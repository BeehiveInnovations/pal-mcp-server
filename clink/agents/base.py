"""Execute configured CLI agents for the clink tool and parse output."""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from clink.constants import DEFAULT_STREAM_LIMIT
from clink.models import ResolvedCLIClient, ResolvedCLIRole
from clink.parsers import BaseParser, ParsedCLIResponse, ParserError, get_parser

logger = logging.getLogger("clink.agent")

# Upper bound for reaping a killed CLI process during cancellation. A configured CLI
# may spawn helpers that inherit stdout/stderr, so killing the direct process alone
# does not necessarily close the pipes; without a bound, the reap wait could hang and
# the cancellation would never propagate.
CANCEL_REAP_TIMEOUT_SECONDS = 5.0
# Upper bound for the follow-up wait() when communicate() timed out.
CANCEL_WAIT_TIMEOUT_SECONDS = 1.0
# Windows has no SIGKILL; fall back to SIGTERM there (the Windows path uses taskkill).
_KILL_SIGNAL = getattr(signal, "SIGKILL", signal.SIGTERM)
# Job-object flags used to keep the spawned CLI and every descendant killable.
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001
# The CLI starts suspended so nothing it spawns can escape the job before assignment.
_CREATE_SUSPENDED = 0x00000004
_TH32CS_SNAPTHREAD = 0x00000004
_THREAD_SUSPEND_RESUME = 0x0002
_RESUME_THREAD_FAILED = 0xFFFFFFFF


