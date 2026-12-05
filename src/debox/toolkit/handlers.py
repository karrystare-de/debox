"""``toolkit.list``, ``toolkit.show`` and ``toolkit.fetch``.

Thin handlers over ``debox_kit.api`` (the standalone ``toolkit/`` package, installed with
``uv sync --extra toolkit``). The package is imported in ``on_init``, so a missing install is
refused before any work runs.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from debox.contracts import Artifact, ErrorCategory, Issue
from debox.runtime import Handler, HandlerContext, HandlerError, Outcome, Request

if TYPE_CHECKING:
    from debox.runtime import Dispatcher

INSTALL_HINT = "debox-kit is not installed; run `uv sync --extra toolkit`"


class _ToolkitHandler(Handler):
    safety_tier = "S0"  # reads the tool folders; fetch writes a zip to a local folder

    def __init__(self) -> None:
        super().__init__()
        self._api: Any = None
        self._kit_error: type[Exception] = Exception

    def on_init(self, context: HandlerContext) -> None:
        try:
            from debox_kit import api
            from debox_kit.errors import KitError
        except ImportError:
            raise HandlerError(ErrorCategory.UNSUPPORTED, "TOOLKIT_MISSING", INSTALL_HINT) from None
        self._api = api
        self._kit_error = KitError

    def on_shutdown(self) -> None:
        self._api = None  # nothing else to release; safe after a partial init

    def on_handle(self, request: Request) -> Outcome:
        try:
            return self.run(request.params)
        except self._kit_error as exc:
            category = (
                ErrorCategory.INVALID_INPUT if exc.exit_code == 2 else ErrorCategory.EXECUTION
            )
            raise HandlerError(category, exc.code, exc.message) from None

    def run(self, params: Mapping[str, Any]) -> Outcome:
        raise NotImplementedError


def _path(params: Mapping[str, Any], key: str) -> Path | None:
    value = params.get(key)
    return Path(value) if value else None


def _required(params: Mapping[str, Any], key: str) -> Any:
    value = params.get(key)
    if value in (None, ""):
        raise HandlerError(ErrorCategory.INVALID_INPUT, "MISSING_PARAM", f"{key} is required")
    return value


class ToolkitList(_ToolkitHandler):
    name = "toolkit.list"

    def run(self, params: Mapping[str, Any]) -> Outcome:
        report = self._api.list_tools(tools_dir=_path(params, "tools_dir"))
        return Outcome(metrics={"tools": len(report["tools"])}, report=report)


class ToolkitShow(_ToolkitHandler):
    name = "toolkit.show"

    def run(self, params: Mapping[str, Any]) -> Outcome:
        report = self._api.show_tool(
            _required(params, "name"),
            file=params.get("file"),
            tools_dir=_path(params, "tools_dir"),
        )
        return Outcome(report=report)


class ToolkitFetch(_ToolkitHandler):
    name = "toolkit.fetch"

    def run(self, params: Mapping[str, Any]) -> Outcome:
        name = _required(params, "name")
        # The CLI resolves ./dist against the caller's directory; library callers say where.
        out_dir = Path(_required(params, "out_dir"))
        steps = 0

        def progress(message: str) -> None:
            nonlocal steps
            steps += 1
            self.context.progress(downloads=steps)

        report = self._api.fetch_tool(
            name,
            mode=params.get("mode") or "slim",
            target=params.get("target"),
            out_dir=out_dir,
            force=bool(params.get("force", False)),
            with_client=bool(params.get("with_client", False)),
            tools_dir=_path(params, "tools_dir"),
            progress=progress,
        )
        return Outcome(
            metrics={"files": report["files"], "bytes": report["bytes"]},
            warnings=tuple(
                Issue("UNCOMMITTED_CHANGES", warning, ErrorCategory.QUALITY)
                for warning in report["warnings"]
            ),
            artifacts=(Artifact("toolkit_bundle", "zip", report["path"]),),
            report=report,
        )


HANDLERS = (ToolkitList, ToolkitShow, ToolkitFetch)


def register(dispatcher: Dispatcher) -> None:
    for cls in HANDLERS:
        dispatcher.register_handler(cls)
