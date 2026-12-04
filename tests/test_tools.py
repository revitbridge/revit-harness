import json
import socket
import subprocess
import sys

import pytest
from revit_bridge.capabilities import ToolStore
from revit_bridge.paths import builtin_capabilities_dir
from revit_bridge.revit import RevitClientPool
from revit_bridge.spec.models import TaskSpec

from revit_harness import ports, tools
from revit_harness.catalogue import TOOL_NAMES
from revit_harness.local import LocalRevit
from revit_harness.session import Session
from tests.fake_revit import FakeRevit


WALL = {"level_name": "L1", "start_x": 0, "start_y": 0, "end_x": 5000, "end_y": 0, "height": 3000}
READER = "get_element_geometry"
STEPS = [{"id": "a", "title": "Inspect", "tool": READER},
         {"id": "b", "title": "Build wall", "tool": "create_wall"}]
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jCowAAAAASUVORK5CYII="


def spec_for(tool, **params):
    return {
        "task": f"run {tool}",
        "action": {"kind": "run_tool", "tool": tool},
        "parameters": [
            {"name": k, "value": v, "unit": "mm" if isinstance(v, (int, float)) else None,
             "source": "answer", "evidence": f"q_{k}"}
            for k, v in params.items()
        ],
    }


# from tests/test_api_v1.py::test_snapshot_is_the_package_snapshot
def test_default_local_port_uses_package_pool(revit, session, runner):
    async def check():
        with ports.use(ports.Ports(revit=LocalRevit())):
            try:
                snap = await tools.call_tool("get_project_snapshot", {"categories": ["OST_Walls"]}, session)
                assert snap.result["document"]["title"] == "Project1"
                assert [t["category"] for t in snap.result["family_types"]] == ["OST_Walls"]
                assert revit.requests
            finally:
                await RevitClientPool.disconnect()
    runner.run(check())


# from tests/test_host_loop.py::test_host_loop_walks_the_bridge_flow
def test_snapshot_missing_parameters_and_wall_cards(call, session):
    snap = call("get_project_snapshot", {"categories": ["OST_Walls"]}).result
    assert [level["name"] for level in snap["levels"]] == ["L1", "L2"]
    assert snap["fingerprint"] and session.snapshot_fingerprint == snap["fingerprint"]
    questions = call("missing_params", {"tool": "create_wall", "known": {"start_x": 0, "start_y": 0},
                                        "language": "en"}).result
    assert [q["param"] for q in questions] == ["level_name", "end_x", "end_y"]
    assert [o["value"] for o in questions[0]["options"]] == ["L1", "L2"]

    wrong = spec_for("create_wall", **{**WALL, "level_name": "L9"})
    bad = call("propose_spec", {"spec": wrong})
    assert bad.result["accepted"] is False
    assert bad.spec_event["errors"] == []
    assert bad.spec_event["reconcile"] == bad.result["reconcile"]
    assert [(c["param"], c["kind"]) for c in bad.result["reconcile"]["conflicts"]] == [("level_name", "not_found")]
    assert [o["value"] for o in bad.result["reconcile"]["questions"][0]["options"]] == ["L1", "L2"]
    missing = call("propose_spec", {"spec": spec_for("create_wall")})
    assert missing.result["accepted"] is False
    assert "level_name" in [q["param"] for q in missing.result["reconcile"]["questions"]]

    right = {**spec_for("create_wall", **WALL), "snapshot_fingerprint": snap["fingerprint"]}
    good = call("propose_spec", {"spec": right})
    assert good.result["accepted"] is True and good.result["errors"] == []
    assert good.result["reconcile"]["ready"] and good.result["reconcile"]["questions"] == []
    assert set(good.spec_event) == {"spec", "card", "errors", "reconcile"}
    assert good.spec_event["card"].startswith("Task: run create_wall\nTool: create_wall (run_tool)")
    assert session.spec == good.spec_event["spec"]


