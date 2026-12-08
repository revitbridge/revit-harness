"""Ground view IDs in Revit reads, from the planner's choices to the native receipt."""
import json
from unittest.mock import AsyncMock

import pytest
from revit_bridge.spec.models import projection_hash

from revit_harness import embed
from tests.fake_model import text_turn, tool_turn
from tests.fake_revit import model_handler
from tests.test_engine import data, harness
from tests.test_list_views import assert_unchecked_card, last_tool_result, native_reads, query
from tests.test_open_view import activations
from tests.test_turn_context import collect


NAME = "L1 - Architectural"
FLOOR = {"Id": 321, "Name": NAME, "Type": "FloorPlan", "Level": "L1"}
CEILING = {"Id": 322, "Name": NAME, "Type": "CeilingPlan", "Level": None}
OPTIONS = [{"label": NAME + " (FloorPlan, L1)", "value": 321},
           {"label": NAME + " (CeilingPlan)", "value": 322}]


def ask(options):
    return "ask", {"questions": [{"id": "view_id", "text": "Which view?", "options": options}]}


def by_id(n):
    return "open_view", {"view_id": n}


def test_shared_name_answer_activates_exact_id(harness, runner, model, revit, monkeypatch):
    """Mutations: exclude shared names, lose cross-filter candidates, lose answer IDs, skip approval,
    call the port with the name, or omit the ID/type/name from the gate projection."""
    revit.handler = model_handler(view_rows=[FLOOR, CEILING])
    h = harness()
    port = h.ports.revit
    opener = AsyncMock(wraps=port.open_view)
    monkeypatch.setattr(port, "open_view", opener)
    service = embed.Service(h, "person")
    sid = runner.run(service.thread_start())["thread_id"]
    # The selected ceiling plan appears only in shared_views, outside the items filter.
    model.script("planner", tool_turn(query(type="FloorPlan")), tool_turn(ask(OPTIONS)), tool_turn(by_id(322)))
    first = runner.run(collect(service.turn_start(sid, "Open " + NAME)))[-1]["data"]
    assert first["state"] == "form" and first["form"]["questions"][0]["options"] == OPTIONS
    planner = model.requests[0]
    tools = {t["function"]["name"]: t["function"] for t in planner["tools"]}
    schema = tools["open_view"]["parameters"]
    assert schema["properties"] == {"name": {"type": "string"}, "view_id": {"type": "integer"}}
    assert schema["minProperties"] == schema["maxProperties"] == 1
    assert schema["required"] == [] and schema["additionalProperties"] is False
    for source in (planner["messages"][0]["content"], tools["query"]["description"], tools["open_view"]["description"]):
        for instruction in ("shared_views", "ask tool", "<name> (<type>, <level>)", "integer view id as its value",
                            "open_view(view_id)", "already identifies one type"):
            assert instruction in source
    assert len(native_reads(revit)) == 1
    pending = runner.run(collect(service.turn_answer(sid, ["2"])))[-1]["data"]["card"]
    answer_block = json.loads(model.requests[-1]["messages"][-1]["content"].split("\n\n", 1)[1])
    assert answer_block["answers"][0]["answers"] == [{"id": "view_id", **OPTIONS[1]}]
    action = {"kind": "open_view", "name": NAME, "view_id": 322, "view_type": "CeilingPlan"}
    assert pending["spec"]["action"] == action and pending["card_id"] == projection_hash(pending["spec"])
    assert pending["card"] == "Activate view: L1 - Architectural (CeilingPlan, id 322)"
    assert pending["run_reason"] == "lean_needs_person" and service.awaiting_designer(sid)
    assert len(native_reads(revit)) == 2 and not activations(revit) and not port.gate._tokens
    opener.assert_not_awaited()
    done = runner.run(collect(service.approval_respond(sid, "approve", pending["card_id"])))[-1]["data"]
    receipt = done["execution"]
    assert receipt["success"] and (receipt["view_id"], receipt["view_name"]) == (322, NAME)
    opener.assert_awaited_once_with(view_id=322)
    assert activations(revit) == [{"view_id": 322}] and not service.has_pending_card(sid)
    token, = port.gate._tokens.values()
    assert token.used_at and token.projection_hash == projection_hash(action) and token.spec_hash == pending["card_id"]


