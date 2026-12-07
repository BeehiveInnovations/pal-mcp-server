"""clink tool - bridge PAL MCP requests to external AI CLIs."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass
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

# Long CLI runs can outlive the deadline an MCP client allows for a single tool call.
# Instead of losing the work when the caller gives up, clink hands back a job handle
# before that deadline and lets the caller poll for the finished result.
DEFAULT_WAIT_SECONDS = 140.0
MAX_WAIT_SECONDS = 165
JOB_RESULT_TTL_SECONDS = 600
DEFAULT_WAIT_SECONDS_ENV = "CLINK_DEFAULT_WAIT_SECONDS"


def _get_default_wait_seconds() -> float:
    """Resolve how long a single clink call waits before handing back a job_id.

    Hosts differ in how long they allow a tool call to run, so the budget can be
    overridden with the ``CLINK_DEFAULT_WAIT_SECONDS`` environment variable. Values
    outside ``[0, MAX_WAIT_SECONDS]`` are clamped so a bad setting cannot make a call
    outlive the hard deadline.
    """
    raw = os.getenv(DEFAULT_WAIT_SECONDS_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_WAIT_SECONDS

    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.warning(
            "Ignoring invalid %s=%r; falling back to %ss",
            DEFAULT_WAIT_SECONDS_ENV,
            raw,
            DEFAULT_WAIT_SECONDS,
        )
        return DEFAULT_WAIT_SECONDS

    return max(0.0, min(value, float(MAX_WAIT_SECONDS)))


@dataclass
class _CLinkJob:
    """Isolated state for one background CLI execution.

    Every job carries its own request/client/role/material snapshot so that two
    concurrent reviews (or a poll arriving while another job runs) can never leak
    settings into each other through the shared tool instance.
    """

    job_id: str
    cli_name: str
    role_name: str
    client_config: ResolvedCLIClient
    role_config: ResolvedCLIRole
    request: CLinkRequest
    arguments: dict[str, Any]
    model_context: Any
    continuation_id: str | None
    created_at: float
    prompt_text: str
    system_prompt_text: str
    files: list[str]
    images: list[str]
    task: asyncio.Task[None] | None = None
    final_response_json: str | None = None
    final_error_json: str | None = None
    finalized: bool = False
    cancelled: bool = False
    completed_at: float | None = None
    # Set while a cancellation is being processed so a deferred finalizer knows
    # whether the handle must be dropped (undelivered job) or kept for polling.
    discard_on_cancel: bool = False


class CLinkRequest(BaseModel):
    """Request model for clink tool."""

    prompt: str | None = Field(
        default=None,
        description="Prompt forwarded to the target CLI. Required unless job_id is supplied.",
    )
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
    job_id: str | None = Field(
        default=None,
        description=(
            "Background job handle returned with status='in_progress'. Supply it alone to keep "
            "waiting for the same execution; do not resend the prompt."
        ),
    )
    wait_seconds: int | None = Field(
        default=None,
        ge=0,
        le=MAX_WAIT_SECONDS,
        description=(
            "How long to wait for the CLI before returning status='in_progress' with a job_id "
            f"(default {DEFAULT_WAIT_SECONDS:g}s, max {MAX_WAIT_SECONDS}s). 0 returns immediately."
        ),
    )
    cancel_job: bool = Field(
        default=False,
        description="When used with job_id, terminates the running CLI process and discards its result.",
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
        self._jobs: dict[str, _CLinkJob] = {}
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
            "job_id": {
                "type": "string",
                "description": (
                    "Background job handle returned with status='in_progress'. Pass it alone (no prompt) "
                    "to keep waiting for the same execution until it finishes."
                ),
            },
            "wait_seconds": {
                "type": "integer",
                "minimum": 0,
                "maximum": MAX_WAIT_SECONDS,
                "description": (
                    f"Seconds to wait for the CLI before returning status='in_progress' with a job_id "
                    f"(default {DEFAULT_WAIT_SECONDS:g}, max {MAX_WAIT_SECONDS}). 0 returns immediately."
                ),
            },
            "cancel_job": {
                "type": "boolean",
                "default": False,
                "description": "With job_id, terminate the running CLI process and discard its result.",
            },
        }

        schema = {
            "type": "object",
            "properties": properties,
            # prompt/job_id are validated in execute(): a job_id poll intentionally sends
            # no prompt, so neither can be marked required here.
            "required": [],
            "additionalProperties": False,
        }

        return schema

    def get_tool_fields(self) -> dict[str, dict[str, Any]]:
        """Unused by clink because we override the schema end-to-end."""
        return {}

    async def execute(self, arguments: dict[str, Any]) -> list[TextContent]:
        # Drop finished jobs whose cached result has outlived the retention window.
        self._cleanup_expired_jobs()

        request = self.get_request_model()(**arguments)

        # Poll / cancel path: the execution was already started by an earlier call.
        if request.job_id:
            return await self._handle_existing_job(request)

        self._current_arguments = arguments

        continuation_id = self.get_request_continuation_id(request)
        # reconstruct_thread_context() records the caller's inline prompt as a user turn before
        # this tool runs; a continuation rejected below must not leave that turn behind.
        recorded_inline_prompt = arguments["_original_user_prompt"] if "_original_user_prompt" in arguments else ""

        try:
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

            images = self.get_request_images(request)

            self._model_context = arguments.get("_model_context")

            system_prompt_text = role_config.prompt_path.read_text(encoding="utf-8")
            include_system_prompt = not self._use_external_system_prompt(client_config)

            # ``prompt.txt`` wins over the inline text and reconstruct_thread_context() only
            # records a user turn for a non-empty inline prompt, so remember what the caller
            # actually supplied before the file is consumed below.
            prompt_file_supplied = any(
                Path(file_path).name == "prompt.txt" for file_path in self.get_request_files(request)
            )
            raw_inline_prompt = (
                arguments["_original_user_prompt"] if "_original_user_prompt" in arguments else (request.prompt or "")
            )

            try:
                prompt_text = await self._prepare_prompt_for_role(
                    request,
                    role_config,
                    system_prompt=system_prompt_text,
                    include_system_prompt=include_system_prompt,
                    raw_inline_prompt=raw_inline_prompt,
                )
            except ToolExecutionError:
                # Prompt validation already produced a structured tool error.
                raise
            except Exception as exc:
                logger.exception("Failed to prepare clink prompt")
                self._raise_tool_error(f"Failed to prepare prompt: {exc}")
        except Exception:
            # Nothing was started, so drop the turn the host recorded for this request.
            if continuation_id and recorded_inline_prompt:
                self._discard_rejected_user_turn(continuation_id, recorded_inline_prompt)
            raise

        # prompt.txt is consumed while assembling the message; keep it out of the job's
        # file references so the CLI is not asked to read it again.
        remaining_files = self.get_request_files(request)

        if continuation_id and prompt_file_supplied:
            self._record_continuation_user_turn(
                continuation_id,
                request.prompt or "",
                remaining_files,
                raw_inline_prompt=raw_inline_prompt,
            )

        job = _CLinkJob(
            job_id=str(uuid.uuid4()),
            cli_name=client_config.name,
            role_name=role_config.name,
            client_config=client_config,
            role_config=role_config,
            request=request,
            arguments=dict(arguments),
            model_context=arguments.get("_model_context"),
            continuation_id=continuation_id,
            created_at=time.monotonic(),
            prompt_text=prompt_text,
            system_prompt_text=system_prompt_text,
            files=remaining_files,
            images=images,
        )

        # Run detached so a host-side deadline cannot discard a long review: the task
        # keeps going and its result is collected by a later job_id call.
        job.task = asyncio.create_task(self._run_job(job))
        self._jobs[job.job_id] = job

        return await self._await_job(job, request.wait_seconds, cancel_on_caller_cancel=True)

    # ------------------------------------------------------------------
    # Background job orchestration
    # ------------------------------------------------------------------

    def _cleanup_expired_jobs(self) -> None:
        now = time.monotonic()
        for job_id, job in list(self._jobs.items()):
            if job.completed_at is not None and now - job.completed_at > JOB_RESULT_TTL_SECONDS:
                self._jobs.pop(job_id, None)

    async def _handle_existing_job(self, request: CLinkRequest) -> list[TextContent]:
        job = self._jobs.get(request.job_id or "")
        if job is None:
            self._raise_tool_error(
                f"Unknown clink job_id '{request.job_id}'. It may have expired (results are kept for "
                f"{JOB_RESULT_TTL_SECONDS}s) or the PAL MCP server was restarted; start a new review instead."
            )

        if request.cancel_job:
            return await self._cancel_job(job)

        return await self._await_job(job, request.wait_seconds)

    def _finalize_cancelled_job(self, job: _CLinkJob) -> list[TextContent]:
        """Record the cancellation outcome for a job whose CLI already stopped."""
        if job.finalized and (job.final_response_json or job.final_error_json):
            # The CLI finished before the cancellation landed: its result (and, for a
            # continuation, the recorded assistant turn) already exists, so keep it
            # instead of hiding it behind a cancellation notice.
            return self._job_result_payload(job)

        job.cancelled = True
        if not job.finalized:
            job.finalized = True
            job.completed_at = time.monotonic()

        output = ToolOutput(
            status="success",
            content=f"clink job {job.job_id} was cancelled.",
            content_type="text",
            metadata={"tool_name": "clink", "job_id": job.job_id, "cancelled": True, "cli_name": job.cli_name},
        )
        # Cache the notice so later polls of the same handle stay idempotent instead
        # of failing as if the job had vanished.
        job.final_response_json = output.model_dump_json()
        job.final_error_json = None
        return [TextContent(type="text", text=job.final_response_json)]

    def _finalize_cancelled_job_when_done(self, job: _CLinkJob, task: asyncio.Task[None], *, discard: bool) -> None:
        """Finish a cancellation only after the CLI teardown really completed.

        The ``cancel_job`` call itself can be cancelled (host deadline, client
        disconnect). Finalizing at that point would cache a cancelled result while the
        CLI process tree may still be alive, so the finalization is attached to the job
        task instead and runs once the teardown is done.
        """

        def _on_job_done(done_task: asyncio.Task[None]) -> None:
            if not done_task.cancelled():
                # Retrieve the exception so a failing teardown is not reported as unhandled.
                done_task.exception()
            self._finalize_cancelled_job(job)
            if discard:
                self._jobs.pop(job.job_id, None)

        task.add_done_callback(_on_job_done)

    async def _shutdown_job_task(self, job: _CLinkJob) -> bool:
        """Cancel the job task and wait for its CLI cleanup to finish.

        Returns once the CLI process tree is gone, so the caller may finalize the job.
        If the calling coroutine is cancelled first, the deferred finalizer is armed and
        the cancellation is re-raised: the job is never finalized early.
        """
        already_cancelling = job.cancelled
        if job.finalized:
            # Nothing left to tear down, and the cached result must stay untouched.
            return True
        job.cancelled = True
        task = job.task
        if task is None or task.done():
            return True

        if not already_cancelling:
            # A second cancel() would be injected into the cleanup coroutine and could
            # abort the process-tree teardown halfway through.
            task.cancel()

        try:
            # shield(): a cancellation of this call must not propagate into the job task
            # (nor cut the await short) before the CLI process tree is torn down.
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():
                # The job task finished cancelling: the teardown ran to completion.
                return True
            self._finalize_cancelled_job_when_done(job, task, discard=job.discard_on_cancel)
            raise
        except Exception:
            logger.debug("Background clink job %s raised while cancelling", job.job_id, exc_info=True)

        if not already_cancelling and job.finalized and (job.final_response_json or job.final_error_json):
            # The task completed before cancel() took effect: it was never a cancellation.
            job.cancelled = False

        return True

    async def _cancel_job(self, job: _CLinkJob) -> list[TextContent]:
        if job.finalized:
            # A cancel that arrives after completion must return the real result: the CLI
            # already ran and its answer is recorded in the thread.
            return self._job_result_payload(job)

        job.discard_on_cancel = False
        await self._shutdown_job_task(job)
        if job.finalized and (job.final_response_json or job.final_error_json):
            return self._job_result_payload(job)
        return self._finalize_cancelled_job(job)

    async def _await_job(
        self,
        job: _CLinkJob,
        wait_seconds: int | None,
        *,
        cancel_on_caller_cancel: bool = False,
    ) -> list[TextContent]:
        if job.finalized:
            return self._job_result_payload(job)

        default_wait = _get_default_wait_seconds()
        effective_wait = (
            default_wait if wait_seconds is None else max(0.0, min(float(wait_seconds), float(MAX_WAIT_SECONDS)))
        )

        if effective_wait > 0 and job.task is not None:
            try:
                # shield() is essential: a host-side timeout must not cancel the task.
                await asyncio.wait_for(asyncio.shield(job.task), timeout=effective_wait)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                if job.cancelled and job.task is not None and job.task.done():
                    # The job was cancelled and its cleanup already finished; report the
                    # cached cancellation instead of a stale cancellation error.
                    return self._finalize_cancelled_job(job)
                # The caller was cancelled before the wait expired (for example the host
                # deadline is shorter than the default wait). shield() keeps the job
                # alive, but on the first call the job_id has not been delivered yet, so
                # nobody could ever poll or cancel it - clean it up instead of leaking a
                # token-burning orphan. Later polls already own a handle, so they let the
                # job keep running.
                if cancel_on_caller_cancel and not job.finalized:
                    await self._abandon_job(job)
                raise

        if job.finalized:
            return self._job_result_payload(job)

        return self._in_progress_payload(job)

    async def _abandon_job(self, job: _CLinkJob) -> None:
        """Cancel a detached job whose job_id was never handed to the caller."""
        job.discard_on_cancel = True
        await self._shutdown_job_task(job)
        self._finalize_cancelled_job(job)
        self._jobs.pop(job.job_id, None)

    def _job_result_payload(self, job: _CLinkJob) -> list[TextContent]:
        if job.final_error_json:
            raise ToolExecutionError(job.final_error_json)
        if job.final_response_json:
            return [TextContent(type="text", text=job.final_response_json)]
        self._raise_tool_error(f"clink job {job.job_id} finished without a result.")

    def _in_progress_payload(self, job: _CLinkJob) -> list[TextContent]:
        elapsed = round(time.monotonic() - job.created_at, 1)
        output = ToolOutput(
            status="in_progress",
            content=(
                f"CLI '{job.cli_name}' is still running after {elapsed}s. Call clink with "
                f"job_id='{job.job_id}' to keep waiting for the same execution; do not resend the prompt."
            ),
            content_type="text",
            metadata={
                "tool_name": "clink",
                "job_id": job.job_id,
                "cli_name": job.cli_name,
                "role": job.role_name,
                "elapsed_seconds": elapsed,
            },
        )
        return [TextContent(type="text", text=output.model_dump_json())]

    async def _run_job(self, job: _CLinkJob) -> None:
        """Execute the CLI detached from any single MCP call and cache the result."""
        agent = create_agent(job.client_config)

        try:
            result = await agent.run(
                role=job.role_config,
                prompt=job.prompt_text,
                system_prompt=job.system_prompt_text if job.system_prompt_text.strip() else None,
                files=job.files,
                images=job.images,
            )
        except asyncio.CancelledError:
            job.cancelled = True
            job.completed_at = time.monotonic()
            raise
        except CLIAgentError as exc:
            metadata = self._build_error_metadata(job.client_config, exc)
            error_output = ToolOutput(
                status="error",
                content=f"CLI '{job.client_config.name}' execution failed: {exc}",
                content_type="text",
                metadata=metadata,
            )
            job.final_error_json = error_output.model_dump_json()
            job.finalized = True
            job.completed_at = time.monotonic()
            return
        except Exception as exc:
            logger.exception("Unexpected failure in clink job %s", job.job_id)
            error_output = ToolOutput(status="error", content=f"clink job failed: {exc}", content_type="text")
            job.final_error_json = error_output.model_dump_json()
            job.finalized = True
            job.completed_at = time.monotonic()
            return

        try:
            job.final_response_json = self._build_job_output(job, result)
        except Exception as exc:
            logger.exception("Failed to assemble clink job %s output", job.job_id)
            error_output = ToolOutput(
                status="error", content=f"clink job output assembly failed: {exc}", content_type="text"
            )
            job.final_error_json = error_output.model_dump_json()
        finally:
            job.finalized = True
            job.completed_at = time.monotonic()

    def _build_job_output(self, job: _CLinkJob, result: AgentOutput) -> str:
        """Convert a finished CLI run into the serialized tool response.

        Multiple jobs may run concurrently on the same tool instance, so the shared
        `_current_arguments` / `_model_context` scratch fields are swapped in and out
        around this call instead of being left to whatever the last caller set.
        """
        saved_arguments = getattr(self, "_current_arguments", None)
        saved_model_context = getattr(self, "_model_context", None)
        self._current_arguments = job.arguments
        self._model_context = job.model_context

        try:
            metadata = self._build_success_metadata(job.client_config, job.role_config, result)
            metadata = self._prune_metadata(metadata, job.client_config, reason="normal")

            content, metadata = self._apply_output_limit(
                job.client_config,
                result.parsed.content,
                metadata,
            )

            model_info = {
                "provider": job.client_config.name,
                "model_name": result.parsed.metadata.get("model_used"),
            }

            if job.continuation_id:
                try:
                    self._record_assistant_turn(job.continuation_id, content, job.request, model_info)
                except Exception:
                    logger.debug(
                        "Failed to record assistant turn for continuation %s",
                        job.continuation_id,
                        exc_info=True,
                    )

            continuation_offer = self._create_continuation_offer(job.request, model_info)
            if continuation_offer:
                tool_output = self._create_continuation_offer_response(
                    content,
                    continuation_offer,
                    job.request,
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

            return tool_output.model_dump_json()
        finally:
            self._current_arguments = saved_arguments
            self._model_context = saved_model_context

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
        raw_inline_prompt: str | None = None,
    ) -> str:
        """Load the role prompt and assemble the final user message.

        ``raw_inline_prompt`` is what the caller actually typed: on a continuation
        ``request.prompt`` carries the reconstructed history, so prompt validation must use
        the caller's value instead.
        """
        self._active_system_prompt = system_prompt
        try:
            # handle_prompt_file_with_fallback() prefers prompt.txt over the inline text and
            # then drops the file from the request, so the file body is what the CLI actually
            # received. Remember that up front: conversation memory must record the same text
            # even when the caller also passed an inline prompt.
            prompt_file_supplied = any(
                Path(file_path).name == "prompt.txt" for file_path in self.get_request_files(request)
            )
            # A continuation call arrives with the reconstructed thread history embedded in
            # ``prompt``; resolving prompt.txt must splice the file body in rather than throw
            # that history away.
            reconstructed_prompt = request.prompt or ""
            # Reconstruction is a property of the call, not of the prompt text: a fresh call
            # may legitimately contain the history marker in its own words.
            current_arguments = getattr(self, "_current_arguments", None) or {}
            is_continuation = bool(self.get_request_continuation_id(request))
            has_reconstructed_history = (
                is_continuation
                and "_original_user_prompt" in current_arguments
                and "=== CONVERSATION HISTORY" in reconstructed_prompt
            )
            if prompt_file_supplied:
                # ``handle_prompt_file_with_fallback()`` silently falls back to
                # ``request.prompt`` when the file cannot be read, which on a continuation is
                # the reconstructed history: that would ship (and record) history as if it
                # were the new user turn. Read the file explicitly and reject it instead.
                prompt_content, updated_files = self.handle_prompt_file(self.get_request_files(request))
                if not (prompt_content or "").strip():
                    if is_continuation:
                        self._raise_tool_error(
                            "clink could not read a non-empty prompt from 'prompt.txt'; refusing to "
                            "reuse the reconstructed conversation history as the prompt."
                        )
                    # A fresh call still has its own prompt: an unreadable prompt.txt must not
                    # discard it, so fall back to the inline text.
                    prompt_content = self.get_request_prompt(request)
                    if not (prompt_content or "").strip():
                        self._raise_tool_error(
                            "clink could not read a non-empty prompt from 'prompt.txt' and no "
                            "inline 'prompt' was supplied."
                        )
                size_check = self.check_prompt_size(self.get_prompt_content_for_size_validation(prompt_content))
                if size_check:
                    self._raise_tool_error(ToolOutput(**size_check).model_dump_json())
                self.set_request_files(request, updated_files or [])
                file_body = prompt_content.strip()
                # Keep ``request.prompt`` clean (the file body only): it is the user turn
                # conversation memory must record, while the CLI receives the merged prompt.
                request.prompt = file_body
                user_content = file_body
                if has_reconstructed_history:
                    user_content = self._merge_prompt_file_into_history(
                        reconstructed_prompt,
                        file_body,
                        raw_inline_prompt=raw_inline_prompt,
                    )
            else:
                # ``request.prompt`` holds the reconstructed history on a continuation, so the
                # caller's own input is what has to be validated here: history alone must not
                # satisfy the contract that a prompt is required outside a job_id poll.
                caller_prompt = request.prompt if raw_inline_prompt is None else raw_inline_prompt
                if not caller_prompt.strip():
                    self._raise_tool_error("clink requires a non-empty 'prompt' when no job_id is supplied.")
                user_content = self.handle_prompt_file_with_fallback(request).strip()
                if not user_content:
                    self._raise_tool_error("clink requires a non-empty 'prompt' when no job_id is supplied.")
            # ``handle_prompt_file()`` reports updated files as ``None`` when prompt.txt was
            # the only file, leaving ``absolute_file_paths`` untouched; drop prompt.txt so
            # it is neither re-referenced below nor forwarded to the CLI.
            current_files = self.get_request_files(request)
            if any(Path(file_path).name == "prompt.txt" for file_path in current_files):
                self.set_request_files(
                    request,
                    [file_path for file_path in current_files if Path(file_path).name != "prompt.txt"],
                )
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

    @staticmethod
    def _merge_prompt_file_into_history(
        reconstructed_prompt: str, file_body: str, *, raw_inline_prompt: str | None = None
    ) -> str:
        """Splice a prompt.txt body into an already reconstructed thread prompt.

        ``reconstruct_thread_context()`` skips ``add_turn()`` for an empty inline prompt and
        still appends ``=== NEW USER INPUT ===`` with an empty body, so the file has to
        replace that section instead of overwriting the whole prompt.
        """
        marker = "=== NEW USER INPUT ===\n"
        if marker not in reconstructed_prompt:
            return f"{reconstructed_prompt}\n\n=== NEW USER INPUT ===\n{file_body}"

        prefix, remainder = reconstructed_prompt.split(marker, 1)
        inline = raw_inline_prompt or ""
        if inline and remainder.startswith(inline):
            # prompt.txt wins over the inline text that is already in the history block.
            remainder = remainder[len(inline) :]
        return f"{prefix}{marker}{file_body}{remainder}"

    def _discard_rejected_user_turn(self, continuation_id: str, expected_content: str) -> None:
        """Drop the user turn the host recorded for a continuation that was rejected."""
        try:
            from utils.conversation_memory import discard_last_user_turn

            discard_last_user_turn(continuation_id, expected_content=expected_content)
        except Exception:
            logger.debug("Failed to drop rejected user turn for %s", continuation_id, exc_info=True)

    def _record_continuation_user_turn(
        self, continuation_id: str, content: str, files: list[str], *, raw_inline_prompt: str = ""
    ) -> None:
        """Make the thread's newest user turn match the prompt the CLI actually received.

        ``reconstruct_thread_context()`` records the inline prompt as a user turn before this
        tool resolves ``prompt.txt``. When the file wins it becomes the real new input, so that
        turn is corrected in place instead of appending a second, conflicting one. A
        prompt.txt-only turn was never recorded and is appended here.
        """
        if not content.strip():
            return
        try:
            from utils.conversation_memory import add_turn, replace_last_user_turn

            if raw_inline_prompt and replace_last_user_turn(
                continuation_id, content, files=files, expected_content=raw_inline_prompt
            ):
                return
            add_turn(continuation_id, "user", content, files=files)
        except Exception:
            logger.debug("Failed to record file-backed user turn for %s", continuation_id, exc_info=True)

    def get_request_prompt(self, request: CLinkRequest) -> str:
        """Return the inline prompt, or an empty string when only prompt.txt is used."""
        return request.prompt or ""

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
