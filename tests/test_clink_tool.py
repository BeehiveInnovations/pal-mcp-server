import asyncio
import json

import pytest

from clink import get_registry
from clink.agents import AgentOutput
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
# Background job handoff (MCP client deadline protection)
# ---------------------------------------------------------------------------


def _slow_agent_factory(*, delay=0.25, content="Slow review finished"):
    async def run(self, **kwargs):
        await asyncio.sleep(delay)
        return AgentOutput(
            parsed=ParsedCLIResponse(content=content, metadata={"model_used": "gemini-2.5-pro"}),
            sanitized_command=["gemini", "-o", "json"],
            returncode=0,
            stdout=json.dumps({"response": content}),
            stderr="",
            duration_seconds=delay,
            parser_name="gemini_json",
            output_file_content=None,
        )

    return type("SlowAgent", (), {"run": run})


async def _poll_until_done(tool, job_id, *, attempts=60):
    payload = None
    for _ in range(attempts):
        results = await tool.execute({"job_id": job_id, "wait_seconds": 1})
        payload = json.loads(results[0].text)
        if payload["status"] != "in_progress":
            return payload
        await asyncio.sleep(0.05)
    return payload


@pytest.mark.asyncio
async def test_clink_tool_hands_back_job_id_when_cli_is_slow(monkeypatch):
    tool = CLinkTool()
    monkeypatch.setattr("tools.clink.create_agent", lambda client: _slow_agent_factory()())

    results = await tool.execute(
        {
            "prompt": "Review the deployment change",
            "cli_name": "gemini",
            "role": "default",
            "wait_seconds": 0,
            "absolute_file_paths": [],
            "images": [],
        }
    )
    payload = json.loads(results[0].text)

    assert payload["status"] == "in_progress"
    metadata = payload["metadata"]
    assert metadata["cli_name"] == "gemini"
    job_id = metadata["job_id"]
    assert job_id

    finished = await _poll_until_done(tool, job_id)
    assert finished["status"] in {"success", "continuation_available"}
    assert "Slow review finished" in finished["content"]


@pytest.mark.asyncio
async def test_clink_tool_job_result_is_cached_for_repeat_polls(monkeypatch):
    tool = CLinkTool()
    monkeypatch.setattr("tools.clink.create_agent", lambda client: _slow_agent_factory(delay=0.05)())

    first = await tool.execute({"prompt": "Review", "cli_name": "gemini", "role": "default", "wait_seconds": 0})
    job_id = json.loads(first[0].text)["metadata"]["job_id"]

    finished = await _poll_until_done(tool, job_id)
    assert finished["status"] in {"success", "continuation_available"}

    # The same handle keeps returning the cached payload without re-running the CLI.
    again = await tool.execute({"job_id": job_id})
    repeat = json.loads(again[0].text)
    assert repeat["content"] == finished["content"]


@pytest.mark.asyncio
async def test_clink_tool_job_cancel_stops_running_cli(monkeypatch):
    tool = CLinkTool()
    cancelled = asyncio.Event()

    class CancellableAgent:
        async def run(self, **kwargs):
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.set()
                raise

    monkeypatch.setattr("tools.clink.create_agent", lambda client: CancellableAgent())

    started = await tool.execute({"prompt": "Review", "cli_name": "gemini", "role": "default", "wait_seconds": 0})
    job_id = json.loads(started[0].text)["metadata"]["job_id"]

    # Let the background task actually enter the CLI call before cancelling it.
    await asyncio.sleep(0.05)

    result = await tool.execute({"job_id": job_id, "cancel_job": True})
    payload = json.loads(result[0].text)

    assert payload["status"] == "success"
    assert payload["metadata"]["cancelled"] is True
    assert cancelled.is_set()

    # Polling a cancelled job must not resurrect it.
    after = json.loads((await tool.execute({"job_id": job_id}))[0].text)
    assert after["metadata"].get("cancelled") is True