@pytest.mark.parametrize("bad", [{"label": OPTIONS[0]["label"], "value": 123},
                                 {"label": OPTIONS[1]["label"], "value": 321}])
def test_ask_requires_exact_id_label_pair(bad, harness, runner, model, revit):
    """Mutations: accept invented IDs or a real ID paired with the wrong view's label."""
    revit.handler = model_handler(view_rows=[FLOOR, CEILING])
    h = harness()
    model.script("planner", tool_turn(query()), tool_turn(ask([bad, OPTIONS[1]])), text_turn("Which type?"))
    events = runner.run(h.collect(h.message, h.session(), "Open the architectural plan"))
    assert "must come from a Revit read" in last_tool_result(model.requests[-1])["message"]
    assert not data(events, "questions") and not data(events, "spec")


@pytest.mark.parametrize("source", ["never", "filtered", "truncated", "other-thread", "older-read", "name-validation"])
def test_only_ids_exposed_in_this_threads_latest_views_read(source, harness, runner, model, revit):
    """Mutations: validate against the entire native list, global or stale IDs, implicit reads or model input."""
    h = harness()
    session = h.session()
    if source == "truncated":
        revit.handler = model_handler(view_rows=[FLOOR, dict(FLOOR, Id=2, Name="Z" * 4000)])
        model.script("planner", tool_turn(query()), text_turn("Listed."))
        runner.run(h.collect(h.message, session, "List views"))
        result = last_tool_result(model.requests[-1])
        assert result["truncated"] and 2 not in {v["id"] for v in result["items"]}
    if source in ("other-thread", "older-read", "filtered"):
        lookup = h.session() if source == "other-thread" else session
        filters = {"name_contains": "Roof"} if source == "filtered" else {}
        model.script("planner", tool_turn(query(**filters)), text_turn("Listed."))
        runner.run(h.collect(h.message, lookup, "List views"))
    if source == "older-read":
        model.script("planner", tool_turn(query(name_contains="Roof")), text_turn("Listed roof views."))
        runner.run(h.collect(h.message, session, "List roof views"))
    if source == "name-validation":
        model.script("planner", tool_turn(("open_view", {"name": "Level 2"})))
        runner.run(h.collect(h.message, session, "Open Level 2"))
    model.script("planner", tool_turn(by_id(2)), text_turn("I need to query views first."))
    events = runner.run(h.collect(h.message, session, "Open view 2"))
    assert "query views first" in data(events, "tool")[-1]["error"].lower()
    assert not data(events, "spec") and not activations(revit)


@pytest.mark.parametrize("args", [{"name": "Level 1", "view_id": 1}, {"view_id": None}, {"view_id": True},
                                  {"view_id": 1.0}, {"view_id": "1"}, {"view_id": 0}, {"view_id": 2**63}])
def test_id_argument_is_exclusive_and_strict(args, harness, runner, model):
    """Mutations: silently prefer one selector, coerce booleans/strings/floats or accept invalid ElementIds."""
    h = harness()
    model.script("planner", tool_turn(query()), tool_turn(("open_view", args)), tool_turn(by_id(1)))
    events = runner.run(h.collect(h.message, h.session(), "Open the first plan"))
    assert data(events, "tool")[3]["status"] == "error"
    assert data(events, "spec")[0]["spec"]["action"]["view_id"] == 1


