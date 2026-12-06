"""clink tool - bridge PAL MCP requests to external AI CLIs."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mcp.types import TextContent
from pydantic import BaseModel, Field

from clink import get_registry
from clink.agents import AgentOutput, CLIAgentError, create_agent
from clink.models import ResolvedCLIClient, ResolvedCLIRole
from config import TEMPERATURE_BALANCED
from tools.models import ToolModelCategory, ToolOutput
from tools.shared.base_models import COMMON_FIELD_DESCRIPTIONS
from tools.shared.exceptions import ToolExecutionError
from tools.simple.base import SchemaBuilder, SimpleTool

logger = logging.getLogger(__name__)

MAX_RESPONSE_CHARS = 20_000
SUMMARY_PATTERN = re.compile(r"<SUMMARY>(.*?)</SUMMARY>", re.IGNORECASE | re.DOTALL)


class CLinkRequest(BaseModel):
    """Request model for clink tool."""

    prompt: str = Field(..., description="Prompt forwarded to the target CLI.")
    cli_name: str | None = Field(
        default=None,
        description="Configured CLI client name to invoke. Defaults to the first configured CLI if omitted.",
    )
    role: str | None = Field(
        default=None,
        description="Optional role preset defined in the CLI configuration (defaults to 'default').",
    )
    absolute_file_paths: list[str] = Field(
        default_factory=list,
        description=COMMON_FIELD_DESCRIPTIONS["absolute_file_paths"],
    )
    images: list[str] = Field(
        default_factory=list,
        description=COMMON_FIELD_DESCRIPTIONS["images"],
    )
    continuation_id: str | None = Field(
        default=None,
        description=COMMON_FIELD_DESCRIPTIONS["continuation_id"],
    )
    fresh_session: bool = Field(
        default=False,
        description=(
            "When true, forces a brand-new CLI session for this turn even if the continuation_id "
            "is bound to a resumable native CLI session. Omit continuation_id entirely to start a "
            "brand-new conversation thread as well."
        ),
    )


class CLinkTool(SimpleTool):
    """Bridge MCP requests to configured CLI agents.

    Schema metadata is cached at construction time and execution relies on the shared
    SimpleTool hooks for conversation memory. Prompt preparation is customised so we
    pass instructions and file references suitable for another CLI agent.
    """

    def __init__(self) -> None:
        # Cache registry metadata so the schema surfaces concrete enum values.
        self._registry = get_registry()
        self._cli_names = self._registry.list_clients()
        self._role_map: dict[str, list[str]] = {name: self._registry.list_roles(name) for name in self._cli_names}
        self._all_roles: list[str] = sorted({role for roles in self._role_map.values() for role in roles})
        if "gemini" in self._cli_names:
            self._default_cli_name = "gemini"
        else:
            self._default_cli_name = self._cli_names[0] if self._cli_names else None
        self._active_system_prompt: str = ""
        super().__init__()

    def get_name(self) -> str:
        return "clink"

    def get_description(self) -> str:
        return (
            "Link a request to an external AI CLI (Gemini CLI, Qwen CLI, etc.) through PAL MCP to reuse "
            "their capabilities inside existing workflows."
        )

    def get_annotations(self) -> dict[str, Any]:
        return {"readOnlyHint": True}

    def requires_model(self) -> bool:
        return False

    def get_model_category(self) -> ToolModelCategory:
        return ToolModelCategory.BALANCED

    def get_default_temperature(self) -> float:
        return TEMPERATURE_BALANCED

    def get_system_prompt(self) -> str:
        return self._active_system_prompt or ""

    def get_request_model(self):
        return CLinkRequest

    def get_input_schema(self) -> dict[str, Any]:
        # Surface configured CLI names and roles directly in the schema so MCP clients
        # (and downstream agents) can discover available options without consulting
        # a separate registry call.
        role_descriptions = []
        for name in self._cli_names:
            roles = ", ".join(sorted(self._role_map.get(name, ["default"]))) or "default"
            role_descriptions.append(f"{name}: {roles}")

        if role_descriptions:
            cli_available = ", ".join(self._cli_names) if self._cli_names else "(none configured)"
            default_text = (
                f" Default: {self._default_cli_name}." if self._default_cli_name and len(self._cli_names) <= 1 else ""
            )
            cli_description = (
                "Configured CLI client name (from conf/cli_clients). Available: " + cli_available + default_text
            )
            role_description = (
                "Optional role preset defined for the selected CLI (defaults to 'default'). Roles per CLI: "
                + "; ".join(role_descriptions)
            )
        else:
            cli_description = "Configured CLI client name (from conf/cli_clients)."
            role_description = "Optional role preset defined for the selected CLI (defaults to 'default')."

        properties = {
            "prompt": {
                "type": "string",
                "description": "User request forwarded to the CLI (conversation context is pre-applied).",
            },
            "cli_name": {
                "type": "string",
                "enum": self._cli_names,
                "description": cli_description,
            },
            "role": {
                "type": "string",
                "enum": self._all_roles or ["default"],
                "description": role_description,
            },
            "absolute_file_paths": SchemaBuilder.SIMPLE_FIELD_SCHEMAS["absolute_file_paths"],
            "images": SchemaBuilder.COMMON_FIELD_SCHEMAS["images"],
            "continuation_id": SchemaBuilder.COMMON_FIELD_SCHEMAS["continuation_id"],
            "fresh_session": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Force a brand-new CLI session even when continuation_id could resume an existing "
                    "native CLI session (fresh_session=true)."
                ),
            },
        }

        schema = {
            "type": "object",
            "properties": properties,
            "required": ["prompt"],
            "additionalProperties": False,
        }

        if len(self._cli_names) > 1:
            schema["required"].append("cli_name")

        return schema

    def get_tool_fields(self) -> dict[str, dict[str, Any]]:
        """Unused by clink because we override the schema end-to-end."""
        return {}

    async def execute(self, arguments: dict[str, Any]) -> list[TextContent]:
        self._current_arguments = arguments
        request = self.get_request_model()(**arguments)

        path_error = self._validate_file_paths(request)
        if path_error:
            self._raise_tool_error(path_error)

        selected_cli = request.cli_name or self._default_cli_name
        if not selected_cli:
            self._raise_tool_error("No CLI clients are configured for clink.")

        try:
            client_config = self._registry.get_client(selected_cli)
        except KeyError as exc:
            self._raise_tool_error(str(exc))

        try:
            role_config = client_config.get_role(request.role)
        except KeyError as exc:
            self._raise_tool_error(str(exc))

        absolute_file_paths = self.get_request_files(request)
        images = self.get_request_images(request)
        continuation_id = self.get_request_continuation_id(request)

        self._model_context = arguments.get("_model_context")

        system_prompt_text = role_config.prompt_path.read_text(encoding="utf-8")
        include_system_prompt = not self._use_external_system_prompt(client_config)

        # A prompt.txt in the request carries the real instructions while `prompt` may
        # only be a short pointer. Remember its contents before _prepare_prompt_for_role
        # consumes it (that path removes the file from the request).
        prompt_file_content: str | None = None
        if absolute_file_paths:
            try:
                prompt_file_content, _ = self.handle_prompt_file(absolute_file_paths)
            except Exception:
                logger.debug("Failed to read prompt.txt for clink resume", exc_info=True)
                prompt_file_content = None

        try:
            prompt_text = await self._prepare_prompt_for_role(
                request,
                role_config,
                system_prompt=system_prompt_text,
                include_system_prompt=include_system_prompt,
            )
        except Exception as exc:
            logger.exception("Failed to prepare clink prompt")
            self._raise_tool_error(f"Failed to prepare prompt: {exc}")

        # prompt.txt was consumed above; keep the rest of the files for reference rendering.
        remaining_files = self.get_request_files(request)

        agent = create_agent(client_config)

        session_key = self._cli_session_key(client_config, role_config)
        native_resume_supported = self._supports_native_resume(client_config)
        resume_session_id: str | None = None
        resume_prompt_text: str | None = None

        if continuation_id and native_resume_supported and not request.fresh_session:
            resume_session_id = self._lookup_resume_session(continuation_id, session_key)
            if resume_session_id:
                raw_prompt = self._extract_incremental_prompt(
                    arguments,
                    request,
                    prompt_file_content=prompt_file_content,
                )
                if raw_prompt:
                    resume_prompt_text = self._prepare_resume_prompt(raw_prompt, remaining_files)
                else:
                    # No clean incremental prompt available: fall back to the classic
                    # full-history request rather than replaying history twice.
                    logger.debug(
                        "Clink resume skipped for %s: no incremental prompt available (thread %s)",
                        client_config.name,
                        continuation_id,
                    )
                    resume_session_id = None

        session_resumed = False
        try:
            if resume_session_id and resume_prompt_text is not None:
                try:
                    result = await agent.run(
                        role=role_config,
                        prompt=resume_prompt_text,
                        system_prompt=None,
                        files=remaining_files,
                        images=images,
                        resume_session_id=resume_session_id,
                    )
                    session_resumed = True
                except CLIAgentError as resume_exc:
                    logger.warning(
                        "Clink failed to resume %s session %s (%s); retrying with a fresh session and full history",
                        client_config.name,
                        resume_session_id,
                        resume_exc,
                    )
                    result = await agent.run(
                        role=role_config,
                        prompt=prompt_text,
                        system_prompt=system_prompt_text if system_prompt_text.strip() else None,
                        files=absolute_file_paths,
                        images=images,
                    )
                    session_resumed = False
            else:
                result = await agent.run(
                    role=role_config,
                    prompt=prompt_text,
                    system_prompt=system_prompt_text if system_prompt_text.strip() else None,
                    files=absolute_file_paths,
                    images=images,
                )
        except CLIAgentError as exc:
            metadata = self._build_error_metadata(client_config, exc)
            self._raise_tool_error(
                f"CLI '{client_config.name}' execution failed: {exc}",
                metadata=metadata,
            )

        metadata = self._build_success_metadata(client_config, role_config, result)
        metadata["session_resumed"] = session_resumed
        metadata = self._prune_metadata(metadata, client_config, reason="normal")

        content, metadata = self._apply_output_limit(
            client_config,
            result.parsed.content,
            metadata,
        )

        model_info = {
            "provider": client_config.name,
            "model_name": result.parsed.metadata.get("model_used"),
        }

        if continuation_id:
            try:
                self._record_assistant_turn(continuation_id, content, request, model_info)
            except Exception:
                logger.debug("Failed to record assistant turn for continuation %s", continuation_id, exc_info=True)

        continuation_offer = self._create_continuation_offer(request, model_info)
        if continuation_offer:
            tool_output = self._create_continuation_offer_response(
                content,
                continuation_offer,
                request,
                model_info,
            )
            tool_output.metadata = self._merge_metadata(tool_output.metadata, metadata)
        else:
            tool_output = ToolOutput(
                status="success",
                content=content,
                content_type="text",
                metadata=metadata,
            )

        self._bind_cli_session(
            client=client_config,
            role=role_config,
            native_resume_supported=native_resume_supported,
            continuation_id=continuation_id,
            continuation_offer=continuation_offer,
            session_key=session_key,
            result=result,
        )

        return [TextContent(type="text", text=tool_output.model_dump_json())]

    # ------------------------------------------------------------------
    # Native CLI session reuse helpers
    # ------------------------------------------------------------------

    def _supports_native_resume(self, client: ResolvedCLIClient) -> bool:
        """Whether the CLI can resume its own session id (currently Claude only)."""
        runner_name = (client.runner or client.name or "").lower()
        return runner_name == "claude"

    def _cli_session_key(self, client: ResolvedCLIClient, role: ResolvedCLIRole) -> str:
        """Key isolating native sessions per CLI client and role."""
        return f"{client.name}:{role.name}"

    def _lookup_resume_session(self, thread_id: str, session_key: str) -> str | None:
        try:
            from utils.conversation_memory import get_thread_cli_session

            return get_thread_cli_session(thread_id, session_key)
        except Exception:
            logger.debug("Failed to look up CLI session for thread %s", thread_id, exc_info=True)
            return None

    def _extract_incremental_prompt(
        self,
        arguments: dict[str, Any],
        request: CLinkRequest,
        *,
        prompt_file_content: str | None = None,
    ) -> str | None:
        """Return the current turn's prompt only, without reconstructed history.

        A prompt.txt file holds the effective request while the ``prompt`` field may be
        a short pointer to it, so its contents win when present.
        """
        if prompt_file_content and prompt_file_content.strip():
            return prompt_file_content.strip()

        raw_prompt = arguments.get("_raw_prompt")
        if isinstance(raw_prompt, str) and raw_prompt.strip():
            return raw_prompt.strip()

        prompt = request.prompt or ""
        if "=== CONVERSATION HISTORY ===" in prompt:
            # History was injected but the original input is unavailable: refuse to
            # resume with a duplicated history prompt.
            return None
        return prompt.strip() or None

    def _prepare_resume_prompt(self, raw_prompt: str, files: list[str]) -> str:
        """Assemble a minimal prompt for a resumed native CLI session."""
        sections: list[str] = [raw_prompt.strip()]
        file_section = self._format_file_references(files)
        if file_section:
            sections.append("=== FILE REFERENCES ===\n" + file_section)
        return "\n\n".join(section for section in sections if section)

    def _bind_cli_session(
        self,
        *,
        client: ResolvedCLIClient,
        role: ResolvedCLIRole,
        native_resume_supported: bool,
        continuation_id: str | None,
        continuation_offer: dict[str, Any] | None,
        session_key: str,
        result: AgentOutput,
    ) -> None:
        """Persist the CLI-reported session id for later native resumption."""
        if not native_resume_supported:
            return

        active_thread_id = continuation_id or (
            continuation_offer.get("continuation_id") if continuation_offer else None
        )
        if not active_thread_id:
            return

        new_session_id = result.parsed.metadata.get("session_id")
        if not isinstance(new_session_id, str) or not new_session_id:
            return

        try:
            from utils.conversation_memory import set_thread_cli_session

            if set_thread_cli_session(active_thread_id, session_key, new_session_id):
                logger.debug(
                    "Bound %s session %s to thread %s (%s)",
                    client.name,
                    new_session_id,
                    active_thread_id,
                    session_key,
                )
        except Exception:
            logger.debug("Failed to bind CLI session for thread %s", active_thread_id, exc_info=True)

    async def prepare_prompt(self, request) -> str:
        client_config = self._registry.get_client(request.cli_name)
        role_config = client_config.get_role(request.role)
        system_prompt_text = role_config.prompt_path.read_text(encoding="utf-8")
        include_system_prompt = not self._use_external_system_prompt(client_config)
        return await self._prepare_prompt_for_role(
            request,
            role_config,
            system_prompt=system_prompt_text,
            include_system_prompt=include_system_prompt,
        )

    async def _prepare_prompt_for_role(
        self,
        request: CLinkRequest,
        role: ResolvedCLIRole,
        *,
        system_prompt: str,
        include_system_prompt: bool,
    ) -> str:
        """Load the role prompt and assemble the final user message."""
        self._active_system_prompt = system_prompt
        try:
            user_content = self.handle_prompt_file_with_fallback(request).strip()
            guidance = self._agent_capabilities_guidance()
            file_section = self._format_file_references(self.get_request_files(request))

            sections: list[str] = []
            active_prompt = self.get_system_prompt().strip()
            if include_system_prompt and active_prompt:
                sections.append(active_prompt)
            sections.append(guidance)
            sections.append("=== USER REQUEST ===\n" + user_content)
            if file_section:
                sections.append("=== FILE REFERENCES ===\n" + file_section)
            sections.append("Provide your response below using your own CLI tools as needed:")
            return "\n\n".join(sections)
        finally:
            self._active_system_prompt = ""

    def _use_external_system_prompt(self, client: ResolvedCLIClient) -> bool:
        runner_name = (client.runner or client.name).lower()
        return runner_name == "claude"

    def _build_success_metadata(
        self,
        client: ResolvedCLIClient,
        role: ResolvedCLIRole,
        result: AgentOutput,
    ) -> dict[str, Any]:
        """Capture execution metadata for successful CLI calls."""
        metadata: dict[str, Any] = {
            "cli_name": client.name,
            "role": role.name,
            "command": result.sanitized_command,
            "duration_seconds": round(result.duration_seconds, 3),
            "parser": result.parser_name,
            "return_code": result.returncode,
        }
        metadata.update(result.parsed.metadata)

        if result.stderr.strip():
            metadata.setdefault("stderr", result.stderr.strip())
        if result.output_file_content and "raw" not in metadata:
            metadata["raw_output_file"] = result.output_file_content
        return metadata

    def _merge_metadata(self, base: dict[str, Any] | None, extra: dict[str, Any]) -> dict[str, Any]:
        merged = dict(base or {})
        merged.update(extra)
        return merged

    def _apply_output_limit(
        self,
        client: ResolvedCLIClient,
        content: str,
        metadata: dict[str, Any],
    ) -> tuple[str, dict[str, Any]]:
        if len(content) <= MAX_RESPONSE_CHARS:
            return content, metadata

        summary = self._extract_summary(content)
        if summary:
            summary_text = summary
            if len(summary_text) > MAX_RESPONSE_CHARS:
                logger.debug(
                    "Clink summary from %s exceeded %d chars; truncating summary to fit.",
                    client.name,
                    MAX_RESPONSE_CHARS,
                )
                summary_text = summary_text[:MAX_RESPONSE_CHARS]
            summary_metadata = self._prune_metadata(metadata, client, reason="summary")
            summary_metadata.update(
                {
                    "output_summarized": True,
                    "output_original_length": len(content),
                    "output_summary_length": len(summary_text),
                    "output_limit": MAX_RESPONSE_CHARS,
                }
            )
            logger.info(
                "Clink compressed %s output via <SUMMARY>: original=%d chars, summary=%d chars",
                client.name,
                len(content),
                len(summary_text),
            )
            return summary_text, summary_metadata

        truncated_metadata = self._prune_metadata(metadata, client, reason="truncated")
        truncated_metadata.update(
            {
                "output_truncated": True,
                "output_original_length": len(content),
                "output_limit": MAX_RESPONSE_CHARS,
            }
        )

        excerpt_limit = min(4000, MAX_RESPONSE_CHARS // 2)
        excerpt = content[:excerpt_limit]
        truncated_metadata["output_excerpt_length"] = len(excerpt)

        logger.warning(
            "Clink truncated %s output: original=%d chars exceeds limit=%d; excerpt_length=%d",
            client.name,
            len(content),
            MAX_RESPONSE_CHARS,
            len(excerpt),
        )

        message = (
            f"CLI '{client.name}' produced {len(content)} characters, exceeding the configured clink limit "
            f"({MAX_RESPONSE_CHARS} characters). The full output was suppressed to stay within MCP response caps. "
            "Please narrow the request (review fewer files, summarize results) or run the CLI directly for the full log.\n\n"
            f"--- Begin excerpt ({len(excerpt)} of {len(content)} chars) ---\n{excerpt}\n--- End excerpt ---"
        )

        return message, truncated_metadata

    def _extract_summary(self, content: str) -> str | None:
        match = SUMMARY_PATTERN.search(content)
        if not match:
            return None
        summary = match.group(1).strip()
        return summary or None

    def _prune_metadata(
        self,
        metadata: dict[str, Any],
        client: ResolvedCLIClient,
        *,
        reason: str,
    ) -> dict[str, Any]:
        cleaned = dict(metadata)
        events = cleaned.pop("events", None)
        if events is not None:
            cleaned[f"events_removed_for_{reason}"] = True
            logger.debug(
                "Clink dropped %s events metadata for %s response (%s)",
                client.name,
                reason,
                type(events).__name__,
            )
        return cleaned

    def _build_error_metadata(self, client: ResolvedCLIClient, exc: CLIAgentError) -> dict[str, Any]:
        """Assemble metadata for failed CLI calls."""
        metadata: dict[str, Any] = {
            "cli_name": client.name,
            "return_code": exc.returncode,
        }
        if exc.stdout:
            metadata["stdout"] = exc.stdout.strip()
        if exc.stderr:
            metadata["stderr"] = exc.stderr.strip()
        return metadata

    def _raise_tool_error(self, message: str, metadata: dict[str, Any] | None = None) -> None:
        error_output = ToolOutput(status="error", content=message, content_type="text", metadata=metadata)
        raise ToolExecutionError(error_output.model_dump_json())

    def _agent_capabilities_guidance(self) -> str:
        return (
            "You are operating through the Gemini CLI agent. You have access to your full suite of "
            "CLI capabilities—including launching web searches, reading files, and using any other "
            "available tools. Gather current information yourself and deliver the final answer without "
            "asking the PAL MCP host to perform searches or file reads."
        )

    def _format_file_references(self, files: list[str]) -> str:
        if not files:
            return ""

        references: list[str] = []
        for file_path in files:
            try:
                path = Path(file_path)
                stat = path.stat()
                modified = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()
                size = stat.st_size
                references.append(f"- {file_path} (last modified {modified}, {size} bytes)")
            except OSError:
                references.append(f"- {file_path} (unavailable)")
        return "\n".join(references)
