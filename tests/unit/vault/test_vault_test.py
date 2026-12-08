"""`vault test`: the plugin that owns a profile's platform probes it (`<module>.probe`, a runtime
call planned like any profile call); its report comes back, never the secret, and its failure is
the probe's own error."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest
from tests.unit.vault.vault_helpers import SECRET, failed, ok, run_rows

import debox_echo
from debox.core.config import ConnectorConfig, ModuleConfig
from debox.core.errors import ErrorCategory
from debox.core.params import Params
from debox.dispatch import (
    Handler,
    HandlerError,
    ModuleSpec,
    Outcome,
    Request,
    connector_schema_handler,
)
from debox.testing import MemorySecrets, add_profile, inline_session


@dataclass(frozen=True, kw_only=True)
class FlakyConnector(ConnectorConfig):
    timeout: int = field(default=5, metadata={"help": "Seconds."})


@dataclass(frozen=True, kw_only=True)
class ProbeParams(Params):
    profile: str = field(metadata={"help": "Connection profile.", "complete": "profile"})


class FlakyProbe(Handler):
    """Fail to reach the profile's system (a probe that fails)."""

    name = "flaky.probe"
    module = "flaky"
    params_cls = ProbeParams
    safety_tier = "S0"
    runs_in = "runtime"

    def on_handle(self, request: Request) -> Outcome:
        raise HandlerError(
            ErrorCategory.EXTERNAL,
            "FLAKY_UNREACHABLE",
            "the flaky system did not answer",
            "Check that the flaky host is up.",
        )


# owns `flaky` and probes it (and fails); owns `mute` without a probe
FLAKY = ModuleSpec(
    "flaky",
    ModuleConfig,
    (FlakyProbe, connector_schema_handler("flaky")),
    connector_configs={"flaky": FlakyConnector},
)
MUTE = ModuleSpec(
    "mute",
    ModuleConfig,
    (connector_schema_handler("mute"),),
    connector_configs={"mute": FlakyConnector},
)


def session(environment: str | None = None, secrets: MemorySecrets | None = None):
    return inline_session(
        "t",
        modules=(debox_echo.MODULE, FLAKY, MUTE),
        environment=environment,
        secrets=secrets if secrets is not None else MemorySecrets(),
    )


@pytest.fixture
def s():
    with session() as s:
        yield s


def test_test_dispatches_probe_through_runtime(s):
    add_profile(s, "erp", "echo", secret=SECRET)
    res = s.dispatch("vault.test", name="erp")
    report = ok(res)
    assert {k: report[k] for k in ("name", "platform", "ok", "has_secret")} == {
        "name": "erp",
        "platform": "echo",
        "ok": True,
        "has_secret": True,  # the secret reached the runtime, from its ticket
    }
    rows = run_rows(s)
    # the probe ran as vault's child, planned like any profile call: resolve and secret asked
    for op in ("echo.probe", "vault.resolve", "vault.secret"):
        assert f'"{op}"' in rows
    assert SECRET not in res.to_json() + repr(res) + rows
    assert s.vault.test(name="erp")["ok"] is True  # the facade too


def test_a_profile_without_a_secret_probes_too(s):
    add_profile(s, "plain", "echo")
    assert ok(s.dispatch("vault.test", name="plain"))["has_secret"] is False


def test_a_probe_failure_is_the_probes_own_error(s):
    add_profile(s, "box", "flaky", secret=SECRET)
    res = s.dispatch("vault.test", name="box")
    e = failed(res, "FLAKY_UNREACHABLE")
    assert e.message == "the flaky system did not answer"
    assert e.hint.startswith("Check that the flaky host is up.")
    assert SECRET not in res.to_json()


def test_an_owner_without_a_probe_is_probe_missing(s):
    add_profile(s, "quiet", "mute")
    e = failed(s.dispatch("vault.test", name="quiet"), "PROBE_MISSING")
    assert e.message == "platform 'mute' comes from mute, which has no probe operation"
    assert e.hint.startswith("The mute plugin does not support `vault test` yet: check")


HUSH = ModuleSpec(  # owns `mute` too, without a probe
    "hush",
    ModuleConfig,
    (connector_schema_handler("hush"),),
    connector_configs={"mute": FlakyConnector},
)


def test_several_owners_without_a_probe_are_named_as_several():
    with inline_session("t", modules=(MUTE, HUSH), secrets=MemorySecrets()) as s:
        add_profile(s, "quiet", "mute")
        e = failed(s.dispatch("vault.test", name="quiet"), "PROBE_MISSING")
        assert e.message == (
            "platform 'mute' comes from mute and hush, none of which has a probe operation"
        )
        assert e.hint.startswith(
            "None of the plugins that provide it (mute and hush) supports `vault test` yet"
        )


def test_the_environment_rule_applies_when_the_probe_is_planned():
    secrets = MemorySecrets()
    with session(secrets=secrets) as admin:
        add_profile(admin, "erp", "echo", secret=SECRET, tag="prod")
    with session(secrets=secrets) as s:
        res = s.dispatch("vault.test", name="erp")
        e = failed(res, "PROFILE_WRONG_ENVIRONMENT")
        assert "--environment prod" in e.hint
        assert '"echo.probe"' in run_rows(s)  # the probe's planning refused it
    with session(environment="prod", secrets=secrets) as s:
        assert ok(s.dispatch("vault.test", name="erp"))["ok"] is True


def test_an_unknown_profile_has_a_close_name(s):
    add_profile(s, "erp", "echo")
    e = failed(s.dispatch("vault.test", name="epr"), "PROFILE_NOT_FOUND")
    assert "'erp'" in e.hint