@pytest.mark.parametrize("language,title", [("en", "Activate view"), ("zh", "激活视图")])
def test_specific_type_opens_by_id_and_card_escapes_both_fields(language, title, harness, runner, model, revit):
    """Mutations: require an ask for an identified type, lose localization, trust model text, or hash the preview."""
    name = "L1\nEast"
    typ = "Floor\x1bPlan" + "x" * 200
    revit.handler = model_handler(view_rows=[dict(FLOOR, Name=name, Type=typ), dict(CEILING, Name=name)])
    h = harness()
    model.script("planner", tool_turn(query()), tool_turn(by_id(321)))
    events = runner.run(h.collect(h.message, h.session(), "Open the L1 architectural floor plan", language=language))
    card, = data(events, "spec")
    assert card["card"] == title + r": L1\nEast (Floor\u001bPlan" + "x" * 185 + " ... (210 characters), id 321)"
    assert card["spec"]["action"] == {"kind": "open_view", "name": name, "view_type": typ, "view_id": 321}
    assert card["card_id"] == projection_hash(card["spec"])
    assert not data(events, "questions") and not activations(revit) and len(native_reads(revit)) == 1


@pytest.mark.parametrize("language", ["en", "zh"])
def test_recorded_013_card_identity(language, harness, runner, model):
    """Mutation: serialize null by-ID fields into the historical by-name spec or projection."""
    h = harness()
    model.script("planner", tool_turn(("open_view", {"name": "Level 2"})))
    card, = data(runner.run(h.collect(h.message, h.session(), "Open Level 2", language=language)), "spec")
    assert card["card"] == "Activate view: Level 2"
    assert card["spec"]["action"] == {"kind": "open_view", "name": "Level 2"}
    if language == "en":
        # Recorded through the 0.1.3 planner on the default fake document with revit-bridge 0.14.0.
        assert card["card_id"] == "143846c9d007ec8de8e68b0d4623905c05d6e55a3aff3b2fa06f7b2d84935d05"


def test_legacy_port_inspected_once_and_shared_name_explained(harness, runner, model, revit, monkeypatch):
    """Mutations: probe by calling the port, inspect on each turn, pass the ID to a legacy port or suggest upgrading it."""
    import inspect

    h = harness()
    session = h.session()
    port = h.ports.revit
    open_native = port.open_view

    async def name_only(name):
        return await open_native(name)

    inspections = []
    signature = inspect.signature

    def count_signature(fn, *args, **kwargs):
        if fn is name_only:
            inspections.append(fn)
        return signature(fn, *args, **kwargs)

    monkeypatch.setattr(port, "open_view", name_only)
    monkeypatch.setattr(inspect, "signature", count_signature)
    model.script("planner", tool_turn(query()), tool_turn(by_id(3)), tool_turn(("open_view", {"name": "roof"})),
                 text_turn("Choose a unique name."), tool_turn(("open_view", {"name": "Level 2"})))
    first = runner.run(h.collect(h.message, session, "Open Roof"))
    assert not data(first, "spec") and not activations(revit)
    assert "name only" in last_tool_result(model.requests[2])["message"]
    shared = last_tool_result(model.requests[3])["message"]
    assert "Roof (FloorPlan, id 3)" in shared and "ROOF (CeilingPlan, id 4)" in shared
    prompt = model.requests[0]["messages"][0]["content"]
    assert "switch in Revit or rename one" in prompt and "0.7.0" not in prompt + shared
    assert data(runner.run(h.collect(h.message, session, "Open Level 2")), "spec")
    assert data(runner.run(h.collect(h.confirm, session)), "execution")[0]["success"]
    assert activations(revit) == [{"name": "Level 2"}] and inspections == [name_only]


