"""Approval text regressions. Each test names the mutation it detects."""
import json
import sys
from pathlib import Path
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
from revit_harness.service import Approvals, Service
from revit_harness.trace import Redactor
from tests.fake_model import text_turn, tool_turn
from tests.fake_revit import SNAPSHOT_RESULT, WALL, spec_for
from tests.test_app_server import initialize, pipe
from tests.test_command_line import cli, writes
from tests.test_engine import data, harness
from tests.test_mcp_server import anyio_backend, call, connect, server
from tests.test_service import completed


BREAKS = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"


def test_complete_prompt_and_card_fit_at_the_exact_character_limits():
    """Mutation: reject equality, or count encoded Unicode bytes instead of displayed characters."""
    prompt = "\u4e2d" * 30_000
    card = {"text": "\u4e2d" * (60_000 - len(cards.line_json({"text": ""})))}
    assert cards.bound_prompt(prompt) == prompt and cards.bound_card(card) == card


@pytest.mark.parametrize("source,evidence", [
    ("agent", "agent:derived"), ("designer", "call:element_ids"), ("tool", "result:explicit_picker"),
])
def test_selection_size_exemption_follows_the_binding_source(source, evidence, monkeypatch):
    """Mutation: exempt a typed ID list because its text or its parameter name matches the selection."""
    ids = list(range(1000000, 1000100))
    value = ",".join(map(str, ids))
    binding = {"name": "element_ids", "source": source, "evidence": evidence, "value": value}
    spec = {"selection": {"document_id": "sample", "element_ids": ids}, "parameters": [binding]}
    size = len(cards.line_json({"spec": {**spec, "selection": {**spec["selection"], "element_ids": []}}}))
    monkeypatch.setattr(cards, "CARD_CHARS", size - 1)
    with pytest.raises(ApiError, match=f"card as JSON has {size} characters"):
        cards.bound_card({"spec": spec})


def test_status_reason_can_change_at_publication_limit(harness, runner, monkeypatch):
    """Mutation: size a volatile confirm reason after accepting the same card with allowed=true."""
    available = True
    service = Service(harness(), Approvals("person", prompt_available=lambda: available))

    def propose():
        return runner.run(completed(service.call("create_level", {"name": "L3", "elevation": 10}, dry_run=True)))

    first = propose()["card"]
    assert first["confirm"] == {"allowed": True}
    monkeypatch.setattr(cards, "CARD_CHARS", len(cards.line_json(first)))
    second = propose()
    assert second["card"] == first
    available = False
    status = runner.run(service.thread_status(second["session_id"]))["card"]
    assert status == {**first, "confirm": {"allowed": False, "reason": "client_cannot_ask"}}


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


@pytest.mark.parametrize("selection_card", [False, True])
def test_planner_measures_prompt_with_source_labels(harness, runner, model, selection, monkeypatch, selection_card):
    """Mutation: measure a planner proposal as structured, leaving its source labels out of the prompt."""
    h = harness()
    proposal = ("run", {"tool": "create_level", "params": {"name": "L3", "elevation": 30}, "task": "Add L3"})
    if selection_card:
        selection["ids"] = ["1000000042", "1000000043"]
        proposal = ("run", {"tool": "move_elements", "params": {"x": 30, "y": 0, "z": 0}, "task": "Move selection"})

    def propose():
        session = h.session()
        model.script("planner", tool_turn(proposal), text_turn("Done."))
        return runner.run(h.collect(h.message, session, "Add L3")), session

    events, _ = propose()
    spec = cards.stored_spec(data(events, "spec")[0]["spec"])
    pack = h.ports.revit.pack_for(spec)
    prompt = mcp_server.approval_prompt(spec, pack, Redactor())
    label = " (from the current selection)" if selection_card else " (from your request)"
    assert label in prompt and " (chosen by the model)" in prompt
    monkeypatch.setattr(cards, "PROMPT_CHARS", len(prompt) - 1)
    model.turns.clear()
    events, session = propose()
    assert not data(events, "spec") and h.pending(session) is None
    refusal = data(events, "error") if selection_card else model.requests[-1]["messages"][-1]["content"]
    assert f"approval prompt has {len(prompt)} characters" in str(refusal)


