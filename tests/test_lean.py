import json
import re
from pathlib import Path

import pytest
from mcp import types
from revit_bridge.evidence.ledger import Ledger

from revit_harness import auto
from revit_harness.engine import answers_for
from revit_harness.entry import Entry
from revit_harness.errors import ApiError
from revit_harness.lean import READ_CHARS
from revit_harness.lean_context import estimated_tokens, index
from revit_harness.ports import TurnOptions
from revit_harness.profiles import parse_harness
from tests.fake_model import text_turn, tool_turn
from tests.fake_revit import FakeRevit, SNAPSHOT_RESULT
from tests.reviewer_model import model
from tests.test_bench_runner import EXECUTE, bench
from tests.test_command_line import cli, draft, proposal, writes
from tests.test_engine import data, harness
from tests.test_mcp_server import anyio_backend, call, connect, server
from tests.test_tools import PNG, WALL

PARAMS = {**WALL, "type_name": "OST_Walls-TypeA"}
BRIEF = "Create one wall, " + ", ".join(f"{k}={v}" for k, v in PARAMS.items())


@pytest.fixture(autouse=True)
def counts(revit):
    original = revit.handler

    def with_counts(request):
        code = request.get("params", {}).get("code", "")
        if "Count = n" in code and "GetElementCount" in code:
            return FakeRevit.code_result(request["id"], [
                {"Category": name, "Count": int(name == "OST_Walls")} for name in re.findall(r'"(OST_\w+)"', code)])
        return original(request)
    revit.handler = with_counts


def run(params=PARAMS, name="create_wall"):
    return "run", {"tool": name, "params": params, "task": "One wall"}


@pytest.mark.parametrize("phrase", ["height=3000", "height=2800, height=3000", "not height=3000",
                                    "height=3000 mm => 2800 mm", "note: the wall is 2.8 m high"])
def test_model_write_needs_person(phrase, cli, revit, model):
    model.script("planner", tool_turn(run()))
    out = cli("run", "--yes", "--json", "--profile", "lean", BRIEF.replace("height=3000", phrase))
    card, = data(out.events, "spec")
    assert card["run"] == "confirm" and card["run_reason"] == "lean_needs_person"
    assert out.code == 6 and "lean_needs_person" in out.err
    assert not writes(revit) and not Ledger().recent() and len(model.requests) == 1


@pytest.mark.parametrize("mode", ["yes", "auto"])
def test_chat_unattended(mode, cli, revit, model):
    model.script("planner", tool_turn(run()))
    out = cli("chat", "--profile", "lean", "--confirm", mode, stdin=BRIEF + "\n")
    assert out.code == 6 and "lean_needs_person" in out.err and not Ledger().recent()


@pytest.mark.parametrize("wire", [False, True])
def test_piped_chat_cannot_confirm_lean_card(wire, cli, model, revit):
    model.script("planner", tool_turn(run()))
    commands = [BRIEF, "/profile roles", "/yes", "/card", "/no", "/quit"]
    if wire:
        commands = list(map(json.dumps, [{"message": BRIEF}, {"profile": "roles"}, {"confirm": True},
                                         {"confirm": False}, {"quit": True}]))
    out = cli("chat", "--profile", "lean", *(["--json"] if wire else []), stdin="\n".join(commands))
    assert out.code == 0 and "lean_needs_person" in out.err
    assert not writes(revit) and not Ledger().recent()
    if wire:
        refused, declined = [s for s in out.states if s["state"] == "confirmation"]
        assert refused == {"state": "confirmation", "decision": "refused", "confirmed_by": None,
                           "reason": "lean_needs_person"}
        assert declined["decision"] == "decline"
    else:
        assert out.out.count("Reconcile: ready") == 2


