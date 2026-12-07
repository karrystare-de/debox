"""The runtime executor (Task 15b): a runtime call runs in a worker process in a runtime.

Storage is the fake one with the real temp-scope operations and a fake `env_spawn`
(`executor_helpers`): the real worker loop (`serve`) on a thread over OS pipes, or a worker
that misbehaves on purpose. One test starts the real `python -m debox.worker` (this
interpreter, with the echo plugin) instead. Cursors are in `test_cursors`."""

from __future__ import annotations

import dataclasses
import gc
import os
import threading
from pathlib import Path

import pytest
from tests.unit.runtimes.executor_helpers import (  # noqa: F401 (pytest fixtures)
    OWN_KEYS,
    ROWS,
    after,
    exec_d_fixture,
    executor_storage,
    make_exec_d_fixture,
    shown,
    spawns_fixture,
    temps,
)
from tests.unit.runtimes.runtimes_helpers import (  # noqa: F401 (pytest fixtures)
    checkout_fixture,
    err,
    ok,
    storage_fixture,
)

import debox_echo
from debox.api import Item, Rows, wrap
from debox.api.rows import text_table
from debox.artifacts import MODULE as ARTIFACTS
from debox.cli.render import plain, render
from debox.core.config import ModuleConfig
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.tenant import debox_home, resolve_tenant
from debox.runs import MODULE as RUNS
from debox.runtime import Dispatcher, InlineExecutor, ModuleSpec, Outcome
from debox.runtime import channel as channel_module
from debox.runtimes import executor as executor_module
from debox.runtimes.executor import installed_text
from debox.storage import procs
from debox.tenants import service
from debox_echo import handlers as echo_handlers

# -- a call through the worker --------------------------------------------------------------


def test_a_call_runs_in_a_worker_in_the_runtime_and_says_where(d, spawns, storage):
    res = d.dispatch("echo.say", text="hi")
    report = ok(res)
    assert report["text"] == "hi"
    assert (report["runtime"], report["installed"]) == ("default", "echo")  # its first use
    assert len(report["ticket_id"]) == 26
    assert spawns.argv == [["-m", "debox.worker"]]
    (proc,) = spawns.started
    assert proc.gone
    after(d)
    again = ok(d.dispatch("echo.say", text="again"))
    assert (again["runtime"], again["installed"]) == ("default", "")  # nothing new to install
    assert again["ticket_id"] != report["ticket_id"]
    assert [op for op, _, _ in storage.calls].count("storage.env_spawn") == 2


def test_history_has_runtime_and_ticket_id_not_ticket(d):
    res = d.dispatch("echo.say", text="hi")
    report = ok(res)
    run = shown(d, res.run_id)
    assert run["status"] == "success"
    assert run["result"]["summary"] == {
        "runtime": "default",
        "installed": "echo",
        "ticket_id": report["ticket_id"],
    }
    catalogs = Path(d.tenant.root) / "catalogs"
    stored = b"".join(p.read_bytes() for p in catalogs.glob("runs.sqlite*"))
    for ticket_field in (b"plugin_versions", b"debox_version", b"planned_at"):
        assert ticket_field not in stored  # nothing of the ticket itself


def test_crashed_worker_runtime_crashed_hint(d, spawns, capsys):
    spawns.mode = "crash"
    res = d.dispatch("echo.say", text="hi")
    e = err(res, "RUNTIME_CRASHED")
    assert "exited with code 3" in e.message
    assert e.hint == (  # where the worker's words went, then how to fix the runtime
        "What the worker printed is above, on stderr (in a notebook, in the cell's output). "
        "Then run: debox runtimes check default, then debox runtimes reset default"
    )
    assert "worker: something broke" in capsys.readouterr().err  # ...and they did
    assert res.report["runtime"] == "default" and res.report["ticket_id"]
    assert shown(d, res.run_id)["status"] == "failed"
    (proc,) = spawns.started
    assert proc.gone
    after(d)