def test_selection_record_caps_live_membership():
    """Mutation: remove the selection ID cap from the size-exempt part of a card."""
    ids = list(range(1, cards.MAX_SELECTION + 1))
    assert cards.Selection(document_id="doc", element_ids=ids).element_ids == ids
    with pytest.raises(ValueError, match="element_ids"):
        cards.Selection(document_id="doc", element_ids=ids + [len(ids) + 1])


@pytest.mark.parametrize("limit,label", [("CARD_CHARS", "card as JSON"), ("PROMPT_CHARS", "approval prompt")])
def test_engine_confirmation_rechecks_display_limits(harness, runner, monkeypatch, revit, limit, label):
    """Mutation: rely on MCP to recheck sizes, allowing an embedding host to confirm an oversized card."""
    h = harness()
    session = h.session()
    runner.run(h.collect(h.prepare_call, session, "create_level", {"name": "L3", "elevation": 30}))
    monkeypatch.setattr(cards, limit, 1)
    with pytest.raises(ApiError, match=f"displayed {label}"):
        runner.run(h.collect(h.confirm, session))
    assert not h.ports.revit.gate._tokens and not writes(revit)


def test_stated_values_at_input_limit_get_actionable_card_refusal(harness, runner, local):
    """Mutation: charge only the values, exempt designer evidence copies or give batch-only advice."""
    params = {f"p{i}": " " * 3998 for i in range(4)}
    local.store.solidify("add_notes", "return 1;", description="Add notes",
                         parameters=[{"name": name, "type": "string", "default": ""} for name in params])
    service = Service(harness(), "person")
    refused = runner.run(completed(service.call("add_notes", params, dry_run=True)))
    assert refused["code"] == "invalid_args" and "card as JSON" in refused["text"]
    assert "60000" in refused["text"] and "shorter values or fewer values per call" in refused["text"]
    assert not service.has_pending_card(refused["session_id"])
    accepted = runner.run(completed(service.call("add_notes", params, derived=list(params), dry_run=True)))
    assert {p["name"]: p["value"] for p in accepted["card"]["spec"]["parameters"]} == params


@pytest.mark.parametrize("escaped", [r'\"', r'\\\"', r"\u0001", r"\s{3998}"])
@pytest.mark.parametrize("boundary", [400, 794])
def test_wrapping_preserves_whole_escapes_at_each_boundary(escaped, boundary):
    """Mutation: split an escaped quote, a Unicode escape or a counted run of spaces."""
    for cut in range(1, len(escaped)):
        field = "a" * (boundary - cut) + escaped + "tail"
        lines = list(cards.wrapped_field(field))
        parts = [lines[0], *(line.removeprefix("    | ") for line in lines[1:])]
        assert "".join(parts) == field and all(len(line) <= 400 for line in lines)
        for part in parts[:-1]:
            assert (len(part) - len(part.rstrip("\\"))) % 2 == 0
        if escaped.startswith((r"\u", r"\s")):
            assert any(escaped in part for part in parts)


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
    assert {"omitted_defaults", "card_hint"} <= spec.keys()
    assert event["card_id"] == projection_hash(spec)
    legacy = {k: v for k, v in spec.items() if k not in ("omitted_defaults", "card_hint")}
    assert event["card_id"] != projection_hash(legacy)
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
        return types.ElicitResult(action="accept", content={"decision": "once"})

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
    controls = "".join(map(chr, [*range(32), *range(127, 160), 0x2028, 0x2029, 0x200b, 0x2066, 0xfeff]))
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
        monkeypatch.setattr(console, "card_json", lambda item: "detail\n")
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


