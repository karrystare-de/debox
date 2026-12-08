"""The artifact registry (Task 13): owners, links, related, find, doctor and @last."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

import debox
from debox.cli import main
from debox.contracts import Status
from debox.core.config import ModuleConfig
from debox.core.params import Params
from debox.dispatch import Handler, ModuleSpec, Outcome, Request


@dataclass(frozen=True, kw_only=True)
class CallParams(Params):
    op: str = field(metadata={"help": "Operation."})
    args: dict[str, Any] = field(default_factory=dict, metadata={"help": "Its params."})


def fake_module(name: str, types: tuple[str, ...]) -> ModuleSpec:
    """A module whose `<name>.call` child-dispatches an operation, so `caller` is real."""

    class Call(Handler):
        module = name
        params_cls = CallParams
        safety_tier = "S1"

        def on_handle(self, request: Request) -> Outcome:
            res = self.context.dispatch(request.params.op, **request.params.args)
            return Outcome(report=res.report, artifacts=res.artifacts)

    Call.name = f"{name}.call"
    return ModuleSpec(name, ModuleConfig, (Call,), artifact_types=types)


MAKER = fake_module("maker", ("report", "note"))
OTHER = fake_module("other", ("report",))


@pytest.fixture
def s(monkeypatch):
    from debox import modules

    monkeypatch.setattr(modules, "MODULES", (*modules.MODULES, MAKER, OTHER))
    with debox.session() as t:
        t.tenant.create(name="acme")
    with debox.session("acme") as session:
        yield session


def ok(res):
    assert res.status is Status.SUCCESS, res.errors
    return res.report


def err(res, code):
    assert res.status is Status.FAILED and res.errors[0].code == code, res.errors
    assert res.errors[0].hint
    return res.errors[0]


def as_(s, who, op, **args):
    return s.dispatch(f"{who}.call", op=op, args=args)


def reg(s, name, type_="report", who="maker", **kw):
    return ok(as_(s, who, "artifacts.register", type=type_, name=name, **kw))["id"]


def test_owner_only_register_refused_for_others(s):
    e = err(s.dispatch("artifacts.register", type="report", name="q3"), "NOT_OWNER")
    assert "module" in e.hint
    a = reg(s, "q3")
    got = ok(s.dispatch("artifacts.get", id=a))
    assert got["module"] == "maker" and got["status"] == "active" and got["workspace"] == "main"
    # another module, and the user, cannot change what maker owns
    err(as_(s, "other", "artifacts.rename", id=a, name="q4"), "NOT_OWNER")
    err(s.dispatch("artifacts.rename", id=a, name="q4"), "NOT_OWNER")
    err(s.dispatch("artifacts.remove", id=a), "NOT_OWNER")
    err(as_(s, "other", "artifacts.set_classification", id=a, level="public"), "NOT_OWNER")
    ok(as_(s, "maker", "artifacts.rename", id=a, name="q4"))
    ok(as_(s, "maker", "artifacts.set_classification", id=a, level="confidential"))
    assert ok(s.dispatch("artifacts.get", id=a))["classification"] == "confidential"
    # a type the module does not declare, and a taken name
    e = err(as_(s, "maker", "artifacts.register", type="reprot", name="x"), "INVALID_PARAMS")
    assert "Did you mean `report`?" in e.hint
    e = err(as_(s, "maker", "artifacts.register", type="report", name="q4"), "ARTIFACT_EXISTS")
    # open operations work for anyone in the tenant
    ok(s.dispatch("artifacts.tag", id=a, tags="Finance, q4"))
    ok(s.dispatch("artifacts.describe", id=a, text="Quarterly numbers"))
    got = ok(s.dispatch("artifacts.get", id=a))
    assert got["tags"] == ["Finance", "q4"] and got["description"] == "Quarterly numbers"
    ok(s.dispatch("artifacts.untag", id=a, tags=["finance"]))  # any case
    assert ok(s.dispatch("artifacts.get", id=a))["tags"] == ["q4"]


def test_register_tags_what_it_registers_in_the_same_write(s):
    """A module can tag an artifact as it registers it (one write: never registered without
    its tags); the tags are checked as `artifacts.tag` checks them, and a refused tag
    registers nothing."""
    a = reg(s, "q3", tags=["lake-01ABC", "Q3", "q3"])
    assert ok(s.dispatch("artifacts.get", id=a))["tags"] == ["lake-01ABC", "Q3"]  # any case once
    found = ok(s.dispatch("artifacts.find", tags=["lake-01abc"]))["artifacts"]
    assert [x["id"] for x in found] == [a]
    assert ok(s.dispatch("artifacts.get", id=reg(s, "q4")))["tags"] == []  # none by default
    for bad in ([], [""], ["x" * 51], ["a\nb"]):
        args = {"type": "report", "name": "q5", "tags": bad}
        err(as_(s, "maker", "artifacts.register", **args), "INVALID_PARAMS")
    assert ok(s.dispatch("artifacts.find", name="q5"))["artifacts"] == []


def test_get_by_prefix_name_and_find(s):
    a = reg(s, "Sales Report")
    b = reg(s, "notes 1", "note")
    ok(s.dispatch("artifacts.describe", id=b, text="Ghi chú về DOANH THU"))
    assert ok(s.dispatch("artifacts.get", id=a[:22].lower()))["id"] == a
    assert ok(s.dispatch("artifacts.get", type="note", name="notes 1"))["id"] == b
    assert ok(s.dispatch("artifacts.get", id="Sales Report"))["id"] == a  # a unique name
    e = err(s.dispatch("artifacts.get", id=a[:2]), "ARTIFACT_ID_AMBIGUOUS")
    assert "Sales Report" in e.hint
    err(s.dispatch("artifacts.get", id="ZZZZ"), "ARTIFACT_NOT_FOUND")
    found = lambda **kw: [r["id"] for r in ok(s.dispatch("artifacts.find", **kw))["artifacts"]]  # noqa: E731
    assert found(text="doanh thu") == [b]  # case-insensitive, beyond ASCII
    assert found(text="sales") == [a] and found(type="note") == [b]
    assert sorted(found()) == sorted([a, b]) and found(name="report") == [a]
    ok(s.dispatch("artifacts.tag", id=a, tags=["q3"]))
    assert found(tags=["Q3"]) == [a]
    ok(s.dispatch("artifacts.set_status", id=b, status="archived"))
    assert found(type="note") == [] and found(type="note", status="archived") == [b]
    e = err(s.dispatch("artifacts.set_status", id=b, status="archive"), "INVALID_PARAMS")
    assert "Did you mean `archived`?" in e.hint


def test_find_exact_matches_the_whole_name_before_the_limit(s):
    """A part of a name matches many artifacts, newest first, cut at `limit`; `exact` asks
    for one name, so newer names that contain it never push it out."""
    orders = reg(s, "sales.orders")
    for n in range(3):  # newer, and each contains "sales.orders"
        reg(s, f"sales.orders_{n:03}")
    reg(s, "Sales.Orders", "note")  # another type, and another case
    found = lambda **kw: [r["name"] for r in ok(s.dispatch("artifacts.find", **kw))["artifacts"]]  # noqa: E731
    assert found(type="report", name="sales.orders", limit=2) == [
        "sales.orders_002",
        "sales.orders_001",
    ]
    hit = ok(s.dispatch("artifacts.find", type="report", name="sales.orders", exact=True, limit=1))
    assert [(r["id"], r["name"]) for r in hit["artifacts"]] == [(orders, "sales.orders")]
    assert found(name="sales.orders", exact=True) == ["sales.orders"]  # the case is kept
    assert found(name="sales.order", exact=True) == []  # a part is not the name
    e = err(s.dispatch("artifacts.find", exact=True), "INVALID_PARAMS")
    assert "--name" in e.hint


def test_link_and_related_both_ways(s):
    a, b, c = reg(s, "a"), reg(s, "b"), reg(s, "c", "note")
    link = ok(s.dispatch("artifacts.link", source=a, type="derived_from", target=b))["link_id"]
    again = ok(s.dispatch("artifacts.link", source=a, type="derived_from", target=b))
    assert again["link_id"] == link and "already" in again["note"]
    ok(s.dispatch("artifacts.link", source=c, type="explains", target=a))
    out = ok(s.dispatch("artifacts.related", id=a))["links"]
    assert {(r["direction"], r["type"], r["id"]) for r in out} == {
        ("->", "derived_from", b),
        ("<-", "explains", c),
    }
    back = ok(s.dispatch("artifacts.related", id=b))["links"]
    assert [(r["direction"], r["type"], r["name"]) for r in back] == [("<-", "derived_from", "a")]
    assert len(ok(s.dispatch("artifacts.related", id=a, direction="out"))["links"]) == 1
    # two levels: c explains a, which derives from b
    tree = ok(s.dispatch("artifacts.related", id=c, direction="out", depth=2))["links"]
    assert [r["link"].strip() for r in tree] == ["-> explains", "-> derived_from"]
    assert tree[1]["link"].startswith("  ")
    err(s.dispatch("artifacts.link", source=a, type="derived_from", target=a), "SELF_LINK")
    e = err(s.dispatch("artifacts.link", source=a, type="derivd_from", target=b), "INVALID_PARAMS")
    assert "Did you mean `derived_from`?" in e.hint
    # runs are link targets: an existing run of this tenant
    run_id = as_(s, "maker", "artifacts.register", type="note", name="d").run_id
    ok(s.dispatch("artifacts.link", source=a, type="produced_by", target=f"run:{run_id}"))
    err(
        s.dispatch("artifacts.link", source=a, type="produced_by", target="run:ZZZZ"),
        "RUN_NOT_FOUND",
    )
    ok(s.dispatch("artifacts.unlink", link_id=link))
    assert all(r["id"] != b for r in ok(s.dispatch("artifacts.related", id=a))["links"])


def test_supersedes_and_status_stay_consistent(s):
    old, new, newer = reg(s, "v1"), reg(s, "v2"), reg(s, "v3")
    ok(s.dispatch("artifacts.link", source=new, type="supersedes", target=old))
    got = ok(s.dispatch("artifacts.get", id=old))
    assert got["status"] == "superseded" and got["superseded_by"] == new
    ok(s.dispatch("artifacts.set_status", id=new, status="superseded", superseded_by=newer))
    links = ok(s.dispatch("artifacts.related", id=newer, direction="out"))["links"]
    assert [(r["type"], r["id"]) for r in links] == [("supersedes", new)]
    err(s.dispatch("artifacts.set_status", id=old, status="superseded"), "INVALID_PARAMS")
    ok(s.dispatch("artifacts.set_status", id=old, status="active"))  # drops the link too
    assert ok(s.dispatch("artifacts.related", id=new, direction="out"))["links"] == []


def test_remove_breaks_incoming_and_doctor_lists(s):
    a, b = reg(s, "a"), reg(s, "b")
    ok(s.dispatch("artifacts.link", source=a, type="depends_on", target=b))
    ok(s.dispatch("artifacts.link", source=b, type="references", target=a))
    rep = ok(as_(s, "maker", "artifacts.remove", id=b))
    assert rep["broken_links"] == 1 and rep["removed_links"] == 1
    (row,) = ok(s.dispatch("artifacts.related", id=a))["links"]  # b's own link went with it
    assert row["id"] == b and row["status"] == "missing" and row["direction"] == "->"
    res = s.dispatch("artifacts.doctor")
    assert res.ok and res.report["broken_links"] == 1
    w = next(w for w in res.warnings if w.code == "ARTIFACT_LINKS_BROKEN")
    assert "--repair" in w.hint
    fixed = ok(s.dispatch("artifacts.doctor", repair=True))
    assert fixed["removed_links"] == 1
    assert ok(s.dispatch("artifacts.related", id=a))["links"] == []
    assert not s.dispatch("artifacts.doctor").warnings


def test_recent_and_at_last_resolves(s, capsys):
    res = s.dispatch("artifacts.get", id="@last")
    assert res.errors[0].code == "NO_ARTIFACTS" and res.errors[0].hint
    a = reg(s, "first")
    b = reg(s, "second", "note")
    ok(s.dispatch("artifacts.tag", id=a, tags=["x"]))  # touching a makes it the newest
    recent = ok(s.dispatch("artifacts.recent"))["artifacts"]
    assert [r["id"] for r in recent] == [a, b]
    assert [r["id"] for r in ok(s.dispatch("artifacts.recent", type="note"))["artifacts"]] == [b]
    assert ok(s.dispatch("artifacts.get", id="@last"))["id"] == a
    # scope fields: @last is the newest scope artifact's name
    ok(s.dispatch("storage.create", scope="work"))
    assert ok(s.dispatch("storage.show", scope="@last"))["name"] == "work"
    assert main(["storage", "show", "@last"]) == 0
    assert "name: work" in capsys.readouterr().out
    # Tab offers artifact names and ids, and @last
    assert main(["_complete", "artifacts", "get", ""]) == 0
    words = capsys.readouterr().out.split("\n")
    assert "first" in words and a in words and "@last" in words
    assert main(["_complete", "artifacts", "find", "--type", ""]) == 0
    assert {"report", "note", "scope", "lake"} <= set(capsys.readouterr().out.split())


def test_history_keeps_no_user_text(s):
    a = reg(s, "a")
    res = s.dispatch("artifacts.describe", id=a, text="SECRET-ish words")
    assert res.ok and res.artifacts == (a,)
    shown = ok(s.dispatch("runs.show", run_id=res.run_id))
    assert "SECRET-ish" not in str(shown["result"]) and shown["artifacts"] == [a]


def test_cli_table_output(s, capsys):
    reg(s, "a")
    assert main(["artifacts", "find"]) == 0
    out = capsys.readouterr().out
    assert "report" in out and "a" in out and "{" not in out


def test_supersedes_cycles_refused(s):
    a, b, c = reg(s, "a"), reg(s, "b"), reg(s, "c")
    ok(s.dispatch("artifacts.link", source=b, type="supersedes", target=a))
    ok(s.dispatch("artifacts.set_status", id=b, status="superseded", superseded_by=c))
    err(s.dispatch("artifacts.link", source=a, type="supersedes", target=b), "SUPERSEDES_CYCLE")
    e = s.dispatch("artifacts.set_status", id=c, status="superseded", superseded_by=a)
    err(e, "SUPERSEDES_CYCLE")
    assert ok(s.dispatch("artifacts.get", id=c))["status"] == "active"


def test_only_storage_passes_an_id_and_clash_hints(s):
    e = err(as_(s, "maker", "artifacts.register", type="report", name="x", id="01ABC"), "NOT_OWNER")
    assert "storage" in e.message
    a = reg(s, "taken")
    e = err(as_(s, "maker", "artifacts.register", type="report", name="taken"), "ARTIFACT_EXISTS")
    assert a in e.hint


def test_unlink_by_prefix_or_triple_and_positional_tags(s, capsys):
    a, b = reg(s, "a"), reg(s, "b")
    link = ok(s.dispatch("artifacts.link", source=a, type="supports", target=b))["link_id"]
    ok(s.dispatch("artifacts.unlink", link_id=link[:20].lower()))
    ok(s.dispatch("artifacts.link", source=a, type="supports", target=b))
    ok(s.dispatch("artifacts.unlink", link_id="a", type="supports", target="b"))
    assert ok(s.dispatch("artifacts.related", id=a))["links"] == []
    e = err(
        s.dispatch("artifacts.unlink", link_id="a", type="supports", target="b"), "LINK_NOT_FOUND"
    )
    assert "debox artifacts related" in e.hint
    assert main(["artifacts", "tag", "a", "x,y"]) == 0
    assert ok(s.dispatch("artifacts.get", id=a))["tags"] == ["x", "y"]


def test_doctor_lists_what_it_would_fix(s, capsys):
    a, b = reg(s, "a"), reg(s, "b")
    ok(s.dispatch("artifacts.link", source=a, type="depends_on", target=b))
    ok(as_(s, "maker", "artifacts.remove", id=b))
    (row,) = ok(s.dispatch("artifacts.doctor"))["broken"]
    assert (row["source"], row["type"], row["target"]) == ("a", "depends_on", b)
    assert main(["artifacts", "doctor"]) == 0
    out = capsys.readouterr().out
    assert "depends_on" in out and "{" not in out


def test_tab_offers_last_for_scope_arguments(s, capsys):
    assert main(["_complete", "storage", "show", ""]) == 0
    words = capsys.readouterr().out.split()
    assert "@last" in words and "@last-run" not in words


def test_doctor_skips_runtime_store_and_temp_scopes(s):
    from debox.core.tenant import debox_home, resolve_tenant
    from debox.storage.catalog import StorageCatalog

    with StorageCatalog.for_tenant(resolve_tenant(debox_home(), "acme")) as cat:
        for kind, name in (("runtime", "runtimes/dev"), ("store", "runtimes/store")):
            cat.execute(
                "INSERT INTO scopes (id, name, kind, owner, created_at, updated_at) "
                "VALUES (?, ?, ?, 'runtimes', 'now', 'now')",
                (kind, name, kind),
            )
        cat.execute(
            "INSERT INTO scopes (id, name, kind, created_at, updated_at) "
            "VALUES ('t1', 'temp/scopes/t1', 'temp', 'now', 'now')"
        )
    got = ok(s.dispatch("artifacts.doctor", repair=True))
    assert got["missing"] == 0 and got["scopes"] == []
    assert ok(s.dispatch("artifacts.doctor"))["missing"] == 0