def test_ctrl_c_kills_worker_and_cancels_run(d, spawns):
    spawns.mode = "ctrl-c"
    with pytest.raises(KeyboardInterrupt):
        d.dispatch("echo.say", text="hi")
    (proc,) = spawns.started
    assert proc.killed.is_set() and proc.gone
    runs = d.dispatch("runs.recent", limit=5, top_level=True).raise_for_error().report["runs"]
    (run,) = [r for r in runs if r["operation"] == "echo.say"]
    assert run["status"] == "cancelled"
    after(d)


def test_a_report_with_one_list_of_records_keeps_its_shape(d, spawns, capsys):
    """Where it ran does not turn a listing into an Item, nor a table into `key:` lines."""
    spawns.mode = "rows"
    res = d.dispatch("echo.say", text="hi")
    rows = wrap(res)
    assert isinstance(rows, Rows) and list(rows) == ROWS
    assert rows.result.report["runtime"] == "default"  # still there, for whoever asks
    assert plain(res.report, res.executor_keys) == text_table(ROWS)
    assert render(res, as_json=False, fields=[]) == 0
    assert capsys.readouterr().out.splitlines() == text_table(ROWS).splitlines()  # the CLI's
    spawns.mode = "serve"
    said = d.dispatch("echo.say", text="hi")  # a report that is not one list stays an Item
    assert isinstance(wrap(said), Item)
    assert "runtime: default" in plain(said.report, said.executor_keys)


def inline_dispatcher(storage, spawns) -> Dispatcher:
    """A dispatcher for tenant acme whose runtime calls run inline (no worker)."""
    if not (debox_home() / "tenants" / "acme").exists():
        service.create(debox_home(), "acme")
    tenant = resolve_tenant(debox_home(), "acme")
    disp = Dispatcher(tenant, {}, RUNS.run_store(tenant))
    inline = ModuleSpec(
        "runtimes",
        ModuleConfig,
        (),
        executor=lambda ctx: InlineExecutor(ctx, (debox_echo.MODULE,)),
    )
    for spec in (executor_storage(storage, spawns), inline, ARTIFACTS, RUNS, debox_echo.MODULE):
        disp.register(spec)
    return disp


@pytest.mark.parametrize(
    ("report", "shape"),
    [({"runtime": ROWS}, Rows), ({"runtime": "theirs", "items": ROWS}, Item)],
)
def test_a_handlers_own_runtime_key_gives_one_shape_inline_and_in_a_runtime(
    d, storage, spawns, monkeypatch, report, shape
):
    """The shape comes from what the handler reported, whatever its keys are called: only
    the keys the executor added are left out of it."""
    monkeypatch.setattr(
        echo_handlers.Say, "on_handle", lambda self, request: Outcome(report=dict(report))
    )
    in_runtime = d.dispatch("echo.say", text="hi")
    assert ok(in_runtime)["runtime"] == report["runtime"]  # the handler's own value stays
    inline = inline_dispatcher(storage, spawns)
    try:
        ran_inline = inline.dispatch("echo.say", text="hi")
    finally:
        inline.close()
    assert ok(ran_inline) == report
    for res in (in_runtime, ran_inline):
        assert type(wrap(res)) is shape, res.report
    assert plain(in_runtime.report, in_runtime.executor_keys).startswith(
        plain(ran_inline.report, ran_inline.executor_keys)
    )


def test_the_handlers_own_keys_are_never_overwritten(d, spawns):
    spawns.mode = "own-keys"
    res = d.dispatch("echo.say", text="hi")
    assert ok(res) == OWN_KEYS  # the handler's own runtime, installed and ticket_id
    summary = shown(d, res.run_id)["result"]["summary"]
    assert (summary["runtime"], summary["installed"]) == ("default", "echo")  # where it ran
    assert len(summary["ticket_id"]) == 26
    after(d)


