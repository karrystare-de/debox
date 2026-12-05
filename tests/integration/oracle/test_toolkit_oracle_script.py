"""The instant-toolkit Oracle script against the disposable database."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

# Throwaway passwords from connections/oracle/fixture/setup.sql (see conftest.ACCOUNTS).
ACCOUNTS = {
    "reader": ("DEBOX_READER", "debox_reader_pw"),
    "minimal": ("DEBOX_MINIMAL", "debox_minimal_pw"),
}
SCRIPT = Path(__file__).parents[3] / "toolkit" / "tools" / "oracle" / "oracle.py"


def _run(dsn: str, user: str, password: str, tmp_path: Path) -> subprocess.CompletedProcess:
    empty_env = tmp_path / "empty.env"
    empty_env.write_text("")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ORACLE_", "SHOW_"))} | {
        "ORACLE_USER": user,
        "ORACLE_PASSWORD": password,
        "ORACLE_DSN": dsn,
    }
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--all", "--json", "--env", str(empty_env)],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_reader_account_passes_with_permissions(oracle_fixture, tmp_path):
    user, password = ACCOUNTS["reader"]
    out = _run(oracle_fixture, user, password, tmp_path)
    assert out.returncode == 0, out.stderr
    data = json.loads(out.stdout)
    assert all(step["status"] == "ok" for step in data["steps"])
    assert data["permissions"]


def test_minimal_account_marks_hidden_views(oracle_fixture, tmp_path):
    user, password = ACCOUNTS["minimal"]
    out = _run(oracle_fixture, user, password, tmp_path)
    assert out.returncode == 0, out.stderr
    data = json.loads(out.stdout)
    statuses = {item["status"] for item in data["info"] + data["permissions"]}
    assert statuses <= {"ok", "not visible"}


def test_wrong_password_exit_3_and_never_echoed(oracle_fixture, tmp_path):
    user, _ = ACCOUNTS["reader"]
    out = _run(oracle_fixture, user, "Wrong-Pw#123", tmp_path)
    assert out.returncode == 3
    assert "ORA-01017" in out.stderr
    assert "Wrong-Pw#123" not in out.stdout + out.stderr
