"""Connection settings for the standalone Oracle tools.

Passwords never come from command-line flags, because flags end up in shell
history and process listings. They are read from an environment variable or
prompted for on a terminal, and are kept out of ``repr`` and every output.
"""

from __future__ import annotations

import getpass
import os
import re
import sys
from dataclasses import dataclass, field

from debox.contracts import Target

DEFAULT_PORT = 1521
DEFAULT_PASSWORD_ENV = "DEBOX_ORACLE_PASSWORD"
DSN_ENV = "DEBOX_ORACLE_DSN"
USER_ENV = "DEBOX_ORACLE_USER"

# Easy Connect: [tcp[s]://]host[:port][/service][?params]
_EASY_CONNECT = re.compile(
    r"^(?:(?P<protocol>tcps?)://)?"
    r"(?P<host>\[[^\]]+\]|[^:/?\s()]+)"
    r"(?::(?P<port>\d+))?"
    r"(?:/(?P<service>[^?:\s]+))?"
    r"(?:[:?].*)?$",
    re.IGNORECASE,
)


class SettingsError(ValueError):
    """The supplied connection settings are invalid or incomplete."""


@dataclass(frozen=True)
class Endpoint:
    """Network endpoint parsed from an Easy Connect string."""

    host: str
    port: int
    service_name: str | None
    protocol: str  # "tcp" or "tcps"


@dataclass(frozen=True)
class OracleSettings:
    dsn: str
    user: str
    password: str = field(repr=False)
    connect_timeout: float = 10.0
    profile: str | None = None

    @property
    def endpoint(self) -> Endpoint | None:
        """The endpoint for network probes, or None for TNS aliases and descriptors."""
        return parse_endpoint(self.dsn)

    def connect_params(self) -> dict:
        return {
            "user": self.user,
            "password": self.password,
            "dsn": self.dsn,
            "tcp_connect_timeout": self.connect_timeout,
        }

    def result_target(self) -> Target:
        """The execution result's target: profile, service and user schema."""
        endpoint = self.endpoint
        return Target(
            platform="oracle",
            profile=self.profile,
            catalog=endpoint.service_name if endpoint else None,
            schema=self.user.upper(),
            user=self.user,
        )

    def target(self) -> dict:
        """Description of the target that is safe to persist.

        It never holds the password or the raw connection string: an Easy Connect
        string becomes host, port and service, a TNS alias is kept by name, and a
        full descriptor is recorded only as ``descriptor``.
        """
        endpoint = self.endpoint
        target = {"platform": "oracle", "profile": self.profile, "user": self.user}
        if endpoint is None:
            dsn = self.dsn.strip()
            is_alias = re.fullmatch(r"[A-Za-z][\w.$#-]*", dsn) is not None
            target["dsn_form"] = "tns_alias" if is_alias else "descriptor"
            if is_alias:
                target["tns_alias"] = dsn
        else:
            target.update(
                host=endpoint.host,
                port=endpoint.port,
                service_name=endpoint.service_name,
                protocol=endpoint.protocol,
            )
        return {k: v for k, v in target.items() if v is not None}


def parse_endpoint(dsn: str) -> Endpoint | None:
    dsn = dsn.strip()
    if not dsn or dsn.startswith("(") or "@" in dsn:
        return None
    match = _EASY_CONNECT.match(dsn)
    if not match:
        return None
    host = match["host"].strip("[]")
    # A bare word without port or service is most likely a tnsnames alias.
    if match["port"] is None and match["service"] is None and match["protocol"] is None:
        return None
    return Endpoint(
        host=host,
        port=int(match["port"] or DEFAULT_PORT),
        service_name=match["service"],
        protocol=(match["protocol"] or "tcp").lower(),
    )


def resolve_settings(
    *,
    dsn: str | None = None,
    host: str | None = None,
    port: int | None = None,
    service_name: str | None = None,
    user: str | None = None,
    password_env: str = DEFAULT_PASSWORD_ENV,
    prompt: bool = True,
    connect_timeout: float = 10.0,
    profile: str | None = None,
    environ: dict | None = None,
    password: str | None = None,
) -> OracleSettings:
    """Build settings from flags, then environment variables, then a prompt.

    ``password`` (from the vault's keyring) takes the place of the env var and prompt.
    """
    env = os.environ if environ is None else environ

    if dsn and host:
        raise SettingsError("Use either --dsn or --host/--port/--service, not both.")
    if host:
        if not service_name:
            raise SettingsError("--service is required with --host.")
        dsn = f"{host}:{port or DEFAULT_PORT}/{service_name}"
    dsn = dsn or env.get(DSN_ENV)
    if not dsn:
        raise SettingsError(f"No database given. Pass --dsn or --host/--service, or set {DSN_ENV}.")

    user = user or env.get(USER_ENV)
    if not user:
        raise SettingsError(f"No user given. Pass --user or set {USER_ENV}.")

    if password is None:
        password = env.get(password_env)
    if password is None:
        if prompt and sys.stdin.isatty():
            password = getpass.getpass(f"Password for {user}: ")
        else:
            raise SettingsError(
                f"No password available. Set {password_env} or run from a terminal to be prompted."
            )

    if connect_timeout <= 0:
        raise SettingsError("--timeout must be positive.")

    return OracleSettings(
        dsn=dsn,
        user=user,
        password=password,
        connect_timeout=connect_timeout,
        profile=profile,
    )
