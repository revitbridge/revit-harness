"""Selection attribution through confirmation, readback and subsequent cards."""
import hashlib
from copy import deepcopy
from dataclasses import astuple
from pathlib import Path

import pytest
from revit_bridge.spec.models import projection_hash

from revit_harness import lean_context
from revit_harness.errors import ApiError
from tests.fake_model import tool_turn
from tests.test_engine import data, harness
from tests.test_lean import run


BOX = {"corner1_mm": "0,0,0", "corner2_mm": "900,900,900"}
FILTER = {"category": "OST_Walls"}
LABEL = "Matches the selection the assistant set with"


@pytest.fixture
def propose(model, runner):
    def card(h, session, tool="zoom_to_elements", params=None):
        model.script("planner", tool_turn(run(params or {}, tool)))
        events = runner.run(h.collect(h.message, session, f"Use {tool}."))
        return data(events, "spec")[0]
    return card


def read_positions(revit):
    return [i for i, request in enumerate(revit.requests)
            if "count = ids.Count," in request.get("params", {}).get("code", "")
            and "document_id = document.GetHashCode()" in request["params"]["code"]]


@pytest.mark.parametrize("tool,params", [
    ("select_elements", {"element_ids": "42", "mode": "add"}),
    ("select_in_box", BOX), ("select_by_filter", FILTER), ("clear_selection", {}),
])
def test_builtin_writer_samples_once_after_confirmation(harness, runner, revit, selection, tool, params):
    h = harness()
    session = h.session()
    original = revit.handler

    def handle(request):
        code = request.get("params", {}).get("code", "")
        if "details = true" in code:
            return revit.code_result(request["id"], {"document_id": "doc-1", "items": [
                {"id": "42", "name": "Wall", "category": "OST_Walls", "family": "Basic", "level": "L1"}]})
        if ".SetElementIds(" in code:
            ids = [] if tool == "clear_selection" else ["43", "42"]
            selection.update(ids=ids, count=len(ids))
        return original(request)

    revit.handler = handle
    runner.run(h.collect(h.prepare_call, session, tool, params))
    assert not read_positions(revit) and session.assistant_selection is None
    events = runner.run(h.collect(h.confirm, session))
    assert data(events, "execution")[0]["success"]
    read, = read_positions(revit)
    write, = [i for i, r in enumerate(revit.requests) if ".SetElementIds(" in r.get("params", {}).get("code", "")]
    assert write < read
    cleared = tool == "clear_selection"
    payload = b'["doc-1",[]]' if cleared else b'["doc-1",[42,43]]'
    assert astuple(session.assistant_selection) == (tool, 0 if cleared else 2, hashlib.sha256(payload).digest())


def test_latest_writer_in_hashed_event_and_gate_card(harness, runner, propose, selection):
    h = harness()
    session = h.session()
    for tool, params in (("select_by_filter", FILTER), ("select_in_box", BOX)):
        propose(h, session, tool, params)
        assert data(runner.run(h.collect(h.confirm, session)), "execution")[0]["success"]
    selection["ids"].reverse()
    card = propose(h, session)
    label = f"{LABEL} select_in_box in this conversation"
    assert card["spec"]["selection"]["set_by"] == {"tool": "select_in_box", "count": 2}
    assert label in card["card"].splitlines()
    plain = propose(h, h.session())
    assert "set_by" not in plain["spec"]["selection"] and LABEL not in plain["card"]
    without_source = deepcopy(card["spec"])
    del without_source["selection"]["set_by"]
    assert projection_hash(without_source) != card["card_id"] == projection_hash(card["spec"])
    events = runner.run(h.collect(h.confirm, session, expected=card["card_id"]))
    assert data(events, "execution")[0]["success"]
    issued, = [c for c in h.ports.revit.gate._tokens.values() if c.spec_hash == card["card_id"]]
    assert label in issued.card.splitlines()


@pytest.mark.parametrize("when,change", [
    ("proposal", {"ids": ["42", "44"]}), ("confirmation", {"document_id": "doc-2"}),
    ("confirmation", {"ids": [], "count": 0}), ("confirmation", {"ids": None, "count": 5001}),
])
def test_changed_selection_stays_unlabelled_after_restore(harness, runner, propose, selection, when, change):
    h = harness()
    session = h.session()
    propose(h, session, "select_by_filter", FILTER)
    runner.run(h.collect(h.confirm, session))
    assert "set_by" in propose(h, session)["spec"]["selection"]
    previous = selection.copy()
    selection.update(change)
    if when == "confirmation":
        with pytest.raises(ApiError) as exc:
            runner.run(h.collect(h.confirm, session))
        assert exc.value.payload["error"] == "selection_changed"
    else:
        assert "set_by" not in propose(h, session)["spec"]["selection"]
    selection.update(previous)
    restored = propose(h, session)
    assert "set_by" not in restored["spec"]["selection"] and LABEL not in restored["card"]


