import asyncio
import json
import shutil
from pathlib import Path

import pytest

from clink.agents import base as base_module
from clink.agents.base import CLIAgentError
from clink.agents.claude import ClaudeAgent
from clink.models import ResolvedCLIClient, ResolvedCLIRole


class DummyProcess:
    def __init__(self, *, stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0):
        self._stdout = stdout
        self._stderr = stderr
        self.returncode = returncode
        self.stdin_data: bytes | None = None

    async def communicate(self, input_data):
        self.stdin_data = input_data
        return self._stdout, self._stderr


@pytest.fixture()
def claude_agent():
    prompt_path = Path("systemprompts/clink/default.txt").resolve()
    role = ResolvedCLIRole(name="default", prompt_path=prompt_path, role_args=[])
    client = ResolvedCLIClient(
        name="claude",
        executable=["claude"],
        internal_args=["--print", "--output-format", "json"],
        config_args=["--permission-mode", "acceptEdits"],
        env={},
        timeout_seconds=30,
        parser="claude_json",
        runner="claude",
        roles={"default": role},
        output_to_file=None,
        working_dir=None,
    )
    return ClaudeAgent(client), role


async def _run_agent_with_process(monkeypatch, agent, role, process, *, system_prompt="System prompt"):
    async def fake_create_subprocess_exec(*_args, **_kwargs):
        return process

    def fake_which(executable_name):
        return f"/usr/bin/{executable_name}"

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(shutil, "which", fake_which)

    return await agent.run(
        role=role,
        prompt="Respond with 42",
        system_prompt=system_prompt,
        files=[],
        images=[],
    )


@pytest.mark.asyncio
async def test_claude_agent_injects_system_prompt(monkeypatch, claude_agent):
    agent, role = claude_agent
    stdout_payload = json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "42",
        }
    ).encode()
    process = DummyProcess(stdout=stdout_payload)

    result = await _run_agent_with_process(monkeypatch, agent, role, process)

    assert "--append-system-prompt" in result.sanitized_command
    idx = result.sanitized_command.index("--append-system-prompt")
    assert result.sanitized_command[idx + 1] == "System prompt"
    assert process.stdin_data.decode().startswith("Respond with 42")


@pytest.mark.asyncio
async def test_claude_agent_recovers_error_payload(monkeypatch, claude_agent):
    agent, role = claude_agent
    stdout_payload = json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": True,
            "result": "API Error",
        }
    ).encode()
    process = DummyProcess(stdout=stdout_payload, returncode=2)

    result = await _run_agent_with_process(monkeypatch, agent, role, process)

    assert result.returncode == 2
    assert result.parsed.content == "API Error"
    assert result.parsed.metadata["is_error"] is True


@pytest.mark.asyncio
async def test_claude_agent_propagates_unparseable_output(monkeypatch, claude_agent):
    agent, role = claude_agent
    process = DummyProcess(stdout=b"", returncode=1)

    with pytest.raises(CLIAgentError):
        await _run_agent_with_process(monkeypatch, agent, role, process)


@pytest.mark.asyncio
async def test_base_agent_kills_process_when_cancelled(monkeypatch, claude_agent):
    """Cancelling a run must not leave the CLI process alive in the background."""
    agent, role = claude_agent

    class HangingProcess:
        def __init__(self):
            self.returncode = None
            self.killed = False
            self._killed_event = asyncio.Event()

        async def communicate(self, input_data=None):
            if input_data is not None:
                await self._killed_event.wait()
            return b"", b""

        def kill(self):
            self.killed = True
            self.returncode = -9
            self._killed_event.set()

    process = HangingProcess()

    async def fake_create_subprocess_exec(*_args, **_kwargs):
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")

    task = asyncio.create_task(agent.run(role=role, prompt="Respond with 42", system_prompt=None, files=[], images=[]))
    await asyncio.sleep(0.05)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert process.killed is True


@pytest.mark.asyncio
async def test_cancelled_run_bounds_reap_wait_when_descendant_holds_pipe(monkeypatch, claude_agent):
    """A descendant holding the inherited pipes must not block cancellation forever."""
    agent, role = claude_agent
    monkeypatch.setattr(base_module, "CANCEL_REAP_TIMEOUT_SECONDS", 0.05)

    class StubbornProcess:
        def __init__(self):
            self.returncode = None
            self.killed = False
            self.wait_called = False
            self._killed_event = asyncio.Event()

        async def communicate(self, input_data=None):
            if input_data is not None:
                await self._killed_event.wait()
                return b"", b""
            # Post-kill reap: a grandchild still holds the pipe, so EOF never arrives.
            await asyncio.Event().wait()

        def kill(self):
            self.killed = True
            self.returncode = -9
            self._killed_event.set()

        async def wait(self):
            self.wait_called = True
            return self.returncode

    process = StubbornProcess()

    async def fake_create_subprocess_exec(*_args, **_kwargs):
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")

    task = asyncio.create_task(agent.run(role=role, prompt="Respond with 42", system_prompt=None, files=[], images=[]))
    await asyncio.sleep(0.05)
    task.cancel()

    done, _pending = await asyncio.wait({task}, timeout=3)
    assert task in done, "cancellation hung while reaping the killed CLI process"
    with pytest.raises(asyncio.CancelledError):
        task.result()

    assert process.killed is True
    assert process.wait_called is True
