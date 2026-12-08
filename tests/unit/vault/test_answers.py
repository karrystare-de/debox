"""The answers the planner and storage rely on: `vault.resolve`, `vault.secret`,
`vault.secret_env`; child-only, and each under the environment rule."""

from __future__ import annotations

import pytest
from tests.unit.vault.vault_helpers import SECRET, ask, failed, ok, run_rows, session

from debox.core.errors import DeboxError
from debox.testing import MemorySecrets, add_profile, inline_session


@pytest.mark.parametrize(
    ("op", "args"),
    [
        ("vault.resolve", {"name": "erp"}),
        ("vault.secret", {"name": "erp"}),
        ("vault.secret_env", {"names": {"ERP": "erp"}}),
    ],
)
def test_resolve_child_only(op, args):
    with session() as s:
        add_profile(s, "erp", "echo", secret=SECRET)
        e = failed(s.dispatch(op, **args), "CHILD_ONLY")
        assert SECRET not in f"{e.message} {e.hint}"
        assert ok(ask(s, op, **args))  # a module may ask
        assert op not in {o.name for o in s.operations()}  # hidden: not in help or the CLI


def test_resolve_and_secret_answer_shapes():
    with session() as s:
        add_profile(
            s, "erp", "echo", secret=SECRET, settings={"host": "db1"}, connector={"retries": 3}
        )
        add_profile(s, "plain", "echo")
        assert ok(ask(s, "vault.resolve", name="erp")) == {
            "platform": "echo",
            "settings": {"host": "db1"},
            "connector": {"retries": 3},
            "classification": "internal",
            "environment": None,
        }
        assert ok(ask(s, "vault.secret", name="erp")) == {"secret": SECRET}
        assert ok(ask(s, "vault.secret", name="plain")) == {"secret": None}  # never had one
        failed(ask(s, "vault.secret", name="nope"), "PROFILE_NOT_FOUND")
        assert SECRET not in run_rows(s)


def test_secret_unavailable_when_the_store_lost_it():
    secrets = MemorySecrets()
    with session(secrets=secrets) as s:
        add_profile(s, "erp", "echo", secret=SECRET)
        secrets.entries.clear()  # e.g. removed with the keyring's own tool
        for res in (
            ask(s, "vault.secret", name="erp"),
            ask(s, "vault.secret_env", names={"ERP": "erp"}),
        ):
            e = failed(res, "SECRET_UNAVAILABLE")
            assert e.hint.startswith("Set it again: debox vault edit erp --secret -")


def test_secret_env_gives_names_in_the_report_and_values_in_the_value():
    with session() as s:
        add_profile(
            s, "fx", "echo", secret=SECRET, settings={"host": "db1", "port": 5, "ssl": False}
        )
        add_profile(s, "plain", "echo", settings={"service_name": "x"})
        res = ask(s, "vault.secret_env", names={"FX": "fx", "PLAIN": "plain"})
        assert ok(res) == {
            "names": ["FX_HOST", "FX_PORT", "FX_SECRET", "FX_SSL", "PLAIN_SERVICE_NAME"]
        }
        assert res.value == {
            "FX_HOST": "db1",
            "FX_PORT": "5",
            "FX_SECRET": SECRET,
            "FX_SSL": "false",
            "PLAIN_SERVICE_NAME": "x",  # and no PLAIN_SECRET: that profile has none
        }
        assert SECRET not in run_rows(s)


def test_secret_env_refuses_a_variable_two_profiles_would_give():
    with session() as s:
        add_profile(s, "fx", "echo", settings={"x_secret": "VAL-ONE"})
        add_profile(s, "wh", "echo", secret=SECRET)
        res = ask(s, "vault.secret_env", names={"API": "fx", "API_X": "wh"})
        e = failed(res, "SECRET_ENV_CLASH")
        assert "API_X_SECRET" in e.message and "'fx'" in e.message and "'wh'" in e.message
        assert "prefix" in e.hint
        text = res.to_json() + repr(res)
        assert SECRET not in text and "VAL-ONE" not in text
        assert SECRET not in run_rows(s)


def test_setting_names_that_differ_only_in_case_are_refused():
    with session() as s:
        res = s.dispatch(
            "vault.add", name="x", platform="echo", settings={"host": "a", "HOST": "b"}
        )
        e = failed(res, "SETTING_NAME_CLASH")
        assert "HOST" in e.message and "host" in e.message and "<PREFIX>_HOST" in e.hint
        add_profile(s, "erp", "echo", settings={"host": "a"})
        e = failed(
            s.dispatch("vault.edit", name="erp", settings={"Host": "b"}), "SETTING_NAME_CLASH"
        )
        assert "--settings OLD=null" in e.hint
        ok(s.dispatch("vault.edit", name="erp", settings={"Host": "b", "host": None}))  # a rename


# the session's environment (columns) against the profile's tag (rows): resolves, or refused
MATRIX = [
    (None, None, True),
    (None, "prod", False),
    ("dev", None, True),
    ("dev", "dev", True),
    ("dev", "prod", False),
    ("prod", "prod", True),
]


@pytest.mark.parametrize(("environment", "tag", "resolves"), MATRIX)
def test_environment_resolution_matrix(environment, tag, resolves):
    secrets = MemorySecrets()
    with session(secrets=secrets) as admin:
        add_profile(admin, "erp", "echo", secret=SECRET, tag=tag)
    with session(environment=environment, secrets=secrets) as s:
        assert s.context.environment == environment
        results = [
            ask(s, "vault.resolve", name="erp"),
            ask(s, "vault.secret", name="erp"),
            ask(s, "vault.secret_env", names={"ERP": "erp"}),
        ]
        for res in results:
            if resolves:
                ok(res)
                continue
            e = failed(res, "PROFILE_WRONG_ENVIRONMENT")
            assert f"--environment {tag}" in e.hint
            assert repr(tag) in e.message
            assert ("has none" in e.message) is (environment is None)
        assert ok(s.dispatch("vault.show", name="erp"))["environment"] == tag  # people see it


def test_inline_session_checks_its_environment_by_the_name_rule():
    with pytest.raises(DeboxError) as refused:
        inline_session(environment="Prod!")
    assert refused.value.code == "INVALID_NAME" and "try 'prod'" in refused.value.hint
