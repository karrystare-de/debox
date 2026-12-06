from __future__ import annotations

import importlib.util
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).parents[3]
_spec = importlib.util.spec_from_file_location(
    "gen_plugin_readmes", ROOT / "scripts" / "gen_plugin_readmes.py"
)
gen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen)


def _copy_echo(tmp_path: Path) -> Path:
    plugins = tmp_path / "plugins"
    folder = plugins / "echo"
    folder.mkdir(parents=True)
    shutil.copy(ROOT / "plugins" / "echo" / "pyproject.toml", folder / "pyproject.toml")
    return plugins


def test_plugin_readme_check_detects_drift(tmp_path):
    plugins = _copy_echo(tmp_path)
    assert gen.sync(plugins, check=True) == ["echo"]  # no README yet
    assert not (plugins / "echo" / "README.md").exists()  # --check writes nothing
    assert gen.sync(plugins, check=False) == ["echo"]
    assert gen.sync(plugins, check=True) == []
    readme = plugins / "echo" / "README.md"
    text = readme.read_text(encoding="utf-8")
    assert "`echo.say`" in text and "runtime" in text and "S0" in text
    readme.write_text(text.replace("# Echo", "# Echoed"), encoding="utf-8")
    assert gen.sync(plugins, check=True) == ["echo"]


def test_plugin_readme_keeps_hand_written_notes(tmp_path):
    plugins = _copy_echo(tmp_path)
    gen.sync(plugins, check=False)
    readme = plugins / "echo" / "README.md"
    text = readme.read_text(encoding="utf-8")
    readme.write_text(text.replace("- (none yet)", "- my note"), encoding="utf-8")
    assert gen.sync(plugins, check=True) == []
    assert gen.sync(plugins, check=False) == []
    assert "- my note" in readme.read_text(encoding="utf-8")


def test_repo_plugin_readmes_are_current():
    assert gen.sync(ROOT / "plugins", check=True) == []


def test_check_names_the_fix_command(tmp_path, capsys, monkeypatch):
    plugins = _copy_echo(tmp_path)
    monkeypatch.setattr(gen, "PLUGINS", plugins)
    monkeypatch.setattr(sys, "argv", ["gen_plugin_readmes.py", "--check"])
    assert gen.main() == 1
    out = capsys.readouterr().out
    assert "plugins/echo/README.md: differs" in out
    assert "uv run python scripts/gen_plugin_readmes.py" in out
