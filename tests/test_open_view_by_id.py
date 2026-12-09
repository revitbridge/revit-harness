"""Ground view IDs in Revit reads, from the planner's choices to the native receipt."""
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from revit_bridge.mention_cache import DOCUMENT_STAMP
from revit_bridge.spec.models import projection_hash

from revit_harness import embed
from revit_harness.engine import answers_for
from tests.fake_model import text_turn, tool_turn
from tests.fake_revit import model_handler
from tests.test_engine import data, harness
from tests.test_list_views import assert_unchecked_card, last_tool_result, native_reads, query
from tests.test_open_view import activations
from tests.test_turn_context import collect


NAME = "L1 - Architectural"
FLOOR = {"Id": 321, "Name": NAME, "Type": "FloorPlan", "Level": "L1"}
CEILING = {"Id": 322, "Name": NAME, "Type": "CeilingPlan", "Level": None}
OPTIONS = [{"label": NAME + " (FloorPlan, L1, id 321)", "value": 321},
           {"label": NAME + " (CeilingPlan, id 322)", "value": 322}]
ADDIN_HINT = ("this add-in opens views by name only; updating the add-in to 0.7.0 or later lets me open "
              "a view that shares its name")


def ask(options):
    return "ask", {"questions": [{"id": "view_id", "text": "Which view?", "options": options}]}


def by_id(n):
    return "open_view", {"view_id": n}


def list_in_turn(h, session, runner, model, **filters):
    model.script("planner", tool_turn(query(**filters)), text_turn("Listed."))
    runner.run(h.collect(h.message, session, "List views"))


def open_schema(request):
    return next(t["function"]["parameters"] for t in request["tools"] if t["function"]["name"] == "open_view")


def test_shared_name_answer_activates_exact_id(harness, runner, model, revit, monkeypatch):
    """Mutations: restore min/maxProperties, lose exactly-one guidance or cross-filter choices,
    lose the typed answer, skip approval, or drop document/ID/type/name from the gate projection."""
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
    assert "minProperties" not in schema and "maxProperties" not in schema
    assert "exactly one of name or view_id" in tools["open_view"]["description"]
    assert schema["required"] == [] and schema["additionalProperties"] is False
    for source in (planner["messages"][0]["content"], tools["query"]["description"], tools["open_view"]["description"]):
        for instruction in ("shared_views", "ask tool", "integer view id as each option value",
                            "open_view(view_id)", "already identifies one type"):
            assert instruction in source
    assert len(native_reads(revit)) == 1
    pending = runner.run(collect(service.turn_answer(sid, ["2"])))[-1]["data"]["card"]
    answer_block = json.loads(model.requests[-1]["messages"][-1]["content"].split("\n\n", 1)[1])
    assert answer_block["answers"][0]["answers"] == [{"id": "view_id", **OPTIONS[1]}]
    action = {"kind": "open_view", "name": NAME, "view_id": 322, "view_type": "CeilingPlan", "document_id": "doc-1"}
    assert pending["spec"]["action"] == action and pending["card_id"] == projection_hash(pending["spec"])
    assert pending["card"] == "Activate view: id 322, CeilingPlan - L1 - Architectural"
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


def test_ask_refuses_an_invented_view_id(harness, runner, model, revit):
    """Mutation: accept an ID no read returned."""
    revit.handler = model_handler(view_rows=[FLOOR, CEILING])
    h = harness()
    bad = {"label": OPTIONS[0]["label"], "value": 123}
    model.script("planner", tool_turn(query()), tool_turn(ask([bad, OPTIONS[1]])), text_turn("Which type?"))
    events = runner.run(h.collect(h.message, h.session(), "Open the architectural plan"))
    assert "must come from a Revit read" in last_tool_result(model.requests[-1])["message"]
    assert not data(events, "questions") and not data(events, "spec")


@pytest.mark.parametrize("label", [None, NAME, NAME + " (CeilingPlan, id 321)", NAME + "\uff08\u697c\u5c42\u5e73\u9762\uff09",
                                   NAME + " (FloorPlan, Level 1)"])
