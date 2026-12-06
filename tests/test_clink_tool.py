import json

import pytest

from clink import get_registry
from clink.agents import AgentOutput
from clink.agents.base import CLIAgentError
from clink.parsers.base import ParsedCLIResponse
from tools.clink import MAX_RESPONSE_CHARS, CLinkTool


@pytest.mark.asyncio
async def test_clink_tool_execute(monkeypatch):
    tool = CLinkTool()

    async def fake_run(**kwargs):
        return AgentOutput(
            parsed=ParsedCLIResponse(content="Hello from Gemini", metadata={"model_used": "gemini-2.5-pro"}),
            sanitized_command=["gemini", "-o", "json"],
            returncode=0,
            stdout='{"response": "Hello from Gemini"}',
            stderr="",
            duration_seconds=0.42,
            parser_name="gemini_json",
            output_file_content=None,
        )

    class DummyAgent:
        async def run(self, **kwargs):
            return await fake_run(**kwargs)

    def fake_create_agent(client):
        return DummyAgent()

    monkeypatch.setattr("tools.clink.create_agent", fake_create_agent)

    arguments = {
        "prompt": "Summarize the project",
        "cli_name": "gemini",
        "role": "default",
        "absolute_file_paths": [],
        "images": [],
    }

    results = await tool.execute(arguments)
    assert len(results) == 1

    payload = json.loads(results[0].text)
    assert payload["status"] in {"success", "continuation_available"}
    assert "Hello from Gemini" in payload["content"]
    metadata = payload.get("metadata", {})
    assert metadata.get("cli_name") == "gemini"
    assert metadata.get("command") == ["gemini", "-o", "json"]


def test_registry_lists_roles():
    registry = get_registry()
    clients = registry.list_clients()
    assert {"codex", "gemini"}.issubset(set(clients))
    roles = registry.list_roles("gemini")
    assert "default" in roles
    assert "default" in registry.list_roles("codex")
    codex_client = registry.get_client("codex")
    # Verify codex uses --enable web_search_request (not --search which is unsupported by exec)
    assert codex_client.config_args == [
        "--json",
        "--dangerously-bypass-approvals-and-sandbox",
        "--enable",
        "web_search_request",
    ]


@pytest.mark.asyncio
async def test_clink_tool_defaults_to_first_cli(monkeypatch):
    tool = CLinkTool()

    async def fake_run(**kwargs):
        return AgentOutput(
            parsed=ParsedCLIResponse(content="Default CLI response", metadata={"events": ["foo"]}),
            sanitized_command=["gemini"],
            returncode=0,
            stdout='{"response": "Default CLI response"}',
            stderr="",
            duration_seconds=0.1,
            parser_name="gemini_json",
            output_file_content=None,
        )

    class DummyAgent:
        async def run(self, **kwargs):
            return await fake_run(**kwargs)

    monkeypatch.setattr("tools.clink.create_agent", lambda client: DummyAgent())

    arguments = {
        "prompt": "Hello",
        "absolute_file_paths": [],
        "images": [],
    }

    result = await tool.execute(arguments)
    payload = json.loads(result[0].text)
    metadata = payload.get("metadata", {})
    assert metadata.get("cli_name") == tool._default_cli_name
    assert metadata.get("events_removed_for_normal") is True


@pytest.mark.asyncio
async def test_clink_tool_truncates_large_output(monkeypatch):
    tool = CLinkTool()

    summary_section = "<SUMMARY>This is the condensed summary.</SUMMARY>"
    long_text = "A" * (MAX_RESPONSE_CHARS + 500) + summary_section

    async def fake_run(**kwargs):
        return AgentOutput(
            parsed=ParsedCLIResponse(content=long_text, metadata={"events": ["event1", "event2"]}),
            sanitized_command=["codex"],
            returncode=0,
            stdout="{}",
            stderr="",
            duration_seconds=0.2,
            parser_name="codex_jsonl",
            output_file_content=None,
        )

    class DummyAgent:
        async def run(self, **kwargs):
            return await fake_run(**kwargs)

    monkeypatch.setattr("tools.clink.create_agent", lambda client: DummyAgent())

    arguments = {
        "prompt": "Summarize",
        "cli_name": tool._default_cli_name,
        "absolute_file_paths": [],
        "images": [],
    }

    result = await tool.execute(arguments)
    payload = json.loads(result[0].text)
    assert payload["status"] in {"success", "continuation_available"}
    assert payload["content"].strip() == "This is the condensed summary."
    metadata = payload.get("metadata", {})
    assert metadata.get("output_summarized") is True
    assert metadata.get("events_removed_for_normal") is True
    assert metadata.get("output_original_length") == len(long_text)