@pytest.mark.asyncio
async def test_clink_cancel_job_survives_cancellation_of_the_cancel_call(monkeypatch):
    """A cancelled cancel_job call must not finalize a job whose CLI still runs."""
    tool = CLinkTool()
    started = asyncio.Event()
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    cleanup_finished = asyncio.Event()
    state = {"cancel_count": 0, "cleanup_interrupted": False}

    class SlowCleanupAgent:
        async def run(self, **kwargs):
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                state["cancel_count"] += 1
                cleanup_started.set()
                try:
                    # Stand-in for a slow process-tree teardown (taskkill, job object).
                    await release_cleanup.wait()
                except asyncio.CancelledError:
                    state["cleanup_interrupted"] = True
                    raise
                cleanup_finished.set()
                raise

    monkeypatch.setattr("tools.clink.create_agent", lambda client: SlowCleanupAgent())

    launched = await tool.execute({"prompt": "Review", "cli_name": "gemini", "role": "default", "wait_seconds": 0})
    job_id = json.loads(launched[0].text)["metadata"]["job_id"]
    await asyncio.wait_for(started.wait(), timeout=5)

    job = tool._jobs[job_id]
    cancel_task = asyncio.create_task(tool.execute({"job_id": job_id, "cancel_job": True}))
    await asyncio.wait_for(cleanup_started.wait(), timeout=5)

    # The MCP client gives up on the cancel request while the cleanup is still running.
    cancel_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancel_task

    # The caller's cancellation must neither finalize the job nor be forwarded to the
    # job task, which is still tearing the CLI down.
    assert job.finalized is False
    assert job.final_response_json is None
    assert state["cancel_count"] == 1
    assert state["cleanup_interrupted"] is False

    release_cleanup.set()
    await asyncio.wait_for(cleanup_finished.wait(), timeout=5)
    for _ in range(100):
        if job.finalized:
            break
        await asyncio.sleep(0.01)

    # The deferred finalizer wrote the cancelled result only after the teardown ended.
    assert state["cleanup_interrupted"] is False
    assert state["cancel_count"] == 1
    assert job.finalized is True
    assert job.cancelled is True

    cached = json.loads((await tool.execute({"job_id": job_id, "wait_seconds": 0}))[0].text)
    assert cached["status"] == "success"
    assert cached["metadata"]["cancelled"] is True
    assert "was cancelled" in cached["content"]


@pytest.mark.asyncio
@pytest.mark.no_mock_provider
async def test_clink_continuation_with_prompt_file_preserves_history_and_records_turn(tmp_path, monkeypatch):
    """A prompt.txt-backed continuation must keep thread history and record the user turn."""
    from server import reconstruct_thread_context
    from utils.conversation_memory import add_turn, create_thread, get_thread
    from utils.model_context import ModelContext

    thread_id = create_thread("clink", {"prompt": "First question"})
    assert add_turn(thread_id, "user", "First question")
    assert add_turn(thread_id, "assistant", "First answer")

    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("Follow-up from file", encoding="utf-8")

    captured: dict = {}

    async def fake_run(**kwargs):
        captured.update(kwargs)
        return AgentOutput(
            parsed=ParsedCLIResponse(content="File-backed follow-up", metadata={"model_used": "gemini-2.5-pro"}),
            sanitized_command=["gemini", "-o", "json"],
            returncode=0,
            stdout='{"response": "File-backed follow-up"}',
            stderr="",
            duration_seconds=0.1,
            parser_name="gemini_json",
            output_file_content=None,
        )

    class DummyAgent:
        async def run(self, **kwargs):
            return await fake_run(**kwargs)

    monkeypatch.setattr("tools.clink.create_agent", lambda client: DummyAgent())

    enhanced = await reconstruct_thread_context(
        {
            "continuation_id": thread_id,
            "prompt": "",
            "absolute_file_paths": [str(prompt_file)],
            "cli_name": "gemini",
            "role": "default",
            "_model_context": ModelContext("gemini-2.5-flash"),
        }
    )
    # server.py only records a user turn for a non-empty inline prompt, so this arrives empty.
    assert enhanced["_original_user_prompt"] == ""

    await CLinkTool().execute(enhanced)

    sent_prompt = captured["prompt"]
    assert "=== CONVERSATION HISTORY" in sent_prompt
    assert "First question" in sent_prompt
    assert "First answer" in sent_prompt
    assert "=== NEW USER INPUT ===" in sent_prompt
    assert "Follow-up from file" in sent_prompt
    assert captured["files"] == []

    turns = get_thread(thread_id).turns
    recorded = [
        index for index, turn in enumerate(turns) if turn.role == "user" and turn.content == "Follow-up from file"
    ]
    assert recorded, [(turn.role, turn.content) for turn in turns]
    assert any(turn.role == "assistant" for turn in turns[recorded[-1] + 1 :])


