"""A runtime's process: started so that main can stop it, and everything it started.

On Windows a venv's `python.exe` is a launcher: it starts the base interpreter as a child
and waits for it, so the pid `subprocess.Popen` knows is the launcher's, not the real
Python's. `RuntimeProcess` puts the launcher in a job object of its own before it runs any
code (it starts suspended), so the real Python and whatever it starts are in the job too:
`kill()` ends the whole job. The job is made with KILL_ON_JOB_CLOSE, so when its handle goes
(this object is collected, or main dies) nothing it held keeps running. `poll()` and `wait()`
follow the launcher, which exits after the real Python, with its exit code.

Chosen over killing the process tree (a pid can be reused between finding a child and
killing it, and a child started in between is missed) and over starting the base
interpreter that `pyvenv.cfg` names (that relies on how the launcher sets up `sys.path`,
which CPython does not document).

On POSIX the venv's `python` is the real interpreter. It leads a new session (its own
process group), and `kill()` signals the whole group while the process is not yet reaped
(after that, the group's id may belong to another process).

Ctrl-C: on Windows the process is in a new process group, without a console window of its
own; on POSIX it is out of the terminal's foreground group. Either way Ctrl-C in main's
console reaches main only, and main decides what happens to the worker.

stdin, stdout and stderr are pipes: the caller must read stderr too, or the process blocks
once the pipe is full.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import weakref
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

CREATE_SUSPENDED = 0x00000004  # Windows: the process runs no code until it is resumed


def start(argv: Sequence[str], *, cwd: Path, env: Mapping[str, str]) -> RuntimeProcess:
    """Start `argv` in `cwd` with exactly `env`, its standard streams as pipes. OSError when
    it cannot start (nothing is left running then)."""
    return RuntimeProcess(argv, cwd=cwd, env=env)


def start_options() -> dict[str, Any]:
    """The `subprocess.Popen` options that keep Ctrl-C and console windows away from it."""
    if sys.platform == "win32":
        return {
            "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.CREATE_NO_WINDOW
            | CREATE_SUSPENDED
        }
    return {"start_new_session": True}


class RuntimeProcess(subprocess.Popen[bytes]):
    """A started runtime process. `kill()` ends it and every process it started."""

    def __init__(self, argv: Sequence[str], *, cwd: Path, env: Mapping[str, str]) -> None:
        self._job: int | None = None
        super().__init__(
            list(argv),
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **start_options(),
        )
        if sys.platform == "win32":
            try:
                self._join_job()
                _resume(self.pid)
            except BaseException:  # never leave a suspended process behind
                self.kill()
                self.wait()
                self.close_pipes()
                raise

    def kill(self) -> None:
        """End the process and what it started (the real Python behind a venv launcher, a
        driver's helpers). Harmless once it has exited."""
        if self._job is not None:
            _k32.TerminateJobObject(self._job, 1)  # ends every process in the job
        elif sys.platform != "win32" and self.returncode is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.pid, signal.SIGKILL)
        super().kill()

    def close_pipes(self) -> None:
        """Close main's ends of the pipes. Call it only when no thread reads them any more:
        closing a stream another thread is reading blocks until that read returns."""
        for stream in (self.stdin, self.stdout, self.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()

    def _join_job(self) -> None:
        """Put the (still suspended) process in a new job that ends with its handle."""
        job = _k32.CreateJobObjectW(None, None)
        if not job:
            raise _win_error()
        try:
            info = _ExtendedLimit()
            info.BasicLimitInformation.LimitFlags = _KILL_ON_JOB_CLOSE
            if not _k32.SetInformationJobObject(
                job, _EXTENDED_LIMIT_INFORMATION, ctypes.byref(info), ctypes.sizeof(info)
            ):
                raise _win_error()
            if not _k32.AssignProcessToJobObject(job, int(self._handle)):  # type: ignore[attr-defined]
                raise _win_error()
        except BaseException:
            _k32.CloseHandle(job)
            raise
        self._job = job
        weakref.finalize(self, _k32.CloseHandle, job)


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _EXTENDED_LIMIT_INFORMATION = 9  # JobObjectExtendedLimitInformation
    _KILL_ON_JOB_CLOSE = 0x00002000
    _SNAP_THREADS = 0x00000004  # TH32CS_SNAPTHREAD
    _THREAD_SUSPEND_RESUME = 0x0002
    _INVALID_HANDLE = ctypes.c_void_p(-1).value

    class _BasicLimit(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            (name, ctypes.c_uint64)
            for name in ("Reads", "Writes", "Others", "ReadBytes", "WriteBytes", "OtherBytes")
        ]

    class _ExtendedLimit(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimit),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _ThreadEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD),
            ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", wintypes.LONG),
            ("tpDeltaPri", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
        ]

    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    _k32.SetInformationJobObject.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    )
    _k32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    _k32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    _k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _k32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    _k32.Thread32First.argtypes = (wintypes.HANDLE, ctypes.POINTER(_ThreadEntry))
    _k32.Thread32Next.argtypes = (wintypes.HANDLE, ctypes.POINTER(_ThreadEntry))
    _k32.OpenThread.restype = wintypes.HANDLE
    _k32.OpenThread.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _k32.ResumeThread.restype = wintypes.DWORD
    _k32.ResumeThread.argtypes = (wintypes.HANDLE,)

    def _win_error() -> OSError:
        return ctypes.WinError(ctypes.get_last_error())

    def _resume(pid: int) -> None:
        """Resume the threads of process `pid` (one: it was started suspended). Popen
        closes the thread handle CreateProcess gave it, so the thread is found again."""
        snap = _k32.CreateToolhelp32Snapshot(_SNAP_THREADS, 0)
        if not snap or snap == _INVALID_HANDLE:
            raise _win_error()
        resumed = 0
        try:
            entry = _ThreadEntry()
            entry.dwSize = ctypes.sizeof(entry)
            more = _k32.Thread32First(snap, ctypes.byref(entry))
            while more:
                if entry.th32OwnerProcessID == pid:
                    thread = _k32.OpenThread(_THREAD_SUSPEND_RESUME, False, entry.th32ThreadID)
                    if not thread:
                        raise _win_error()
                    try:
                        if _k32.ResumeThread(thread) == 0xFFFFFFFF:
                            raise _win_error()
                    finally:
                        _k32.CloseHandle(thread)
                    resumed += 1
                more = _k32.Thread32Next(snap, ctypes.byref(entry))
        finally:
            _k32.CloseHandle(snap)
        if not resumed:
            raise OSError(f"process {pid} has no thread to resume")
