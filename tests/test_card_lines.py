"""Approval text regressions. Each test names the mutation it detects."""
import json
from types import SimpleNamespace

import pytest
import yaml
from mcp import types
from revit_bridge.capabilities import ToolStore
from revit_bridge.spec.models import projection_hash

from revit_harness import cards, console, mcp_server
from revit_harness.entry import Entry
from revit_harness.errors import ApiError
from revit_harness.events import Event
from revit_harness.trace import Redactor
from tests.fake_model import tool_turn
from tests.fake_revit import SNAPSHOT_RESULT, WALL, spec_for
from tests.test_app_server import initialize, pipe
from tests.test_command_line import cli
from tests.test_engine import data
from tests.test_mcp_server import anyio_backend, call, connect, server


BREAKS = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
SEPARATORS = [" ", *BREAKS]  # First run is the unspoofed reference for that client.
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


def check_text(text, reference, language, *, selected=False, model_prompt=False):
    lines = text.splitlines()
    assert len(lines) == len(reference.splitlines())
    task = "Task (written by the model): " if model_prompt else "Task: "
    assert [line for line in lines if line.startswith(task)] == [task + " ".join(TASK_PARTS)]
    count, defaults = (("已选构件数量: ", "工具默认值: ") if language == "zh" else
                       ("Selected elements: ", "Pack defaults: "))
    assert [line for line in lines if line.startswith(count)] == ([count + "2"] if selected else [])
    assert sum(line.startswith(defaults) for line in lines) == 1
    assert not any(line.startswith("Matches the selection") for line in lines)


def check_event(event, inputs, reference, language="en", *, selected=False):
    spec = event["spec"]
    assert spec["language"] == language
    assert spec["task"] == " ".join(TASK_PARTS)
    assert event["card_id"] == projection_hash(spec)
    values = {p["name"]: p["value"] for p in spec["parameters"]}
    assert all(p["display"].splitlines() == [p["display"]] for p in spec["parameters"] if p["display"])
    for key in ("note", "level_name", "type_name"):
        original = inputs["params"][key]
        assert values[key] == original
        assert json.dumps(original) in event["card"]
    default = inputs["params"]["note"].replace("Note", "Default")
    assert "note_default=" + json.dumps(default) in event["card"]
    check_text(event["card"], reference, language, selected=selected)


def test_cli_call_task_parameters_and_choices_before_display(cli, wall_inputs):
    """Mutation: forward the raw --task or print an unescaped display/evidence field."""
    reference = None
    for separator in SEPARATORS:
        args = wall_inputs(separator)
        argv = ("call", args["tool"], "--task", args["task"], "--params-json", "-", "--dry-run")
        wire = cli(*argv, "--json", stdin=json.dumps(args["params"]))
        assert wire.code == 0, wire.err
        event, = data(wire.events, "spec")
        reference = reference or event["card"]
        check_event(event, args, reference)
        terminal = cli(*argv, stdin=json.dumps(args["params"]))
        assert terminal.code == 0, terminal.err
        check_text(terminal.out, reference + "\nReconcile: ready", "en")


@pytest.mark.anyio
async def test_app_call_normalizes_before_hashing_and_publication(pipe, wall_inputs):
    """Mutation: bypass normalized storage or checked rendering on JSON-RPC call."""
    async with pipe([]) as peer:
        await initialize(peer, "none")
        reference = None
        for separator in SEPARATORS:
            args = wall_inputs(separator)
            result = (await peer.request("call", **args, dryRun=True))["result"]
            event = result["card"]
            reference = reference or event["card"]
            check_event(event, args, reference)
            pending = (await peer.request("thread/status", threadId=result["session_id"]))["result"]
            assert pending["card"] == event


@pytest.mark.anyio
@pytest.mark.parametrize("language", ["en", "zh"])
@pytest.mark.parametrize("model_run", [False, True], ids=["harness_call", "lean_run"])
async def test_model_and_structured_cards_through_prompt_and_gate(
        model_run, language, server, model, wall_inputs, monkeypatch):
    """Mutations: skip task normalization, use bridge card(), or append unchecked fields in MCP."""
    host = server(lang=language)
    gate = host.h.ports.revit.gate
    prompts, records = [], []
    issue = gate.issue

    def capture_issue(*args, **kwargs):
        confirmation = issue(*args, **kwargs)
        path, = gate.pending_dir.glob("*.json")
        records.append(json.loads(path.read_text(encoding="utf-8")))
        return confirmation

    monkeypatch.setattr(gate, "issue", capture_issue)

    async def accept(ctx, params):
        prompts.append(params.message)
        return types.ElicitResult(action="accept", content={"yes": True})

    reference = None
    async with connect(host, accept) as client:
        for count, separator in enumerate(SEPARATORS, 1):
            args = wall_inputs(separator, selected=model_run)
            if model_run:
                model.script("planner", tool_turn(("run", args)))
                result = await call(client, "request", message=args["params"]["note"], language=language)
            else:
                result = await call(client, "call", **args)
            event = result["card"]
            reference = reference or event["card"]
            check_event(event, args, reference, language, selected=model_run)
            if model_run:
                done = await call(client, "confirm", session_id=result["session_id"], card_id=event["card_id"])
                assert "execution" in done, done
            assert len(records) == len(prompts) == count
            stored = records[-1]
            assert stored["spec_hash"] == event["card_id"]
            assert stored["card"].splitlines()[:-1] == event["card"].splitlines()
            check_text(stored["card"], records[0]["card"], language, selected=model_run)
            check_text(prompts[-1], prompts[0], language, selected=model_run, model_prompt=model_run)
            for key in ("note", "level_name", "type_name"):
                assert json.dumps(args["params"][key]) in prompts[-1]
            assert "note_default=" + json.dumps("Default" + separator + "label") in prompts[-1]