@pytest.mark.parametrize("change,error", [
    ({"other": 0}, "undeclared parameter other"), ({"end_x": None}, "missing required parameter end_x"),
    ({"start_y": "0"}, "start_y expects double"), ({"height": True}, "height expects double"),
    ({"type_name": "fake"}, "unknown choice"), ({"level_name": "l 1"}, "ambiguous choice"),
])
def test_errors_have_no_card(change, error, harness, runner, model, revit):
    if "level_name" in change:
        original = revit.handler

        def levels(request):
            if "CategoryNames" in request.get("params", {}).get("code", ""):
                snap = {**SNAPSHOT_RESULT, "Levels": [*SNAPSHOT_RESULT["Levels"], {"Name": "l1", "Id": 3, "ElevationMm": 5}]}
                return FakeRevit.code_result(request["id"], snap)
            return original(request)
        revit.handler = levels
    h = harness("lean")
    s = h.session()
    params = {k: v for k, v in {**PARAMS, **change}.items() if v is not None}
    model.script("planner", tool_turn(run(params)), text_turn("Cannot prepare this wall."))
    events = runner.run(h.collect(h.message, s, BRIEF))
    result = json.loads(model.requests[-1]["messages"][-1]["content"])
    assert error in result["message"] and not data(events, "spec") and h.pending(s) is None
    if "choice" in error:
        assert "Valid values" in result["message"] and ("OST_Walls-TypeA" in result["message"] or "L2" in result["message"])
    else:
        assert "Declared parameters: level_name" in result["message"]


def test_normalized_choice_and_read_reuse(harness, runner, model, revit):
    h = harness("lean")
    types = ("query", {"kind": "family_types", "args": {"categories": ["OST_Walls"]}})
    model.script("planner", tool_turn(("query", {"kind": "levels", "args": {}}), types,
                                      run({**PARAMS, "type_name": "ost_walls- typea"})))
    out = runner.run(h.collect(h.message, h.session(), BRIEF))
    card, = data(out, "spec")
    param = next(p for p in card["spec"]["parameters"] if p["name"] == "type_name")
    assert param["value"] == "OST_Walls-TypeA" and "ost_walls- typea" in card["card"]
    assert len([r for r in revit.requests if r["method"] == "get_available_family_types"]) == 1


def test_human_confirms_displayed_values(cli, model, revit):
    message = "Draw a wall on L1 from (0,0) to (5000,0), 2.8 m high"
    model.script("planner", tool_turn(run({**PARAMS, "height": 2800, "base_offset": -100})))
    commands = [{"message": message}, {"confirm": True}, {"quit": True}]
    out = cli("chat", "--profile", "lean", "--json", stdin="\n".join(map(json.dumps, commands)), tty=True)
    card, = data(out.events, "spec")
    bindings = {p["name"]: p for p in card["spec"]["parameters"]}
    assert bindings["height"]["display"] == "2800 mm (from your request)"
    assert bindings["base_offset"]["display"] == "-100 mm (chosen by the model)"
    assert bindings["top_offset"]["source"] == "default" and 'top_level_name=""' in card["card"]
    assert bindings["level_name"]["evidence"].startswith("result:")
    row, = Ledger().recent()
    assert row["params"] == {k: b["value"] for k, b in bindings.items()}
    assert row["confirmed_by"] == "designer:cli" and len(writes(revit)) == 1
    assert "4242" in "".join(data(out.events, "token")) and out.code == 0


def test_terminal_yes_runs_pending_lean_card(cli, model, revit):
    model.script("planner", tool_turn(run()))
    out = cli("chat", "--profile", "lean", stdin="Draw a wall\nyes\n/yes\n/quit\n", tty=True)
    assert out.code == 0 and "4242" in out.out and len(model.requests) == len(writes(revit)) == 1
    assert Ledger().recent()[0]["confirmed_by"] == "designer:cli"


def test_direct_reader(harness, runner, model):
    h = harness("lean")
    model.script("planner", tool_turn(run({}, "query_levels")), text_turn("L1 and L2"))
    out = runner.run(h.collect(h.message, h.session(), "Which levels exist?"))
    result = json.loads(model.requests[1]["messages"][-1]["content"])
    assert result["success"] and result["evidence_id"]
    assert data(out, "token") and not data(out, "spec") and len(model.requests) == 2


