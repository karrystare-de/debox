from __future__ import annotations

import os
from pathlib import Path

import debox_echo
from debox.contracts import Status
from debox.dispatch import Dispatcher, FetchConfig, NullRunStore, Planner
from debox.testing import add_profile, inline_session

ROOT = Path(__file__).parents[3]  # the checkout: plugins/echo/tests/ is three levels down


def test_echo_plugin_registers():
    d = Dispatcher(None, {}, NullRunStore())
    d.register(debox_echo.MODULE)
    ops = {o.name: o for o in d.operations()}
    assert {"echo.say", "echo.ask_path", "echo.register", "echo.sneak", "echo.nested"} <= set(ops)
    assert "echo.env" in ops
    assert {"echo.fetch_one", "echo.fetch_many", "echo.fetch_all"} <= set(ops)
    assert all(o.runs_in == "runtime" for n, o in ops.items() if n != "echo.connector_schema")
    assert ops["echo.connector_schema"].runs_in == "main"  # the core handler, hidden
    assert ops["echo.say"].module == "echo"
    assert debox_echo.MODULE.config_cls is FetchConfig  # echo fetches rows (echo.fetch_*)
    assert debox_echo.MODULE.artifact_types == ("echo",)


def test_every_operation_has_a_whole_sentence_of_help():
    # the help is the docstring's first line: a summary over two lines is cut mid-sentence
    d = Dispatcher(None, {}, NullRunStore())
    d.register(debox_echo.MODULE)
    cut = [o.name for o in d.operations() if not o.help.endswith(".")]
    assert cut == []


def test_echo_owns_an_internal_platform_checked_by_the_core_schema_operation():
    """A profile's platform needs an owner: echo's `echo` platform gives tests a real one."""
    assert set(debox_echo.MODULE.connector_configs) == {"echo"}
    with inline_session(modules=(debox_echo.MODULE,)) as s:
        res = s.dispatch("echo.connector_schema", platform="echo", values={"retries": 2})
        assert res.status is Status.SUCCESS, res.errors
        assert [f["name"] for f in res.report["fields"]] == ["greeting", "retries"]
        bad = s.dispatch("echo.connector_schema", platform="echo", values={"greting": "x"})
        (e,) = bad.errors
        assert e.code == "INVALID_CONFIG" and "Did you mean `greeting`?" in e.hint


def test_echo_runs_through_the_ticket_path():
    with inline_session(modules=(debox_echo.MODULE,)) as s:
        assert s.echo.say(text="hi")["text"] == "hi"
        assert s.echo.nested(text="yo")["said"] == "yo"
        assert s.echo.register(name="r1")["deferred"] is True


def test_a_cursor_source_that_registers_defers_it_to_its_close():
    """`register` makes the source register an artifact when it opens: the plan defers that
    write, so it is applied once, when the cursor closes."""
    with inline_session(modules=(debox_echo.MODULE,)) as s:
        cur = s.echo.fetch_many(n=6, size=2, register="early")
        cur.fetch_many()
        assert list(s.artifacts.find(type="echo")) == []  # deferred until it closes
        cur.close()
        assert [a["name"] for a in s.artifacts.find(type="echo")] == ["early"]


def test_plugin_tests_get_a_temporary_home(tmp_path):
    # The root conftest.py gives plugin tests the same isolation as tests/.
    assert Path(os.environ["DEBOX_HOME"]).is_relative_to(tmp_path)
    assert "DEBOX_TENANT" not in os.environ


def test_say_shout_prints_to_stdout(capfd):
    with inline_session(modules=(debox_echo.MODULE,)) as s:
        assert s.echo.say(text="hi", shout=True)["text"] == "HI"
        assert s.echo.say(text="hi")["text"] == "hi"
        assert s.echo.nested(text="yo")["said"] == "yo"  # its child says it plainly
    out = capfd.readouterr().out
    assert "echo: HI" in out and "echo (fd 1): HI" in out


def test_env_reports_variable_names_never_values():
    with inline_session(modules=(debox_echo.MODULE,)) as s:
        names = s.echo.env()["names"]
    assert names == sorted(names) and "DEBOX_HOME" in names
    assert os.environ["DEBOX_HOME"] not in str(names)


def test_token_reports_its_length_and_no_run_keeps_the_token():
    """echo.token takes a secret param: it travels in the ticket, and the run history keeps
    it redacted (the end-to-end test looks for it on disk after a real runtime call)."""
    marker = "ECHO-T0KEN-MARKER-7"
    with inline_session(modules=(debox_echo.MODULE,)) as s:
        assert s.echo.token(token=marker) == {"length": len(marker)}
        (run,) = [r for r in s.runs.list(all=True) if r["operation"] == "echo.token"]
        shown = s.runs.show(run_id=run["run_id"])
    assert marker not in repr(shown) and marker not in repr(run)
    home = Path(os.environ["DEBOX_HOME"])
    assert not [p for p in home.rglob("*") if p.is_file() and marker.encode() in p.read_bytes()]


PROFILE_MARKER = "ECHO-PR0FILE-MARKER-8"


def _runs(s) -> str:
    return repr([s.runs.show(run_id=r["run_id"]) for r in s.runs.list(all=True)])


def test_probe_reports_the_platform_and_whether_a_secret_came_never_the_secret():
    """echo.probe is the plugin side of `vault test`: it plans the profile, reads the vault's
    answers in the runtime and says whether a secret came, never the secret."""
    with inline_session(modules=(debox_echo.MODULE,)) as s:
        add_profile(s, "erp", "echo", secret=PROFILE_MARKER)
        add_profile(s, "plain", "echo")
        res = s.dispatch("echo.probe", profile="erp")
        assert res.status is Status.SUCCESS, res.errors
        assert {k: res.report[k] for k in ("platform", "ok", "has_secret")} == {
            "platform": "echo",
            "ok": True,
            "has_secret": True,
        }
        assert s.echo.probe(profile="plain")["has_secret"] is False
        assert PROFILE_MARKER not in res.to_json() + repr(res) + _runs(s)


def test_secret_on_a_profile_without_one_says_how_to_give_it():
    with inline_session(modules=(debox_echo.MODULE,)) as s:
        add_profile(s, "plain", "echo")
        res = s.dispatch("echo.secret", profile="plain")
        assert res.status is Status.FAILED
        (e,) = res.errors
        assert e.code == "NO_SECRET" and "debox vault edit plain --secret -" in e.hint


def test_an_echo_profile_asks_for_the_echo_extra_and_storage_knows_it():
    """Planning a call with an echo-platform profile adds the feature `echo[echo]` (one extra
    per engine, named after its platform): echo declares it, empty, so a runtime installs it."""
    from debox.storage.envdef import features_of

    with inline_session(modules=(debox_echo.MODULE,)) as s:
        add_profile(s, "erp", "echo")
        planner = Planner(s.dispatcher._context_for("echo"), run_id="R", temp_scope="tmp")
        handler = s.dispatcher.handler_for("echo.probe")
        plan = planner.plan(handler, handler.params_cls(profile="erp"))
    assert plan.features == ("echo", "echo[echo]")
    feature = features_of(ROOT, plan.features)["echo"]
    assert feature.extras == ("echo",) and feature.requirement == "debox-echo[run,echo]"