# from tests/test_api_v1.py::test_reconcile_checks_the_draft_against_the_snapshot
def test_reconcile_against_live_or_supplied_snapshot(call, revit):
    wrong = spec_for("create_wall", **{**WALL, "level_name": "L9"})
    report = call("reconcile", {"spec": wrong}).result
    conflict, = report["conflicts"]
    assert not report["ready"] and conflict["available"] == ["L1", "L2"]
    snapshot = call("get_project_snapshot", {}).result
    count = len(revit.requests)
    spec = spec_for("create_wall", **WALL)
    assert call("reconcile", {"spec": spec, "snapshot": snapshot}).result["ready"]
    assert call("reconcile", {"spec": spec, "snapshot": {"levels": 3}}).result["error"] == "invalid_snapshot"
    assert len(revit.requests) == count


# from tests/test_api_v1.py::test_query_returns_the_package_answer_as_is
def test_query_levels(call):
    result = call("query", {"kind": "levels"}).result
    assert result["kind"] == "levels" and [level["name"] for level in result["items"]] == ["L1", "L2"]
    assert call("query", {"kind": "rooms"}).result["error"] == "unknown_kind"


# from tests/test_api_v1.py::test_tool_choices_come_from_revit
def test_tool_choices(call):
    choices = call("get_tool_choices", {"name": "create_wall"}).result
    assert [level["value"] for level in choices["level_name"]] == ["L1", "L2"]
    assert choices["type_name"] == [{"label": "OST_Walls-TypeA", "value": "OST_Walls-TypeA"}]
    assert call("get_tool_choices", {"name": "query_levels"}).result == {
        "message": "Tool 'query_levels' has no dynamic parameters"}
    assert call("get_tool_choices", {"name": "absent"}).result == {"error": "unknown_tool", "tool": "absent"}


# from tests/test_workbench.py::test_a_pack_another_process_saves_is_listed_at_once
def test_list_tools_reads_disk_on_each_call(call):
    before = {t["name"]: t for t in call("list_tools", {}).result}
    assert set(before) == {p.stem for p in builtin_capabilities_dir().glob("*.yaml") if not p.name.startswith("_")}
    assert before[READER]["builtin"] and before[READER]["read_only"]
    assert "directly" in before[READER]["description"]
    subprocess.run([sys.executable, "-c", "from revit_bridge.capabilities import ToolStore; "
                    "ToolStore().solidify(name='harness_test_pack', code='return 1;', description='test')"],
                   check=True, timeout=30)
    after = {t["name"]: t for t in call("list_tools", {}).result}
    assert set(after) == set(before) | {"harness_test_pack"}
    assert after["harness_test_pack"]["origin"] == "user"
    assert all("directory" not in item for item in after.values())


# from tests/test_host_loop.py::test_tool_failures_are_results_the_model_can_read
def test_unknown_and_malformed_arguments(call):
    assert call("no_such_tool", {}).result == {"error": "unknown_tool", "tool": "no_such_tool", "known": sorted(TOOL_NAMES)}
    for raw in ("not json", "[]", "null"):
        args = tools.parse_arguments(raw)
        assert args is None
        assert call("list_tools", args).result == {"error": "invalid_args", "message": "arguments must be a JSON object"}
    assert tools.parse_arguments(" ") == {}


# from tests/test_host_loop.py::test_propose_spec_edge_cases
# from tests/test_host_loop.py::test_tool_failures_are_results_the_model_can_read
def test_invalid_proposal_and_unreachable_revit(revit, session, runner, monkeypatch):
    async def check(endpoint):
        with ports.use(ports.Ports(revit=LocalRevit())):
            for name, args in [("get_project_snapshot", {}), ("query", {"kind": "levels"})]:
                outcome = await tools.call_tool(name, args, session)
                assert outcome.result["error"] == "revit_unreachable" and outcome.result["endpoint"] == endpoint
                if name == "query":
                    assert outcome.result["kind"] == "levels"
            bad = await tools.call_tool("propose_spec", {"spec": {"task": "x"}}, session)
            assert bad.spec_event is None and bad.result["errors"][0]["code"] == "invalid_spec"
            assert not bad.result["accepted"] and session.spec is None
            assert bad.result["reconcile"] is None
            verdict = await tools.call_tool("propose_spec", {"spec": spec_for("create_wall", **WALL)}, session)
            assert verdict.result["accepted"] is False and verdict.spec_event["reconcile"] is None
            assert verdict.spec_event["errors"] == []
            assert verdict.spec_event["card"].startswith("Task: run create_wall")
            assert verdict.spec_event["reconcile_error"] == verdict.result["reconcile"]
            assert verdict.result["reconcile"]["error"] == "revit_unreachable"
            missing = await tools.call_tool("missing_params", {"tool": "create_wall"}, session)
            assert missing.result[0]["options"] == []

    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        host, port = unavailable.getsockname()
        monkeypatch.setenv("REVIT_BRIDGE_HOST", host)
        monkeypatch.setenv("REVIT_BRIDGE_PORT", str(port))
        runner.run(check(f"{host}:{port}"))


