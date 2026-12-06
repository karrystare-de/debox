from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).parents[3]
_spec = importlib.util.spec_from_file_location("architecture", ROOT / "scripts" / "architecture.py")
arch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(arch)


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_architecture_flags_cross_import(tmp_path):
    _write(tmp_path, "a/x.py", "from debox.b.y import z\n")
    _write(tmp_path, "b/y.py", "z = 1\n")
    (v,) = arch.check(tmp_path)
    assert "a/x.py" in v and "debox.b.y" in v


def test_architecture_allows_core_and_self(tmp_path):
    _write(tmp_path, "a/x.py", "import debox.core.ids\nfrom debox.a.y import z\nimport debox\n")
    assert arch.check(tmp_path) == []


def test_architecture_flags_driver_outside_types(tmp_path):
    _write(tmp_path, "a/x.py", "import oracledb\n")
    _write(tmp_path, "a/types/oracle/c.py", "import oracledb\n")
    (v,) = arch.check(tmp_path)
    assert "a/x.py" in v and "oracledb" in v


def test_architecture_keyring_and_duckdb_modules(tmp_path):
    _write(tmp_path, "vault/k.py", "import keyring\n")
    _write(tmp_path, "dataset/d.py", "import duckdb\n")
    _write(tmp_path, "files/k.py", "import keyring\nimport deltalake\n")
    assert len(arch.check(tmp_path)) == 2


def test_architecture_clean_tree():
    assert arch.check(ROOT / "src" / "debox") == []