def test_the_harness_writes_view_choice_labels(label, harness, runner, model, revit):
    """Mutations: show the model's wording, another view's label, a translated label or a label without the ID."""
    revit.handler = model_handler(view_rows=[FLOOR, CEILING])
    h = harness()
    first = {"value": 321} if label is None else {"label": label, "value": 321}
    model.script("planner", tool_turn(query()), tool_turn(ask([first, {"value": 322}])))
    events = runner.run(h.collect(h.message, h.session(), "Open the architectural plan"))
    assert data(events, "questions")[0]["questions"][0]["options"] == OPTIONS
    assert len(model.requests) == 2  # no refused attempt, no repair round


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


@pytest.mark.parametrize("args", [{}, {"name": "Level 1", "view_id": 1}, {"view_id": None}, {"view_id": True},
                                  {"view_id": 1.0}, {"view_id": "1"}, {"view_id": 0}, {"view_id": 2**63}])
def test_id_argument_is_exclusive_and_strict(args, harness, runner, model):
    """Mutations: silently prefer one selector, coerce booleans/strings/floats or accept invalid ElementIds."""
    h = harness()
    model.script("planner", tool_turn(query()), tool_turn(("open_view", args)), tool_turn(by_id(1)))
    events = runner.run(h.collect(h.message, h.session(), "Open the first plan"))
    assert data(events, "tool")[3]["status"] == "error"
    assert data(events, "spec")[0]["spec"]["action"]["view_id"] == 1


@pytest.mark.parametrize("language", ["en", "zh"])
def test_specific_type_opens_by_id_and_card_escapes_both_fields(language, harness, runner, model, revit):
    """Mutations: put name first, translate the label, drop escaping/bounds, or hash the preview."""
    name = "id 322, Section - L1\n" + "x" * 220
    typ = "Floor\x1bPlan" + "x" * 200
    revit.handler = model_handler(view_rows=[dict(FLOOR, Name=name, Type=typ), dict(CEILING, Name=name)])
    h = harness()
    model.script("planner", tool_turn(query()), tool_turn(by_id(321)))
    events = runner.run(h.collect(h.message, h.session(), "Open the L1 architectural floor plan", language=language))
    card, = data(events, "spec")
    assert card["card"] == ("Activate view: id 321, Floor\\u001bPlan" + "x" * 185 + " ... (210 characters) - "
                            + r"id 322, Section - L1\n".ljust(200, "x") + f" ... ({len(name)} characters)")
    assert card["spec"]["action"] == {"kind": "open_view", "name": name, "view_type": typ, "view_id": 321,
                                      "document_id": "doc-1"}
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
    """Mutations: remember legacy IDs, probe an ineligible port, alter 0.1.3 guidance or suggest upgrading it."""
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
    probe = AsyncMock(return_value=True)
    monkeypatch.setattr(port, "view_id_supported", probe)
    monkeypatch.setattr(inspect, "signature", count_signature)
    model.script("planner", tool_turn(query()), tool_turn(by_id(3)), tool_turn(("open_view", {"name": "roof"})),
                 text_turn("Choose a unique name."), tool_turn(("open_view", {"name": "Level 2"})))
    first = runner.run(h.collect(h.message, session, "Open Roof"))
    assert not data(first, "spec") and not activations(revit)
    assert not session.queried_views and session.views_document_id is None
    probe.assert_not_awaited()
    assert "name only" in last_tool_result(model.requests[2])["message"]
    shared = last_tool_result(model.requests[3])["message"]
    assert "Roof (FloorPlan, id 3)" in shared and "ROOF (CeilingPlan, id 4)" in shared
    prompt = model.requests[0]["messages"][0]["content"]
    assert "When several views fit the request, use ask with their exact names as option values." in prompt
    assert "switch in Revit or rename one" in prompt and "0.7.0" not in prompt + shared
    assert data(runner.run(h.collect(h.message, session, "Open Level 2")), "spec")
    assert data(runner.run(h.collect(h.confirm, session)), "execution")[0]["success"]
    assert activations(revit) == [{"name": "Level 2"}] and inspections == [name_only]