@pytest.mark.parametrize("separator", BREAKS)
def test_all_rendered_fields_escape_before_join(separator):
    """Mutation: interpolate any raw field, or use plain ensure_ascii=False JSON."""
    def render(sep):
        value = "A" + sep + "B"
        given = spec_for(value)
        given.update(language="zh", task="a task", card_hint=value,
                     steps=[value], interpretations=[{"text": value, "confirmed": True}],
                     omitted_defaults={value: {"nested": value}},
                     selection={"document_id": "local", "element_ids": [1],
                                "set_by": {"tool": value, "count": 1}})
        given["parameters"] = [
            {"name": value, "display": value, "value": "original", "unit": "u" + value,
             "source": "designer", "evidence": value},
            {"name": "json", "source": "default", "value": {value: [value]}, "evidence": "default"},
        ]
        spec = cards.stored_spec(given)
        text = spec.card(confirmation=False)
        event = {"spec": spec.model_dump(), "card": text, "errors": [value], "reconcile": {}}
        return console.console_card(event).splitlines()

    rows = render(separator)
    # Replacing just the encoded separator reproduces *every* ordinary field,
    # including the unit, source, nested JSON keys, note, hint and the console detail.
    escaped = json.dumps(separator)[1:-1]
    assert [" ".join(line.replace(escaped, " ").split()) for line in rows] == [
        " ".join(line.split()) for line in render(" ")]


def test_task_normalization_collapses_all_controls_then_bounds():
    """Mutation: strip/split whitespace only, or cap the raw input before collapsing it."""
    controls = "".join(map(chr, [*range(32), *range(127, 160), 0x2028, 0x2029]))
    spec = cards.stored_spec({**spec_for("tool"), "task": "  A" + controls * 10 + "B  " + "c" * 400})
    assert spec.task == "A B " + "c" * 293 + "..."


def test_non_break_controls_are_visible_in_json_and_refused_in_rendered_fields():
    """Mutation: accept terminal controls that Python splitlines does not recognize."""
    for code in [*range(32), *range(127, 160)]:
        control = chr(code)
        value = "a" + control + "b"
        assert cards.line_json(value) == json.dumps(value)
        with pytest.raises(ApiError) as caught:
            cards.checked_lines([value])
        assert caught.value.payload["error"] == "invalid_spec"


@pytest.mark.parametrize("surface", ["released", "gate", "mcp", "console", "console-card-mismatch"])
def test_assembly_fails_closed_after_the_last_field(surface, monkeypatch):
    """Mutation: remove the final structural check or perform it before the last field."""
    spec = cards.stored_spec({**spec_for("tool"), "selection": {"document_id": "doc", "element_ids": [1]}})
    event = {"spec": spec.model_dump(), "card": spec.card(confirmation=False), "errors": ["detail"]}
    if surface == "console":
        monkeypatch.setattr(console, "line_json", lambda item: "detail\n")
    elif surface == "console-card-mismatch":
        event["card"] += "\nextra"
    else:
        monkeypatch.setattr(cards.SelectionSpec, "selection_lines", lambda self: ["Selected elements: 1\r"])
    with pytest.raises(ApiError) as caught:
        if surface.startswith("console"):
            console.console_card(event)
        elif surface == "mcp":
            mcp_server.approval_prompt(spec, SimpleNamespace(parameters=[]), Redactor())
        else:
            spec.card(confirmation=surface == "gate")
    assert caught.value.payload["error"] == "invalid_spec"


def test_form_choice_and_pending_entry_hint_are_single_lines(capsys):
    """Mutation: print raw choice labels or echo the raw entry hint on a pending card."""
    output = console.Output(SimpleNamespace(json=False, debug=False), Redactor())
    for sep in BREAKS:
        label = "A" + sep + "B"
        escaped = json.dumps(label)[1:-1]
        output.event(Event("questions", {"questions": [{"id": "q", "text": label, "options": [{"label": label}]}]}))
        assert capsys.readouterr().out.splitlines() == [f"1. {escaped} [q]", f"   1) {escaped}"]
        assert Entry("embedded", card_hint=label).pending_hint == escaped
