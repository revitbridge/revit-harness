"""Inputs shared by the turn-engine parity recordings and their replay."""
import json
import time
from types import SimpleNamespace
from uuid import UUID

from revit_bridge import execution
from revit_bridge.evidence import ledger
from revit_bridge.snapshot import project

from tests.fake_model import USAGE_SHAPES, json_turn, text_turn, tool_turn

BASES = ("single", "roles", "roles_analyst")
RECIPES = {
    "read": "test_roles.py::test_route_query_runs_the_planner_with_the_read_tools_only",
    "card": "test_default_path.py::test_a_requested_mode_sends_what_its_switch_sends",
    "confirm": "test_host_loop.py::test_host_loop_walks_the_bridge_flow + test_roles.py::test_route_tool_proposes_and_the_supervisor_reports",
    "questions": "test_questions.py::test_form_ends_turn_and_answers_reach_planner",
    "plan": "test_multi_step.py::test_wall_result_reaches_window_card_and_final_report",
    "pass": "test_reviewer.py::test_pass_only_adds_the_review_frames",
    "revise": "test_reviewer.py::test_one_send_back_closes_calls_and_only_releases_the_second_card",
    "scout": "test_scout.py::test_found_facts_and_private_tool_rounds",
    "looker": "test_looker.py::test_described_pictures_and_private_handoff",
    "use_workflow": "backend/api/chat.py::Turn.loop (unknown workflow and designer follow-up)",
}
CASES = [(mode, kind) for mode in BASES for kind in ("read", "card", "confirm", "questions", "plan")]
CASES += [("checked", "pass"), ("checked", "revise"), ("research", "scout"), ("pictured", "looker")]
CASES += [("roles", "use_workflow"), ("single", "use_workflow")]
PROFILES = {"checked": {"base": "roles", "roles": {"reviewer": True}},
            "research": {"base": "roles_analyst", "roles": {"scout": True}},
            "pictured": {"base": "roles_analyst", "roles": {"looker": True}}}
MODELS = {"models": {"main": {"base_url": "https://fake.example/v1", "model": "main-model", "api_key_env": "R2B_FAKE_KEY"},
                     "eyes": {"base_url": "https://fake.example/v1", "model": "vision-model", "api_key_env": "R2B_FAKE_KEY",
                              "vision": True}},
          "roles": {"planner": "main", "looker": "eyes"}}
FAKE_KEY = "fake-key-for-r2b-parity"
CLOCK = SimpleNamespace(monotonic=lambda: 10.0, time=time.time)
WALL = {"level_name": "L1", "start_x": 0, "start_y": 0, "end_x": 5000, "end_y": 0, "height": 3000}
STEPS = [{"id": "wall", "title": "Build the wall", "tool": "create_wall"},
         {"id": "window", "title": "Place the window", "tool": "create_window_on_wall"}]
FORM = {"questions": [{"id": "level", "text": "Base level?", "allow_other": True,
                       "options": [{"value": 1, "label": "L1"}, {"value": 2, "label": "L2"}]}]}
WORKFLOW_FOLLOWUP = "Which workflow did I ask for?"
ROUTING_TOOL = {"route": "tool", "tool": "create_wall", "facts_needed": ["end point"], "note": "Ask for the end."}
ROUTING_QUERY = {"route": "query", "facts_needed": [], "note": "Read the levels."}
SCOUT_ROUTING = {"route": "query", "facts_needed": ["level names", "grid names"], "note": "Check the model."}
FACTS = {"facts": [{"need": "level names", "answer": "L1 and L2"}], "missing": ["grid names"]}
DONE = {"verdict": "done", "report": "One wall was created on L1; the validator passed."}
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jCowAAAAASUVORK5CYII="


def canonical(body):
    return json.dumps(body, sort_keys=True, ensure_ascii=False)


def fixed_sources(patch, plans, questions, tools, captures):
    # Fix input sources only. No transformations on model requests or output events.
    patch.setattr(project, "time", CLOCK)
    patch.setattr(execution, "time", CLOCK)
    patch.setattr(ledger, "new_id", lambda now=None: "ev_20260101T000000_aabbcc")
    patch.setattr(plans, "uuid4", lambda: UUID(int=1))
    patch.setattr(questions, "uuid4", lambda: UUID(int=2))
    patch.setattr(tools, "uuid4", lambda: UUID(int=3))
    patch.setattr(captures, "secrets", SimpleNamespace(token_hex=lambda size: "ab" * size))