@pytest.mark.asyncio
async def test_clink_rejects_unreadable_prompt_file_on_continuation(tmp_path, monkeypatch):
    """An unreadable prompt.txt must error out instead of reusing thread history."""
    from server import reconstruct_thread_context
    from tools.shared.exceptions import ToolExecutionError
    from utils.conversation_memory import add_turn, create_thread, get_thread
    from utils.model_context import ModelContext

    thread_id = create_thread("clink", {"prompt": "First question"})
    assert add_turn(thread_id, "user", "First question")
    assert add_turn(thread_id, "assistant", "First answer")

    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("Follow-up from file", encoding="utf-8")

    def broken_read(_path):
        raise OSError("permission denied")

    monkeypatch.setattr("tools.shared.base_tool.read_file_content", broken_read)

    enhanced = await reconstruct_thread_context(
        {
            "continuation_id": thread_id,
            "prompt": "",
            "absolute_file_paths": [str(prompt_file)],
            "cli_name": "gemini",
            "role": "default",
            "_model_context": ModelContext("gemini-2.5-flash"),
        }
    )

    with pytest.raises(ToolExecutionError) as excinfo:
        await CLinkTool().execute(enhanced)

    # The reconstructed history must never be accepted as the prompt.txt body.
    assert "prompt.txt" in str(excinfo.value)
    assert len(get_thread(thread_id).turns) == 2


@pytest.mark.asyncio
async def test_clink_tool_rejects_unknown_job_id():
    from tools.shared.exceptions import ToolExecutionError

    tool = CLinkTool()

    with pytest.raises(ToolExecutionError):
        await tool.execute({"job_id": "does-not-exist"})


@pytest.mark.asyncio
async def test_clink_tool_requires_prompt_without_job_id():
    from tools.shared.exceptions import ToolExecutionError

    tool = CLinkTool()

    with pytest.raises(ToolExecutionError):
        await tool.execute({"cli_name": "gemini"})


@pytest.mark.asyncio
async def test_clink_allows_prompt_file_without_inline_prompt(monkeypatch, tmp_path):
    """prompt.txt alone must satisfy the prompt, as it did before the job handoff."""
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("Review the staged diff", encoding="utf-8")

    captured: dict = {}

    async def fake_run(**kwargs):
        captured.update(kwargs)
        return AgentOutput(
            parsed=ParsedCLIResponse(content="File-backed review", metadata={"model_used": "gemini-2.5-pro"}),
            sanitized_command=["gemini", "-o", "json"],
            returncode=0,
            stdout='{"response": "File-backed review"}',
            stderr="",
            duration_seconds=0.1,
            parser_name="gemini_json",
            output_file_content=None,
        )

    class DummyAgent:
        async def run(self, **kwargs):
            return await fake_run(**kwargs)

    monkeypatch.setattr("tools.clink.create_agent", lambda client: DummyAgent())

    tool = CLinkTool()
    for arguments in (
        {"cli_name": "gemini", "absolute_file_paths": [str(prompt_file)]},
        {"cli_name": "gemini", "prompt": "", "absolute_file_paths": [str(prompt_file)]},
    ):
        captured.clear()
        results = await tool.execute(arguments)

        payload = json.loads(results[0].text)
        assert payload["status"] in {"success", "continuation_available"}
        assert "File-backed review" in payload["content"]
        assert "Review the staged diff" in captured["prompt"]
        assert captured["files"] == []


