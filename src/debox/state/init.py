"""``state.init`` (``debox init``): create DEBOX_HOME from pristine templates.

Idempotent: existing files are never overwritten, and a second run creates nothing.
"""

from __future__ import annotations

from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path

from debox.contracts import Issue, Status
from debox.runtime import Handler, HandlerError, Outcome, Request
from debox.state import paths, settings
from debox.state.inventory import PRIMARY, StateItem

STATE_ITEMS = (
    StateItem("config/settings.toml", PRIMARY, "file", "user settings"),
    StateItem("templates/**", PRIMARY, "file", "templates, copied on init; may be customized"),
)
# Directories created up front so the layout is visible; areas create the rest on use.
LAYOUT = ("config", "templates", "datasets", "artifacts/catalog")


class InitHandler(Handler):
    name = "state.init"
    safety_tier = "S0"  # local only

    def on_handle(self, request: Request) -> Outcome:
        home = paths.home(self.context.settings)
        created: list[str] = []
        if not home.exists():
            home.mkdir(parents=True, mode=0o700)
            created.append(".")
        for relative in LAYOUT:
            target = home / relative
            if not target.exists():
                target.mkdir(parents=True)
                created.append(relative + "/")
        _copy_new(files("debox.templates"), home / "templates", home, created)

        warnings: tuple[Issue, ...] = ()
        settings_path = home / "config" / "settings.toml"
        if settings_path.exists():
            try:
                settings.load(settings_path)
            except HandlerError as exc:
                warnings = (exc.to_issue(),)
        else:
            settings_path.write_text(settings.example_text(), encoding="utf-8")
            created.append("config/settings.toml")
        return Outcome(
            status=Status.SUCCESS,
            warnings=warnings,
            metrics={"created": len(created)},
            report={"home": str(home), "created": created},
        )


def _copy_new(source: Traversable, dest: Path, home: Path, created: list[str]) -> None:
    for entry in source.iterdir():
        if entry.name.startswith(("__", ".")) or entry.name.endswith(".py"):
            continue
        target = dest / entry.name
        if entry.is_dir():
            _copy_new(entry, target, home, created)
        elif not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(entry.read_bytes())
            created.append(target.relative_to(home).as_posix())


def register(dispatcher) -> None:
    dispatcher.register(InitHandler.name, InitHandler, safety_tier=InitHandler.safety_tier)