def _load_windows_job_api() -> dict:
    """Build the ctypes view of the Win32 job-object and thread APIs.

    Declared explicitly with ``argtypes``/``restype`` so 64-bit handles are not
    truncated to C ``int`` on 64-bit Windows. Imported lazily because the module must
    stay importable on POSIX.
    """
    import ctypes
    import ctypes.wintypes as wt

    class JobObjectBasicLimitInformation(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", wt.LARGE_INTEGER),
            ("PerJobUserTimeLimit", wt.LARGE_INTEGER),
            ("LimitFlags", wt.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wt.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wt.DWORD),
            ("SchedulingClass", wt.DWORD),
        ]

    class IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class JobObjectExtendedLimitInformation(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", JobObjectBasicLimitInformation),
            ("IoInfo", IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class ThreadEntry32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wt.DWORD),
            ("cntUsage", wt.DWORD),
            ("th32ThreadID", wt.DWORD),
            ("th32OwnerProcessID", wt.DWORD),
            ("tpBasePri", wt.LONG),
            ("tpDeltaPri", wt.LONG),
            ("dwFlags", wt.DWORD),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    kernel32.CreateJobObjectW.restype = wt.HANDLE
    kernel32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
    kernel32.SetInformationJobObject.restype = wt.BOOL
    kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel32.OpenProcess.restype = wt.HANDLE
    kernel32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wt.BOOL
    kernel32.TerminateJobObject.argtypes = [wt.HANDLE, wt.UINT]
    kernel32.TerminateJobObject.restype = wt.BOOL
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.CloseHandle.restype = wt.BOOL
    kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
    kernel32.Thread32First.argtypes = [wt.HANDLE, ctypes.c_void_p]
    kernel32.Thread32First.restype = wt.BOOL
    kernel32.Thread32Next.argtypes = [wt.HANDLE, ctypes.c_void_p]
    kernel32.Thread32Next.restype = wt.BOOL
    kernel32.OpenThread.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel32.OpenThread.restype = wt.HANDLE
    kernel32.ResumeThread.argtypes = [wt.HANDLE]
    kernel32.ResumeThread.restype = wt.DWORD

    return {
        "ctypes": ctypes,
        "kernel32": kernel32,
        "extended_limit_information": JobObjectExtendedLimitInformation,
        "thread_entry": ThreadEntry32,
        "invalid_handle_value": ctypes.c_void_p(-1).value,
    }


class _WindowsJobObject:
    """Keep the spawned CLI inside a kill-on-close Windows job object.

    ``taskkill /F /T /PID <wrapper>`` can only walk the tree from a live root pid, so a
    wrapper that exits while its CLI child keeps the inherited pipes open leaves that
    child unreachable. A job object tracks its members itself, so terminating the job
    still reaches the descendant after the wrapper is gone.

    The job is created *before* the CLI starts and the CLI starts suspended, so nothing
    it spawns can escape the job in the window between creation and assignment.
    """

    def __init__(self, handle, api: dict) -> None:
        self._handle = handle
        self._api = api

    @property
    def _kernel32(self):
        return self._api["kernel32"]

    @classmethod
    def create(cls) -> _WindowsJobObject | None:
        """Create a kill-on-close job object, or return ``None`` on any failure."""
        if os.name != "nt":
            return None

        try:
            api = _load_windows_job_api()
        except (ImportError, OSError, AttributeError):  # pragma: no cover - Windows only
            logger.debug("Windows job objects are unavailable; falling back to taskkill", exc_info=True)
            return None

        ctypes = api["ctypes"]
        kernel32 = api["kernel32"]
        job = kernel32.CreateJobObjectW(None, None)
        if not job:  # pragma: no cover - Windows only
            logger.debug("CreateJobObjectW failed; falling back to taskkill")
            return None

        info = api["extended_limit_information"]()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        configured = kernel32.SetInformationJobObject(
            job,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not configured:  # pragma: no cover - Windows only
            kernel32.CloseHandle(job)
            logger.debug("SetInformationJobObject failed; falling back to taskkill")
            return None

        return cls(job, api)

    def assign(self, pid: int) -> bool:
        """Move an already started (suspended) process into the job."""
        handle = self._handle
        if not handle or os.name != "nt":  # pragma: no cover - defensive
            return False
        kernel32 = self._kernel32
        process_handle = kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
        if not process_handle:  # pragma: no cover - Windows only
            logger.debug("OpenProcess failed for CLI process %s", pid)
            return False
        try:
            return bool(kernel32.AssignProcessToJobObject(handle, process_handle))
        finally:
            kernel32.CloseHandle(process_handle)

    def resume_process(self, pid: int) -> bool:
        """Resume the primary thread of a process started with CREATE_SUSPENDED."""
        if os.name != "nt":  # pragma: no cover - defensive
            return False
        api = self._api
        ctypes = api["ctypes"]
        kernel32 = api["kernel32"]
        snapshot = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0)
        if not snapshot or snapshot == api["invalid_handle_value"]:  # pragma: no cover - Windows only
            logger.debug("CreateToolhelp32Snapshot failed for CLI process %s", pid)
            return False

        resumed = False
        try:
            entry = api["thread_entry"]()
            entry.dwSize = ctypes.sizeof(entry)
            more_threads = kernel32.Thread32First(snapshot, ctypes.byref(entry))
            while more_threads:
                if entry.th32OwnerProcessID == pid:
                    thread_handle = kernel32.OpenThread(
                        _THREAD_SUSPEND_RESUME,
                        False,
                        entry.th32ThreadID,
                    )
                    if thread_handle:
                        try:
                            if kernel32.ResumeThread(thread_handle) != _RESUME_THREAD_FAILED:
                                resumed = True
                        finally:
                            kernel32.CloseHandle(thread_handle)
                more_threads = kernel32.Thread32Next(snapshot, ctypes.byref(entry))
        finally:
            kernel32.CloseHandle(snapshot)
        return resumed

    def terminate(self) -> bool:
        """Terminate every process currently in the job."""
        handle = self._handle
        if not handle:  # pragma: no cover - defensive
            return False
        try:
            return bool(self._kernel32.TerminateJobObject(handle, 1))
        except Exception:  # pragma: no cover - best effort cleanup
            logger.debug("TerminateJobObject failed for the cancelled CLI", exc_info=True)
            return False

    def close(self) -> None:
        """Release the job handle; kill-on-close drops any surviving descendant."""
        handle = self._handle
        self._handle = None
        if not handle:  # pragma: no cover - defensive
            return
        try:
            self._kernel32.CloseHandle(handle)
        except Exception:  # pragma: no cover - best effort cleanup
            logger.debug("CloseHandle failed for the CLI job object", exc_info=True)


@dataclass
class AgentOutput:
    """Container returned by CLI agents after successful execution."""

    parsed: ParsedCLIResponse
    sanitized_command: list[str]
    returncode: int
    stdout: str
    stderr: str
    duration_seconds: float
    parser_name: str
    output_file_content: str | None = None


class CLIAgentError(RuntimeError):
    """Raised when a CLI agent fails (non-zero exit, timeout, parse errors)."""

    def __init__(self, message: str, *, returncode: int | None = None, stdout: str = "", stderr: str = "") -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class BaseCLIAgent:
    """Execute a configured CLI command and parse its output."""

    def __init__(self, client: ResolvedCLIClient):
        self.client = client
        self._parser: BaseParser = get_parser(client.parser)
        self._logger = logging.getLogger(f"clink.runner.{client.name}")

    async def run(
        self,
        *,
        role: ResolvedCLIRole,
        prompt: str,
        system_prompt: str | None = None,
        files: Sequence[str],
        images: Sequence[str],
    ) -> AgentOutput:
        # Files and images are already embedded into the prompt by the tool; they are
        # accepted here only to keep parity with SimpleTool callers.
        _ = (files, images)
        # The runner simply executes the configured CLI command for the selected role.
        command = self._build_command(role=role, system_prompt=system_prompt)
        env = self._build_environment()

        # Resolve executable path for cross-platform compatibility (especially Windows)
        executable_name = command[0]
        resolved_executable = shutil.which(executable_name)
        if resolved_executable is None:
            raise CLIAgentError(
                f"Executable '{executable_name}' not found in PATH for CLI '{self.client.name}'. "
                f"Ensure the command is installed and accessible."
            )
        command[0] = resolved_executable

        sanitized_command = list(command)

        cwd = str(self.client.working_dir) if self.client.working_dir else None
        limit = DEFAULT_STREAM_LIMIT

        stdout_text = ""
        stderr_text = ""
        output_file_content: str | None = None
        start_time = time.monotonic()

        output_file_path: Path | None = None
        command_with_output_flag = list(command)

        if self.client.output_to_file:
            fd, tmp_path = tempfile.mkstemp(prefix="clink-", suffix=".json")
            os.close(fd)
            output_file_path = Path(tmp_path)
            flag_template = self.client.output_to_file.flag_template
            try:
                rendered_flag = flag_template.format(path=str(output_file_path))
            except KeyError as exc:  # pragma: no cover - defensive
                raise CLIAgentError(f"Invalid output flag template '{flag_template}': missing placeholder {exc}")
            command_with_output_flag.extend(shlex.split(rendered_flag))
            sanitized_command = list(command_with_output_flag)

        self._logger.debug("Executing CLI command: %s", " ".join(sanitized_command))
        if cwd:
            self._logger.debug("Working directory: %s", cwd)

        windows_job = _WindowsJobObject.create()

        try:
            process = await asyncio.create_subprocess_exec(
                *command_with_output_flag,
                **self._subprocess_kwargs(
                    cwd=cwd,
                    limit=limit,
                    env=env,
                    suspend=windows_job is not None,
                ),
            )
        except FileNotFoundError as exc:
            if windows_job is not None:
                windows_job.close()
            self._discard_output_file(output_file_path)
            raise CLIAgentError(f"Executable not found for CLI '{self.client.name}': {exc}") from exc
        except BaseException:
            if windows_job is not None:
                windows_job.close()
            self._discard_output_file(output_file_path)
            raise

        if windows_job is not None:
            pid = getattr(process, "pid", None)
            if not isinstance(pid, int) or pid <= 0:  # pragma: no cover - mocked processes
                windows_job.close()
                windows_job = None
            else:
                # The CLI was started suspended, so joining the job here still happens
                # before it can spawn anything (no helper can escape the job).
                assigned = windows_job.assign(pid)
                if not windows_job.resume_process(pid):
                    # A suspended CLI would hang until the timeout; fail fast and clean up.
                    if assigned:
                        windows_job.terminate()
                    else:
                        self._kill_direct_process(process)
                    windows_job.close()
                    self._discard_output_file(output_file_path)
                    raise CLIAgentError(
                        f"Failed to resume the suspended CLI process for '{self.client.name}'",
                        returncode=None,
                    )
                if not assigned:
                    logger.debug(
                        "CLI process %s could not join the Windows job object; falling back to taskkill",
                        pid,
                    )
                    windows_job.close()
                    windows_job = None

        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                process.communicate(prompt.encode("utf-8")),
                timeout=self.client.timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            process.kill()
            await process.communicate()
            self._discard_output_file(output_file_path)
            raise CLIAgentError(
                f"CLI '{self.client.name}' timed out after {self.client.timeout_seconds} seconds",
                returncode=None,
            ) from exc
        except asyncio.CancelledError:
            # The caller aborted the request (MCP client timeout, client disconnect, or a
            # cancelled background job). Kill the whole process tree so a CLI wrapped by a
            # script cannot keep burning tokens unnoticed, then let the cancellation
            # propagate.
            #
            # The tree is cleaned up even when the direct child already exited: a wrapper
            # can exit while the CLI it spawned keeps the inherited stdout/stderr pipes
            # open, leaving ``communicate()`` blocked and the descendant running (and
            # billing) unnoticed.
            await self._terminate_process_tree(process, windows_job=windows_job)
            await self._reap_cancelled_process(process)
            # The normal-success path unlinks the output file after reading it; an aborted
            # run never gets there, so drop the partial file here to avoid leaving
            # ``clink-*.json`` behind in the temp directory.
            self._discard_output_file(output_file_path)
            raise
        finally:
            # Closing the job handle also kills anything still inside it, so a wrapper
            # that already exited cannot leave its CLI child behind.
            if windows_job is not None:
                windows_job.close()

        duration = time.monotonic() - start_time
        return_code = process.returncode
        stdout_text = stdout_bytes.decode("utf-8", errors="replace")
        stderr_text = stderr_bytes.decode("utf-8", errors="replace")

        if output_file_path and output_file_path.exists():
            output_file_content = output_file_path.read_text(encoding="utf-8", errors="replace")
            if self.client.output_to_file and self.client.output_to_file.cleanup:
                try:
                    output_file_path.unlink()
                except OSError:  # pragma: no cover - best effort cleanup
                    pass

            if output_file_content and not stdout_text.strip():
                stdout_text = output_file_content

        if return_code != 0:
            recovered = self._recover_from_error(
                returncode=return_code,
                stdout=stdout_text,
                stderr=stderr_text,
                sanitized_command=sanitized_command,
                duration_seconds=duration,
                output_file_content=output_file_content,
            )
            if recovered is not None:
                return recovered

        if return_code != 0:
            raise CLIAgentError(
                f"CLI '{self.client.name}' exited with status {return_code}",
                returncode=return_code,
                stdout=stdout_text,
                stderr=stderr_text,
            )

        try:
            parsed = self._parser.parse(stdout_text, stderr_text)
        except ParserError as exc:
            raise CLIAgentError(
                f"Failed to parse output from CLI '{self.client.name}': {exc}",
                returncode=return_code,
                stdout=stdout_text,
                stderr=stderr_text,
            ) from exc

        return AgentOutput(
            parsed=parsed,
            sanitized_command=sanitized_command,
            returncode=return_code,
            stdout=stdout_text,
            stderr=stderr_text,
            duration_seconds=duration,
            parser_name=self._parser.name,
            output_file_content=output_file_content,
        )

    @staticmethod
    def _subprocess_kwargs(
        *,
        cwd: str | None,
        limit: int,
        env: dict[str, str],
        suspend: bool = False,
    ) -> dict[str, object]:
        """Build subprocess kwargs, isolating the CLI into its own process group.

        The CLI is usually the direct child, but users can configure a wrapper script
        that launches the real CLI as a grandchild. Putting the child into its own
        process group/session lets cancellation signal the whole tree instead of only
        the wrapper, so no CLI keeps running (and billing) after the request aborts.
        """
        kwargs: dict[str, object] = {
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "cwd": cwd,
            "limit": limit,
            "env": env,
        }
        if os.name == "nt":
            flags = subprocess.CREATE_NEW_PROCESS_GROUP
            if suspend:
                flags |= _CREATE_SUSPENDED
            kwargs["creationflags"] = flags
        else:
            kwargs["start_new_session"] = True
        return kwargs

    async def _terminate_process_tree(
        self,
        process: asyncio.subprocess.Process,
        *,
        windows_job: _WindowsJobObject | None = None,
    ) -> None:
        """Kill the CLI and any descendant it spawned.

        ``process.kill()`` only signals the direct child. When a wrapper script started
        the real CLI as its own child, that child survives and keeps running, so the
        whole process group (POSIX) or process tree (Windows) is terminated instead.

        Cleanup is attempted even when the direct child already exited, because a
        descendant that inherited the CLI pipes outlives its parent: on POSIX it stays
        reachable through the process group rooted at the original pid, and on Windows it
        is tracked by the ``windows_job`` object created when the CLI was spawned.
        """
        pid = getattr(process, "pid", None)

        if os.name == "nt":
            killed_tree = False
            if windows_job is not None:
                # The job keeps tracking descendants after the wrapper exits, unlike
                # taskkill /T which needs a live root pid.
                killed_tree = windows_job.terminate()
            if not killed_tree and isinstance(pid, int) and pid > 0:
                try:
                    result = await asyncio.to_thread(
                        subprocess.run,
                        ["taskkill", "/F", "/T", "/PID", str(pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=CANCEL_REAP_TIMEOUT_SECONDS,
                        check=False,
                    )
                    killed_tree = result.returncode == 0
                except Exception:  # pragma: no cover - best effort cleanup
                    logger.debug(
                        "taskkill failed for cancelled CLI process %s ('%s')",
                        pid,
                        self.client.name,
                        exc_info=True,
                    )
            if not killed_tree and process.returncode is None:
                self._kill_direct_process(process)
            return

        killed_group = False
        if isinstance(pid, int) and pid > 0:
            try:
                # Only signal a group the child actually leads; signalling the parent's
                # own group would kill this server process too.
                if pid != os.getpgrp():
                    os.killpg(pid, _KILL_SIGNAL)
                    killed_group = True
            except ProcessLookupError:  # pragma: no cover - already exited
                killed_group = True
            except OSError:  # pragma: no cover - best effort cleanup
                logger.debug(
                    "killpg failed for cancelled CLI process %s ('%s')",
                    pid,
                    self.client.name,
                    exc_info=True,
                )
        if not killed_group and process.returncode is None:
            self._kill_direct_process(process)

    def _kill_direct_process(self, process: asyncio.subprocess.Process) -> None:
        try:
            process.kill()
        except (ProcessLookupError, OSError):  # pragma: no cover - already exited
            logger.debug("CLI process for '%s' was already gone", self.client.name, exc_info=True)

    async def _reap_cancelled_process(self, process: asyncio.subprocess.Process) -> None:
        """Reap a killed child without letting cancellation block forever.

        ``communicate()`` only returns once stdout/stderr reach EOF. If the CLI spawned
        helpers that inherited those pipes, the direct process can be dead while the
        pipes stay open, so an unbounded wait would hang and the cancellation would
        never propagate. Bound the reap and fall back to ``wait()``.
        """
        try:
            await asyncio.wait_for(process.communicate(), timeout=CANCEL_REAP_TIMEOUT_SECONDS)
            return
        except asyncio.TimeoutError:
            logger.debug(
                "Timed out after %.1fs reaping cancelled CLI process for '%s'; a descendant may still "
                "hold the stdout/stderr pipes open",
                CANCEL_REAP_TIMEOUT_SECONDS,
                self.client.name,
            )
        except Exception:  # pragma: no cover - best effort cleanup
            logger.debug("Failed to reap cancelled CLI process", exc_info=True)
            return

        try:
            await asyncio.wait_for(process.wait(), timeout=CANCEL_WAIT_TIMEOUT_SECONDS)
        except Exception:  # pragma: no cover - best effort cleanup
            logger.debug(
                "Cancelled CLI process for '%s' could not be reaped after kill",
                self.client.name,
                exc_info=True,
            )

    def _discard_output_file(self, output_file_path: Path | None) -> None:
        """Remove a partially written ``output_to_file`` capture on an aborted run.

        The normal-success path unlinks the capture after reading it; a cancelled or
        failed run returns before that, so the temporary ``clink-*.json`` would stay
        behind in the temp directory.
        """
        if output_file_path is None:
            return

        config = self.client.output_to_file
        if config is None or not config.cleanup:
            return

        try:
            output_file_path.unlink(missing_ok=True)
        except OSError:  # pragma: no cover - best effort cleanup
            logger.debug("Failed to remove CLI output file %s", output_file_path, exc_info=True)

    def _build_command(self, *, role: ResolvedCLIRole, system_prompt: str | None) -> list[str]:
        base = list(self.client.executable)
        base.extend(self.client.internal_args)
        base.extend(self.client.config_args)
        base.extend(role.role_args)

        return base

    def _build_environment(self) -> dict[str, str]:
        env = os.environ.copy()
        env.update(self.client.env)
        return env

    # ------------------------------------------------------------------
    # Error recovery hooks
    # ------------------------------------------------------------------

    def _recover_from_error(
        self,
        *,
        returncode: int,
        stdout: str,
        stderr: str,
        sanitized_command: list[str],
        duration_seconds: float,
        output_file_content: str | None,
    ) -> AgentOutput | None:
        """Hook for subclasses to convert CLI errors into successful outputs.

        Return an AgentOutput to treat the failure as success, or None to signal
        that normal error handling should proceed.
        """

        return None