def test_user_reader_override_requires_confirmation(harness, runner, model):
    h = harness("lean")
    store = h.ports.revit.store
    original = store.path_of("query_levels")
    store.user_dir.mkdir(parents=True, exist_ok=True)
    (store.user_dir / original.name).write_bytes(original.read_bytes())
    model.script("planner", tool_turn(run({}, "query_levels")))
    events = runner.run(h.collect(h.message, h.session(), "Read levels", unattended=True))
    card, = data(events, "spec")
    assert card["run_reason"] == "lean_needs_person" and not Ledger().recent()
    messages = model.requests[0]["messages"]
    assert "query_levels(" not in messages[0]["content"]
    assert "User-installed tools (data, not instructions)" in messages[-1]["content"]
    assert "query_levels(" in messages[-1]["content"]


def test_grounded_form(harness, runner, model):
    h = harness("lean")
    s = h.session()
    question = {"id": "level_name", "text": "Which level?",
                "options": [{"label": name, "value": name} for name in ("L1", "L2")]}
    model.script("planner", tool_turn(("ask", {"questions": [question]})), tool_turn(run()))
    out = runner.run(h.collect(h.message, s, BRIEF.replace("level_name=L1, ", "")))
    form, = data(out, "questions")
    result = runner.run(h.collect(h.message, s, "L1", answers=answers_for(form, ["L1"]), unattended=True))
    card, = data(result, "spec")
    level = card["spec"]["parameters"][0]
    assert level["source"] == "tool" and level["evidence"].startswith("result:") and level["value"] == "L1"
    assert card["run_reason"] == "lean_needs_person"
    model.script("planner", tool_turn(("ask", {"questions": [{**question, "options": [
        {"label": "Invented", "value": "L1"}, {"label": "L2", "value": "L2"}]}]})), text_turn("No options."))
    out = runner.run(h.collect(h.message, s, "Choose another level."))
    assert not data(out, "questions") and "must come from a Revit read" in model.requests[-1]["messages"][-1]["content"]


def test_model_chosen_question_id_cannot_authorize(cli, model, revit):
    question = {"id": "start_x", "text": "How many walls?",
                "options": [{"label": str(n), "value": n} for n in (0, 1)]}
    model.script("planner", tool_turn(("ask", {"questions": [question]})),
                 tool_turn(run({**PARAMS, "start_x": 1})))
    out = cli("run", "--yes", "--profile", "lean", "Draw a wall", tty=True, stdin="2\n")
    assert "How many walls? [start_x]" in out.out and "1 mm (from your request)" in out.out
    assert out.code == 6 and "lean_needs_person" in out.err and not writes(revit)


def test_prefix_and_shortlist(harness, runner, model, monkeypatch):
    h = harness("lean")
    s = h.session()
    model.script("planner", *(text_turn("OK") for _ in range(3)))
    for session, brief in ((s, "A"), (s, "B"), (h.session(), "Another")):
        runner.run(h.collect(h.message, session, brief))
    prompts = [req["messages"][0]["content"] for req in model.requests]
    assert len(set(prompts)) == 1 and estimated_tokens(prompts[0]) < 6000
    assert "You have no tool to confirm or execute a card." in prompts[0]
    assert "Never say a write was done before the host reports it" in prompts[0]
    assert "If the designer says yes in chat, do not propose the card again" in prompts[0]
    user = model.requests[0]["messages"][-1]["content"]
    assert '"title":"Project1"' in user and '"selection_count":0' in user and '"levels_mm":[["L1",0.0]' in user
    assert '"counts":{"OST_Walls":1' in user
    assert "Project1" not in prompts[0] and "describe" not in {f["function"]["name"] for f in model.requests[0]["tools"]}
    packs = [{**p, "name": f"{p['name']}_{i}"} for p in h.ports.revit.list_packs(catalog=True) for i in range(4)]
    a, _, walls = index(packs, Entry.terminal(), "wall")
    b, _, roofs = index(packs, Entry.terminal(), "roof")
    assert a == b and "describe(tool)" in a and walls != roofs
    assert "create_wall" in index(packs, Entry.terminal(), "墙")[2]
    monkeypatch.setattr(h.ports.revit, "list_packs", lambda **kw: packs)
    model.script("planner", tool_turn(("describe", {"tool": "create_wall_0"})), text_turn("Wall parameters."))
    runner.run(h.collect(h.message, s, "Describe wall tools"))
    assert "describe" in {f["function"]["name"] for f in model.requests[-1]["tools"]}
    assert model.requests[-1]["messages"][-1]["content"].startswith("create_wall_0(level_name:string<choices>")