@pytest.mark.parametrize("mode", ["no_view_id", "renamed", "wrong_id", "changed_type", "removed"])
def test_post_approval_by_id_receipt(mode, harness, runner, model, revit, monkeypatch):
    """Mutations: send to an old add-in, lose the native failure, ignore a wrong ID/type, fail a rename,
    retain a spent card, or offer another by-ID switch after no_view_id."""
    h = harness()
    session = h.session()
    revit.handler = model_handler(view_rows=[FLOOR, CEILING], activate_view_by_id=mode != "no_view_id")
    if mode == "no_view_id":
        monkeypatch.delattr(type(h.ports.revit), "view_id_supported")
    model.script("planner", tool_turn(query()), tool_turn(by_id(321)))
    card, = data(runner.run(h.collect(h.message, session, "Open the architectural floor plan")), "spec")
    if mode == "renamed":
        revit.handler = model_handler(view_rows=[dict(FLOOR, Name="New\nName")])
    if mode == "changed_type":
        revit.handler = model_handler(view_rows=[dict(FLOOR, Name="Section B", Type="Section")])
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
        assert ADDIN_HINT in report.lower()
        assert "Switch in Revit or rename one" in report
        assert NAME + " (FloorPlan, id 321)" in report and NAME + " (CeilingPlan, id 322)" in report
        model.script("planner", tool_turn(by_id(321)), text_turn("Switch in Revit or rename one."))
        again = runner.run(h.collect(h.message, session, "Try again"))
        tool = next(t["function"] for t in model.requests[-1]["tools"] if t["function"]["name"] == "open_view")
        assert "view_id" not in tool["parameters"]["properties"] and not data(again, "spec")
        assert ADDIN_HINT in data(again, "tool")[-1]["error"].lower()
    else:
        assert activations(revit) == [{"view_id": 321}]
        if mode == "renamed":
            assert receipt["view_name"] == "New\nName" and r"The view is now named New\nName" in report
        elif mode == "wrong_id":
            assert receipt["error"] == "view_id_mismatch" and "322" in report and "321" in report
        elif mode == "changed_type":
            message = ("Revit opened Section B (Section, id 321). The approved view was a FloorPlan. "
                       "The active document may have changed.")
            assert receipt["error"] == "view_changed" and receipt["message"] == message
            assert message in report and "now named" not in report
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
    shown = form["questions"][0]["options"]
    assert [o["label"] for o in shown] == ["Roof (FloorPlan, Roof, id 3)", "ROOF (CeilingPlan, Roof, id 4)"]
    answer = {"ask_id": form["ask_id"], "items": [{"id": "view_id", **shown[1]}]}
    card, = data(runner.run(h.collect(h.message, session, "Ceiling plan", answers=answer)), "spec")
    assert card["card"] == "Activate view: id 4, CeilingPlan - ROOF"


@pytest.mark.parametrize("hostile_level", [False, True], ids=["same-name", "level-collision"])
def test_colliding_view_labels_are_replaced(hostile_level, harness, runner, model, revit):
    """Mutations: show duplicate read names or colliding composed labels."""
    first, second = FLOOR, CEILING
    label = NAME  # Both plain (value, label) pairs occur in the view query.
    if hostile_level:
        first = dict(FLOOR, Name="A", Level="L1) (Section, L2")
        second = dict(CEILING, Name="A (FloorPlan, L1)", Type="Section", Level="L2")
        label = "A (FloorPlan, L1) (Section, L2)"
    revit.handler = model_handler(view_rows=[first, second])
    bad = [dict(label=label, value=n) for n in (321, 322)]
    fixed = []
    for row in (first, second):
        detail = ", ".join(filter(None, [row["Type"], row["Level"], f"id {row['Id']}"]))
        fixed.append(dict(label=f"{row['Name']} ({detail})", value=row["Id"]))
    h = harness()
    model.script("planner", tool_turn(query()), tool_turn(ask(bad)))
    events = runner.run(h.collect(h.message, h.session(), "Choose a view"))
    assert data(events, "questions")[0]["questions"][0]["options"] == fixed