@pytest.mark.asyncio
async def test_clink_tool_truncates_without_summary(monkeypatch):
    tool = CLinkTool()

    long_text = "B" * (MAX_RESPONSE_CHARS + 1000)

    async def fake_run(**kwargs):
        return AgentOutput(
            parsed=ParsedCLIResponse(content=long_text, metadata={"events": ["event"]}),
            sanitized_command=["codex"],
            returncode=0,
            stdout="{}",
            stderr="",
            duration_seconds=0.2,
            parser_name="codex_jsonl",
            output_file_content=None,
        )

    class DummyAgent:
        async def run(self, **kwargs):
            return await fake_run(**kwargs)

    monkeypatch.setattr("tools.clink.create_agent", lambda client: DummyAgent())

    arguments = {
        "prompt": "Summarize",
        "cli_name": tool._default_cli_name,
        "absolute_file_paths": [],
        "images": [],
    }

    result = await tool.execute(arguments)
    payload = json.loads(result[0].text)
    assert payload["status"] in {"success", "continuation_available"}
    assert "exceeding the configured clink limit" in payload["content"]
    metadata = payload.get("metadata", {})
    assert metadata.get("output_truncated") is True
    assert metadata.get("events_removed_for_normal") is True
    assert metadata.get("output_original_length") == len(long_text)


# ---------------------------------------------------------------------------
# Native Claude session reuse (--resume) and fresh-session escape hatch
# ---------------------------------------------------------------------------


def _claude_agent_output(*, content="ok", session_id=None):
    metadata = {"model_used": "claude-sonnet-5-5"}
    if session_id:
        metadata["session_id"] = session_id
    return AgentOutput(
        parsed=ParsedCLIResponse(content=content, metadata=metadata),
        sanitized_command=["claude", "--print"],
        returncode=0,
        stdout="{}",
        stderr="",
        duration_seconds=0.1,
        parser_name="claude_json",
        output_file_content=None,
    )