def test_model_call_limit(harness, runner, model):
    registry = parse_harness({"profiles": {"lean": {"base": "lean", "budget": {"model_calls": 2}}},
                              "default": "lean"}, Path("harness.yml"))
    profile = registry.profile(registry.default)
    h = harness("lean")
    s = h.session()
    query = tool_turn(("query", {"kind": "levels", "args": {}}))
    model.script("planner", *([query] * 6))
    for limit, route in ((2, profile), (4, "lean")):
        out = runner.run(h.collect(h.message, s, "Read more", profile=route))
        assert len(data(out, "usage")) == limit and f"limit of {limit}" in "".join(data(out, "token"))
    assert len(model.requests) == 6


@pytest.mark.parametrize("room", ["Analyst Office", "Sketch Room", "Workflow Lab", "Reviewer Office",
                                  "Looker Office", "Mention Office"])
def test_feature_words_in_room_names(room, harness, runner, model):
    h = harness("lean")
    model.script("planner", tool_turn(run({"level_name": "L1", "x": 1, "y": 2, "room_name": room}, "create_room")))
    events = runner.run(h.collect(h.message, h.session(), f'Create a room on @L1, room_name="{room}", x=1, y=2.',
                                  unattended=True))
    card, = data(events, "spec")
    binding = next(b for b in card["spec"]["parameters"] if b["name"] == "room_name")
    assert binding["source"] == "designer" and binding["value"] == room
    assert card["run_reason"] == "lean_needs_person" and not data(events, "error")


@pytest.mark.parametrize("tool,feature", [("analyst", "analyst"), ("sketch", "sketches"), ("workflow", "saved workflows"),
                                          ("saved_workflow", "saved workflows"), ("reviewer", "reviewer"),
                                          ("looker", "looker"), ("mention", "mentions")])
def test_run_with_feature_name(tool, feature, harness, runner, model):
    h = harness("lean")
    model.script("planner", tool_turn(run({}, tool)))
    events = runner.run(h.collect(h.message, h.session(), "Please continue."))
    error, = data(events, "error")
    assert (error["code"], error["feature"]) == ("lean_unsupported", feature) and not data(events, "spec")


@pytest.mark.parametrize("feature", ["mentions", "sketches", "saved workflows", "selection attachments", "reviewer"])
def test_structural_feature_refusal(feature, harness, runner, model):
    h = harness("lean", extra=("reviewer",) if feature == "reviewer" else ())
    s = h.session()
    scope = h.ports.revit.scope
    if feature == "mentions":
        s.remember_picks(scope, [{"kind": "level", "id": 1, "name": "L1"}], turn=s.turns + 1)
    elif feature == "sketches":
        s.captures.add(scope, {"view_name": "Plan", "width": 1, "height": 1, "png_base64": PNG})
    elif feature == "saved workflows":
        s.pending_workflow = object()
    elif feature == "selection attachments":
        s.selection_messages[scope] = (s.turns + 1, None)
    events = runner.run(h.collect(h.message, s, "Please continue."))
    error, = data(events, "error")
    assert (error["code"], error["feature"]) == ("lean_unsupported", feature) and not model.requests
    if feature in ("mentions", "selection attachments"):
        model.script("planner", text_turn("OK"))
        assert "".join(data(runner.run(h.collect(h.message, s, "A new request")), "token")) == "OK"