@pytest.mark.parametrize("content,pieces,shown", [
    ("\x1b[8m", 1, r"\u001b[8m"),
    ("ok\x1b[8m", 2, r"ok\u001b[8m"),  # "ok ESC" and "[8m" are separate deltas.
    ("up\x1b[2K\x1b[1A\b!", 1, r"up\u001b[2K\u001b[1A\b!"),
    ("\x9b8m", 1, r"\u009b8m"),
])
def test_model_text_cannot_hide_the_following_card(cli, model, content, pieces, shown):
    """Mutation: print raw model deltas or strip only whole ANSI sequences."""
    model.pieces = pieces
    model.script("planner", tool_turn(("run", dict(tool="create_wall", params=WALL, task="Build wall")),
                                      content=content))
    result = cli("chat", stdin="Build wall\n/quit\n", tty=True)
    assert result.code == 0, result.err
    before, card = result.out.split("Task: Build wall\n")
    assert before.endswith(shown + "\n")
    assert not any(ch in result.out for ch in "\x1b\b\x9b")
    assert card.startswith("Tool: create_wall (run_tool)\n")
    assert "Type /yes to run, /no to decline.\nReconcile: ready\n" in card


def test_tty_resets_attributes_immediately_before_each_card(cli, model, monkeypatch):
    """Mutation: omit the reset, reset before flushing tokens, or condition it on color."""
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("NO_COLOR", "1")
    model.script("planner", tool_turn(("run", dict(tool="create_wall", params=WALL, task="Build wall")),
                                      content="\x1b[8m"))
    result = cli("chat", stdin="Build wall\n/card\n/quit\n", tty=True)
    assert result.code == 0, result.err
    assert r"\u001b[8m" + "\n\x1b[0mTask: Build wall\n" in result.out
    assert result.out.count("\x1b") == result.out.count("\x1b[0mTask: ") == 2


def test_terminal_text_and_diagnostics_escape_each_control(capsys):
    """Mutation: protect tokens only, or leave C1, DEL, carriage returns or tabs active."""
    text = "".join(chr(i) for i in [*range(32), *range(127, 160)])
    output = console.Output(SimpleNamespace(json=False, debug=False), Redactor())
    output.event(Event("tool", {"name": text, "status": "ok"}))
    output.event(Event("error", {"detail": text}))
    output.token(text)
    output.end_text()
    out, err = capsys.readouterr()
    expected = "".join("\n" if ch == "\n" else "    " if ch == "\t" else json.dumps(ch)[1:-1] for ch in text)
    assert out == f"  tool {expected}  0 ms  ok\n{expected}\n"
    assert err == expected + "\n"


@pytest.mark.parametrize("value,shown", [
    ("\u202e\u2066\u200b\ufeff", r"\u202e\u2066\u200b\ufeff"),
    ("\ue000\u0378", r"\ue000\u0378"), ("\u00a0\u3000", r"\u00a0\u3000"),
    (" " * 400, r"\s{400}"),
])
def test_unicode_and_spaces_on_every_card_surface(value, shown):
    """Mutation: use the old C0/C1 regex on a field or let JSON display expand space runs."""
    raw = "a" + value + "b"
    encoded = "a" + shown + "b"
    given = spec_for(raw)
    given.update(task="work", language="en", card_hint=raw, steps=[raw],
                 interpretations=[{"text": raw, "confirmed": True}], omitted_defaults={raw: [raw]},
                 selection={"document_id": "doc", "element_ids": [1], "set_by": {"tool": raw, "count": 1}})
    given["parameters"] = [{"name": raw, "display": raw, "unit": raw + "u", "evidence": raw, "source": "designer",
                            "value": raw}, {"name": "obj", "value": {raw: [raw]}, "source": "answer", "evidence": raw}]
    spec = cards.stored_spec(given)
    card = spec.card(confirmation=False)
    event = {"card": card, "spec": spec.model_dump(), "errors": [raw]}
    for surface in [card, spec.card(), console.console_card(event),
                    mcp_server.approval_prompt(spec, SimpleNamespace(parameters=[]), Redactor())]:
        assert raw not in surface and encoded in surface
    assert spec.parameters[0].display == encoded
    assert f'Pack defaults: {encoded}=["{encoded}"]' in card.splitlines()
    assert console.console_card(event).splitlines()[-1] == f'  "{encoded}"'
    assert Entry("test", card_hint=raw).pending_hint == encoded
    assert cards.stored_spec(event["spec"]).card(confirmation=False) == card
    assert json.loads(cards.line_json(event)) == event


