"""`procs.start`: a runtime's process, which main can stop with everything it started.

These start real processes: `sys.executable`, which in this repository's venv is the
Windows venv launcher, so they check that `kill()` reaches the real Python behind it."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from debox.storage import procs

# prints its own pid and a grandchild's, then waits to be killed
PARENT = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-I', '-c', "
    "'import os, time; print(os.getpid(), flush=True); time.sleep(60)'], stdout=subprocess.PIPE)\n"
    "import os\n"
    "print(os.getpid(), child.stdout.readline().decode().strip(), flush=True)\n"
    "time.sleep(60)\n"
)


def _start(code: str, tmp_path: Path) -> procs.RuntimeProcess:
    return procs.start([sys.executable, "-I", "-c", code], cwd=tmp_path, env=dict(os.environ))


class _Watch:
    """Says when a process is gone, by a handle opened while it ran (Windows: a pid can be
    reused at once) or by its pid (POSIX: a dead process left as a zombie counts as gone)."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.handle = None
        if sys.platform == "win32":
            import ctypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.restype = ctypes.c_void_p
            self.k32 = k32
            self.handle = k32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            assert self.handle, "the process to watch is already gone"

    def gone_within(self, seconds: float) -> bool:
        if self.handle is not None:
            import ctypes

            waited = self.k32.WaitForSingleObject(ctypes.c_void_p(self.handle), int(seconds * 1000))
            self.k32.CloseHandle(ctypes.c_void_p(self.handle))
            self.handle = None
            return waited == 0
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if _gone(self.pid):
                return True
            time.sleep(0.05)
        return False


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    stat = Path(f"/proc/{pid}/stat")
    try:
        return stat.read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0] == "Z"
    except (OSError, IndexError):
        return False


def test_kill_ends_the_real_python_and_what_it_started(tmp_path):
    proc = _start(PARENT, tmp_path)
    try:
        assert proc.stdout is not None
        real, grandchild = (int(p) for p in proc.stdout.readline().split())
        watches = [_Watch(real), _Watch(grandchild)]
        assert proc.poll() is None
        proc.kill()
        assert proc.wait(timeout=10) is not None
        assert proc.poll() is not None
        assert [w.gone_within(10) for w in watches] == [True, True]
    finally:
        proc.kill()
        proc.wait(timeout=10)
        proc.close_pipes()


def test_kill_after_the_process_exited_is_harmless(tmp_path):
    proc = _start("import sys; sys.exit(7)", tmp_path)
    assert proc.wait(timeout=30) == 7  # the real Python's exit code, through the launcher
    proc.kill()
    proc.kill()
    assert proc.poll() == 7
    proc.close_pipes()


def test_pipes_carry_stdin_stdout_and_stderr(tmp_path):
    code = "import sys; print(sys.stdin.read().upper()); print('oops', file=sys.stderr)"
    proc = _start(code, tmp_path)
    out, err = proc.communicate(b"hi", timeout=30)
    assert out.strip() == b"HI" and err.strip() == b"oops"


def test_start_options_keep_ctrl_c_and_windows_away_from_the_worker():
    options = procs.start_options()
    if sys.platform == "win32":
        flags = options["creationflags"]
        assert flags & subprocess.CREATE_NEW_PROCESS_GROUP  # Ctrl-C reaches main only
        assert flags & subprocess.CREATE_NO_WINDOW  # no console window opens
        assert flags & procs.CREATE_SUSPENDED  # in the job before it runs any code
    else:
        assert options == {"start_new_session": True}  # its own process group


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_the_worker_leads_its_own_process_group(tmp_path):
    proc = _start("import time; time.sleep(60)", tmp_path)
    try:
        assert os.getpgid(proc.pid) == proc.pid
    finally:
        proc.kill()
        proc.wait(timeout=10)
        proc.close_pipes()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows job objects")
def test_a_process_that_cannot_join_its_job_is_killed_and_refused(tmp_path, monkeypatch):
    started: list[procs.RuntimeProcess] = []

    def refuse(self) -> None:
        started.append(self)
        raise OSError(5, "Access is denied")

    monkeypatch.setattr(procs.RuntimeProcess, "_join_job", refuse)
    with pytest.raises(OSError):
        _start("import time; time.sleep(60)", tmp_path)
    (proc,) = started
    assert proc.returncode is not None  # killed while suspended, and reaped