def test_a_long_install_list_stays_in_history(d, monkeypatch):
    names = tuple(f"feature-{i:02d}" for i in range(40))
    ensure = executor_module.ensure_runtime

    def installing_many(*args, **kwargs):
        return dataclasses.replace(ensure(*args, **kwargs), installed=names)

    monkeypatch.setattr(executor_module, "ensure_runtime", installing_many)
    res = d.dispatch("echo.say", text="hi")
    installed = ok(res)["installed"]
    assert installed.startswith("feature-00, feature-01, ")
    assert installed.endswith(" more") and len(installed) <= 200
    kept = installed.removesuffix(" more").rsplit(" and ", 1)
    assert len(kept[0].split(", ")) + int(kept[1]) == 40  # every name, shown or counted
    assert shown(d, res.run_id)["result"]["summary"]["installed"] == installed
    after(d)


def test_installed_text_fits_what_history_keeps():
    assert installed_text(()) == ""
    assert installed_text(("echo", "db")) == "echo, db"
    assert installed_text(("a" * 30, "b" * 30, "c" * 30), limit=70) == f"{'a' * 30} and 2 more"
    assert installed_text(("a" * 30, "b"), limit=10) == "2 features"  # not even one name fits
    assert installed_text(("a" * 30,), limit=10) == "1 feature"


# -- the value and the effects ----------------------------------------------------------------


def test_the_value_holds_its_temp_scope_until_it_is_released(d):
    res = d.dispatch("echo.fetch_all", n=4)
    assert ok(res)["runtime"] == "default"
    table = res.value
    assert table.column("id").to_pylist() == [0, 1, 2, 3]
    assert len(temps(d)) == 1  # the table is memory-mapped from its file there
    del res, table
    gc.collect()
    assert temps(d) == []


def test_effects_the_worker_asked_for_are_applied_in_main(d):
    ok(d.dispatch("echo.register", name="made-in-a-runtime"))
    found = ok(d.dispatch("artifacts.find", type="echo"))
    assert [a["name"] for a in found["artifacts"]] == ["made-in-a-runtime"]


def test_a_value_outside_the_temp_scope_fails_the_call_after_its_effects(d, spawns, monkeypatch):
    """The call fails, but what was applied is still reported: its effects and files."""

    def plan(cls, params, planner):  # echo.register, writing a file too
        planner.defer("artifacts.register", type="echo", name=params.name)
        planner.defer("storage.write_file", path_under="in", scope="raw", path="in")

    monkeypatch.setattr(echo_handlers.Register, "plan", classmethod(plan))
    spawns.mode = "outside"
    res = d.dispatch("echo.register", name="kept")
    err(res, "VALUE_NOT_IN_TEMP")
    assert [e["name"] for e in res.report["effects"] if "name" in e] == ["kept"]
    assert [(f["to_dir"], f["to_name"]) for f in res.report["files"]] == [("in", "a.csv")]
    assert res.artifacts and res.report["runtime"] == "default"
    found = ok(d.dispatch("artifacts.find", type="echo"))
    assert [a["name"] for a in found["artifacts"]] == ["kept"]
    (proc,) = spawns.started
    assert proc.gone
    after(d)


# -- one result per ticket, and nothing left running ------------------------------------------


@pytest.mark.parametrize(
    ("mode", "code"),
    [("batch", "TICKET_MISMATCH"), ("garbage", "CHANNEL_CORRUPT")],
)
def test_a_worker_that_breaks_the_channel_is_killed_and_reaped(d, spawns, mode, code):
    spawns.mode = mode
    res = d.dispatch("echo.say", text="hi")
    err(res, code)
    (proc,) = spawns.started
    assert proc.killed.is_set() and proc.gone
    after(d)


def test_a_worker_that_lingers_after_its_result_is_stopped_and_its_result_applied(
    d, spawns, monkeypatch
):
    monkeypatch.setattr(channel_module, "EXIT_WAIT_S", 0.2)
    spawns.mode = "linger"
    res = d.dispatch("echo.say", text="hi")
    assert ok(res)["text"] == "hi"
    (warning,) = [w for w in res.warnings if w.code == "WORKER_NOT_EXITED"]
    assert "applied" in warning.hint and "debox runtimes check default" in warning.hint
    (proc,) = spawns.started
    assert proc.killed.is_set() and proc.gone
    after(d)


