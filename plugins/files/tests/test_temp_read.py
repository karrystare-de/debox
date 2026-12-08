"""A6 through the Dispatcher: an operation reads a file in its own temp scope with a child
`files.fetch_all`, as a shortcut reads its download, and passes its source's level. The rows
are as strict as the stricter of the temp scope's (internal) and the level passed."""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from plugins.files.tests.files_helpers import ok

import debox_files
from debox.core.config import Classification, ModuleConfig
from debox.core.params import Params
from debox.dispatch import Handler, ModuleSpec, Outcome, Request
from debox.dispatch.files import staged_name
from debox.testing import inline_session


@dataclass(frozen=True, kw_only=True)
class ShortcutParams(Params):
    source: str  # stands in for what a shortcut downloads: a file put in its temp scope
    level: Classification | None = None  # the level of where the shortcut got it


def _read(scope: str, params: ShortcutParams) -> dict:
    return {"scope": scope, "name": staged_name(params.source), "classification": params.level}


class Shortcut(Handler):
    name = "probe.shortcut"
    module = "probe"
    params_cls = ShortcutParams
    safety_tier = "S0"
    runs_in = "runtime"

    @classmethod
    def plan(cls, params, planner):
        planner.stage(params.source)  # the file lands in the call's temp scope
        planner.child("files.fetch_all", **_read(planner.temp_scope, params))

    def on_handle(self, request: Request) -> Outcome:
        # the call's temp folder is its temp scope's folder, named as the scope
        read = self.context.dispatch(
            "files.fetch_all", **_read(self.context.tenant.temp.name, request.params)
        )
        read.raise_for_error()
        return Outcome(report={"classification": read.classification, "rows": read.value.num_rows})


PROBE = ModuleSpec("probe", ModuleConfig, (Shortcut,))


@pytest.mark.parametrize(
    ("level", "expected"),
    [(None, "internal"), ("public", "internal"), ("confidential", "confidential")],
)
def test_a_temp_scope_read_keeps_the_stricter_level_passed(tmp_path, level, expected):
    source = tmp_path / "download.csv"
    source.write_bytes(b"id\n1\n2\n")
    with inline_session(modules=(debox_files.MODULE, PROBE)) as s:
        res = ok(s.dispatch("probe.shortcut", source=str(source), level=level))
        assert res.report == {"classification": expected, "rows": 2}
        (child,) = s.dispatch("runs.list", operation="files.fetch_all", all=True).report["runs"]
        assert child["parent"] == res.run_id