class _RecordingClaudeAgent:
    """Test double that records kwargs and mimics a Claude CLI session."""

    def __init__(self, *, fail_on_resume=False):
        self.calls = []
        self.session_counter = 0
        self.fail_on_resume = fail_on_resume

    async def run(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs.get("resume_session_id") and self.fail_on_resume:
            self.fail_on_resume = False
            raise CLIAgentError("resume failed: session not found")

        self.session_counter += 1
        return _claude_agent_output(session_id=f"claude-sess-{self.session_counter}")


async def _start_claude_thread(tool, agent, monkeypatch):
    monkeypatch.setattr("tools.clink.create_agent", lambda client: agent)
    result = await tool.execute(
        {
            "prompt": "Initial review request",
            "cli_name": "claude",
            "role": "codereviewer",
            "absolute_file_paths": [],
            "images": [],
        }
    )
    payload = json.loads(result[0].text)
    return payload["continuation_offer"]["continuation_id"]


@pytest.mark.asyncio
async def test_clink_tool_claude_native_session_resume(monkeypatch):
    tool = CLinkTool()
    agent = _RecordingClaudeAgent()
    continuation_id = await _start_claude_thread(tool, agent, monkeypatch)

    # Fresh thread: no native resume, new session id gets bound.
    assert agent.calls[0].get("resume_session_id") is None

    enhanced_prompt = (
        "=== CONVERSATION HISTORY ===\n--- Turn 1 (Agent) ---\nInitial review request\n\n"
        "=== NEW USER INPUT ===\nFollow-up question"
    )
    result = await tool.execute(
        {
            "prompt": enhanced_prompt,
            "_raw_prompt": "Follow-up question",
            "cli_name": "claude",
            "role": "codereviewer",
            "continuation_id": continuation_id,
            "absolute_file_paths": [],
            "images": [],
        }
    )
    payload = json.loads(result[0].text)
    metadata = payload.get("metadata", {})

    second_call = agent.calls[1]
    assert second_call["resume_session_id"] == "claude-sess-1"
    assert "=== CONVERSATION HISTORY ===" not in second_call["prompt"]
    assert second_call["prompt"].startswith("Follow-up question")
    # Resumed session must not re-append the system prompt.
    assert second_call["system_prompt"] is None
    assert metadata["session_resumed"] is True


@pytest.mark.asyncio
async def test_clink_tool_claude_fresh_session_override(monkeypatch):
    from utils.conversation_memory import get_thread_cli_session

    tool = CLinkTool()
    agent = _RecordingClaudeAgent()
    continuation_id = await _start_claude_thread(tool, agent, monkeypatch)

    result = await tool.execute(
        {
            "prompt": "=== CONVERSATION HISTORY ===\nold\n\n=== NEW USER INPUT ===\nStart over",
            "_raw_prompt": "Start over",
            "cli_name": "claude",
            "role": "codereviewer",
            "continuation_id": continuation_id,
            "fresh_session": True,
            "absolute_file_paths": [],
            "images": [],
        }
    )
    payload = json.loads(result[0].text)
    metadata = payload.get("metadata", {})

    assert agent.calls[1].get("resume_session_id") is None
    assert metadata["session_resumed"] is False
    # The new session id replaces the previous binding for the same thread/session key.
    assert get_thread_cli_session(continuation_id, "claude:codereviewer") == "claude-sess-2"


@pytest.mark.asyncio
async def test_clink_tool_claude_resume_role_isolation(monkeypatch):
    tool = CLinkTool()
    agent = _RecordingClaudeAgent()
    continuation_id = await _start_claude_thread(tool, agent, monkeypatch)

    result = await tool.execute(
        {
            "prompt": "Different role request",
            "cli_name": "claude",
            "role": "default",
            "continuation_id": continuation_id,
            "absolute_file_paths": [],
            "images": [],
        }
    )
    json.loads(result[0].text)

    # Sessions are keyed per client+role, so a new role must not reuse the old session.
    assert agent.calls[1].get("resume_session_id") is None


@pytest.mark.asyncio
async def test_clink_tool_claude_resume_fallback_on_error(monkeypatch):
    from utils.conversation_memory import get_thread_cli_session

    tool = CLinkTool()
    agent = _RecordingClaudeAgent(fail_on_resume=True)
    continuation_id = await _start_claude_thread(tool, agent, monkeypatch)

    result = await tool.execute(
        {
            "prompt": "=== CONVERSATION HISTORY ===\nold\n\n=== NEW USER INPUT ===\nFollow-up",
            "_raw_prompt": "Follow-up",
            "cli_name": "claude",
            "role": "codereviewer",
            "continuation_id": continuation_id,
            "absolute_file_paths": [],
            "images": [],
        }
    )
    payload = json.loads(result[0].text)
    metadata = payload.get("metadata", {})

    assert len(agent.calls) == 3
    assert agent.calls[1]["resume_session_id"] == "claude-sess-1"
    # Fallback retries with the full reconstructed prompt and no native resume.
    assert agent.calls[2].get("resume_session_id") is None
    assert "=== CONVERSATION HISTORY ===" in agent.calls[2]["prompt"]
    assert metadata["session_resumed"] is False
    assert get_thread_cli_session(continuation_id, "claude:codereviewer") == "claude-sess-2"


@pytest.mark.asyncio
async def test_clink_tool_claude_skips_resume_when_other_tool_turns_interleaved(monkeypatch):
    """clink -> other tool -> clink must not resume a native session missing those turns."""
    from utils.conversation_memory import add_turn

    tool = CLinkTool()
    agent = _RecordingClaudeAgent()
    continuation_id = await _start_claude_thread(tool, agent, monkeypatch)

    # Another PAL tool handled a turn on the same thread.
    add_turn(continuation_id, "user", "Ask chat instead", tool_name="chat")
    add_turn(continuation_id, "assistant", "Chat answer", tool_name="chat")

    enhanced_prompt = (
        "=== CONVERSATION HISTORY ===\n--- Turn 1 (Agent) ---\nInitial review request\n\n"
        "=== NEW USER INPUT ===\nFollow-up question"
    )
    result = await tool.execute(
        {
            "prompt": enhanced_prompt,
            "_raw_prompt": "Follow-up question",
            "cli_name": "claude",
            "role": "codereviewer",
            "continuation_id": continuation_id,
            "absolute_file_paths": [],
            "images": [],
        }
    )
    payload = json.loads(result[0].text)
    metadata = payload.get("metadata", {})

    second_call = agent.calls[1]
    assert second_call.get("resume_session_id") is None
    assert "=== CONVERSATION HISTORY ===" in second_call["prompt"]
    assert metadata["session_resumed"] is False


@pytest.mark.asyncio
async def test_clink_tool_claude_resume_uses_prompt_file_contents(monkeypatch, tmp_path):
    """A resume must forward prompt.txt contents, not the short pointer in `prompt`."""
    tool = CLinkTool()
    agent = _RecordingClaudeAgent()
    continuation_id = await _start_claude_thread(tool, agent, monkeypatch)

    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text(
        "FULL REVIEW INSTRUCTIONS\nPlease check the authentication flow.",
        encoding="utf-8",
    )
    other_file = tmp_path / "module.py"
    other_file.write_text("print('hi')\n", encoding="utf-8")

    result = await tool.execute(
        {
            "prompt": "see prompt.txt",
            "_raw_prompt": "see prompt.txt",
            "cli_name": "claude",
            "role": "codereviewer",
            "continuation_id": continuation_id,
            "absolute_file_paths": [str(prompt_file), str(other_file)],
            "images": [],
        }
    )
    payload = json.loads(result[0].text)
    metadata = payload.get("metadata", {})

    second_call = agent.calls[1]
    assert second_call["resume_session_id"] == "claude-sess-1"
    assert "FULL REVIEW INSTRUCTIONS" in second_call["prompt"]
    assert "Please check the authentication flow." in second_call["prompt"]
    # The short pointer must not be the one forwarded to the CLI.
    assert "see prompt.txt" not in second_call["prompt"]
    # prompt.txt was consumed as the request, so it is not listed as a file reference.
    assert "prompt.txt" not in second_call["prompt"]
    assert "module.py" in second_call["prompt"]
    assert metadata["session_resumed"] is True