@pytest.mark.asyncio
async def test_clink_prompt_file_keeps_user_turn_for_continuation(monkeypatch, tmp_path):
    """A prompt.txt-only call must still record the user turn in conversation memory."""
    from utils import conversation_memory

    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("Review the staged diff", encoding="utf-8")

    recorded: list[tuple[str, str]] = []
    real_add_turn = conversation_memory.add_turn

    def spy_add_turn(thread_id, role, content, **kwargs):
        recorded.append((role, content))
        return real_add_turn(thread_id, role, content, **kwargs)

    monkeypatch.setattr(conversation_memory, "add_turn", spy_add_turn)

    async def fake_run(**kwargs):
        return AgentOutput(
            parsed=ParsedCLIResponse(content="File-backed review", metadata={"model_used": "gemini-2.5-pro"}),
            sanitized_command=["gemini", "-o", "json"],
            returncode=0,
            stdout='{"response": "File-backed review"}',
            stderr="",
            duration_seconds=0.1,
            parser_name="gemini_json",
            output_file_content=None,
        )

    class DummyAgent:
        async def run(self, **kwargs):
            return await fake_run(**kwargs)

    monkeypatch.setattr("tools.clink.create_agent", lambda client: DummyAgent())

    tool = CLinkTool()
    for arguments in (
        {"cli_name": "gemini", "absolute_file_paths": [str(prompt_file)]},
        {"cli_name": "gemini", "prompt": "see prompt.txt", "absolute_file_paths": [str(prompt_file)]},
    ):
        recorded.clear()
        await tool.execute(arguments)

        user_turns = [content for role, content in recorded if role == "user"]
        assert user_turns == ["Review the staged diff"]


@pytest.mark.asyncio
async def test_clink_tool_cancels_undelivered_job_when_initial_call_is_cancelled(monkeypatch):
    """A call aborted before the handoff must not leave an unpollable CLI running."""
    tool = CLinkTool()
    cancelled = asyncio.Event()

    class CancellableAgent:
        async def run(self, **kwargs):
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.set()
                raise

    monkeypatch.setattr("tools.clink.create_agent", lambda client: CancellableAgent())

    # No wait_seconds: the default wait is long, so the cancel lands inside it.
    task = asyncio.create_task(tool.execute({"prompt": "Review", "cli_name": "gemini", "role": "default"}))
    await asyncio.sleep(0.05)
    assert len(tool._jobs) == 1
    job_id = next(iter(tool._jobs))

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert cancelled.is_set()
    assert job_id not in tool._jobs


@pytest.mark.asyncio
async def test_clink_tool_keeps_job_running_when_existing_job_poll_is_cancelled(monkeypatch):
    """Cancelling a poll of an already-delivered handle must not kill the CLI."""
    tool = CLinkTool()
    monkeypatch.setattr("tools.clink.create_agent", lambda client: _slow_agent_factory(delay=0.15)())

    started = await tool.execute({"prompt": "Review", "cli_name": "gemini", "role": "default", "wait_seconds": 0})
    job_id = json.loads(started[0].text)["metadata"]["job_id"]

    poll = asyncio.create_task(tool.execute({"job_id": job_id}))
    await asyncio.sleep(0.02)
    poll.cancel()
    with pytest.raises(asyncio.CancelledError):
        await poll

    # The caller already holds the handle, so the job must survive and stay pollable.
    assert job_id in tool._jobs
    finished = await _poll_until_done(tool, job_id)
    assert finished["status"] in {"success", "continuation_available"}
    assert "Slow review finished" in finished["content"]


def test_clink_schema_exposes_job_controls():
    tool = CLinkTool()
    schema = tool.get_input_schema()

    assert "job_id" in schema["properties"]
    assert "wait_seconds" in schema["properties"]
    assert "cancel_job" in schema["properties"]
    # prompt cannot be required: a job_id poll intentionally omits it.
    assert schema["required"] == []


