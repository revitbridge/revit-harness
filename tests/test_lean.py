import json
import re
from pathlib import Path

import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness.engine import answers_for
from revit_harness.entry import Entry
from revit_harness.lean import READ_CHARS
from revit_harness.lean_context import estimated_tokens, index
from revit_harness.profiles import parse_harness
from tests.fake_model import text_turn, tool_turn
from tests.fake_revit import FakeRevit, SNAPSHOT_RESULT
from tests.reviewer_model import model
from tests.test_bench_runner import EXECUTE, bench
from tests.test_command_line import cli, writes
from tests.test_engine import data, harness
from tests.test_mcp_server import anyio_backend, call, connect, server
from tests.test_tools import WALL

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


def test_cli_one_call_including_confirm_and_report(cli, revit, model):
    model.script("planner", tool_turn(run(), run(), content="Please review."))
    out = cli("run", "--yes", "--json", "--profile", "lean", BRIEF)
    assert out.code == 0, out.out + out.err
    card, = data(out.events, "spec")
    assert card["run"] == "auto" and card["reconcile"]["ready"]
    by_name = {p["name"]: p for p in card["spec"]["parameters"]}
    for name in ("level_name", "type_name"):
        assert by_name[name]["source"] == "tool" and by_name[name]["evidence"].startswith("result:")
    assert by_name["end_x"]["source"] == "designer" and by_name["end_x"]["evidence"] == "end_x=5000"
    assert by_name["base_offset"]["source"] == "default"
    assert "top_level_name" not in by_name and 'top_level_name=""' in card["card"]
    text = "".join(data(out.events, "token"))
    assert "4242" in text and "count_delta" in text and "Please review." in text
    assert len(writes(revit)) == 1
    row, = Ledger().recent()
    assert row["confirmed_by"] == "designer:cli-yes"
    assert len(model.requests) == len(data(out.events, "usage")) == 1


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


def test_model_choice_and_manual_confirm(cli, model, revit):
    args = run({**PARAMS, "height": 2800})
    brief = BRIEF.replace(", height=3000", "")
    model.script("planner", tool_turn(args), tool_turn(args))
    refused = cli("run", "--profile", "lean", "--yes", "--json", brief)
    card, = data(refused.events, "spec")
    assert refused.code == 6 and "height" in refused.err and not writes(revit)
    assert "chosen by the model: 2800" in card["card"]
    assert card["spec"]["interpretations"] == [{"param": "height", "text": "height: chosen by the model: 2800", "confirmed": False}]
    manual = cli("run", "--profile", "lean", "--confirm", "ask", brief, tty=True, stdin="y\n")
    assert manual.code == 0 and len(writes(revit)) == 1 and len(model.requests) == 2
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
    assert card["run_reason"] == "excluded_tool" and not Ledger().recent()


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
    assert (level["source"], level["evidence"], level["value"]) == ("answer", "level_name", "L1")
    assert card["run"] == "auto"
    model.script("planner", tool_turn(("ask", {"questions": [{**question, "options": [
        {"label": "Invented", "value": "L1"}, {"label": "L2", "value": "L2"}]}]})), text_turn("No options."))
    out = runner.run(h.collect(h.message, s, "Choose another level."))
    assert not data(out, "questions") and "must come from a Revit read" in model.requests[-1]["messages"][-1]["content"]


def test_prefix_and_shortlist(harness, runner, model, monkeypatch):
    h = harness("lean")
    s = h.session()
    model.script("planner", *(text_turn("OK") for _ in range(3)))
    for session, brief in ((s, "A"), (s, "B"), (h.session(), "Another")):
        runner.run(h.collect(h.message, session, brief))
    prompts = [req["messages"][0]["content"] for req in model.requests]
    assert len(set(prompts)) == 1 and estimated_tokens(prompts[0]) < 6000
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


def test_limit_and_unsupported(harness, runner, model):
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
    for brief, feature in (("Use @L1", "mentions"), ("Use my sketch", "sketches"),
                           ("Run a saved workflow", "saved workflows"), ("Use the reviewer", "reviewer"),
                           ("Make a multi-step plan", "multi-step plans")):
        out = runner.run(h.collect(h.message, s, brief))
        assert data(out, "error")[0]["feature"] == feature and data(out, "error")[0]["code"] == "lean_unsupported"
    assert len(model.requests) == 6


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


@pytest.mark.anyio
async def test_mcp_auto(server, model, revit):
    model.script("planner", tool_turn(run()), tool_turn(run()))
    async with connect(server("auto", profile="lean")) as client:
        card = await call(client, "request", message=BRIEF)
        assert card["state"] == "card" and card["card"]["confirm"]["allowed"]
        result = await call(client, "confirm", session_id=card["session_id"])
        assert result["execution"]["success"] and "4242" in result["text"]
        card = await call(client, "request", message=BRIEF.replace("start_x=0, ", ""))
        denied = await call(client, "confirm", session_id=card["session_id"])
        assert "start_x" in denied["confirm"]["reason"]
    assert len(model.requests) == 2 and len(writes(revit)) == 1
    assert Ledger().recent()[0]["confirmed_by"] == "designer:mcp-auto"


def test_bench_auto(bench, model, revit):
    model.script("planner", tool_turn(run()), tool_turn(run({}, "query_levels")), text_turn("L1 and L2."))
    report, _, _ = bench([{"id": "wall", "kind": "tool", "message": BRIEF, "expect": {"tool": "create_wall"}},
                          {"id": "levels", "kind": "query", "message": "Read levels."}],
                         "--run", "auto", "--profile", "lean", *EXECUTE)
    trial, = report["runs"][0]["runs"]
    assert set(report["runs"][0]["roles"]) == {"planner"}
    assert trial["trace_usage"]["match"] and trial["totals"]["calls"] == 3
    assert all(task["correct"] for task in trial["tasks"])
    assert len(writes(revit)) == 1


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


def test_model_unit_assumption(harness, runner, model):
    h = harness("lean")
    model.script("planner", tool_turn(run()))
    events = runner.run(h.collect(h.message, h.session(), BRIEF.replace("height=3000", "height=3000 cm"),
                                  unattended=True))
    card, = data(events, "spec")
    assert card["confirm_interpretations"] == ["height"] and "height" in card["run_reason"]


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
    out = runner.run(h.collect(h.message, s, BRIEF, unattended=True))
    wire = model.requests[1]["messages"][-1]["content"]
    projected = json.loads(wire)
    assert projected["success"] and projected["truncated"] and len(wire) <= READ_CHARS
    card, = data(out, "spec")
    ref = next(p["evidence"] for p in card["spec"]["parameters"] if p["name"] == "type_name")
    assert ref == f"result:{projected['evidence_id']}#Items.79.Name" and card["run"] == "auto"


def test_per_message_profile_keeps_receipt_with_card(harness, runner, model):
    h = harness("roles")
    s = h.session()
    model.script("planner", tool_turn(run()))
    runner.run(h.collect(h.message, s, BRIEF, profile="lean"))
    result = runner.run(h.collect(h.confirm, s))
    assert len(model.requests) == 1 and "4242" in "".join(data(result, "token"))