@pytest.mark.parametrize("mode", ["no_view_id", "renamed", "wrong_id", "removed"])
def test_post_approval_by_id_receipt(mode, harness, runner, model, revit):
    """Mutations: send to an old add-in, lose the native failure, ignore a wrong ID, fail a rename,
    retain a spent card, or offer another by-ID switch after no_view_id."""
    h = harness()
    session = h.session()
    revit.handler = model_handler(view_rows=[FLOOR, CEILING], activate_view_by_id=mode != "no_view_id")
    model.script("planner", tool_turn(query()), tool_turn(by_id(321)))
    card, = data(runner.run(h.collect(h.message, session, "Open the architectural floor plan")), "spec")
    if mode == "renamed":
        revit.handler = model_handler(view_rows=[dict(FLOOR, Name="New\nName")])
    if mode == "removed":
        revit.handler = model_handler(view_rows=[CEILING])
    if mode == "wrong_id":
        handle = revit.handler

        def wrong(request):
            result = handle(request)
            if request["method"] == "activate_view_in_revit":
                result["result"]["view_id"] = 322
            return result

        revit.handler = wrong
    events = runner.run(h.collect(h.confirm, session, expected=card["card_id"]))
    receipt, = data(events, "execution")
    report, = data(events, "token")
    assert receipt["success"] is (mode == "renamed") and h.pending(session) is None
    assert ("0.7.0" in report) is (mode == "no_view_id")
    if mode == "no_view_id":
        assert receipt["error"] == mode and not activations(revit)
        assert "updating the add-in to 0.7.0 or later lets me open it" in report.lower()
        assert "Switch in Revit or rename one" in report
        assert NAME + " (FloorPlan, id 321)" in report and NAME + " (CeilingPlan, id 322)" in report
        model.script("planner", tool_turn(by_id(321)), text_turn("Switch in Revit or rename one."))
        again = runner.run(h.collect(h.message, session, "Try again"))
        tool = next(t["function"] for t in model.requests[-1]["tools"] if t["function"]["name"] == "open_view")
        assert "view_id" not in tool["parameters"]["properties"] and not data(again, "spec")
    else:
        assert activations(revit) == [{"view_id": 321}]
        if mode == "renamed":
            assert receipt["view_name"] == "New\nName" and r"The view is now named New\nName" in report
        elif mode == "wrong_id":
            assert receipt["error"] == "view_id_mismatch" and "322" in report and "321" in report
        else:
            assert "View id 321 was not found or cannot be opened." in report


def test_unavailable_id_read_does_not_block_by_name(harness, runner, model, revit, monkeypatch):
    """Mutation: trust a previously queried ID through a read failure, retry it or also refuse the name."""
    h = harness()
    session = h.session()
    model.script("planner", tool_turn(query()), text_turn("Listed."), tool_turn(by_id(2)),
                 tool_turn(("open_view", {"name": "Level 2"})))
    runner.run(h.collect(h.message, session, "List views"))
    fail = AsyncMock(side_effect=embed.ApiError(422, "views_read_failed"))
    monkeypatch.setattr(h.ports.revit, "list_views", fail)
    events = runner.run(h.collect(h.message, session, "Switch to the second view"))
    assert "query views first" in data(events, "tool")[1]["error"].lower()
    assert_unchecked_card(events, "Level 2")
    fail.assert_awaited_once()
    assert not activations(revit)


def test_cross_filter_candidate_retains_its_exact_name(harness, runner, model, revit):
    """Mutation: label or approve a case-insensitive sibling with the matching row's spelling."""
    h = harness()
    session = h.session()
    options = [dict(label="Roof (FloorPlan, Roof)", value=3), dict(label="ROOF (CeilingPlan, Roof)", value=4)]
    model.script("planner", tool_turn(query(type="FloorPlan", name_contains="Roof")), tool_turn(ask(options)),
                 tool_turn(by_id(4)))
    events = runner.run(h.collect(h.message, session, "Switch to Roof"))
    result = last_tool_result(model.requests[1])
    detail, = [v for v in result["shared_views"]["Roof"] if v["id"] == 4]
    assert detail["name"] == "ROOF"
    form, = data(events, "questions")
    answer = {"ask_id": form["ask_id"], "items": [{"id": "view_id", **options[1]}]}
    card, = data(runner.run(h.collect(h.message, session, "Ceiling plan", answers=answer)), "spec")
    assert card["card"] == "Activate view: ROOF (CeilingPlan, id 4)"