def test_clink_default_wait_seconds_env_override(monkeypatch):
    """Hosts with a different per-call deadline can tune the wait budget."""
    from tools import clink as clink_module

    monkeypatch.delenv("CLINK_DEFAULT_WAIT_SECONDS", raising=False)
    assert clink_module._get_default_wait_seconds() == clink_module.DEFAULT_WAIT_SECONDS

    monkeypatch.setenv("CLINK_DEFAULT_WAIT_SECONDS", "42.5")
    assert clink_module._get_default_wait_seconds() == 42.5

    # Out-of-range values are clamped to [0, MAX_WAIT_SECONDS].
    monkeypatch.setenv("CLINK_DEFAULT_WAIT_SECONDS", "9999")
    assert clink_module._get_default_wait_seconds() == float(clink_module.MAX_WAIT_SECONDS)

    monkeypatch.setenv("CLINK_DEFAULT_WAIT_SECONDS", "-5")
    assert clink_module._get_default_wait_seconds() == 0.0

    monkeypatch.setenv("CLINK_DEFAULT_WAIT_SECONDS", "not-a-number")
    assert clink_module._get_default_wait_seconds() == clink_module.DEFAULT_WAIT_SECONDS


@pytest.mark.asyncio
async def test_clink_rejects_empty_prompt_on_continuation(monkeypatch):
    """A continuation whose caller sent no new prompt must not start a billable job."""
    from server import reconstruct_thread_context
    from tools.shared.exceptions import ToolExecutionError
    from utils.conversation_memory import add_turn, create_thread
    from utils.model_context import ModelContext

    thread_id = create_thread("clink", {"prompt": "First question"})
    assert add_turn(thread_id, "user", "First question")
    assert add_turn(thread_id, "assistant", "First answer")

    def fail_create_agent(client):
        raise AssertionError("clink must not start a job without a caller prompt")

    monkeypatch.setattr("tools.clink.create_agent", fail_create_agent)

    for prompt in ("", "   "):
        enhanced = await reconstruct_thread_context(
            {
                "continuation_id": thread_id,
                "prompt": prompt,
                "cli_name": "gemini",
                "role": "default",
                "_model_context": ModelContext("gemini-2.5-flash"),
            }
        )
        # reconstruct_thread_context() puts the history in ``prompt``: that must not count
        # as the caller's new turn.
        assert "=== CONVERSATION HISTORY" in enhanced["prompt"]

        with pytest.raises(ToolExecutionError) as excinfo:
            await CLinkTool().execute(enhanced)

        assert "prompt" in str(excinfo.value)


@pytest.mark.asyncio
@pytest.mark.no_mock_provider
async def test_clink_continuation_prompt_file_replaces_inline_turn(tmp_path, monkeypatch):
    """prompt.txt wins on a continuation, so the recorded user turn must be its body."""
    from server import reconstruct_thread_context
    from utils.conversation_memory import add_turn, create_thread, get_thread
    from utils.model_context import ModelContext

    thread_id = create_thread("clink", {"prompt": "First question"})
    assert add_turn(thread_id, "user", "First question")
    assert add_turn(thread_id, "assistant", "First answer")

    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("Follow-up from file", encoding="utf-8")

    captured: dict = {}

    async def fake_run(**kwargs):
        captured.update(kwargs)
        return AgentOutput(
            parsed=ParsedCLIResponse(content="File-backed follow-up", metadata={"model_used": "gemini-2.5-pro"}),
            sanitized_command=["gemini", "-o", "json"],
            returncode=0,
            stdout='{"response": "File-backed follow-up"}',
            stderr="",
            duration_seconds=0.1,
            parser_name="gemini_json",
            output_file_content=None,
        )

    class DummyAgent:
        async def run(self, **kwargs):
            return await fake_run(**kwargs)

    monkeypatch.setattr("tools.clink.create_agent", lambda client: DummyAgent())

    enhanced = await reconstruct_thread_context(
        {
            "continuation_id": thread_id,
            "prompt": "see prompt.txt",
            "absolute_file_paths": [str(prompt_file)],
            "cli_name": "gemini",
            "role": "default",
            "_model_context": ModelContext("gemini-2.5-flash"),
        }
    )
    assert enhanced["_original_user_prompt"] == "see prompt.txt"

    await CLinkTool().execute(enhanced)

    sent_prompt = captured["prompt"]
    assert "=== CONVERSATION HISTORY" in sent_prompt
    assert "=== NEW USER INPUT ===\nFollow-up from file" in sent_prompt
    # The inline text was replaced by the file body, not sent alongside it.
    assert "see prompt.txt" not in sent_prompt
    assert captured["files"] == []

    turns = get_thread(thread_id).turns
    user_turns = [turn.content for turn in turns if turn.role == "user"]
    assert user_turns == ["First question", "Follow-up from file"]
    replaced_turn = turns[-2]
    assert replaced_turn.role == "user"
    assert replaced_turn.content == "Follow-up from file"
    assert not replaced_turn.files
    assert turns[-1].role == "assistant"


