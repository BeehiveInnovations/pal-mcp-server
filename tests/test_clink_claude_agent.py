import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from clink.agents import base as base_module
from clink.agents.base import BaseCLIAgent, CLIAgentError
from clink.agents.claude import ClaudeAgent
from clink.models import OutputCaptureConfig, ResolvedCLIClient, ResolvedCLIRole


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
    """Cancelling a background job must not leave the CLI running and billing."""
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


def _pid_is_alive(pid: int) -> bool:
    """Cross-platform liveness probe that never terminates the target on Windows."""
    if os.name == "nt":
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            check=False,
        )
        return str(pid) in result.stdout

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # pragma: no cover - still alive, owned by another user
        return True
    return True


def _force_kill(pid: int) -> None:
    """Best-effort cleanup so a failed assertion never leaves a sleeper behind."""
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        else:
            os.kill(pid, signal.SIGKILL)
    except Exception:  # pragma: no cover - cleanup only
        pass


def test_subprocess_isolates_cli_into_its_own_process_group(claude_agent):
    """The CLI must be startable as its own group so the whole tree can be killed."""
    agent, _role = claude_agent

    kwargs = agent._subprocess_kwargs(cwd=None, limit=1024, env={})

    if os.name == "nt":
        assert kwargs["creationflags"] == subprocess.CREATE_NEW_PROCESS_GROUP
        assert "start_new_session" not in kwargs
    else:
        assert kwargs["start_new_session"] is True
        assert "creationflags" not in kwargs


def test_subprocess_start_suspended_when_a_job_object_is_ready(claude_agent):
    """A job-backed CLI must start suspended so no descendant can escape the job."""
    agent, _role = claude_agent

    kwargs = agent._subprocess_kwargs(cwd=None, limit=1024, env={}, suspend=True)

    if os.name == "nt":
        assert kwargs["creationflags"] == (subprocess.CREATE_NEW_PROCESS_GROUP | base_module._CREATE_SUSPENDED)
    else:
        assert kwargs["start_new_session"] is True
        assert "creationflags" not in kwargs


@pytest.mark.asyncio
async def test_terminate_process_tree_signals_process_group_on_posix(monkeypatch, claude_agent):
    """POSIX cancellation must signal the child's group, not just the direct child."""
    agent, _role = claude_agent
    calls: list[tuple] = []

    class FakeProcess:
        pid = 4321
        returncode = None

        def kill(self):  # pragma: no cover - must not be used when killpg works
            calls.append(("kill",))

    monkeypatch.setattr(base_module.os, "name", "posix", raising=False)
    monkeypatch.setattr(base_module.os, "getpgrp", lambda: 1, raising=False)
    monkeypatch.setattr(base_module.os, "killpg", lambda pgid, sig: calls.append(("killpg", pgid, sig)), raising=False)

    await agent._terminate_process_tree(FakeProcess())

    assert ("killpg", 4321, base_module._KILL_SIGNAL) in calls
    assert ("kill",) not in calls


async def _assert_cancel_kills_wrapper_descendants(tmp_path: Path) -> None:
    """Start a wrapper script that spawns the real CLI, cancel it, verify the tree dies."""
    pid_file = tmp_path / "child.pid"
    wrapper = tmp_path / "wrapper.py"
    wrapper.write_text(
        "import pathlib, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        "pathlib.Path(sys.argv[1]).write_text(str(child.pid), encoding='utf-8')\n"
        "time.sleep(120)\n",
        encoding="utf-8",
    )

    prompt_path = Path("systemprompts/clink/default.txt").resolve()
    role = ResolvedCLIRole(name="default", prompt_path=prompt_path, role_args=[])
    client = ResolvedCLIClient(
        name="wrapper",
        executable=[sys.executable, str(wrapper), str(pid_file)],
        internal_args=[],
        config_args=[],
        env={},
        timeout_seconds=120,
        parser="claude_json",
        runner="generic",
        roles={"default": role},
        output_to_file=None,
        working_dir=None,
    )
    agent = BaseCLIAgent(client)

    child_pid: int | None = None
    try:
        task = asyncio.create_task(agent.run(role=role, prompt="hi", system_prompt=None, files=[], images=[]))

        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not pid_file.exists():
            await asyncio.sleep(0.05)
        assert pid_file.exists(), "wrapper never reported the grandchild pid"

        child_pid = int(pid_file.read_text().strip())
        assert _pid_is_alive(child_pid)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and _pid_is_alive(child_pid):
            await asyncio.sleep(0.1)
        assert not _pid_is_alive(child_pid), "the CLI grandchild survived cancellation"
    finally:
        if child_pid is not None:
            _force_kill(child_pid)


