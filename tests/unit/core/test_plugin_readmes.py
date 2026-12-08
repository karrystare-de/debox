from __future__ import annotations

import importlib.util
import shutil
import sys
from pathlib import Path

import pytest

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


def test_a_readme_without_notes_markers_is_never_overwritten(tmp_path, capsys, monkeypatch):
    plugins = _copy_echo(tmp_path)
    readme = plugins / "echo" / "README.md"
    readme.write_text("# Echo\n\nHand-written text with no markers.\n", encoding="utf-8")
    assert gen.sync(plugins, check=True) == ["echo"]  # it differs; --check writes nothing
    with pytest.raises(gen.ReadmeError) as e:
        gen.sync(plugins, check=False)
    assert "plugins/echo/README.md" in e.value.message and "notes markers" in e.value.message
    assert gen.NOTES_BEGIN in e.value.hint and gen.NOTES_END in e.value.hint
    assert readme.read_text(encoding="utf-8").endswith("with no markers.\n")  # kept
    monkeypatch.setattr(gen, "PLUGINS", plugins)
    monkeypatch.setattr(sys, "argv", ["gen_plugin_readmes.py"])
    assert gen.main() == 2
    err = capsys.readouterr().err
    assert "error: plugins/echo/README.md" in err and f"fix: {e.value.hint}" in err
    # with the markers added, the text between them is kept as the notes
    readme.write_text(f"{gen.NOTES_BEGIN}\n- my note\n{gen.NOTES_END}\n", encoding="utf-8")
    assert gen.sync(plugins, check=False) == ["echo"]
    assert "- my note" in readme.read_text(encoding="utf-8")


def test_a_plugin_without_a_tool_debox_table_is_a_hinted_error(tmp_path, capsys, monkeypatch):
    plugins = _copy_echo(tmp_path)
    toml = plugins / "echo" / "pyproject.toml"
    text = toml.read_text(encoding="utf-8")
    start = text.index("[tool.debox]")
    end = text.index("[build-system]")
    toml.write_text(text[:start] + text[end:], encoding="utf-8")
    for check in (True, False):
        with pytest.raises(gen.ReadmeError) as e:
            gen.sync(plugins, check=check)
        assert "[tool.debox]" in e.value.message and "plugins/echo" in e.value.message
        assert "title" in e.value.hint and "plugins/README.md" in e.value.hint
    assert not (plugins / "echo" / "README.md").exists()
    toml.write_text(text.replace('title = "Echo"\n', ""), encoding="utf-8")
    with pytest.raises(gen.ReadmeError) as e:
        gen.sync(plugins, check=True)
    assert "title" in e.value.message
    monkeypatch.setattr(gen, "PLUGINS", plugins)
    monkeypatch.setattr(sys, "argv", ["gen_plugin_readmes.py", "--check"])
    assert gen.main() == 2 and "fix:" in capsys.readouterr().err
