"""Wire measurements and mutations of the document-change protocol."""
import json
import pytest
from revit_bridge.execution import DOCUMENT_PROBE
from revit_bridge.snapshot.query import LEVELS_CODE
from revit_harness.errors import ApiError
from tests.fake_model import text_turn, tool_turn
from tests.fake_revit import LEVELS_RESULT, SNAPSHOT_RESULT, WALL
from tests.test_engine import harness
from tests.test_mcp_server import anyio_backend
from tests.test_snapshot_reuse import levels


STATE = "get_document_state"
CHANGES = "get_document_changes"
CAPS = "get_bridge_capabilities"
CODE = "send_code_to_revit"
FLOOR = {"type_name": "Generic slab", "level_name": "L1", "x": 0, "y": 0, "width": 1000, "length": 2000}


def snapshots(fake):
    return sum("CategoryNames" in r["params"].get("code", "") for r in fake.requests)


def floors(fake):
    original = fake.handler

    def handle(request):
        code = request.get("params", {}).get("code", "")
        if code.startswith("var types = ") and "typeof(FloorType)" in code:
            return fake.code_result(request["id"], [{"Name": "Generic slab", "Id": 10}])
        if "Exists = exists" in code:
            return fake.code_result(request["id"], [{"Id": 4242, "Exists": True, "Matches": True, "Category": "Floors"}])
        return original(request)

    fake.handler = handle


def change_snapshot_fingerprint(fake, field):
    original = fake.handler
    document = SNAPSHOT_RESULT["Document"]
    levels = LEVELS_RESULT
    if field == "title":
        document = {**document, "Title": "Renamed project"}
    else:
        levels = [levels[0], {**levels[1], "ElevationMm": 3700.}]

    def edited(request):
        code = request["params"].get("code", "")
        if "CategoryNames" in code:
            return fake.code_result(request["id"], {**SNAPSHOT_RESULT, "Document": document, "Levels": levels})
        if code == DOCUMENT_PROBE:
            return fake.code_result(request["id"], document)
        if code == LEVELS_CODE:
            return fake.code_result(request["id"], levels)
        return original(request)

    fake.handler = edited


def test_matching_clock_cannot_hide_changed_fingerprint(harness, runner, revit, monkeypatch):
    """A matching clock still requires a fresh pack fingerprint."""
    revit.document_changes = True
    floors(revit)
    h = harness()
    monkeypatch.setattr(h.ports.revit, "checked_client", None)
    session = h.session()
    runner.run(h.collect(h.prepare_call, session, "create_floor", FLOOR))
    revit.requests.clear()
    change_snapshot_fingerprint(revit, "elevation")
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.confirm, session))
    assert caught.value.payload["error"] == "card_changed" and h.pending(session) is None
    assert not any("Floor.Create(" in r["params"].get("code", "") for r in revit.requests)


def test_document_switch_in_the_write_request_skips_body(harness, runner, revit):
    revit.document_changes = True
    h = harness()
    session = h.session()
    runner.run(h.collect(h.prepare_call, session, "create_wall", WALL))
    original_answer, original_handler = revit._answer, revit.handler
    bodies = []

    def switched_on_arrival(request):
        if "Wall.Create(" in request["params"].get("code", ""):
            revit.switch_document()
        return original_answer(request)

    def model(request):
        if "Wall.Create(" in request["params"].get("code", ""):
            bodies.append(request)
        return original_handler(request)

    revit._answer, revit.handler = switched_on_arrival, model
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.confirm, session))
    assert caught.value.payload["error"] == "card_changed"
    assert revit.document_id != "doc-1" and not bodies and not h.pending(session)


def test_named_view_card_refuses_same_title_document_switch(harness, runner, model, revit):
    """Mutation: dispatch a native command against a different document after approving a view name."""
    revit.document_changes = True
    h = harness()
    session = h.session()
    model.script("planner", tool_turn(("open_view", {"name": "Level 2"})))
    runner.run(h.collect(h.message, session, "Open Level 2"))
    revit.switch_document()
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.confirm, session))
    assert caught.value.payload["error"] == "card_changed" and revit.request_counts["activate_view_in_revit"] == 0


def test_reused_number_after_an_observed_rollback_cannot_approve_an_older_card(harness, runner, revit):
    """Mutation: distrust just the poll that detected a regression and then approve an old card at its reused number."""
    revit.document_changes = True
    h = harness()
    session = h.session()
    runner.run(h.collect(h.prepare_call, session, "create_wall", WALL))
    revit.outside_edit(added=[17])
    levels(h, runner)
    revit.events.clear()
    revit.change_seq = 0
    levels(h, runner)
    original = revit.handler

    def other_levels(request):
        if "CategoryNames" in request["params"].get("code", ""):
            return revit.code_result(request["id"], {**SNAPSHOT_RESULT, "Levels": []})
        return original(request)

    revit.handler = other_levels
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.confirm, session))
    assert caught.value.payload["error"] == "card_changed"


@pytest.mark.parametrize("missing", [STATE])
def test_unknown_method_disables_tracking_until_reconnect(missing, harness, runner, revit, local):
    """Mutation: continually retry an unknown method, or carry the negative cache across a reconnect."""
    revit.document_changes = True
    h = harness()
    original = revit.handler

    def absent(request):
        if request["method"] == missing:
            return revit.error(request["id"], -32601, "Method not found")
        return original(request)

    revit.handler = absent
    levels(h, runner)
    revit.outside_edit(added=[123])
    levels(h, runner)
    levels(h, runner)
    assert revit.request_counts[missing] == 1 and revit.request_counts[CAPS] == 1
    revit.handler = original
    runner.run(local.disconnect())
    levels(h, runner)
    assert revit.request_counts[CAPS] == 2 and h.ports.writes.snapshot.stamp.change_seq == 1


def test_planner_reuses_counts_refreshes_only_changed_ui_and_summarizes_transactions(harness, runner, model, revit):
    """Mutations: replay old UI facts, resample stable counts, repeat a previous turn's events, or dump IDs."""
    revit.document_changes = True
    original = revit.handler

    def counts(request):
        if "Category = name, Count = n" in request["params"].get("code", ""):
            return revit.code_result(request["id"], [{"Category": "OST_Walls", "Count": 7}])
        return original(request)

    revit.handler = counts
    h = harness()
    session = h.session()

    def facts():
        model.script("planner", text_turn("OK"))
        runner.run(h.collect(h.message, session, "Describe the project"))
        return json.loads(model.requests[-1]["messages"][-1]["content"].split("\n\n", 1)[1])["project"]

    assert facts()["selection_count"] == 0
    revit.requests.clear()
    assert facts()["counts"]["OST_Walls"] == 7 and revit.request_counts == {STATE: 1}
    revit.active_view_id = 2
    revit.change_selection(91)
    revit.requests.clear()
    changed = facts()
    assert changed["active_view"]["name"] == "Level 2" and changed["selection_count"] == 1
    assert revit.request_counts == {STATE: 1, CODE: 2} and not snapshots(revit)
    revit.outside_edit(added=range(1000, 1100), transactions=["External transaction"])
    assert facts()["changed_since_last_turn"] == dict(events=1, added=100, modified=0, deleted=0,
                                                       transactions=["External transaction"], unavailable_events=0)
    assert facts()["changed_since_last_turn"]["events"] == 0