def test_cancelled_run_kills_descendant_cli_process(tmp_path):
    """A CLI launched by a wrapper script must not survive cancellation.

    Runs in its own event loop: the Windows test suite uses a selector loop, which
    cannot create subprocesses, so a proactor loop is installed for this scenario.
    """
    policy = asyncio.get_event_loop_policy()
    if os.name == "nt":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    try:
        asyncio.run(_assert_cancel_kills_wrapper_descendants(tmp_path))
    finally:
        asyncio.set_event_loop_policy(policy)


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


@pytest.mark.asyncio
async def test_cancelled_run_cleans_process_tree_when_direct_process_already_exited(monkeypatch, claude_agent):
    """A dead wrapper must still trigger tree cleanup for its inherited-pipe descendant."""
    agent, role = claude_agent
    terminated: list[object] = []
    reaped: list[object] = []

    class ExitedWrapperProcess:
        def __init__(self):
            # The wrapper already exited while a descendant keeps the pipes open.
            self.returncode = 0
            self._pipe_held = asyncio.Event()

        async def communicate(self, input_data=None):
            if input_data is not None:
                await self._pipe_held.wait()
            return b"", b""

    process = ExitedWrapperProcess()

    async def fake_create_subprocess_exec(*_args, **_kwargs):
        return process

    async def fake_terminate(target, *, windows_job=None):
        terminated.append(target)

    async def fake_reap(target):
        reaped.append(target)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(agent, "_terminate_process_tree", fake_terminate)
    monkeypatch.setattr(agent, "_reap_cancelled_process", fake_reap)

    task = asyncio.create_task(agent.run(role=role, prompt="Respond with 42", system_prompt=None, files=[], images=[]))
    await asyncio.sleep(0.05)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert terminated == [process], "process tree was not cleaned up after the wrapper exited"
    assert reaped == [process]


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup,expect_removed", [(True, True), (False, False)])
async def test_cancelled_run_discards_partial_output_file(monkeypatch, tmp_path, cleanup, expect_removed):
    """An aborted run must drop its clink-*.json capture when cleanup is enabled."""
    prompt_path = Path("systemprompts/clink/default.txt").resolve()
    role = ResolvedCLIRole(name="default", prompt_path=prompt_path, role_args=[])
    client = ResolvedCLIClient(
        name="claude",
        executable=["claude"],
        internal_args=["--print", "--output-format", "json"],
        config_args=[],
        env={},
        timeout_seconds=30,
        parser="claude_json",
        runner="generic",
        roles={"default": role},
        output_to_file=OutputCaptureConfig(flag_template="--output {path}", cleanup=cleanup),
        working_dir=None,
    )
    agent = BaseCLIAgent(client)

    output_path = tmp_path / "clink-partial.json"

    def fake_mkstemp(prefix="", suffix=""):
        fd = os.open(output_path, os.O_CREAT | os.O_RDWR)
        return fd, str(output_path)

    monkeypatch.setattr(base_module.tempfile, "mkstemp", fake_mkstemp)

    class HangingProcess:
        def __init__(self):
            self.returncode = None

        async def communicate(self, input_data=None):
            if input_data is not None:
                await asyncio.Event().wait()
            return b"", b""

    process = HangingProcess()

    async def fake_create_subprocess_exec(*_args, **_kwargs):
        return process

    async def fake_terminate(target, *, windows_job=None):
        return None

    async def fake_reap(target):
        return None

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(agent, "_terminate_process_tree", fake_terminate)
    monkeypatch.setattr(agent, "_reap_cancelled_process", fake_reap)

    task = asyncio.create_task(agent.run(role=role, prompt="Respond with 42", system_prompt=None, files=[], images=[]))
    for _ in range(200):
        if output_path.exists():
            break
        await asyncio.sleep(0.01)
    assert output_path.exists()
    output_path.write_text('{"partial": ', encoding="utf-8")

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert output_path.exists() is (not expect_removed)