# from tests/test_chat_no_code.py::test_an_execute_code_proposal_is_refused_without_a_card
def test_code_proposal_keeps_previous_spec(call, session, revit):
    session.spec = {"previous": True}
    spec = {"task": "run code", "action": {"kind": "execute_code", "code": "return 1;"}, "parameters": []}
    verdict = call("propose_spec", {"spec": spec})
    assert not verdict.result["accepted"] and verdict.result["errors"][0]["code"] == "code_not_offered"
    assert verdict.spec_event is None and session.spec == {"previous": True} and revit.requests == []


# from tests/test_workbench.py::test_the_model_s_tools_refuse_a_bad_tool_name_before_the_store_is_asked
@pytest.mark.parametrize("name", ["con", "NUL", "com1", "lpt9", "a/../b", "", None, 7])
def test_invalid_names_never_reach_store(call, monkeypatch, name):
    def unexpected(*args):
        pytest.fail("invalid name reached ToolStore")
    monkeypatch.setattr(ToolStore, "load", unexpected)
    assert call("missing_params", {"tool": name}).result["error"] == "invalid_tool_name"
    assert call("get_tool_choices", {"name": name}).result["error"] == "invalid_tool_name"
    if isinstance(name, str) and name:
        spec = spec_for(name)
        assert call("reconcile", {"spec": spec}).result["error"] == "invalid_tool_name"
        refusal = call("propose_spec", {"spec": spec})
        assert refusal.spec_event is None and refusal.result["errors"][0]["code"] == "invalid_tool_name"


# from tests/test_mentions.py::test_a_pick_of_another_session_is_unknown_mention
def test_empty_picks_refuse_mention_evidence(call):
    other = Session("another")
    other.remember_picks("local", [{"kind": "level", "id": 1, "name": "L1"}])
    spec = spec_for("create_wall", **WALL)
    spec["parameters"][0].update(evidence="mention:level#1", source="tool")
    errors = call("reconcile", {"spec": spec}).result["errors"]
    assert [e["code"] for e in errors] == ["unknown_mention"]
    proposal = call("propose_spec", {"spec": spec})
    assert not proposal.result["accepted"] and [e["code"] for e in proposal.result["errors"]] == ["unknown_mention"]


# from tests/test_mentions.py::test_the_spec_routes_refuse_an_unknown_mention
def test_recheck_reports_each_bound_pick(local, runner, session):
    spec = spec_for("select_elements", element_ids="10,20")
    spec["parameters"][0].update(source="tool", evidence="mention:element#10,20")
    draft = TaskSpec.model_validate(spec)
    assert runner.run(local.recheck_picks(draft, session)) == []
    session.remember_picks(local.scope, [{"kind": "element", "id": i} for i in (10, 20)])
    errors = runner.run(local.recheck_picks(draft, session))
    assert [(e.param, e.code) for e in errors] == [("element_ids", "unknown_mention")] * 2
    assert all(f"mention:element#{i}" in e.message for i, e in zip((10, 20), errors))