@pytest.mark.asyncio
async def test_clink_fresh_call_uses_inline_prompt_when_prompt_file_is_unreadable(tmp_path, monkeypatch):
    """An unreadable prompt.txt must not discard the inline prompt of a fresh call."""
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("unused", encoding="utf-8")

    def broken_read(_path):
        raise OSError("permission denied")

    monkeypatch.setattr("tools.shared.base_tool.read_file_content", broken_read)

    captured: dict = {}

    async def fake_run(**kwargs):
        captured.update(kwargs)
        return AgentOutput(
            parsed=ParsedCLIResponse(content="Inline review", metadata={"model_used": "gemini-2.5-pro"}),
            sanitized_command=["gemini", "-o", "json"],
            returncode=0,
            stdout='{"response": "Inline review"}',
            stderr="",
            duration_seconds=0.1,
            parser_name="gemini_json",
            output_file_content=None,
        )

    class DummyAgent:
        async def run(self, **kwargs):
            return await fake_run(**kwargs)

    monkeypatch.setattr("tools.clink.create_agent", lambda client: DummyAgent())

    results = await CLinkTool().execute(
        {
            "prompt": "Review the diff",
            "cli_name": "gemini",
            "role": "default",
            "absolute_file_paths": [str(prompt_file)],
        }
    )

    payload = json.loads(results[0].text)
    assert payload["status"] in {"success", "continuation_available"}
    assert "Review the diff" in captured["prompt"]
    assert captured["files"] == []


@pytest.mark.asyncio
async def test_clink_rejected_continuation_leaves_thread_history_untouched(tmp_path, monkeypatch):
    """A rejected continuation must not leave the recorded user turn in the thread."""
    from server import reconstruct_thread_context
    from tools.shared.exceptions import ToolExecutionError
    from utils.conversation_memory import add_turn, create_thread, get_thread
    from utils.model_context import ModelContext

    thread_id = create_thread("clink", {"prompt": "First question"})
    assert add_turn(thread_id, "user", "First question")
    assert add_turn(thread_id, "assistant", "First answer")

    def fail_create_agent(client):
        raise AssertionError("clink must not start a job for a rejected continuation")

    monkeypatch.setattr("tools.clink.create_agent", fail_create_agent)

    # (a) Whitespace-only prompt without prompt.txt: rejected, and the turn it recorded is gone.
    enhanced = await reconstruct_thread_context(
        {
            "continuation_id": thread_id,
            "prompt": "   ",
            "cli_name": "gemini",
            "role": "default",
            "_model_context": ModelContext("gemini-2.5-flash"),
        }
    )
    with pytest.raises(ToolExecutionError):
        await CLinkTool().execute(enhanced)
    assert [turn.content for turn in get_thread(thread_id).turns] == ["First question", "First answer"]

    # (b) Inline pointer plus an unreadable prompt.txt: rejected, turn rolled back again.
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("unused", encoding="utf-8")

    def broken_read(_path):
        raise OSError("permission denied")

    monkeypatch.setattr("tools.shared.base_tool.read_file_content", broken_read)

    enhanced = await reconstruct_thread_context(
        {
            "continuation_id": thread_id,
            "prompt": "see prompt.txt",
            "absolute_file_paths": [str(prompt_file)],
            "cli_name": "gemini",
            "role": "default",
            "_model_context": ModelContext("gemini-2.5-flash"),
        }
    )
    with pytest.raises(ToolExecutionError):
        await CLinkTool().execute(enhanced)
    assert [turn.content for turn in get_thread(thread_id).turns] == ["First question", "First answer"]