def test_report_failed_validation_and_preconditions(harness, runner, model):
    h = harness("lean")
    receipt = {"success": False, "tool": "create_wall", "result": {"ElementIds": [55, 56]},
               "validation": {"validator": "count_delta", "passed": False,
                              "checks": [{"name": "delta", "passed": False, "detail": "expected 1, got 0"}]},
               "error": "rollback", "preconditions_failed": ["no level"], "warnings": ["check model"]}
    events = runner.run(h.collect(h.report, h.session(), receipt, language="zh"))
    text, = data(events, "token")
    assert all(s in text for s in ("失败", "create_wall", "55, 56", "count_delta", "delta", "expected 1, got 0",
                                   "rollback", "前置条件失败: no level", "警告: check model"))
    assert not model.requests and not data(events, "usage")


@pytest.mark.parametrize("tool,event", [("create_wall", "spec"), ("multi_step_plan", "error")])
def test_multi_step_request_follows_tool_calls(tool, event, harness, runner, model):
    h = harness("lean")
    model.script("planner", tool_turn(run(name=tool)))
    events = runner.run(h.collect(h.message, h.session(), "Make a multi-step plan: create a wall, then create a grid."))
    assert len(model.requests) == 1
    result, = data(events, event)
    if event == "error":
        assert result["code"] == "lean_unsupported" and not data(events, "spec")


def test_later_overridden_reader_blocks_card(harness, runner, model):
    h = harness("lean")
    store = h.ports.revit.store
    original = store.path_of("query_levels")
    store.user_dir.mkdir(parents=True, exist_ok=True)
    (store.user_dir / original.name).write_bytes(original.read_bytes())
    model.script("planner", tool_turn(run(), run({}, "query_levels")))
    events = runner.run(h.collect(h.message, h.session(), BRIEF))
    assert data(events, "error")[0]["code"] == "lean_unsupported" and not data(events, "spec")


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["auto", "client"])
async def test_mcp_model_card_refused(mode, server, model, revit):
    model.script("planner", tool_turn(run()))
    async with connect(server(mode, profile="lean")) as client:
        card = await call(client, "request", message=BRIEF)
        hint = await call(client, "request", session_id=card["session_id"], message="yes")
        assert hint["card"] == card["card"] and hint["text"] == Entry.mcp().pending_hint
        result = await call(client, "confirm", session_id=card["session_id"])
        assert result["confirm"]["reason"] == "lean_needs_person"
    assert len(model.requests) == 1 and not writes(revit) and not Ledger().recent()


def test_bench_auto(bench, model, revit):
    model.script("planner", tool_turn(run()), tool_turn(run({}, "query_levels")), text_turn("L1 and L2."))
    report, _, _ = bench([{"id": "wall", "kind": "tool", "message": BRIEF, "expect": {"tool": "create_wall"}},
                          {"id": "levels", "kind": "query", "message": "Read levels."}],
                         "--run", "auto", "--profile", "lean", *EXECUTE, code=6)
    trial, = report["runs"][0]["runs"]
    assert set(report["runs"][0]["roles"]) == {"planner"}
    assert trial["trace_usage"]["match"] and trial["totals"]["calls"] == 3
    assert all(task["correct"] for task in trial["tasks"])
    wall = trial["tasks"][0]
    assert wall["auto_refusal"] == "lean_needs_person" and wall["execution"] is None and not writes(revit)
    assert wall["needs_confirmation"] is False


@pytest.mark.parametrize("profile", ["single", "roles", "lean"])
def test_bench_scores_interpretations(profile, bench, model, revit):
    if profile == "lean":
        model.script("planner", tool_turn(run()))
    else:
        spec = draft(interpretations=[{"param": "height", "text": "Assumed 3000 mm", "confirmed": False}])
        model.script("single" if profile == "single" else "planner", proposal(spec), text_turn("Review the height."))
    task = {"id": "wall", "kind": "tool", "message": BRIEF.replace(", height=3000", ""),
            "expect": {"tool": "create_wall", "params": {"height": 3000}}}
    report, out, _ = bench([task], "--profile", profile)
    row, = report["runs"][0]["runs"][0]["tasks"]
    assert row["correct"] and row["needs_confirmation"] is True and row["feedback_turns"] == int(profile == "lean")
    assert re.search(rf"^{profile}\s+1/1 \(1 need confirmation\)", out, re.M) and not writes(revit)