def test_unprintable_json_value_and_final_field_check():
    """Mutation: pass through lone surrogates or validate only splitlines and ASCII controls."""
    for ch in "\ud800\ue000\u0378\u2066\u00a0":
        assert cards.escape_controls(ch) == json.dumps(ch)[1:-1]
        assert cards.line_json(ch) == json.dumps(ch)
        with pytest.raises(ApiError, match="approval field"):
            cards.checked_lines(["Tool: tool", ch])


def test_invisible_task_is_refused(cli, revit):
    """Mutation: treat format-only text as a nonempty task."""
    result = cli("call", "create_wall", "--params-json", "-", "--task", "\u200b\ufeff\u2069",
                 "--dry-run", "--json", stdin=json.dumps(WALL))
    assert result.code == 2 and "nonempty task" in result.err
    assert not data(result.events, "spec") and not revit.requests


@pytest.mark.parametrize("edit", ["replace", "add", "remove", "bool-to-number"])
def test_edited_pack_default_invalidates_pending_approval(harness, runner, wall_inputs, revit, edit):
    """Mutations: trust the old defaults, compare only old keys, use Python ==, or keep a stale card."""
    args = wall_inputs(" ")
    h = harness()
    service = Service(h, Approvals("unattended", budget=1))
    path = h.ports.revit.store.path_of(args["tool"])
    pack = yaml.safe_load(path.read_text(encoding="utf-8"))
    param = pack["parameters"][-1]
    if edit == "bool-to-number":
        param["default"] = False
        path.write_text(yaml.safe_dump(pack), encoding="utf-8")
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


def test_011_changed_section_documents_the_card_contract():
    """Mutation: remove the 0.1.1 Changed section or omit a compatibility change."""
    log = (Path(__file__).resolve().parents[1] / "CHANGELOG.md").read_text(encoding="utf-8")
    release = log.split("## [0.1.1]", 1)[1].split("\n## ", 1)[0]
    changed = release.split("\n### Changed\n", 1)[1].split("\n### ", 1)[0]
    for term in ("omitted_defaults", "card_hint", "card_id", "0.1.0", "Pack defaults",
                 "300", "invalid_spec", "card_changed", "control characters"):
        assert term in changed


def test_a_diagnostic_never_fails_when_its_reader_went_away(monkeypatch):
    class Gone:
        def write(self, text):
            raise OSError(22, "Invalid argument")

        def flush(self):
            raise OSError(22, "Invalid argument")

    monkeypatch.setattr(console.sys, "stderr", Gone())
    console.Output(SimpleNamespace(json=False, debug=False), Redactor()).diagnostic("run failed")


def test_the_mcp_server_writes_its_diagnostics_as_utf8(monkeypatch):
    from revit_harness import cli, mcp_server

    class Piped:
        encoding = "gbk"
        seen = None

        def isatty(self):
            return False

        def reconfigure(self, **options):
            if "encoding" in options:
                Piped.seen = options

        def write(self, text):
            return len(text)

        def flush(self):
            pass

    async def serve(args):
        return 0

    monkeypatch.setattr(mcp_server, "serve", serve)
    monkeypatch.setattr(cli.sys, "stderr", Piped())
    assert cli.main(["mcp"]) == 0
    assert Piped.seen == {"encoding": "utf-8", "errors": "backslashreplace"}