async def _assert_cancel_kills_descendants_after_wrapper_exit(tmp_path: Path) -> None:
    """Wrapper exits immediately while its child holds the inherited pipes."""
    pid_file = tmp_path / "pids.txt"
    wrapper = tmp_path / "exiting_wrapper.py"
    wrapper.write_text(
        "import os, pathlib, subprocess, sys\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        "pathlib.Path(sys.argv[1]).write_text(f'{os.getpid()}\\n{child.pid}', encoding='utf-8')\n",
        encoding="utf-8",
    )

    prompt_path = Path("systemprompts/clink/default.txt").resolve()
    role = ResolvedCLIRole(name="default", prompt_path=prompt_path, role_args=[])
    client = ResolvedCLIClient(
        name="exiting-wrapper",
        executable=[sys.executable, str(wrapper), str(pid_file)],
        internal_args=[],
        config_args=[],
        env={},
        timeout_seconds=120,
        parser="claude_json",
        runner="generic",
        roles={"default": role},
        output_to_file=None,
        working_dir=None,
    )
    agent = BaseCLIAgent(client)

    child_pid: int | None = None
    try:
        task = asyncio.create_task(agent.run(role=role, prompt="hi", system_prompt=None, files=[], images=[]))

        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if pid_file.exists() and len(pid_file.read_text(encoding="utf-8").split()) == 2:
                break
            await asyncio.sleep(0.05)
        assert pid_file.exists(), "wrapper never reported its pids"

        wrapper_pid_text, child_pid_text = pid_file.read_text(encoding="utf-8").split()
        wrapper_pid = int(wrapper_pid_text)
        child_pid = int(child_pid_text)

        # The wrapper must be gone while the child still holds the stdout/stderr pipes,
        # which is the window where a bare ``returncode is None`` guard skips cleanup.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and _pid_is_alive(wrapper_pid):
            await asyncio.sleep(0.05)
        assert not _pid_is_alive(wrapper_pid), "the wrapper process did not exit"
        assert _pid_is_alive(child_pid), "the grandchild exited before the test could cancel"
        # Give the event loop a moment to reap the wrapper and record its returncode.
        await asyncio.sleep(0.2)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and _pid_is_alive(child_pid):
            await asyncio.sleep(0.1)
        assert not _pid_is_alive(child_pid), "the CLI grandchild survived cancellation"
    finally:
        if child_pid is not None:
            _force_kill(child_pid)


def test_cancelled_run_kills_descendants_after_wrapper_exit(tmp_path):
    """An exited wrapper must not let its CLI descendant survive cancellation.

    Uses the same standalone-loop approach as the other real-subprocess test: the
    Windows default selector loop cannot spawn subprocesses, and Windows relies on the
    job object rather than ``taskkill`` once the wrapper is gone.
    """
    policy = asyncio.get_event_loop_policy()
    if os.name == "nt":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    try:
        asyncio.run(_assert_cancel_kills_descendants_after_wrapper_exit(tmp_path))
    finally:
        asyncio.set_event_loop_policy(policy)
