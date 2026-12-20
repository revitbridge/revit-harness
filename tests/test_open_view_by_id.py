"""Ground view IDs in Revit reads, from the planner's choices to the native receipt."""
from unittest.mock import AsyncMock

import pytest
from revit_bridge.mention_cache import DOCUMENT_STAMP
from revit_harness import embed
from tests.fake_model import text_turn, tool_turn
from tests.fake_revit import model_handler
from tests.test_engine import data, harness
from tests.test_list_views import query
from tests.test_open_view import activations
NAME = "L1 - Architectural"
FLOOR = {"Id": 321, "Name": NAME, "Type": "FloorPlan", "Level": "L1"}
CEILING = {"Id": 322, "Name": NAME, "Type": "CeilingPlan", "Level": None}
ADDIN_HINT = ("this add-in opens views by name only; updating the add-in to 0.7.0 or later lets me open "
              "a view that shares its name")


def ask(options):
    return "ask", {"questions": [{"id": "view_id", "text": "Which view?", "options": options}]}


def by_id(n):
    return "open_view", {"view_id": n}


def test_post_approval_by_id_receipt(harness, runner, model, revit, monkeypatch):
    """Mutations: send to an old add-in, lose the native failure, ignore a wrong ID/type, fail a rename,
    retain a spent card, or offer another by-ID switch after no_view_id."""
    mode = "no_view_id"
    h = harness()
    session = h.session()
    revit.handler = model_handler(view_rows=[FLOOR, CEILING], activate_view_by_id=mode != "no_view_id")
    monkeypatch.delattr(type(h.ports.revit), "view_id_supported")
    model.script("planner", tool_turn(query()), tool_turn(by_id(321)))
    card, = data(runner.run(h.collect(h.message, session, "Open the architectural floor plan")), "spec")
    events = runner.run(h.collect(h.confirm, session, expected=card["card_id"]))
    receipt, = data(events, "execution")
    report, = data(events, "token")
    assert receipt["success"] is (mode == "renamed") and h.pending(session) is None
    assert ("0.7.0" in report) is (mode == "no_view_id")
    assert receipt["error"] == mode and not activations(revit)
    assert ADDIN_HINT in report.lower()
    assert "Switch in Revit or rename one" in report
    assert NAME + " (FloorPlan, id 321)" in report and NAME + " (CeilingPlan, id 322)" in report
    model.script("planner", tool_turn(by_id(321)), text_turn("Switch in Revit or rename one."))
    again = runner.run(h.collect(h.message, session, "Try again"))
    tool = next(t["function"] for t in model.requests[-1]["tools"] if t["function"]["name"] == "open_view")
    assert "view_id" not in tool["parameters"]["properties"] and not data(again, "spec")
    assert ADDIN_HINT in data(again, "tool")[-1]["error"].lower()


def test_document_changes_before_approval(harness, runner, model, revit):
    """Mutation: issue the token, keep the stale card/IDs, or activate an identical view in another document."""
    h = harness()
    session = h.session()
    revit.handler = model_handler(view_rows=[FLOOR])
    model.script("planner", tool_turn(query()), tool_turn(by_id(321)))
    card, = data(runner.run(h.collect(h.message, session, "Open plan")), "spec")
    revit.handler = model_handler(view_rows=[FLOOR], document_id="doc-2")
    before = len(revit.requests)
    with pytest.raises(embed.ApiError) as exc:
        runner.run(h.collect(h.confirm, session, expected=card["card_id"]))
    assert (exc.value.status, exc.value.payload["error"]) == (409, "card_changed")
    assert [r["params"]["code"] for r in revit.requests[before:]] == [DOCUMENT_STAMP]
    assert h.pending(session) is None and session.spec is None and not session.model_card
    assert not session.queried_views and not h.ports.revit.gate._tokens and not activations(revit)


def test_host_without_code_reader_uses_receipt_type_check(harness, runner, model, monkeypatch):
    """Mutation: require a new add-in method from hosts or omit type verification without a code reader."""
    h = harness()
    session = h.session()
    model.script("planner", tool_turn(query()), tool_turn(by_id(2)))
    runner.run(h.collect(h.message, session, "Open Level 2"))
    port = h.ports.revit
    monkeypatch.setattr(port, "client", AsyncMock(return_value=object()))
    monkeypatch.setattr(port, "open_view", AsyncMock(return_value={"view_id": 2, "view_name": "B", "view_type": "Section"}))
    receipt, = data(runner.run(h.collect(h.confirm, session)), "execution")
    assert not receipt["success"] and receipt["error"] == "view_changed"


def test_id_option_limit(harness, runner, model, revit):
    """Mutations: accept an ID a browser can round, or reject the largest exactly representable option."""
    limit = 2**53 - 1
    revit.handler = model_handler(view_rows=[dict(FLOOR, Id=limit), dict(CEILING, Id=limit + 1), dict(FLOOR, Id=1)])
    options = [dict(label=NAME + f" (FloorPlan, L1, id {n})", value=n) for n in (1, limit)]
    h = harness()
    session = h.session()
    model.script("planner", tool_turn(query()), tool_turn(by_id(limit + 1)), tool_turn(ask(options)), tool_turn(by_id(limit)))
    events = runner.run(h.collect(h.message, session, "Choose a plan"))
    assert f"option limit of {limit}" in data(events, "tool")[3]["error"]
    assert "unique view name or switch in Revit" in data(events, "tool")[3]["error"]
    form, = data(events, "questions")
    answer = {"ask_id": form["ask_id"], "items": [{"id": "view_id", **options[1]}]}
    card, = data(runner.run(h.collect(h.message, session, "Second plan", answers=answer)), "spec")
    assert card["spec"]["action"]["view_id"] == limit
