"""The planner with the real vault: a runtime call's profile field is resolved and its secret
answered while planning, under the environment rule, and the secret reaches only the runtime."""

from __future__ import annotations

import pytest
from tests.unit.vault.vault_helpers import SECRET, failed, ok, run_rows, session

from debox.dispatch import Planner
from debox.testing import MemorySecrets, add_profile


def test_planner_profile_with_real_vault_feature_and_answers():
    with session() as s:
        add_profile(
            s, "erp", "echo", secret=SECRET, settings={"host": "db1"}, connector={"retries": 2}
        )
        planner = Planner(s.dispatcher._context_for("echo"), run_id="R", temp_scope="tmp")
        handler = s.dispatcher.handler_for("echo.secret")
        plan = planner.plan(handler, handler.params_cls(profile="erp"))
        assert plan.features == ("echo", "echo[echo]")  # echo owns the `echo` platform
        answers = {a.call.operation: a for a in plan.answers}
        assert sorted(answers) == ["vault.resolve", "vault.secret"]
        resolved, secret = answers["vault.resolve"], answers["vault.secret"]
        assert (resolved.call.module, resolved.call.params) == ("echo", {"name": "erp"})
        assert resolved.report == {
            "platform": "echo",
            "settings": {"host": "db1"},
            "connector": {"retries": 2},
            "classification": "internal",
            "environment": None,
        }
        assert secret.report == {"secret": SECRET}  # the runtime's stand-in answers with it
        ticket = plan.ticket(operation="echo.secret", params={}, configs={}, value_in=None)
        for text in (repr(plan), str(plan), repr(ticket), str(ticket), repr(planner)):
            assert SECRET not in text

        # the whole call: the runtime gets the secret from its ticket, the report never
        res = s.dispatch("echo.secret", profile="erp")
        assert ok(res) == {"length": len(SECRET)}
        assert SECRET not in res.to_json() and SECRET not in repr(res)
        rows = run_rows(s)
        assert '"vault.resolve"' in rows and '"vault.secret"' in rows  # asked while planning
        assert SECRET not in rows


def test_a_profile_without_a_secret_is_planned_with_a_none_answer():
    with session() as s:
        add_profile(s, "plain", "echo")
        planner = Planner(s.dispatcher._context_for("echo"), run_id="R", temp_scope="tmp")
        handler = s.dispatcher.handler_for("echo.secret")
        plan = planner.plan(handler, handler.params_cls(profile="plain"))
        answers = {a.call.operation: a.report for a in plan.answers}
        assert answers["vault.secret"] == {"secret": None}


@pytest.mark.parametrize("environment", [None, "dev"])
def test_wrong_environment_refused_at_plan_time(environment, monkeypatch):
    started = []
    monkeypatch.setattr("debox.dispatch.inline.TicketRun", lambda *a, **k: started.append(a))
    secrets = MemorySecrets()
    with session(secrets=secrets) as admin:
        add_profile(admin, "erp", "echo", secret=SECRET, tag="prod")
    with session(environment=environment, secrets=secrets) as s:
        res = s.dispatch("echo.secret", profile="erp")
        e = failed(res, "PROFILE_WRONG_ENVIRONMENT")
        assert "--environment prod" in e.hint
        assert started == []  # refused while planning: no worker started
        assert SECRET not in res.to_json() and SECRET not in run_rows(s)


def test_right_environment_runs_the_call():
    secrets = MemorySecrets()
    with session(secrets=secrets) as admin:
        add_profile(admin, "erp", "echo", secret=SECRET, tag="prod")
    with session(environment="prod", secrets=secrets) as s:
        assert ok(s.dispatch("echo.secret", profile="erp")) == {"length": len(SECRET)}
