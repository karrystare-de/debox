"""Start, list and stop the main workspace's JupyterLab. It runs in debox's own
environment with DEBOX_HOME, DEBOX_TENANT (and DEBOX_ENVIRONMENT) set, so `debox.session()`
in a notebook opens this tenant; temp files go to the tenant's temp/."""

from __future__ import annotations

import importlib.util
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from debox.core import jupyter
from debox.core.errors import DeboxError, ErrorCategory
from debox.core.params import Params
from debox.core.tenant import debox_home
from debox.dispatch import Handler, HandlerContext, Outcome, Request


@dataclass(frozen=True, kw_only=True)
class StartParams(Params):
    port: int | None = field(default=None, metadata={"help": "Port (default: a free one)."})
    wait: bool = field(default=False, metadata={"help": "Run in the foreground until Ctrl-C."})


def installed() -> bool:
    return importlib.util.find_spec("jupyterlab") is not None


class _Notebook(Handler):
    module = "notebook"
    params_cls = Params
    safety_tier = "S1"

    def on_init(self, context: HandlerContext) -> None:
        self.root = Path(context.dispatch("storage.ensure_module_scope", module="notebook")
                         .report["path"])  # fmt: skip
        self.runtime = context.tenant.temp / "notebook"

    def on_handle(self, request: Request) -> Outcome:
        return Outcome(report=self.run(request.params))

    def run(self, p: Params) -> dict:
        raise NotImplementedError


class Start(_Notebook):
    """Start JupyterLab for this tenant (in the background unless --wait)."""

    name = "notebook.start"
    params_cls = StartParams

    def run(self, p):
        running = jupyter.servers(self.runtime)
        if running and not p.wait:
            note = "already running; stop it first to restart: debox notebook stop"
            if p.port is not None and running[0].get("port") != p.port:
                note = (
                    f"already running on port {running[0].get('port')}, not {p.port}; to move "
                    f"it: debox notebook stop, then debox notebook start --port {p.port}"
                )
            return {**jupyter.public(running[0]), "note": note}
        if not installed():
            raise DeboxError(
                ErrorCategory.UNSUPPORTED,
                "NOT_INSTALLED",
                "JupyterLab is not installed",
                "Run: uv sync --extra main --extra notebook",
            )
        t = self.context.tenant
        t.temp.mkdir(mode=0o700, parents=True, exist_ok=True)
        env = {**os.environ, "DEBOX_HOME": str(debox_home().resolve()), "DEBOX_TENANT": t.name}
        env.pop("DEBOX_ENVIRONMENT", None)
        if t.environment:
            env["DEBOX_ENVIRONMENT"] = t.environment
        env.update(TEMP=str(t.temp), TMP=str(t.temp), TMPDIR=str(t.temp))
        argv = [sys.executable, "-m", "jupyterlab", f"--ServerApp.root_dir={self.root}"]
        argv += [] if p.wait else ["--no-browser"]
        if p.port is not None:
            argv += [f"--port={p.port}", "--ServerApp.port_retries=0"]
        info = jupyter.start(argv, cwd=self.root, env=env, runtime=self.runtime, wait=p.wait)
        if p.wait:
            return info
        if sys.stderr.isatty():  # the token goes to the terminal, never into results
            print(f"open: {jupyter.full_url(info)}", file=sys.stderr)
        return {**jupyter.public(info), "log": info["log"]}


class Stop(_Notebook):
    """Stop this tenant's JupyterLab servers."""

    name = "notebook.stop"

    def run(self, p):
        running = jupyter.servers(self.runtime)
        for info in running:
            jupyter.shutdown(info)
        report = {"stopped": [jupyter.public(i) for i in running]}
        return report if running else {**report, "note": "no notebook running"}


class List(_Notebook):
    """List this tenant's running JupyterLab servers (pid, port, URL without its token)."""

    name = "notebook.list"
    safety_tier = "S0"

    def run(self, p):
        return {"servers": [jupyter.public(i) for i in jupyter.servers(self.runtime)]}


HANDLERS = (Start, Stop, List)