# from tests/test_direct_reads.py::test_reader_returns_to_planner_without_a_confirmation_or_supervisor
# from tests/test_direct_reads.py::test_limit_is_per_designer_message
def test_direct_read_evidence_and_limit(call, revit, local, session, monkeypatch, caplog):
    key = "fake-r2a-model-key"
    monkeypatch.setenv("LLM_API_KEY", key)
    limit = ports.TurnOptions.direct_run_limit
    session.direct_reads = limit - 1
    original = revit.handler

    def handler(req):
        if "LocationCurve" in req.get("params", {}).get("code", ""):
            return FakeRevit.code_result(req["id"], {"Midpoint": 1750})
        return original(req)
    revit.handler = handler
    args = {"spec": spec_for(READER, element_id=72)}
    read = call("propose_spec", args)
    assert read.read_tool == READER and read.spec_event is None and read.result["success"]
    assert read.result["result"] == {"Midpoint": 1750}
    evidence = read.result["evidence_id"]
    assert session.read_results["local", evidence] == read.result["result"]
    row = local.ledger.get(evidence)
    assert (row["host"], row["scope"], row["channel"], row["confirmed_by"]) == (
        "harness", "local", "host_ui", "host:read-only")
    assert "token" not in read.result
    assert key not in json.dumps([read.result, row, revit.requests]) + caplog.text
    before = len(revit.requests)
    assert call("propose_spec", args).result["error"] == "read_limit"
    assert call("open_view", {"name": "Plan"}).result["error"] == "read_limit"
    assert len(revit.requests) == before and session.direct_reads == limit


# from tests/test_direct_reads.py::test_a_user_override_never_gets_direct_execution
def test_user_override_requires_card(call, local, session):
    store = local.store
    original = store.path_of(READER).read_bytes()
    store.user_dir.mkdir(parents=True, exist_ok=True)
    (store.user_dir / (READER + ".yaml")).write_bytes(original)
    card = call("propose_spec", {"spec": spec_for(READER, element_id=72)})
    assert card.spec_event and card.read_tool is None
    assert session.direct_reads == 0 and local.ledger.recent() == []


# from tests/test_auto_run.py::test_delete_card_discloses_assistant_selection
@pytest.mark.parametrize("tool,params,result,shown", [
    ("select_by_filter", {"category": "OST_Walls"}, {"Count": 31, "ElementIds": list(range(1, 32))},
     [str(i) for i in range(1, 21)]),
    ("select_elements", {"element_ids": "71,72", "mode": "remove"}, {"Count": 5}, []),
    ("clear_selection", {}, {"Count": 0}, []),
])
def test_selection_writer_discloses_provenance_on_card(tool, params, result, shown, revit, local, call):
    original = revit.handler

    def handler(req):
        if "SetElementIds" in req.get("params", {}).get("code", ""):
            return FakeRevit.code_result(req["id"], result)
        return original(req)
    revit.handler = handler
    read = call("propose_spec", {"spec": spec_for(tool, **params)})
    assert read.read_tool == tool and read.result["ui_only"] and read.result["success"]
    assert local.device_selection.assistant and local.device_selection.writes == 0
    card = call("propose_spec", {"spec": spec_for("delete_selected")})
    assert card.spec_event["assistant_selection"] == {"tool": tool, "count": result["Count"], "ids": shown}
    assert len(local.ledger.recent()) == 1


# from tests/test_direct_reads.py::test_explicit_reader_step_records_evidence_and_rejects_stale_ids
def test_plan_reader_completes_only_the_named_step(call, session):
    stale = call("propose_spec", {"step_id": "missing", "spec": spec_for(READER, element_id=72)})
    assert stale.result["errors"][0]["code"] == "invalid_step"
    session.request_text = "Inspect the element, then build the wall."
    plan = call("set_plan", {"steps": STEPS})
    assert plan.result["original_request"] == session.request_text
    assert plan.plan_event["steps"][0]["status"] == "pending"
    args = {"spec": spec_for(READER, element_id=72)}
    assert call("propose_spec", args).plan_event is None and session.plan.current.id == "a"
    read = call("propose_spec", {**args, "step_id": "a"})
    assert read.plan_event["steps"][0]["evidence_id"] == read.result["evidence_id"]
    card = call("propose_spec", {"spec": spec_for("create_wall", **WALL), "step_id": "b"})
    assert [s["status"] for s in card.plan_event["steps"]] == ["done", "proposed"]


