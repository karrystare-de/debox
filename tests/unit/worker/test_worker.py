"""The worker process: one ticket in on stdin, one result out on stdout (`python -m debox.worker`).

Each test starts a real worker from the dev environment, as a runtime starts it: no `DEBOX_*`
variables, and the temp folders pointing at the ticket's temp folder.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import pyarrow as pa
import pytest
from tests.unit.worker.worker_helpers import (
    CRASH_HINT,
    SECRET,
    TIMEOUT_S,
    Worker,
    errors_of,
    make_ticket,
)

from debox.cli.main import PREFIX, build_parser
from debox.contracts import (
    Answer,
    BatchRequest,
    Call,
    DispatchResult,
    Effect,
    RuntimeResult,
    Status,
)
from debox.core.errors import DeboxError
from debox.core.params import parse
from debox.dispatch import channel as channel_module
from debox.dispatch import planner as planner_module
from debox.dispatch.channel import WorkerChannel, write_frame
from debox.dispatch.planner import debox_version
from debox.dispatch.values import read_value
from debox.session import operations
from debox.worker import __main__ as worker_main


def test_worker_runs_echo_and_returns_envelope(worker, tmp_path):
    ticket = make_ticket(tmp_path, params={"text": "hi"})
    result = worker.run(ticket)
    assert result.ticket_id == ticket.ticket_id
    assert result.outcome["status"] == "success", result.outcome["errors"]
    assert result.outcome["report"] == {"text": "hi"}
    assert result.outcome["run_id"] == ticket.run_id
    assert result.outcome["operation"] == "echo.say"
    assert result.value_file is None and result.effects == ()
    assert worker.process.wait(timeout=TIMEOUT_S) == 0  # exits once its result is sent


def test_plugin_print_does_not_corrupt_channel(worker, tmp_path):
    ticket = make_ticket(tmp_path, params={"text": "hi", "shout": True})
    result = worker.run(ticket)
    assert result.outcome["status"] == "success", result.outcome["errors"]
    assert result.outcome["report"] == {"text": "HI"}
    assert worker.process.wait(timeout=TIMEOUT_S) == 0
    printed = worker.stderr()  # print() and a write to file descriptor 1 both end up here
    assert "echo: HI" in printed and "echo (fd 1): HI" in printed


def test_worker_refuses_other_ticket_version(worker, tmp_path):
    ticket = make_ticket(tmp_path, schema_version=2)
    result = worker.run(ticket)
    (error,) = errors_of(result)
    assert error["code"] == "TICKET_VERSION"
    assert "debox runtimes reset" in error["hint"]
    assert result.ticket_id == ticket.ticket_id  # still answered, so main can tell why
    assert worker.process.wait(timeout=TIMEOUT_S) == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"debox_version": "0.0.0+other"},
        {"plugin_versions": {"echo": "9.9.9"}},
    ],
)
def test_worker_stale_debox_version(tmp_path, changes):
    w = Worker(tmp_path)
    try:
        result = w.run(make_ticket(tmp_path, **changes))
    finally:
        w.close()
    (error,) = errors_of(result)
    assert error["code"] == "RUNTIME_STALE"
    assert "debox runtimes reset NAME" in error["hint"]


def test_a_plugin_main_has_and_the_runtime_lacks_is_not_installed(tmp_path, monkeypatch):
    """Main has debox-nope 1.0.0, so its planner names it in the ticket; the runtime has no
    such plugin: installing it is the fix, not a rebuild (RUNTIME_STALE)."""
    found = planner_module.version

    def main_has_nope(dist: str) -> str:
        return "1.0.0" if dist == "debox-nope" else found(dist)

    monkeypatch.setattr(planner_module, "version", main_has_nope)
    versions = planner_module._plugin_versions("nope.say")
    assert versions == {"nope": "1.0.0"}
    w = Worker(tmp_path)
    try:
        ticket = make_ticket(
            tmp_path, operation="nope.say", plugin_versions=versions, runtime="default"
        )
        result = w.run(ticket)
    finally:
        w.close()
    (error,) = errors_of(result)
    assert error["code"] == "PLUGIN_NOT_INSTALLED" and "debox-nope" in error["message"]
    assert "debox runtimes install default nope" in error["hint"]  # not a reset
    p = install_command(error["hint"])
    assert (p.name, p.features) == ("default", ("nope",))  # one word per feature


def install_command(hint: str):
    """The params the real CLI reads from the `debox runtimes install ...` command in a
    hint: the command the hint names must be one the CLI takes as it is written."""
    m = re.search(r"debox (runtimes install [^.]+)", hint)
    assert m, hint
    args, extra = build_parser(operations()).parse_known_args(shlex.split(m[1]))
    assert not extra and args.info.name == "runtimes.install", (extra, m[1])
    raw = {k[len(PREFIX) :]: v for k, v in vars(args).items() if k.startswith(PREFIX)}
    return parse(args.info.params_cls, raw, from_cli=True)


def test_worker_matches_its_plugin_versions(worker, tmp_path):
    ticket = make_ticket(tmp_path, plugin_versions={"echo": version("debox-echo")})
    assert worker.run(ticket).outcome["status"] == "success"


def test_worker_value_written_as_ipc_in_temp(worker, tmp_path):
    ticket = make_ticket(tmp_path, operation="echo.fetch_all", params={"n": 5, "batch": 2})
    result = worker.run(ticket)
    assert result.outcome["status"] == "success", result.outcome["errors"]
    assert result.value_file is not None
    path = Path(ticket.temp) / result.value_file
    assert path.parent == Path(ticket.temp)
    assert sorted(p.name for p in Path(ticket.temp).iterdir()) == [result.value_file]
    with pa.OSFile(str(path), "rb") as f:  # the Arrow IPC file format, not the stream
        assert pa.ipc.open_file(f).num_record_batches >= 1
    table = read_value(path)
    assert table.num_rows == 5
    assert table.column("id").to_pylist() == [0, 1, 2, 3, 4]
    assert table.column_names == ["id", "name"]
    del table  # Windows: the memory map holds the file until the table is gone


def test_a_value_that_cannot_be_written_still_answers(worker, tmp_path):
    gone = tmp_path / "gone"  # the call's temp folder vanished while it ran
    ticket = make_ticket(tmp_path, operation="echo.fetch_all", params={"n": 2}, temp=str(gone))
    result = worker.run(ticket)
    (error,) = errors_of(result)
    assert error["code"] == "VALUE_NOT_WRITTEN" and result.value_file is None
    assert result.outcome["report"]  # the call's own report still goes back
    assert worker.process.wait(timeout=TIMEOUT_S) == 0


def test_exit_without_envelope_is_crash(worker, tmp_path):
    # a frame cut short: the worker exits without a result
    worker.process.stdin.write(b"DBXT\x00\x00\x00\x64" + b"{" * 10)
    worker.process.stdin.close()
    with pytest.raises(DeboxError) as e:
        worker.channel.receive()
    assert e.value.code == "RUNTIME_CRASHED"
    assert "exited with code 2" in e.value.message
    assert e.value.hint == CRASH_HINT
    assert "debox worker:" in worker.stderr()


def test_a_process_that_dies_is_a_crash_naming_the_runtime(tmp_path):
    w = Worker(tmp_path, ("-c", "import sys; sys.stdin.buffer.read(); sys.exit(3)"))
    try:
        channel = WorkerChannel(w.process, runtime="default")
        channel.send_ticket(make_ticket(tmp_path))
        w.process.stdin.close()  # the stand-in reads to the end, then dies
        with pytest.raises(DeboxError) as e:
            channel.receive()
    finally:
        w.close()
    assert e.value.code == "RUNTIME_CRASHED" and "exited with code 3" in e.value.message
    assert e.value.hint == "debox runtimes check default, then debox runtimes reset default"


def test_ticket_never_written_to_disk(worker, tmp_path):
    unused = Answer(Call("echo", "storage.path", {"scope": "x"}), {"path": SECRET})
    ticket = make_ticket(tmp_path, params={"text": "hi"}, answers=(unused,))
    result = worker.run(ticket)
    assert result.outcome["status"] == "success", result.outcome["errors"]
    assert worker.process.wait(timeout=TIMEOUT_S) == 0
    assert SECRET.encode() not in result.to_bytes()  # the envelope never echoes the ticket
    worker.close()  # flush and release the stderr file, so it is checked too
    files = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert files  # the stderr file at least
    assert not [p for p in files if SECRET.encode() in p.read_bytes()]


def test_worker_unknown_plugin_is_a_hinted_error(worker, tmp_path):
    result = worker.run(make_ticket(tmp_path, operation="nope.say", runtime="default"))
    (error,) = errors_of(result)
    assert error["code"] == "PLUGIN_NOT_INSTALLED"
    assert "debox-nope" in error["message"] and "debox runtimes install" in error["hint"]
    p = install_command(error["hint"])  # the runtimes module's own CLI syntax
    assert (p.name, p.features) == ("default", ("nope",))


def test_worker_reads_value_in_only_from_temp(worker, tmp_path):
    outside = tmp_path / "outside.arrow"
    outside.write_bytes(b"x")
    result = worker.run(make_ticket(tmp_path, value_in="../outside.arrow"))
    (error,) = errors_of(result)
    assert error["code"] == "VALUE_NOT_IN_TEMP" and error["hint"]


def test_worker_env_reports_names_without_debox_variables(worker, tmp_path):
    result = worker.run(make_ticket(tmp_path, operation="echo.env", params={}))
    assert result.outcome["status"] == "success", result.outcome["errors"]
    names = result.outcome["report"]["names"]
    assert names == sorted(names)
    assert not [n for n in names if n.upper().startswith("DEBOX_")]
    assert "TEMP" in {n.upper() for n in names}
    assert str(tmp_path) not in json.dumps(result.outcome["report"])  # names, never values


def test_a_plugin_reading_stdin_gets_eof_not_the_channel(worker, tmp_path):
    ticket = make_ticket(tmp_path, operation="echo.stdin", params={})
    worker.channel.send_ticket(ticket)
    request = io.BytesIO()
    write_frame(request, "request", BatchRequest(size=1).to_bytes())
    bait = request.getvalue() * 4096  # protocol bytes, more than the channel's buffer takes in
    stdin = worker.process.stdin
    with contextlib.suppress(OSError):  # the worker closes its end: a broken pipe
        stdin.write(bait)
        stdin.flush()
    with contextlib.suppress(OSError):
        stdin.close()
    result = worker.channel.receive()
    assert isinstance(result, RuntimeResult)
    assert result.outcome["status"] == "success", result.outcome["errors"]
    assert result.outcome["report"] == {"input": None, "read": ""}  # the null device: EOF


# -- in-process: one ticket's pieces -------------------------------------------------------


def test_a_call_without_a_cursor_closes_the_channel_stdin(tmp_path):
    channel_in = io.BytesIO()
    result = worker_main._run(make_ticket(tmp_path), channel_in, io.BytesIO())
    assert result.outcome["status"] == "success", result.outcome["errors"]
    assert channel_in.closed


def test_a_call_that_opens_a_cursor_keeps_the_channel_stdin(tmp_path):
    channel_in = io.BytesIO()
    ticket = make_ticket(tmp_path, operation="echo.fetch_many", params={"n": 3, "size": 1})
    worker_main._run(ticket, channel_in, io.BytesIO())
    assert not channel_in.closed  # its requests arrive there


def test_a_broken_plugin_hint_is_the_check_then_reset_hint(tmp_path):
    error = worker_main._broken("echo", make_ticket(tmp_path, runtime="default"), "ImportError")
    assert error.code == "PLUGIN_BROKEN"
    assert error.hint == "debox runtimes check default, then debox runtimes reset default"


def big_result(effects: tuple[Effect, ...] = ()) -> RuntimeResult:
    outcome = DispatchResult("R1", "echo.say", Status.SUCCESS, report={"text": "x" * 3000})
    return RuntimeResult(
        "T1",
        outcome.to_dict(),
        value_file="v.arrow",
        child_runs=({"run_id": "C1", "report": {"text": "y" * 500}},),
        effects=effects,
    )


def test_a_result_that_fits_is_sent_as_it_is():
    result = big_result()
    assert worker_main._encoded(result) == result.to_bytes()


def test_a_result_over_the_frame_limit_goes_back_failed_with_its_effects(monkeypatch):
    effects = (Effect("artifacts", "artifacts.register", {"type": "echo", "name": "r1"}),)
    monkeypatch.setattr(channel_module, "MAX_FRAME", 2000)
    payload = worker_main._encoded(big_result(effects))
    assert len(payload) <= 2000
    sent = RuntimeResult.from_bytes(payload)
    assert sent.ticket_id == "T1"
    (error,) = errors_of(sent)
    assert error["code"] == "FRAME_TOO_LARGE" and error["hint"]
    assert sent.outcome["run_id"] == "R1" and sent.outcome["operation"] == "echo.say"
    assert sent.outcome["report"] == {}  # the report, value and child runs are dropped
    assert sent.value_file is None and sent.child_runs == ()
    assert sent.effects == effects  # main still performs what the call asked of it


def test_effects_are_dropped_only_when_even_they_do_not_fit(monkeypatch):
    effects = (Effect("artifacts", "artifacts.register", {"name": "z" * 3000}),)
    monkeypatch.setattr(channel_module, "MAX_FRAME", 2000)
    payload = worker_main._encoded(big_result(effects))
    assert len(payload) <= 2000
    sent = RuntimeResult.from_bytes(payload)
    (error,) = errors_of(sent)
    assert error["code"] == "FRAME_TOO_LARGE"
    assert "1 effect" in error["message"]  # said, never silent
    assert sent.effects == () and sent.child_runs == ()


def test_self_test_output_survives_an_import_that_prints(tmp_path):
    # a stand-in for a plugin or driver that prints while it is imported
    code = (
        "import os, sys\n"
        "from debox.worker import __main__ as w\n"
        "real = w._check_plugin\n"
        "def noisy(name, failed):\n"
        "    print('noisy import', flush=True)\n"
        "    os.write(1, b'noisy fd 1\\n')\n"
        "    real(name, failed)\n"
        "w._check_plugin = noisy\n"
        "sys.exit(w.main(['--self-test']))\n"
    )
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("DEBOX_")}
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, env=env, cwd=tmp_path, timeout=TIMEOUT_S
    )
    printed = done.stderr.decode(errors="replace")
    assert done.returncode == 0, printed
    assert json.loads(done.stdout)["failed"] == {}
    assert "noisy import" in printed and "noisy fd 1" in printed


def test_self_test_prints_versions(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("DEBOX_")}
    done = subprocess.run(
        [sys.executable, "-m", "debox.worker", "--self-test"],
        capture_output=True,
        env=env,
        cwd=tmp_path,
        timeout=TIMEOUT_S,
    )
    assert done.returncode == 0, done.stderr.decode(errors="replace")
    report = json.loads(done.stdout)
    assert report["debox"] == debox_version()
    assert report["packages"]["debox-echo"] == version("debox-echo")
    assert report["packages"]["pyarrow"] == pa.__version__
    assert report["failed"] == {}


class _DuckdbFeature:
    """A plugin distribution whose feature needs duckdb (as dataset and pipeline will)."""

    metadata = {"Name": "debox-echo"}
    version = "0.1.0"
    requires = ["debox", "duckdb>=1.1,<3; extra == 'dataset'"]


def test_self_test_passes_a_runtime_with_duckdb(monkeypatch):
    # duckdb's wheel also ships adbc_driver_duckdb, which needs adbc_driver_manager: importing
    # every top-level name of the distribution failed a runtime that works
    real = [d for d in worker_main._debox_distributions() if d.metadata["Name"] == "debox"]
    monkeypatch.setattr(worker_main, "_debox_distributions", lambda: iter([*real, _DuckdbFeature]))

    class Out(io.BytesIO):
        def close(self) -> None:  # keep the bytes readable
            pass

    out = Out()
    assert worker_main._self_test(out) == 0
    report = json.loads(out.getvalue())
    assert report["failed"] == {}
    assert report["packages"]["duckdb"] == version("duckdb")


def test_import_name_is_the_one_matching_the_distribution(monkeypatch):
    monkeypatch.setattr(
        worker_main.metadata,
        "packages_distributions",
        lambda: {
            "duckdb": ["duckdb"],
            "adbc_driver_duckdb": ["duckdb"],
            "yaml": ["PyYAML"],
            "_yaml": ["PyYAML"],
            "google": ["protobuf"],
            "other": ["protobuf"],
        },
    )
    names = worker_main._import_names()
    assert names["duckdb"] == ["duckdb"]
    assert sorted(names["pyyaml"]) == ["_yaml", "yaml"]  # no match: all of them
    assert sorted(names["protobuf"]) == ["google", "other"]


# -- serve, --debug and stderr --------------------------------------------------------------

BOOM = '''
from dataclasses import dataclass

from debox.core.config import ModuleConfig
from debox.core.params import Params
from debox.dispatch import Handler, ModuleSpec, Outcome


@dataclass(frozen=True, kw_only=True)
class GoParams(Params):
    pass


class Go(Handler):
    """Fail with a bug whose message holds a secret."""

    name = "boom.go"
    module = "boom"
    params_cls = GoParams
    safety_tier = "S0"
    runs_in = "runtime"

    def on_handle(self, request):
        raise RuntimeError("password=TICKET-SECRET-9c4e")


MODULE = ModuleSpec("boom", ModuleConfig, (Go,))
'''


@pytest.mark.parametrize("debug", [False, True])
def test_debug_prints_where_a_bug_happened_and_never_its_message(tmp_path, debug):
    """A worker's environment has no DEBOX_* variable: main passes --debug when it runs
    with DEBOX_DEBUG=1, and the worker then prints the trace (file:line only)."""
    (tmp_path / "debox_boom").mkdir()
    (tmp_path / "debox_boom" / "__init__.py").write_text(BOOM, encoding="utf-8")
    w = Worker(tmp_path, ("-m", "debox.worker", *(["--debug"] if debug else [])))
    try:
        result = w.run(make_ticket(tmp_path, operation="boom.go", params={}, features=()))
        (e,) = errors_of(result)
        assert e["code"] == "UNEXPECTED_ERROR"
    finally:
        w.close()
    err = w.err_path.read_text(encoding="utf-8", errors="replace")
    assert ("debox: RuntimeError in boom.go" in err) is debug
    assert SECRET not in err and "password" not in err


def test_serve_answers_a_ticket_over_any_pair_of_streams(tmp_path):
    """`serve` is the worker loop without the process set-up, so a test can run the real
    worker code on a thread (the runtime executor's fake process does)."""
    ticket = make_ticket(tmp_path)
    to_worker = io.BytesIO()
    write_frame(to_worker, "ticket", ticket.to_bytes())
    to_worker.seek(0)

    class Kept(io.BytesIO):
        def close(self) -> None:  # the worker closes its end: keep the bytes readable
            self.flush()

    out = Kept()
    assert worker_main.serve(to_worker, out) == worker_main.EXIT_OK
    out.seek(0)
    channel = WorkerChannel(_Done(out))
    channel._ticket_id = ticket.ticket_id
    got = channel.receive()
    assert isinstance(got, RuntimeResult) and got.outcome["report"] == {"text": "hi"}


def test_serve_without_a_whole_ticket_says_why_and_exits_2(capsys):
    assert worker_main.serve(io.BytesIO(b"DBX"), io.BytesIO()) == worker_main.EXIT_NO_TICKET
    assert "NO_TICKET" in capsys.readouterr().err


class _Done:
    """A worker that has exited, its output `stdout`."""

    def __init__(self, stdout) -> None:
        self.stdin = None
        self.stdout = stdout

    def wait(self, timeout=None) -> int:
        return 0

    def poll(self) -> int:
        return 0

    def kill(self) -> None:
        pass