@pytest.mark.parametrize("unreadable", [{"failed": True}, {"ids": ["42"]}, {"ids": None, "count": 5001}])
def test_failed_readback_forgets_previous_writer(harness, runner, propose, selection, unreadable):
    h = harness()
    session = h.session()
    propose(h, session, "select_by_filter", FILTER)
    runner.run(h.collect(h.confirm, session))
    assert "set_by" in propose(h, session)["spec"]["selection"]
    propose(h, session, "select_in_box", BOX)
    previous = selection.copy()
    selection.update(unreadable)
    events = runner.run(h.collect(h.confirm, session))
    assert data(events, "execution")[0]["success"] and not data(events, "error")
    selection.clear()
    selection.update(previous)
    assert "set_by" not in propose(h, session)["spec"]["selection"]


def test_readback_deadline_preserves_write_and_forgets_previous_writer(harness, runner, propose, selection, monkeypatch):
    h = harness()
    session = h.session()
    propose(h, session, "select_by_filter", FILTER)
    runner.run(h.collect(h.confirm, session))
    assert "set_by" in propose(h, session)["spec"]["selection"]
    propose(h, session, "select_in_box", BOX)
    assert lean_context.SELECTION_READBACK_SECONDS == 5
    monkeypatch.setattr(lean_context, "SELECTION_READBACK_SECONDS", 0)
    events = runner.run(h.collect(h.confirm, session))
    assert data(events, "execution")[0]["success"] and not data(events, "error")
    assert session.assistant_selection is None
    assert "set_by" not in propose(h, session)["spec"]["selection"]


def test_override_installed_during_writer_origin_check(harness, runner, propose, selection, revit, monkeypatch):
    h = harness()
    session = h.session()
    propose(h, session, "select_in_box", BOX)
    port = h.ports.revit
    origin = port.pack_origin

    def install_override(name):
        kind, source = origin(name)
        assert (name, kind) == ("select_in_box", "builtin")
        port.store.user_dir.mkdir(parents=True, exist_ok=True)
        (port.store.user_dir / source.name).write_bytes(source.read_bytes())
        return kind, source

    with monkeypatch.context() as patch:
        patch.setattr(port, "pack_origin", install_override)
        receipt, = data(runner.run(h.collect(h.confirm, session)), "execution")
    # BuiltinStore refuses a newly shadowed pack before dispatch.
    assert not receipt["success"] and "not found" in receipt["error"]
    assert not any(".SetElementIds(" in r.get("params", {}).get("code", "") for r in revit.requests)
    assert "set_by" not in propose(h, session)["spec"]["selection"]


@pytest.mark.parametrize("kind", ["shadow", "unrelated", "failed"])
def test_only_successful_builtin_writers_are_sampled(harness, runner, propose, revit, selection, kind):
    h = harness()
    session = h.session()
    tool = "set_section_box" if kind == "unrelated" else "select_in_box"
    propose(h, session, tool, BOX)
    if kind == "shadow":
        # An override installed after proposal is the pack confirmation will execute.
        store = h.ports.revit.store
        store.user_dir.mkdir(parents=True, exist_ok=True)
        source = store.path_of(tool)
        (store.user_dir / source.name).write_bytes(source.read_bytes())
    elif kind == "failed":
        original = revit.handler

        def fail_write(request):
            if ".SetElementIds(" in request.get("params", {}).get("code", ""):
                return revit.code_result(request["id"], None, success=False, error="Write failed")
            return original(request)

        revit.handler = fail_write
    receipt, = data(runner.run(h.collect(h.confirm, session)), "execution")
    assert receipt["success"] is (kind != "failed")
    assert not read_positions(revit)
    assert "set_by" not in propose(h, session)["spec"]["selection"]


def test_selection_protocol_documentation():
    root = Path(__file__).resolve().parents[1]
    readme = (root / "README.md").read_text(encoding="utf-8")
    release = (root / "CHANGELOG.md").read_text(encoding="utf-8").split("## [0.1.0] - 2026-12-08\n")[1].split("\n## ")[0]
    assert "advisory" in readme
    for field in ("selection.set_by", "awaiting_designer(thread_id)", "any_awaiting_designer()"):
        assert field in readme and field in release