@pytest.mark.asyncio
async def test_clink_fresh_prompt_containing_history_marker_is_not_treated_as_continuation(tmp_path, monkeypatch):
    """A fresh prompt may mention the history marker without being reconstructed history."""
    marker_prompt = "Summarize this: === CONVERSATION HISTORY is just a heading"

    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("File body wins", encoding="utf-8")

    captured: dict = {}

    async def fake_run(**kwargs):
        captured.update(kwargs)
        return AgentOutput(
            parsed=ParsedCLIResponse(content="Handled", metadata={"model_used": "gemini-2.5-pro"}),
            sanitized_command=["gemini", "-o", "json"],
            returncode=0,
            stdout='{"response": "Handled"}',
            stderr="",
            duration_seconds=0.1,
            parser_name="gemini_json",
            output_file_content=None,
        )

    class DummyAgent:
        async def run(self, **kwargs):
            return await fake_run(**kwargs)

    monkeypatch.setattr("tools.clink.create_agent", lambda client: DummyAgent())

    tool = CLinkTool()

    # (a) prompt.txt wins: the inline marker text is just caller text, never merged as history.
    await tool.execute(
        {
            "prompt": marker_prompt,
            "cli_name": "gemini",
            "role": "default",
            "absolute_file_paths": [str(prompt_file)],
        }
    )
    assert "=== USER REQUEST ===\nFile body wins" in captured["prompt"]
    assert "Summarize this" not in captured["prompt"]
    assert captured["files"] == []

    # (b) unreadable prompt.txt: fall back to the inline prompt that happens to contain the marker.
    def broken_read(_path):
        raise OSError("permission denied")

    monkeypatch.setattr("tools.shared.base_tool.read_file_content", broken_read)
    captured.clear()

    await tool.execute(
        {
            "prompt": marker_prompt,
            "cli_name": "gemini",
            "role": "default",
            "absolute_file_paths": [str(prompt_file)],
        }
    )
    assert "Summarize this" in captured["prompt"]
    assert captured["files"] == []


@pytest.mark.asyncio
async def test_clink_cancel_after_completion_returns_cached_result(monkeypatch):
    """Cancelling a handle whose CLI already finished must not hide the real result."""
    tool = CLinkTool()

    async def fake_run(**kwargs):
        return AgentOutput(
            parsed=ParsedCLIResponse(content="Fast review finished", metadata={"model_used": "gemini-2.5-pro"}),
            sanitized_command=["gemini", "-o", "json"],
            returncode=0,
            stdout='{"response": "Fast review finished"}',
            stderr="",
            duration_seconds=0.1,
            parser_name="gemini_json",
            output_file_content=None,
        )

    class DummyAgent:
        async def run(self, **kwargs):
            return await fake_run(**kwargs)

    monkeypatch.setattr("tools.clink.create_agent", lambda client: DummyAgent())

    started = await tool.execute({"prompt": "Review", "cli_name": "gemini", "role": "default", "wait_seconds": 0})
    job_id = json.loads(started[0].text)["metadata"]["job_id"]

    job = tool._jobs[job_id]
    assert job.task is not None
    await job.task
    assert job.finalized is True

    cancelled = json.loads((await tool.execute({"job_id": job_id, "cancel_job": True}))[0].text)
    assert cancelled["status"] in {"success", "continuation_available"}
    assert "Fast review finished" in cancelled["content"]
    assert "was cancelled" not in cancelled["content"]
    assert cancelled.get("metadata", {}).get("cancelled") is not True

    polled = json.loads((await tool.execute({"job_id": job_id, "wait_seconds": 0}))[0].text)
    assert "Fast review finished" in polled["content"]
