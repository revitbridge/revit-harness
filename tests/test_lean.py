import json
import re
import pytest
from mcp import types
from revit_bridge.evidence.ledger import Ledger

from revit_harness.entry import Entry
from revit_harness.lean import READ_CHARS
from revit_harness.lean_context import estimated_tokens, index
from revit_harness.ports import TurnOptions
from tests.fake_model import text_turn, tool_turn
from tests.fake_revit import FakeRevit
from tests.test_bench_runner import bench
from tests.test_command_line import cli, writes
from tests.test_engine import data, harness
from tests.test_mcp_server import anyio_backend
from tests.fake_revit import WALL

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


@pytest.mark.parametrize("mode,tty", [("auto", True)])
def test_chat_unattended(mode, tty, cli, revit, model):
    model.script("planner", tool_turn(run()))
    out = cli("chat", "--profile", "lean", "--confirm", mode, stdin=BRIEF + "\n", tty=tty)
    assert out.code == 6 and "Unattended confirmation refused (lean_needs_person)" in out.err
    assert not writes(revit) and not Ledger().recent()


def test_piped_chat_cannot_confirm_lean_card(cli, model, revit, tmp_path):
    wire = False
    (tmp_path / "harness.yml").write_text("profiles: {alternate: {base: lean}}", encoding="ascii")
    model.script("planner", tool_turn(run()))
    commands = [BRIEF, "/profile alternate", "/yes", "/card", "/no", "/quit"]
    out = cli("chat", "--profile", "lean", *(["--json"] if wire else []), stdin="\n".join(commands))
    assert out.code == 0 and "lean_needs_person" in out.err
    assert not writes(revit) and not Ledger().recent()
    assert out.out.count("Reconcile: ready") == 2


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


def test_bench_auto(bench, model, revit):
    model.script("planner", tool_turn(run()), tool_turn(run({}, "query_levels")), text_turn("L1 and L2."))
    report, _, _ = bench([{"id": "wall", "kind": "tool", "message": BRIEF, "expect": {"tool": "create_wall"}},
                          {"id": "levels", "kind": "query", "message": "Read levels."}],
                         "--run", "auto", "--profile", "lean", code=6)
    trial, = report["runs"][0]["runs"]
    assert set(report["runs"][0]["roles"]) == {"planner"}
    assert trial["totals"]["calls"] == 3
    assert all(task["correct"] for task in trial["tasks"])
    wall = trial["tasks"][0]
    assert wall["auto_refusal"] == "lean_needs_person" and "execution" not in wall and not writes(revit)
    assert wall["needs_confirmation"] is False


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


ASK = ("ask", {"questions": [{"id": "level_name", "text": "Which level?",
                              "options": [{"label": n, "value": n} for n in ("L1", "L2")]}]})


@pytest.mark.parametrize("first,kind", [(ASK, "questions")])
def test_trailing_reads_are_skipped(first, kind, harness, runner, model):
    h = harness("lean")
    read = run({}, "query_levels")
    repeat = ("run", {**read[1], "repeat": True})
    model.script("planner", tool_turn(first, read, repeat, ("query", {"kind": "levels", "args": {}})))
    events = runner.run(h.collect(h.message, h.session(), BRIEF))
    skipped = [e for e in data(events, "tool") if e["status"] == "skipped"]
    assert [(e["id"], e["name"]) for e in skipped] == [("1.1.2", "run"), ("1.1.3", "run"), ("1.1.4", "query")]
    assert len(data(events, kind)) == 1 and not Ledger().recent()


@pytest.mark.parametrize("entry,hint", [(Entry.neutral(), "请在宿主应用中确认待执行的任务卡。")])
def test_pending_hint_uses_card_language(entry, hint, harness, runner, model):
    h = harness("lean", options=TurnOptions(entry=entry))
    s = h.session()
    model.script("planner", tool_turn(run()))
    runner.run(h.collect(h.message, s, BRIEF, language="zh"))
    events = runner.run(h.collect(h.message, s, "yes"))
    assert data(events, "token") == [hint] and len(model.requests) == 1