@pytest.mark.parametrize("remembered", [False, True], ids=["level-ids", "one-remembered-id"])
def test_question_scope_uses_any_remembered_value(remembered, harness, runner, model, revit):
    """Mutations: check question ID, require all IDs to be views, or change unrelated duplicate labels."""
    original = model_handler(view_rows=[FLOOR, CEILING])

    def with_levels(request):
        reply = original(request)
        if "CategoryNames" in request.get("params", {}).get("code", ""):
            snapshot = json.loads(reply["result"]["result"])
            for level in snapshot["Levels"]:
                level["Name"] = "Same label"
            if remembered:
                snapshot["Levels"][0]["Id"] = 321
            return revit.code_result(request["id"], snapshot)
        return reply

    revit.handler = with_levels
    options = [dict(label="Same label", value=n) for n in (321 if remembered else 1, 2)]
    form = {"id": "level", "text": "Which level?", "options": options}
    model.script("planner", tool_turn(query(), ("query", {"kind": "levels", "args": {}})),
                 tool_turn(("ask", {"questions": [form]})))
    h = harness()
    events = runner.run(h.collect(h.message, h.session(), "Choose a level"))
    if remembered:  # a duplicate label on a remembered view is replaced with the view's own label
        options[0] = dict(label=OPTIONS[0]["label"], value=321)
    assert data(events, "questions")[0]["questions"][0]["options"] == options


@pytest.mark.parametrize("change", ["rename", "delete", "document", "device"])
def test_refresh_before_proposal(change, harness, runner, model, revit, monkeypatch):
    """Mutations: retain the old name, retain a deleted row, merge equal IDs across documents or devices."""
    h = harness()
    session = h.session()
    revit.handler = model_handler(view_rows=[FLOOR, CEILING])
    list_in_turn(h, session, runner, model)
    assert set(session.queried_views) == {321, 322}
    rows = [dict(FLOOR, Name="Renamed")] if change != "delete" else [CEILING]
    revit.handler = model_handler(view_rows=rows, document_id="doc-2" if change == "document" else "doc-1")
    if change == "device":
        monkeypatch.setattr(h.ports.revit, "scope", "second-device")
    model.script("planner", tool_turn(by_id(321)), text_turn("Query again."))
    events = runner.run(h.collect(h.message, session, "Open the floor plan"))
    if change == "rename":
        card, = data(events, "spec")
        assert card["card"] == "Activate view: id 321, FloorPlan - Renamed"
        assert card["spec"]["action"]["name"] == "Renamed"
    else:
        assert not data(events, "spec") and 321 not in session.queried_views
        error = data(events, "tool")[-1]["error"].lower()
        if change == "document":
            assert "the active document changed; query views again" in error
            list_in_turn(h, session, runner, model)
            assert set(session.queried_views) == {321} and session.views_document_id == "doc-2"
            model.script("planner", tool_turn(by_id(321)))
            card, = data(runner.run(h.collect(h.message, session, "Open this project's plan")), "spec")
            assert card["spec"]["action"]["document_id"] == "doc-2"
        else:
            assert "query views first" in error
    assert not activations(revit)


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


def test_view_list_without_identity_only_grounds_names(harness, runner, model, monkeypatch):
    """Mutation: treat missing document identities as matching across reads."""
    h = harness()
    session = h.session()
    no_identity = {"Views": [FLOOR], "Total": 1, "Truncated": False}
    monkeypatch.setattr(h.ports.revit, "list_views", AsyncMock(return_value=no_identity))
    model.script("planner", tool_turn(query()), tool_turn(by_id(321)), tool_turn(("open_view", {"name": NAME})))
    events = runner.run(h.collect(h.message, session, "Switch views"))
    assert not session.queried_views and "no document identity" in last_tool_result(model.requests[1])["note"]
    assert data(events, "tool")[3]["status"] == "error" and data(events, "spec")[0]["card"] == "Activate view: " + NAME


