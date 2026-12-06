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


def test_architecture_flags_relative_cross_import(tmp_path):
    _write(tmp_path, "a/x.py", "from ..b import q\n")
    _write(tmp_path, "a/y.py", "from .x import z\nfrom . import x\n")
    (v,) = arch.check(tmp_path)
    assert "a/x.py" in v and "debox.b" in v


def test_architecture_checks_root_files(tmp_path):
    _write(tmp_path, "__init__.py", "")
    _write(tmp_path, "cli.py", "from debox.a.cli import app\nfrom debox.a.handlers import h\n")
    _write(tmp_path, "session.py", "from debox.a import MODULE\nfrom debox.a.facade import F\n")
    _write(tmp_path, "tool.py", "import debox.a.x\nimport debox.core.ids\n")
    vs = arch.check(tmp_path)
    assert len(vs) == 2
    assert any("cli.py" in v and "debox.a.handlers" in v for v in vs)
    assert any("tool.py" in v for v in vs)


def test_architecture_roots_check_imported_names(tmp_path):
    bad = [
        "from debox.a import handlers\n",
        "from .a import h\n",
        "from . import b\n",
        "from debox import b\n",
        "import debox.a.handlers\n",
    ]
    for i, src in enumerate(bad):
        _write(tmp_path, f"session{'' if i == 0 else i}.py", src)
    names = {f"session{'' if i == 0 else i}.py" for i in range(len(bad))}
    flagged = {v.split(":")[0] for v in arch.check(tmp_path)}
    assert flagged == names
    for f in tmp_path.glob("session*.py"):
        f.unlink()
    _write(tmp_path, "cli.py", "from debox.a import MODULE, cli, facade\nfrom debox import core\n")
    assert arch.check(tmp_path) == []


def test_architecture_relative_import_beyond_package(tmp_path):
    _write(tmp_path, "a/x.py", "from ... import q\n")
    (v,) = arch.check(tmp_path)
    assert "beyond the debox package" in v


def test_architecture_output_has_fix_hints(tmp_path):
    _write(tmp_path, "a/x.py", "import debox.b.y\n")
    assert "context.dispatch" in arch.check(tmp_path)[0]
    _write(tmp_path, "a/z.py", "import duckdb\n")
    assert any("types/<engine>" in v or "dataset" in v for v in arch.check(tmp_path))


def test_architecture_clean_tree():
    assert arch.check(ROOT / "src" / "debox") == []