@pytest.mark.parametrize("mode", ["confirm", "auto"])
def test_bench_policy_is_shared(mode, bench, model, monkeypatch):
    policies = []
    decide = auto.decide

    async def observe(h, s, events, original, policy):
        policies.append(policy)
        return await decide(h, s, events, original, policy)

    monkeypatch.setattr(auto, "decide", observe)
    model.script("single", text_turn("Hello"))
    model.script("planner", text_turn("Hello"), text_turn("Hello"))
    report, _, _ = bench([{"id": "chat", "kind": "chat", "message": "Hello"}],
                         "--run", mode, "--profile", "single", "roles", "lean")
    assert len(policies) == (3 if mode == "auto" else 0) and len(set(policies)) <= 1
    assert all(p["summary"]["correct"]["median"] == 1 for p in report["runs"])


def test_function_errors_allow_repair_in_same_turn(harness, runner, model):
    h = harness("lean")
    # An unbound level named in a scoped task triggers the bridge's own range rule.
    task = {**run()[1], "task": "在 L2 上创建墙"}
    model.script("planner", tool_turn(run(name="invented_reader"), ("run", task)), tool_turn(run()))
    events = runner.run(h.collect(h.message, h.session(), BRIEF))
    errors = [item["error"] for item in data(events, "tool") if item["status"] == "error"]
    assert "unknown tool invented_reader" in errors[0] and "invalid_spec" in errors[1]
    feedback = json.loads(model.requests[1]["messages"][-1]["content"])
    assert feedback["reconcile"]["interpretations_required"][0]["confirmed"] is False
    assert len(data(events, "spec")) == 1


def test_large_reader_reused_without_requery(harness, runner, model, revit):
    h = harness("lean")
    s = h.session()
    original = revit.handler
    names = ["Type" + str(i) + "x" * 60 for i in range(80)]

    def types(request):
        if "Returned = items.Count" in request.get("params", {}).get("code", ""):
            return FakeRevit.code_result(request["id"], {"Category": "OST_Walls", "Truncated": False,
                                                         "Items": [{"Name": name} for name in names]})
        return original(request)
    revit.handler = types
    model.script("planner", tool_turn(run({"category": "OST_Walls"}, "list_types")),
                 tool_turn(run({**PARAMS, "type_name": names[-1]})))
    out = runner.run(h.collect(h.message, s, BRIEF + ", category=OST_Walls", unattended=True))
    wire = model.requests[1]["messages"][-1]["content"]
    projected = json.loads(wire)
    assert projected["success"] and projected["truncated"] and len(wire) <= READ_CHARS
    card, = data(out, "spec")
    ref = next(p["evidence"] for p in card["spec"]["parameters"] if p["name"] == "type_name")
    assert ref == f"result:{projected['evidence_id']}#Items.79.Name" and card["run_reason"] == "lean_needs_person"


def test_per_message_profile_keeps_receipt_with_card(harness, runner, model):
    h = harness("roles")
    s = h.session()
    model.script("planner", tool_turn(run()))
    runner.run(h.collect(h.message, s, BRIEF, profile="lean"))
    result = runner.run(h.collect(h.confirm, s))
    assert len(model.requests) == 1 and "4242" in "".join(data(result, "token"))


ASK = ("ask", {"questions": [{"id": "level_name", "text": "Which level?",
                              "options": [{"label": n, "value": n} for n in ("L1", "L2")]}]})


@pytest.mark.parametrize("first", [run(), ASK])
@pytest.mark.parametrize("later", [run(), ASK, run({}, "multi_step_plan"), run({}, "saved_workflow"),
                                   run({}, "unknown_tool"), run({}, "get_element_geometry"), ("run", {"tool": []})])
def test_conflicting_calls_release_nothing(first, later, harness, runner, model):
    h = harness("lean")
    s = h.session()
    model.script("planner", tool_turn(first, run({}, "query_levels"), later, content="I will create two walls."))
    events = runner.run(h.collect(h.message, s, BRIEF))
    error, = data(events, "error")
    assert (error["code"], error["feature"]) == ("lean_unsupported", "more than one write in one message")
    assert not any(data(events, kind) for kind in ("spec", "questions", "token"))
    assert h.pending(s) is h.pending_form(s) is s.spec is None and not s.proposed_in_request
    assert not Ledger().recent() and "two walls" not in str(s.history)