# from tests/test_multi_step.py::test_invalid_plan_is_refused_without_a_plan_event
def test_invalid_plan(call, session):
    outcome = call("set_plan", {"steps": STEPS[:1]})
    assert outcome.result["error"] == "invalid_plan" and outcome.plan_event is session.plan is None


# from tests/test_reviewer.py::test_plan_and_selection_restored_when_no_replacement
def test_proposal_checkpoint_restores_plan_and_selection(call, session):
    call("set_plan", {"steps": STEPS})
    previous = session.card_selection = ("local", object())
    session.pending_interpretations["original"] = True
    restore = tools.proposal_checkpoint(session)
    card = call("propose_spec", {"spec": spec_for("create_wall", **WALL), "step_id": "a"})
    assert card.result["accepted"] and session.plan.current.status == "proposed"
    session.direct_reads += 1
    session.pending_interpretations.clear()
    session.auto_assumptions = ("new",)
    restore()
    assert session.spec is session.plan.proposed is None and session.plan.current.status == "pending"
    assert session.card_selection is previous and session.proposed_in_request is False
    assert session.plan.interpretations == [] and session.direct_reads == 0
    assert session.pending_interpretations == {"original": True} and session.auto_assumptions is None


# from tests/test_selection_capture.py::test_capture_context_on_following_turns_and_privacy
def test_view_tools_keep_pixels_in_image_event(call, local, revit, session):
    original = revit.handler
    commands = {"export_view_image_in_revit": {"png_base64": PNG, "width": 1, "height": 1, "view_name": "Plan"},
                "activate_view_in_revit": {"view_name": "Plan", "view_type": "Plan", "view_id": 15}}

    def handler(req):
        if req["method"] == "get_bridge_capabilities":
            return FakeRevit.ok(req["id"], {"protocol": "1", "methods": ["send_code_to_revit", *commands]})
        if req["method"] in commands:
            return FakeRevit.ok(req["id"], commands[req["method"]])
        return original(req)
    revit.handler = handler
    view = call("open_view", {"name": "Plan"})
    assert view.result["ui_only"] and view.result["success"] and view.image_event is None
    capture = call("capture_view_image", {})
    assert capture.image_event == {**commands["export_view_image_in_revit"],
                                   "capture_id": session.captures.for_scope("local")[0].id}
    assert capture.result["width"] == capture.result["height"] == 1 and capture.result["success"]
    assert PNG not in str((view.result, capture.result, session.read_results, session.history, local.ledger.recent()))


# from tests/test_questions.py::test_form_ends_turn_and_answers_reach_planner
def test_questions_form(call):
    question = {"id": "level", "text": "Base level?", "allow_other": True,
                "options": [{"value": 1, "label": "L1"}, {"value": 2, "label": "L2"}]}
    outcome = call("ask_designer", {"questions": [question]})
    assert outcome.questions_event == outcome.result and outcome.result["ask_id"]
    assert outcome.result["questions"][0]["text"] == "Base level?"
    assert call("ask_designer", {"questions": []}).result["error"] == "invalid_questions"


# from tests/test_selection_capture.py::test_watch_then_submit_verified_answer
def test_selection_question(call, revit):
    selection = {"mode": "single", "prompt": "Choose a wall", "category": "OST_Walls"}
    outcome = call("ask_selection", selection)
    assert outcome.questions_event["selection"] == selection and outcome.questions_event["ask_id"]
    assert outcome.result == {"awaiting_designer": True} and revit.requests == []
    assert call("ask_selection", {}).result == {"error": "invalid_selection"}


def test_missing_workflow_and_argument_validation(call, session):
    assert call("use_workflow", {"name": "absent", "inputs": {}}).result == {
        "error": "unknown_workflow", "message": "Unknown workflow: absent"}
    assert call("use_workflow", {"name": "../bad"}).result["error"] == "invalid_tool_name"
    assert call("use_workflow", {"inputs": []}).result["error"] == "invalid_workflow"
    assert session.pending_workflow is session.plan is None
    session.proposed_in_request = True
    assert call("use_workflow", {"name": "absent"}).result["error"] == "plan_after_card"
