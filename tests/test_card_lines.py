"""Approval text regressions. Each test names the mutation it detects."""
import json
from types import SimpleNamespace

import pytest
import yaml
from revit_bridge.capabilities import ToolStore
from revit_harness import cards, console
from revit_harness.entry import Entry
from revit_harness.events import Event
from revit_harness.service import Approvals, Service
from revit_harness.trace import Redactor
from tests.fake_revit import SNAPSHOT_RESULT, WALL
from tests.test_command_line import writes
from tests.test_engine import harness
from tests.test_mcp_server import anyio_backend
from tests.test_service import completed


BREAKS = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"


def test_complete_prompt_and_card_fit_at_the_exact_character_limits():
    """Mutation: reject equality, or count encoded Unicode bytes instead of displayed characters."""
    prompt = "\u4e2d" * 30_000
    card = {"text": "\u4e2d" * (60_000 - len(cards.line_json({"text": ""})))}
    assert cards.bound_prompt(prompt) == prompt and cards.bound_card(card) == card


def test_oversize_redacted_publication_clears_ready_card(harness, runner, monkeypatch):
    """Mutation: leave the engine's card confirmable after the service refuses its redacted size."""
    keys = []
    service = Service(harness(secrets=lambda: keys), "person")

    def propose():
        return runner.run(completed(service.call("create_level", {"name": "demo-key" * 10, "elevation": 0}, dry_run=True)))

    card = propose()["card"]
    monkeypatch.setattr(cards, "CARD_CHARS", len(cards.line_json(card)))
    keys.append("demo-key")
    refused = propose()
    assert refused["code"] == "invalid_args" and "card as JSON" in refused["text"]
    sid = refused["session_id"]
    assert not service.has_pending_card(sid) and "card" not in runner.run(service.thread_status(sid))
    assert runner.run(completed(service.approval_respond(sid, "approve")))["code"] == "not_ready"


TASK_PARTS = ["Build", "Task: label", "Selected elements: 999", "Pack defaults: none",
              "已选构件数量: 999", "工具默认值: none", "Matches the selection the assistant set with sample"]


@pytest.fixture
def wall_inputs(revit, selection):
    """Real pack loading and choice resolution against the private TCP fake."""
    store = ToolStore()
    path = store.path_of("create_wall")
    pack = yaml.safe_load(path.read_text(encoding="utf-8"))
    pack["parameters"].extend([
        {"name": "note", "type": "string", "source": "designer"},
        {"name": "element_ids", "type": "string", "source": "designer", "default": ""},
        {"name": "note_default", "type": "string", "source": "designer", "default": ""},
    ])
    store.user_dir.mkdir(parents=True, exist_ok=True)
    original = revit.handler

    def inputs(separator, *, selected=False):
        level = "Level" + separator + "label"
        wall_type = "Type" + separator + "label"
        pack["parameters"][-1]["default"] = "Default" + separator + "label"
        (store.user_dir / path.name).write_text(yaml.safe_dump(pack), encoding="utf-8")

        def handler(request):
            rid = request["id"]
            if "CategoryNames" in request.get("params", {}).get("code", ""):
                levels = [{**SNAPSHOT_RESULT["Levels"][0], "Name": level}]
                return revit.code_result(rid, {**SNAPSHOT_RESULT, "Levels": levels})
            if request["method"] == "get_available_family_types":
                return revit.ok(rid, [{"TypeName": wall_type, "FamilyName": "Basic", "Category": "Walls"}])
            return original(request)

        revit.handler = handler
        params = {**WALL, "level_name": level, "type_name": wall_type, "note": "Note" + separator + "label"}
        if not selected:
            params["element_ids"] = "42"
        return dict(tool="create_wall", task=separator.join(TASK_PARTS), params=params)
    return inputs


def test_form_choice_and_pending_entry_hint_are_single_lines(capsys):
    """Mutation: print raw choice labels or echo the raw entry hint on a pending card."""
    output = console.Output(SimpleNamespace(json=False, debug=False), Redactor())
    for sep in BREAKS:
        label = "A" + sep + "B"
        escaped = json.dumps(label)[1:-1]
        output.event(Event("questions", {"questions": [{"id": "q", "text": label, "options": [{"label": label}]}]}))
        assert capsys.readouterr().out.splitlines() == [f"1. {escaped} [q]", f"   1) {escaped}"]
        assert Entry("embedded", card_hint=label).pending_hint == escaped


def test_edited_pack_default_invalidates_pending_approval(harness, runner, wall_inputs, revit):
    """Mutations: trust the old defaults, compare only old keys, use Python ==, or keep a stale card."""
    edit = "add"
    args = wall_inputs(" ")
    h = harness()
    service = Service(h, Approvals("unattended", budget=1))
    path = h.ports.revit.store.path_of(args["tool"])
    pack = yaml.safe_load(path.read_text(encoding="utf-8"))
    param = pack["parameters"][-1]
    card = runner.run(completed(service.call(**args, dry_run=True)))
    sid = card["session_id"]
    assert "note_default" in card["card"]["spec"]["omitted_defaults"]
    if edit == "remove":
        pack["parameters"].remove(param)
    elif edit == "add":
        pack["parameters"].append({**param, "name": "added"})
    else:
        param["default"] = 0 if edit == "bool-to-number" else "new default"
    path.write_text(yaml.safe_dump(pack), encoding="utf-8")
    result = runner.run(completed(service.approval_respond(sid, "approve", card["card"]["card_id"])))
    assert result["code"] == "card_changed" and "execution" not in result
    assert not service.has_pending_card(sid) and "card" not in runner.run(service.thread_status(sid))
    assert not h.ports.revit.gate._tokens and not writes(revit) and service.budget.used == 0
