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
    _write(tmp_path, "vault/types/keyring/k.py", "import keyring\n")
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
    # the test passes the real plugins/ explicitly, like scripts/architecture.py does
    assert arch.check(ROOT / "src" / "debox", ROOT / "plugins") == []


def test_architecture_flags_files_root_outside_storage(tmp_path):
    _write(tmp_path, "a/x.py", "def f(t):\n    return t.files_root\n")
    _write(tmp_path, "storage/x.py", "def f(t):\n    return t.files_root\n")
    _write(tmp_path, "core/x.py", "def f(t):\n    return t.files_root\n")
    (v,) = arch.check(tmp_path)
    assert "a/x.py" in v and "files_root" in v and "storage.path" in v


def test_architecture_flags_dispatch_bypass(tmp_path):
    body = (
        "def f(c):\n    c.dispatcher.dispatch('x')\n    c.dispatcher._child('a', 'b', None, {})\n"
    )
    _write(tmp_path, "a/x.py", body)
    _write(tmp_path, "dispatch/x.py", "def f(c):\n    c.dispatcher._child('a', 'b', None, {})\n")
    _write(tmp_path, "session.py", "def f(s):\n    s.dispatcher.dispatch('x')\n")
    vs = arch.check(tmp_path)
    assert len(vs) == 2 and all("a/x.py" in v and "context.dispatch" in v for v in vs)


def test_architecture_dispatcher_dispatch_only_in_session(tmp_path):
    _write(tmp_path, "cli/main.py", "def f(s):\n    s.dispatcher.dispatch('x')\n")
    _write(tmp_path, "session.py", "def f(s):\n    s.dispatcher.dispatch('x')\n    s._child()\n")
    _write(tmp_path, "dispatch/handler.py", "def f(s):\n    s.dispatcher._child()\n")
    vs = sorted(arch.check(tmp_path))
    assert len(vs) == 2
    assert vs[0].startswith("cli/main.py") and vs[1].startswith("session.py:3")


def _plugin(tmp_path: Path, name: str, rel: str, text: str) -> None:
    _write(tmp_path, f"plugins/{name}/src/debox_{name}/{rel}", text)


def _check_plugins(tmp_path: Path) -> list[str]:
    (tmp_path / "main").mkdir(exist_ok=True)
    return arch.check(tmp_path / "main", plugins=tmp_path / "plugins")


def test_architecture_flags_plugin_cross_import(tmp_path):
    _plugin(tmp_path, "a", "x.py", "from debox_b import MODULE\n")
    _plugin(tmp_path, "b", "__init__.py", "MODULE = 1\n")
    (v,) = _check_plugins(tmp_path)
    assert v.startswith("plugins/a/src/debox_a/x.py: imports debox_b")


def test_architecture_allows_plugin_self_core_and_relative(tmp_path):
    _plugin(
        tmp_path,
        "a",
        "x.py",
        "from debox_a.y import z\nfrom .y import z\nfrom debox.core import ids\n",
    )
    _plugin(tmp_path, "a", "y.py", "import debox.dispatch\nimport debox.contracts\nz = 1\n")
    assert _check_plugins(tmp_path) == []


def test_architecture_flags_plugin_importing_other_main_module(tmp_path):
    _plugin(tmp_path, "a", "x.py", "from debox.storage import x\n")
    (v,) = _check_plugins(tmp_path)
    assert "debox.storage" in v


def test_architecture_flags_driver_outside_plugin_types(tmp_path):
    _plugin(tmp_path, "a", "x.py", "import oracledb\n")
    _plugin(tmp_path, "a", "types/oracle/c.py", "import oracledb\n")
    (v,) = _check_plugins(tmp_path)
    assert v.startswith("plugins/a/src/debox_a/x.py: imports oracledb")


def test_architecture_flags_keyring_in_any_plugin(tmp_path):
    _plugin(tmp_path, "a", "types/x/c.py", "import keyring\n")
    _plugin(tmp_path, "vault", "types/keyring/c.py", "import keyring\n")
    vs = _check_plugins(tmp_path)
    assert len(vs) == 2
    assert all(
        v.startswith(f"plugins/{n}/src/debox_{n}/") and "imports keyring" in v
        for v, n in zip(vs, ["a", "vault"], strict=True)
    )
    assert all("secrets" in v and "vault" in v and "only in" not in v for v in vs)


def test_architecture_limits_duckdb_to_dataset_and_pipeline_plugins(tmp_path):
    _plugin(tmp_path, "a", "types/duckdb/c.py", "import duckdb\nimport deltalake\n")
    _plugin(tmp_path, "dataset", "types/duckdb/c.py", "import duckdb\nimport deltalake\n")
    _plugin(tmp_path, "pipeline", "x.py", "import duckdb\n")
    vs = _check_plugins(tmp_path)
    assert len(vs) == 3
    assert all(
        v.startswith(("plugins/a/src/debox_a/types/", "plugins/pipeline/src/debox_pipeline/x.py"))
        for v in vs
    )


def test_architecture_flags_keyring_in_main_outside_vault_types(tmp_path):
    _write(tmp_path, "main/vault/k.py", "import keyring\n")
    _write(tmp_path, "main/vault/types/keyring/k.py", "import keyring\n")
    (v,) = arch.check(tmp_path / "main")
    assert "vault/k.py" in v and "keyring" in v


def test_architecture_allows_worker_import_of_plugin_module(tmp_path):
    _plugin(tmp_path, "a", "__init__.py", "MODULE = 1\n")
    _write(
        tmp_path,
        "main/worker/w.py",
        "from debox_a import MODULE\nfrom debox_a.cli import app\nfrom debox_a.facade import F\n",
    )
    _write(tmp_path, "main/testing/t.py", "from debox_a import MODULE\n")
    assert _check_plugins(tmp_path) == []


def test_architecture_flags_root_reaching_into_plugin_internals(tmp_path):
    _write(tmp_path, "main/worker/w.py", "from debox_a.handlers import H\nfrom debox_a import X\n")
    assert len(_check_plugins(tmp_path)) == 2


def test_architecture_flags_main_module_importing_plugin(tmp_path):
    _write(tmp_path, "main/storage/s.py", "import debox_a\n")
    (v,) = _check_plugins(tmp_path)
    assert "storage/s.py" in v and "debox_a" in v


def test_architecture_core_imports_only_core(tmp_path):
    _write(tmp_path, "core/x.py", "import debox.core.ids\nfrom debox.core import errors\n")
    _write(tmp_path, "core/y.py", "from debox.contracts import Thing\n")
    _write(tmp_path, "core/z.py", "import debox.dispatch\nfrom debox import contracts\n")
    _write(tmp_path, "core/types/w.py", "from debox.a.b import c\n")
    vs = arch.check(tmp_path)
    assert any("core/y.py" in v and "debox.contracts" in v for v in vs)
    assert any("core/z.py" in v and "debox.dispatch" in v for v in vs)
    assert any("core/z.py" in v and "contracts" in v for v in vs)
    assert any("core/types/w.py" in v and "debox.a.b" in v for v in vs)
    assert not any("core/x.py" in v for v in vs)


def test_architecture_contracts_may_import_core(tmp_path):
    _write(tmp_path, "contracts/x.py", "from debox.core.errors import DeboxError\n")
    assert arch.check(tmp_path) == []


def test_architecture_real_tree_is_clean():
    assert arch.check(ROOT / "src" / "debox", ROOT / "plugins") == []