def script(model, mode, kind, spec_for):
    role = "single" if mode == "single" else "planner"
    if mode == "roles_analyst" or mode in ("research", "pictured"):
        routing = SCOUT_ROUTING if kind == "scout" else ROUTING_QUERY if kind in ("read", "looker") else ROUTING_TOOL
        model.script("analyst", json_turn(routing, usage=USAGE_SHAPES["openai"][0]))
    wall = spec_for("create_wall", **WALL)
    propose = tool_turn(("propose_spec", {"spec": wall}))
    message = "a wall on L1"
    if kind == "read":
        message = "levels?"
        model.script(role, tool_turn(("query", {"kind": "levels"})), text_turn("L1 and L2."))
    elif kind in ("card", "confirm", "pass"):
        model.script(role, propose, text_turn("The card is below.", usage=USAGE_SHAPES["deepseek"][0]))
        if kind == "confirm":
            if mode == "single":
                model.script(role, text_turn("It ran."))
            else:
                model.script("supervisor", json_turn(DONE))
        elif kind == "pass":
            model.script("reviewer", json_turn({"verdict": "pass", "note": "Looks right."}))
    elif kind == "questions":
        message = "Place the wall"
        model.script(role, tool_turn(("ask_designer", FORM), ("list_tools", {})), text_turn("L1 selected"))
    elif kind == "use_workflow":
        message = "Run the missing_layout workflow."
        model.script(role, tool_turn(("use_workflow", {"name": "missing_layout", "inputs": {}}), ("list_tools", {})),
                     text_turn("You asked for missing_layout."))
    elif kind == "plan":
        message = "Build a wall then place a window at its end. The sill is 900 mm."
        model.script(role, tool_turn(("set_plan", {"steps": STEPS})),
                     tool_turn(("propose_spec", {"spec": wall, "step_id": "wall"})), text_turn("Wall card."))
    elif kind == "revise":
        model.script(role, tool_turn(("propose_spec", {"spec": {**wall, "task": "First wall"}}), ("list_tools", {})),
                     tool_turn(("propose_spec", {"spec": {**wall, "task": "Second wall"}})), text_turn("Ready."))
        model.script("reviewer", json_turn({"verdict": "revise", "note": "Check the wall.", "fix": "Use the second location."}),
                     json_turn({"verdict": "pass", "note": ""}))
    elif kind == "scout":
        message = "Check these levels."
        model.script("scout", tool_turn(("query", {"kind": "levels"}), content="Private scout reasoning."), json_turn(FACTS))
        model.script(role, text_turn("Ready."))
    elif kind == "looker":
        message = "Describe."
        model.script("looker", text_turn("Walls on the left."))
        model.script(role, text_turn("Ready."))
    return message


def seed_session(session, kind):
    if kind == "looker":
        session.captures.add("local", {"png_base64": PNG, "width": 1, "height": 1, "view_name": "Plan"})
    if kind == "scout":
        session.add_message("user", "Earlier planner conversation.")


def answer(form):
    return {"ask_id": form["ask_id"], "items": [{"id": "level", "value": 1, "label": "L1"}]}

AUTO_CASES = [(mode, kind) for mode in ("roles", "single") for kind in ("read", "refused", "accepted")]


def auto_script(model, mode, kind, spec_for):
    if kind == "read":
        return script(model, mode, kind, spec_for)
    wall = spec_for("create_wall", **WALL)
    for binding in wall["parameters"]:
        binding.update(evidence=f"{binding['name']}={binding['value']}")
    if kind == "refused":
        wall["parameters"][0].update(source="tool", evidence="tool:query:levels")
    role = "single" if mode == "single" else "planner"
    model.script(role, tool_turn(("propose_spec", {"spec": wall}), ("query", {"kind": "levels"})))
    if kind == "accepted":
        model.script("supervisor", json_turn(DONE))
    return "Build a wall, " + ", ".join(f"{key}={value}" for key, value in WALL.items())


def capture_wire(model):
    import httpx
    bodies = []
    def handle(request):
        bodies.append(request.content.decode("utf-8"))
        return model._handle(request)
    model.transport = httpx.MockTransport(handle)
    return bodies