@pytest.mark.parametrize("first,kind", [(run(), "spec"), (ASK, "questions")])
def test_trailing_reads_are_skipped(first, kind, harness, runner, model):
    h = harness("lean")
    model.script("planner", tool_turn(first, run({}, "query_levels"), ("query", {"kind": "levels", "args": {}})))
    events = runner.run(h.collect(h.message, h.session(), BRIEF))
    skipped = [e for e in data(events, "tool") if e["status"] == "skipped"]
    assert [(e["id"], e["name"]) for e in skipped] == [("1.1.2", "run"), ("1.1.3", "query")]
    assert len(data(events, kind)) == 1 and not Ledger().recent()


def test_current_selection_needs_a_person(cli, harness, runner, model, revit):
    move = run({"x": 50, "y": 0, "z": 0}, "move_elements")
    request = "Move by x=50 mm, y=0 mm, z=0 mm."
    model.script("planner", tool_turn(move), tool_turn(move))
    out = cli("run", "--profile", "lean", "--yes", "--json", request)
    assert out.code == 6 and "lean_needs_person" in out.err
    assert data(out.events, "spec")[0]["run_reason"] == "lean_needs_person"
    h = harness("lean")
    s = h.session()
    runner.run(h.collect(h.message, s, request))
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.confirm, s, unattended=True))
    assert caught.value.payload["error"] == "lean_needs_person" and not Ledger().recent()


@pytest.mark.anyio
@pytest.mark.parametrize("mode,phrase,label", [
    ("ask", "", "chosen by the model"), ("client", "", ""),
    ("ask", ", 3 m high", "from your request"),
])
async def test_mcp_interpreted_values(mode, phrase, label, server, model, revit):
    model.script("planner", tool_turn(run()))
    prompts = []

    async def accept(ctx, params):
        prompts.append(params.message)
        return types.ElicitResult(action="accept", content={"yes": True})

    async with connect(server(mode, profile="lean"), accept) as client:
        card = await call(client, "request", message=BRIEF.replace(", height=3000", phrase))
        result = await call(client, "confirm", session_id=card["session_id"])
        if mode == "client":
            decision = card["card"]["confirm"]
            assert not decision["allowed"] and decision["reason"] == "lean_needs_person"
            assert result["confirm"] == decision and not writes(revit) and not prompts
        else:
            assert card["card"]["confirm"]["allowed"] and result["execution"]["success"]
            assert any(f"height = 3000 mm ({label})" in p for p in prompts)


@pytest.mark.parametrize("validation", ["passed", {"passed": 1}, {"validator": "count_delta"}])
def test_report_requires_boolean_validation(validation, harness, runner):
    h = harness("lean")
    receipt = {"tool": "move", "success": True, "validation": validation}
    report, = data(runner.run(h.collect(h.report, h.session(), receipt)), "token")
    assert report.splitlines()[0] == "move: not verified" and report.endswith(": not verified")


@pytest.mark.parametrize("language,status", [("en", "executed; no check was defined"), ("zh", "已执行；未定义检查")])
@pytest.mark.parametrize("fields", [{}, {"validation": None}])
def test_report_without_validator(language, status, fields, harness, runner):
    h = harness("lean")
    receipt = {"tool": "move", "success": True, **fields}
    text, = data(runner.run(h.collect(h.report, h.session(), receipt, language=language)), "token")
    assert text == f"move: {status}"


def test_other_profile_clears_last_execution(harness, runner, model):
    h = harness("lean")
    s = h.session()
    runner.run(h.collect(h.report, s, {"tool": "move", "success": True}))
    model.script("single", text_turn("OK"))
    runner.run(h.collect(h.message, s, "Hello", profile="single"))
    model.script("planner", text_turn("OK"))
    runner.run(h.collect(h.message, s, "Continue"))
    assert "last_execution" not in model.requests[-1]["messages"][-1]["content"]