def test_unreadable_stamp_leaves_card_retryable(harness, runner, model, revit):
    """Mutation: spend the token on a failed identity read or clear a retryable card."""
    h = harness()
    session = h.session()
    model.script("planner", tool_turn(query()), tool_turn(by_id(2)))
    card, = data(runner.run(h.collect(h.message, session, "Open Level 2")), "spec")
    original = revit.handler

    def unreadable(request):
        if request.get("params", {}).get("code") == DOCUMENT_STAMP:
            return revit.code_result(request["id"], None, success=False)
        return original(request)

    revit.handler = unreadable
    with pytest.raises(embed.ApiError, match="verify the active Revit document"):
        runner.run(h.collect(h.confirm, session))
    assert h.pending(session) == card["spec"] and not h.ports.revit.gate._tokens and not activations(revit)
    revit.handler = original
    assert data(runner.run(h.collect(h.confirm, session)), "execution")[0]["success"]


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


def test_capability_before_first_card_and_across_threads(harness, runner, model, revit, monkeypatch):
    """Mutations: offer by-ID on an old add-in, probe per tool call, cache discovery per thread or across reconnects."""
    revit.handler = model_handler(view_rows=[FLOOR], activate_view_by_id=False)
    h = harness()
    port = h.ports.revit
    capability = AsyncMock(wraps=port.view_id_supported)
    monkeypatch.setattr(port, "view_id_supported", capability)
    for _ in range(2):
        session = h.session()
        model.script("planner", tool_turn(query()), tool_turn(by_id(321)), tool_turn(("open_view", {"name": NAME})))
        events = runner.run(h.collect(h.message, session, "Open plan"))
        request = model.requests[-1]
        assert "view_id" not in open_schema(request)["properties"]
        assert ADDIN_HINT in request["messages"][0]["content"] and ADDIN_HINT in data(events, "tool")[3]["error"]
        assert not session.queried_views and data(events, "spec")[0]["card"] == "Activate view: " + NAME
    assert capability.await_count == 2
    assert sum(r["method"] == "get_bridge_capabilities" for r in revit.requests) == 1
    revit.handler = model_handler(view_rows=[FLOOR])
    runner.run(port.disconnect())
    list_in_turn(h, session, runner, model)
    assert "view_id" in open_schema(model.requests[-1])["properties"] and 321 in session.queried_views
    assert sum(r["method"] == "get_bridge_capabilities" for r in revit.requests) == 2


@pytest.mark.parametrize("unreadable", ["discovery", "host-error"])
def test_capability_failure_lasts_one_turn(unreadable, harness, runner, model, revit, monkeypatch):
    """Mutation: remember an unreadable capability, skip the check, or surface a host read error as a turn failure."""
    h = harness()
    port = h.ports.revit
    session = h.session()
    if unreadable == "discovery":
        original = revit.handler
        def broken(request):
            if request["method"] == "get_bridge_capabilities":
                return revit.ok(request["id"], {"unexpected": True})
            return original(request)
        revit.handler = broken
    else:
        monkeypatch.setattr(port, "view_id_supported", AsyncMock(side_effect=[OSError("read failed"), True]))
    model.script("planner", tool_turn(by_id(2)), text_turn("Choose a name."))
    events = runner.run(h.collect(h.message, session, "Open a plan"))
    assert "view_id" not in open_schema(model.requests[0])["properties"] and not data(events, "spec")
    assert ADDIN_HINT in data(events, "tool")[-1]["error"]
    revit.handler = model_handler()
    model.script("planner", tool_turn(query()), tool_turn(by_id(2)))
    events = runner.run(h.collect(h.message, session, "Open the second plan"))
    assert "view_id" in open_schema(model.requests[-1])["properties"] and data(events, "spec")