def test_a_stdout_held_open_after_the_worker_exits_never_hangs_main(d, spawns, monkeypatch):
    """Main's drain still reads that stdout: main leaves it open rather than wait on it."""
    monkeypatch.setattr(channel_module, "EXIT_WAIT_S", 0.2)
    spawns.mode = "held"
    box: dict = {}
    call = threading.Thread(target=lambda: box.update(res=d.dispatch("echo.say", text="hi")))
    call.start()
    try:
        call.join(20)
        assert not call.is_alive(), "main waited on a stdout its drain still reads"
    finally:
        (proc,) = spawns.started
        os.close(proc.held_fd)  # what held the pipe lets go: the drain ends
        call.join(20)
    assert ok(box["res"])["text"] == "hi"
    assert "WORKER_NOT_EXITED" in [w.code for w in box["res"].warnings]
    assert proc.stdin.closed and proc.stderr.closed
    proc.stdout.close()  # left open by main while its drain read it
    after(d)


NO_TEMP = DeboxError(
    ErrorCategory.RESOURCE, "DISK_FULL", "no room for a temp scope", "Free some disk space."
)


def test_a_temp_scope_storage_cannot_make_is_storages_hinted_error(d, storage, spawns):
    storage.fail["storage.temp_create"] = NO_TEMP
    res = d.dispatch("echo.say", text="hi")
    e = err(res, "DISK_FULL")
    assert e.hint.startswith("Free some disk space.")
    assert spawns.started == [] and temps(d) == []
    after(d)


def test_the_inline_executor_gives_the_same_error(storage, spawns):
    storage.fail["storage.temp_create"] = NO_TEMP
    if not (debox_home() / "tenants" / "acme").exists():
        service.create(debox_home(), "acme")
    tenant = resolve_tenant(debox_home(), "acme")
    disp = Dispatcher(tenant, {}, RUNS.run_store(tenant))
    inline = ModuleSpec(
        "runtimes",
        ModuleConfig,
        (),
        executor=lambda ctx: InlineExecutor(ctx, (debox_echo.MODULE,)),
    )
    for spec in (executor_storage(storage, spawns), inline, RUNS, debox_echo.MODULE):
        disp.register(spec)
    try:
        e = err(disp.dispatch("echo.say", text="hi"), "DISK_FULL")
        assert e.hint.startswith("Free some disk space.")
    finally:
        disp.close()


def test_a_runtime_whose_python_does_not_start_releases_everything(d, storage):
    storage.fail["storage.env_spawn"] = DeboxError(
        ErrorCategory.EXTERNAL, "SPAWN_FAILED", "it did not start", "debox runtimes reset dev"
    )
    res = d.dispatch("echo.say", text="hi")
    err(res, "SPAWN_FAILED")
    assert res.report["runtime"] == "default"
    after(d)


# -- what is not here yet, and the debug switch -----------------------------------------------


def test_a_cursor_call_is_refused_until_cursors_run_in_runtimes(d, storage):
    res = d.dispatch("echo.fetch_many", n=4, size=2)
    e = err(res, "CURSOR_NOT_READY")
    assert "echo.fetch_all" in e.hint
    assert storage.calls == [] and temps(d) == []  # nothing made, no runtime touched


def test_debug_reaches_the_worker_as_a_flag(d, spawns, monkeypatch):
    monkeypatch.setenv("DEBOX_DEBUG", "1")
    ok(d.dispatch("echo.say", text="hi"))
    assert spawns.argv == [["-m", "debox.worker", "--debug"]]


# -- the real worker --------------------------------------------------------------------------


def test_a_real_worker_runs_echo_and_its_stderr_reaches_main(d, spawns, capsys):
    """This interpreter with the echo plugin stands in for a runtime's Python: what the
    plugin prints (print() and file descriptor 1) reaches main's stderr, never the channel."""
    spawns.mode = "real"
    res = d.dispatch("echo.say", text="héllo", shout=True)
    assert ok(res)["text"] == "HÉLLO"
    err_text = capsys.readouterr().err
    assert "echo: HÉLLO" in err_text and "echo (fd 1): HÉLLO" in err_text
    (proc,) = spawns.started
    assert isinstance(proc, procs.RuntimeProcess) and proc.poll() == 0
    after(d)