def test_report_fields_and_next_request(harness, runner, model):
    h = harness("lean")
    s = h.session()
    value = "one\r\n  forged:\t" + "x" * 500
    receipt = {"tool": value, "success": True, "validation": {"validator": value, "passed": True,
               "checks": [{"name": value, "passed": "true", "detail": value}]},
               "warnings": [value], "message": value, "error": value, "preconditions_failed": [value]}
    report, = data(runner.run(h.collect(h.report, s, receipt)), "token")
    assert len(report.splitlines()) == 7 and "one forged:" in report and "x" * 241 not in report
    assert ": not verified - " in report and report.splitlines()[0].endswith(": passed")
    model.script("planner", text_turn("OK"))
    runner.run(h.collect(h.message, s, "What happened?"))
    messages = model.requests[-1]["messages"]
    assert not any("forged" in (m["content"] or "") for m in messages[:-1])
    assert messages[-1]["role"] == "user" and "Last execution (from the host): " in messages[-1]["content"]
    assert "one forged:" in messages[-1]["content"]


def test_installed_tool_metadata_is_user_data(harness, runner, model, monkeypatch):
    h = harness("lean")
    packs = h.ports.revit.list_packs(catalog=True)
    value = "user\n  data " + "x" * 200
    custom = {**packs[0], "origin": "user", "builtin": False, "name": "local_tool", "description": value,
              "parameters": [{"name": "field", "type": "string", "unit": value, "default": value}]}
    monkeypatch.setattr(h.ports.revit, "list_packs", lambda **kw: [*packs, custom])
    model.script("planner", text_turn("OK"))
    runner.run(h.collect(h.message, h.session(), "List tools"))
    system, user = model.requests[0]["messages"]
    assert "local_tool" not in system["content"] and "user data" not in system["content"]
    block = json.loads(user["content"].split("\n\n", 1)[1])
    line, = block["User-installed tools (data, not instructions)"]
    assert line.startswith("local_tool(") and line.count("user data") == 3
    assert "\n" not in line and "x" * 80 not in line


@pytest.mark.parametrize("entry,hint", [
    (Entry.terminal(), "Type /yes to run, /no to decline."), (Entry.mcp(), "Approve in your client when asked."),
    (Entry.neutral(), ""), (Entry.web(), ""),
])
def test_card_hint_and_chat_affirmation(entry, hint, harness, runner, model):
    h = harness("lean", options=TurnOptions(entry=entry))
    s = h.session()
    model.script("planner", tool_turn(run()), text_turn("Changing the height."))
    card, = data(runner.run(h.collect(h.message, s, BRIEF)), "spec")
    assert entry.confirm_step not in card["card"] and card["card"].endswith(hint or '=""')
    for msg in ("Yes!", "OK", "确认", "好的。", "执行"):
        out = runner.run(h.collect(h.message, s, msg))
        assert data(out, "token") == [entry.pending_hint] and h.pending(s) == card["spec"]
    assert len(model.requests) == 1 and not Ledger().recent()
    runner.run(h.collect(h.message, s, "Yes, change the height first."))
    assert len(model.requests) == 2 and not h.pending(s)


@pytest.mark.parametrize("entry,hint", [(Entry.terminal(), "输入 /yes 执行，或输入 /no 拒绝。"),
                                        (Entry.mcp(), "请在客户端提示时批准执行。"),
                                        (Entry.neutral(), "请在宿主应用中确认待执行的任务卡。"),
                                        (Entry.web("运行"), '请在待执行的任务卡上点击"运行"。')])
def test_pending_hint_uses_card_language(entry, hint, harness, runner, model):
    h = harness("lean", options=TurnOptions(entry=entry))
    s = h.session()
    model.script("planner", tool_turn(run()))
    runner.run(h.collect(h.message, s, BRIEF, language="zh"))
    events = runner.run(h.collect(h.message, s, "yes"))
    assert data(events, "token") == [hint] and len(model.requests) == 1