def test_inherited_capability_stub_assumes_host_accepting_id_can_open_it(harness, runner, model, monkeypatch):
    """Mutation: call an inherited protocol stub as if it were a host's capability read."""
    h = harness()
    monkeypatch.setattr(type(h.ports.revit), "view_id_supported", embed.RevitPort.view_id_supported)
    model.script("planner", tool_turn(query()), tool_turn(by_id(2)))
    assert data(runner.run(h.collect(h.message, h.session(), "Open the second plan")), "spec")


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


def test_round_two_release_contract():
    """Mutation: omit the 0.2.0 compatibility, safety or host contract from either user-facing document."""
    root = Path(__file__).resolve().parents[1]
    notes = (root / "CHANGELOG.md").read_text("utf-8").split("## [0.2.0]", 1)[1].split("\n## ", 1)[0]
    for doc in (notes, (root / "README.md").read_text("utf-8")):
        for term in ("view_changed", "card_changed", "DocumentId", "view_id_supported", "no_view_id",
                     "Activate view: id", "9,007,199,254,740,991", "minProperties", "maxProperties",
                     "<name> (<type>, <level>, id <n>)"):
            assert term in doc


@pytest.mark.parametrize("name", [" Lobby", "Lobby ", "N" * 600], ids=["leading", "trailing", "long"])
@pytest.mark.parametrize("by_number", [False, True], ids=["web", "number"])
def test_a_written_label_can_always_be_answered(name, by_number, harness, runner, model, revit):
    """Mutation: show Revit text that the answer check refuses (edge spaces, over 500 characters)."""
    rows = [dict(FLOOR, Name=name), dict(CEILING, Name=name)]
    revit.handler = model_handler(view_rows=rows)
    h = harness()
    session = h.session()
    model.script("planner", tool_turn(query()), tool_turn(ask([{"value": 321}, {"value": 322}])), tool_turn(by_id(322)))
    form, = data(runner.run(h.collect(h.message, session, "Open it")), "questions")
    shown = form["questions"][0]["options"]
    labels = [o["label"] for o in shown]
    assert len(set(labels)) == 2 and all(x == x.strip() and 0 < len(x) <= 500 for x in labels)
    assert labels[0].endswith("id 321)") and labels[1].endswith("id 322)")  # the id survives a cut
    answer = (answers_for(form, ["2"]) if by_number
              else {"ask_id": form["ask_id"], "items": [{"id": form["questions"][0]["id"], **shown[1]}]})
    card, = data(runner.run(h.collect(h.message, session, "That one", answers=answer)), "spec")
    assert card["card"].startswith("Activate view: id 322, CeilingPlan - ")


def test_an_omitted_label_shows_the_single_read_label(harness, runner, model, revit):
    """Mutations: show the raw value for a level whose name the read returned, or keep a trailing space."""
    original = model_handler(view_rows=[FLOOR, CEILING])
    names = []

    def with_levels(request):
        reply = original(request)
        if "CategoryNames" in request.get("params", {}).get("code", ""):
            snapshot = json.loads(reply["result"]["result"])
            snapshot["Levels"][0]["Name"] = "Ground "
            names[:] = [(level["Id"], level["Name"]) for level in snapshot["Levels"][:2]]
            return revit.code_result(request["id"], snapshot)
        return reply

    revit.handler = with_levels
    h = harness()
    form = {"id": "level", "text": "Which level?", "options": [{"value": 1}, {"value": 2}]}
    model.script("planner", tool_turn(("query", {"kind": "levels", "args": {}})), tool_turn(("ask", {"questions": [form]})))
    shown, = data(runner.run(h.collect(h.message, h.session(), "Choose a level")), "questions")
    assert [n for n, _ in names] == [1, 2] and names[1][1] not in ("1", "2")
    assert [o["label"] for o in shown["questions"][0]["options"]] == ["Ground", names[1][1]]
