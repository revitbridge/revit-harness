"""Experiment runs use the same bridge, monitor and in-memory MCP clients as the controls."""
import hashlib
import json
import re
from pathlib import Path

import pytest

from pydantic import ValidationError

from revit_harness import ablation, api_hints, cli, mcp_server, row_forms, rules
from tests.fake_model import text_turn
from tests.test_api_hints import compiler, diagnostic
from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_builtin_rows import COLUMN
from tests.test_clients import GRID_CALL
from tests.test_element_rows import LEVEL, ROWS, Rows
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_model_summary import Summarized, page
from tests.test_monitor import APPROVE, REJECT, brief, monitored, reply
from tests.test_monitor_questions import ASK
from tests.test_probe import TITLE
from tests.test_row_sources import Drawing
from tests.test_run_first import BODY, CODE, EXPECT, NAME, walls
from tests.test_start_pack import question_and_answer
from tests.test_token_hints import MEASURING, ROOMS
from tests.test_write_batch import card_ids
from tests.test_write_code import ARGS, call, compiling, level_counts

ENV = "REVIT_HARNESS_ABLATION"
pytestmark = pytest.mark.anyio


def records(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_unknown_name_refuses_startup(monkeypatch, capfd):
    monkeypatch.setenv(ENV, "no-context,typo")
    assert cli.main(["mcp"]) == 2
    lines = capfd.readouterr().err.splitlines()
    assert len(lines) == 1 and all(name in lines[0] for name in ablation.VALID)


@pytest.mark.parametrize("value", [None, "", " ONE-ROW, No-Context,one-row "])
async def test_settings_captured_once(server, tmp_path, monkeypatch, value):
    monkeypatch.delenv(ENV, raising=False)
    if value is not None:
        monkeypatch.setenv(ENV, value)
    trace = tmp_path / "trace.jsonl"
    host = server(trace=trace)
    legacy = server(no_chat_approval=True)
    monkeypatch.setenv(ENV, "unknown")
    names = ["no-context", "one-row"] if value else []
    start = records(trace)
    if value:
        assert len(start) == 1 and start[0]["kind"] == "ablation" and start[0]["ablation"] == names
        assert start[0]["time"]
    else:
        assert not start
    async with connect(host, settle=False) as client:
        first, _ = await question_and_answer(client)
        assert first["ablation"] == names
        assert (await call(client, "status"))["ablation"] == names
        assert (await call(client, "status", section="built"))["ablation"] == names
    # The 0.2.0 status protocol gains the field only in an experiment run.
    async with connect(legacy) as client:
        assert (await call(client, "status")).get("ablation", "absent") == (names or "absent")


def test_argument_details_stay_without_context():
    with pytest.raises(ValidationError) as caught:
        mcp_server.Call.model_validate({"tool": "create_wall", "derived": "x"})
    default = mcp_server.argument_error(caught.value, mcp_server.Call)
    token = ablation._active.set(frozenset({"no-context"}))
    try:
        bare = mcp_server.argument_error(caught.value, mcp_server.Call)
    finally:
        ablation._active.reset(token)
    detail = "derived: Input should be a valid list."
    assert detail in default and detail in bare and bare.startswith("wrong type or value in: derived")
    assert "This tool takes" in default and mcp_server.FIELD_HINTS[mcp_server.Call]["derived"] in default
    assert "This tool takes" not in bare and mcp_server.FIELD_HINTS[mcp_server.Call]["derived"] not in bare


@pytest.mark.parametrize("off", [False, True])
async def test_table_visibility_and_calls(monitored, model, revit, tmp_path, monkeypatch, off):
    monkeypatch.setenv(ENV, "no-tables" if off else "")
    trace = tmp_path / "trace.jsonl"
    doc = Rows(revit)
    async with connect(monitored(trace=trace), settle=False) as client:
        _, answer = await question_and_answer(client, "unattended")
        start = answer["start"]
        assert "create_wall" in json.dumps(start["creating"]) and start["editing"]
        assert ("ensure_material" in json.dumps(start)) != off and ("rows" in json.dumps(start)) != off
        # Table-free lines stay. The stage table does not, since code writes never advance it.
        assert "no harness_state polling" in start["text"] and ("harness_state.stages" in start["text"]) != off
        planning = start["guides"]["planning"]
        assert any("grant_left and repairs_open" in rule for rule in planning)
        assert any("rows" in rule for rule in planning) != off and any("TopsNotAtALevel" in r for r in planning)
        listed = await call(client, "tools", names=["ensure_material", "create_wall", "query_levels"])
        names = {row["name"] for row in listed["tools"]}
        assert "query_levels" in names and ("ensure_material" in names) != off and "create_wall" in names
        state = await call(client, "state", plan=[dict(kind="OST_Walls")])
        assert ("stages" in state) != off and ("create_wall" in json.dumps(state.get("stages"))) != off
        entry = await call(client, "call", calls=[dict(tool="query_levels", params={}, task="Read levels")])
        error = entry["errors"][0]
        assert entry["code"] == "invalid_args" and error["expected"] == row_forms.FORMS["calls"][0], entry
        assert "create_level" in json.dumps(error["example"])
        result = await call(client, "call", tool="create_wall", rows=ROWS[:2])
        if off:
            assert "table tools are off" in result["text"].lower() and "write code" in result["text"].lower()
            for tool, args in (("call", dict(tool="create_wall", rows_from={"with": ROWS[0]})), ("code", COLUMN)):
                refused = await call(client, tool, **args)
                assert refused["state"] == "error" and "table tools are off" in refused["text"].lower(), refused
            nested = await call(client, "call", calls=[dict(tool="create_wall", rows=ROWS[:2])], task="Create walls")
            assert nested["code"] == "invalid_args" and "rows" in nested["text"], nested  # never a field of an entry
            assert not (await call(client, "tools", kind="sources"))["tools"] and not doc.writes
            model.turns.append(reply(**APPROVE))  # the first card of the autonomy period
            single = await call(client, "call", **GRID_CALL)
            done = await call(client, "confirm", **unattended_card(single), **AUTO)
            assert done["execution"]["tool"] == GRID_CALL["tool"] and "4242" in done["text"], done  # sent; this fake counts tables only
            assert any(r.get("ablation") == "no-tables" for r in records(trace))
        else:
            await call(client, "confirm", **unattended_card(result), **AUTO)
            assert len(doc.writes) == 1


@pytest.mark.parametrize("route", [{}, {"no_chat_approval": True}, {"route": "delegate"}], ids=["chat", "optout", "delegate"])
async def test_without_a_switch_the_protocol_keeps_its_040_bytes(monitored, monkeypatch, request, route):
    """Instructions, descriptions, input and output schemas. An intended change updates this file with its source."""
    monkeypatch.delenv(ENV, raising=False)
    released = json.loads(Path(__file__).with_name("mcp_chat_protocol_040.json").read_text(encoding="utf-8"))
    async with connect(monitored(**route)) as client:
        listed = dict(instructions=(await client.initialize()).instructions,
                      tools=[t.model_dump(mode="json") for t in (await client.list_tools()).tools])
    if not route:
        assert listed["instructions"] == released["instructions"]
        assert {t["name"]: {k: t[k] for k in ("description", "input_schema")} for t in listed["tools"]} == released["tools"]
    digest = hashlib.sha256(json.dumps(listed).encode()).hexdigest()
    assert digest == released["sha256"][request.node.callspec.id]


async def test_table_fields_leave_the_input_schema(monitored, monkeypatch):
    monkeypatch.setenv(ENV, "no-tables")
    released = json.loads(Path(__file__).with_name("mcp_chat_protocol_040.json").read_text(encoding="utf-8"))["tools"]
    async with connect(monitored()) as client:
        schemas = {t.name: t.input_schema for t in (await client.list_tools()).tools}
    fields = {"rows", "rows_from", "preview", "count_by", "rows_ticket", "typed_rows_reason", "keep_reason"}
    gone = {"harness_call": fields, "harness_code": fields | {"verify", "own_function_reason"}}
    for name, schema in schemas.items():
        assert released[name]["input_schema"]["properties"].keys() - schema["properties"].keys() == gone.get(name, set())
        assert not re.search(r"rows_from|[Ww]ith rows", json.dumps(schema)), name
    assert "sources" not in schemas["harness_tools"]["properties"]["kind"]["enum"]
    assert "Every parameter needs a default" in schemas["harness_code"]["properties"]["parameters"]["description"]


@pytest.mark.parametrize("off", [False, True])
async def test_code_limit(monitored, revit, model, monkeypatch, off):
    monkeypatch.setenv(ENV, "no-tables" if off else "")
    doc = Rows(revit)
    host = monitored(review_first=True)
    host.grants.add("*")
    model.turns.append(reply(**APPROVE))

    async def measure(*args):
        return dict(success=True, rolled_back=True, result=dict(HarnessDocument="doc-1"),
                    changes=dict(added=5, added_by_category={"OST_Walls": 5}, modified=0, deleted=0))

    monkeypatch.setattr(host.h.ports.revit, "dry_run_code", measure)
    async with connect(host, accepting([])) as client:
        result = await call(client, "code", task="Create walls", code=BODY)
        if off:
            assert result["state"] == "done" and len(model.requests) == 1, result
            assert any(k == "write" and "HarnessRowLimit" not in code for k, code, *_ in doc.reads)
        else:
            assert result["code"] == "use_rows", result


@pytest.mark.parametrize("off", [False, True])
async def test_row_checks_and_monitor(monitored, revit, model, monkeypatch, tmp_path, off):
    monkeypatch.setenv(ENV, "no-row-checks" if off else "")
    trace = tmp_path / "run.jsonl"
    doc = Rows(revit)
    doc.missing = 1
    model.turns.extend([reply(**APPROVE), reply(**ASK), reply(**REJECT)])
    async with connect(monitored(trace=trace)) as client:
        await unattended(client)
        card = await call(client, "call", tool="create_wall", rows=ROWS[:2])
        done = await call(client, "confirm", **unattended_card(card), **AUTO)
        assert done["state"] == ("done" if off else "check"), done
        assert len(doc.writes) == 1 and ("!Verify(row, element)" in doc.writes[0]) != off
        if not off:
            assert not done["row_checks"]["count_ok"] and not model.requests
            return
        assert "row_checks" not in done and not doc.reads
        assert brief(model.requests[0])["tables"][0]["rows"] == ROWS[:2]
        assert any(r.get("ablation") == "no-row-checks" and r["step"] == "row_checks" for r in records(trace))
        held = await call(client, "call", tool="create_wall", rows=ROWS[2:4])
        assert held["code"] == "monitor_question" and len(doc.writes) == 1, held
        rejected = await call(client, "confirm", **card_ids(held), monitor_answer="Use the submitted positions.")
        assert rejected["code"] == "monitor_rejected" and len(doc.writes) == 1, rejected


@pytest.mark.parametrize("off", [False, True])
async def test_context(monitored, revit, monkeypatch, off):
    monkeypatch.setenv(ENV, "no-context" if off else "")
    doc = Summarized(revit, {0: page()})
    host = monitored()
    async with connect(host, settle=False) as client:
        _, answer = await question_and_answer(client, "unattended")
        assert ("start" in answer) != off
        tools = {t.name: t.description for t in (await client.list_tools()).tools}
        advice = [rules.text(name) for name in ("source", "loop", "table", "call_tables")]
        shown = [host.instructions(), *tools.values()]
        assert all(any(text in s for s in shown) != off for text in advice)
        assert any(rules.text("table_facts") in s for s in shown) == off
        planning = (await call(client, "tools", names=["planning"]))["tools"][0]["rules"]
        for kept in (planning, host.planning_rules(short=True)):
            assert any(re.search(r"\brows?(_from)?\b|\btables?\b|name the source", r, re.I) for r in kept) != off
            assert any("wait: false" in r for r in kept)
        assert ("See planning guide" in shown[0]) != off
        assert ("stages" in await call(client, "state")) != off
        if not off:
            await call(client, "state", plan=[{"stage": "walls"}, {"stage": "rooms"}])
        card = await call(client, "call", tool="create_wall", rows=ROWS[:12])
        result = await call(client, "confirm", **unattended_card(card), **AUTO)
        assert result["state"] == "done" and len(result["ids"]) == (12 if off else 8), result
        assert ("stage_next" in result) != off
        assert ("summary" in await call(client, "status")) != off and bool(doc.summaries) != off
        compiler(revit, lambda body: [diagnostic(body, "getBoundingBox", "CS0122")])
        bad = await call(client, "code", probe=True, task="Read", code="return document.getBoundingBox(null);")
        assert bad["code"] == "compile_failed" and ("get_BoundingBox" in str(bad)) != off, bad


@pytest.mark.parametrize("switch", ["", "no-context", "no-tables"])
async def test_compact_forms_before_and_after_typed_calls(monitored, revit, monkeypatch, switch):
    monkeypatch.setenv(ENV, switch)
    doc = Drawing(revit)
    async with connect(monitored(), settle=False) as client:
        _, answer = await question_and_answer(client, "unattended")
        start = answer.get("start", {})
        grid = await call(client, "tools", kind="sources", names=["grid_intersections"])
        if switch == "no-tables":
            assert not grid["tools"] and all(k not in str(start) for k in ("rows_from", "storeys for", "grid_segments", "20 rows"))
            return
        enabled = not switch
        if enabled:
            assert all(term in start["text"] for term in (
                "Over 20 rows", "source table", "{value: ...}", "one cross", "storeys", "where", "skip"))
            assert start["examples"][1]["harness_call"]["rows_from"]["cross"]["storeys"] == ["F2", "F3"]
        else:
            assert not start
        assert ("L-plan" in str(grid)) == ("skip" in grid["tools"][0]["example"]["rows_from"]) == enabled
        doc.category = "OST_StructuralColumns"
        columns = [dict(type_name=doc.category + "-TypeA", level_name="L1", x=i * 6000, y=0) for i in range(40)]
        card = await call(client, "call", tool="create_structural_column", rows=columns)
        done = await call(client, "confirm", **unattended_card(card), **AUTO)
        assert done["ok"] == 40 and ("rows_typed" in done) == enabled
        doc.category = "OST_StructuralFraming"
        for level in ("L2", "L3"):
            beams = [dict(type_name=doc.category + "-TypeA", level_name=level, start_x=0, start_y=i * 6000,
                          end_x=6000, end_y=i * 6000) for i in range(66)]
            args = dict(tool="create_beam", rows=beams)
            if level == "L2":
                preview = await call(client, "call", **args, preview=True)
                assert ("rows_typed" in preview) == enabled, preview
            response = await client.call_tool("harness_call", args)
            result = response.structured_content
            assert result.get("ok") == 66 and ("rows_typed" in result) == (enabled and level == "L2"), result
            if enabled:
                assert len(response.content[0].text) <= 900
                if level == "L2":
                    assert all(s in result["rows_typed"] for s in ("create_beam", "rows_from", "table", "text", '"value"'))
            assert (row_forms.PER_STOREY in result.get("next", "")) == (enabled and level == "L3")
        assert not doc.queries


@pytest.mark.parametrize("off", [False, True])
async def test_context_fix_hints(monitored, revit, model, monkeypatch, off):
    monkeypatch.setenv(ENV, "no-context" if off else "")
    Rows(revit)
    host = monitored(review_first=True)
    host.grants.add("*")
    model.turns.append(reply(**APPROVE))

    async def measure(*args):
        return dict(success=True, rolled_back=True, result=dict(HarnessDocument="doc-1"),
                    changes=dict(added=1, added_by_category={"OST_Walls": 1}, modified=0, deleted=0))

    monkeypatch.setattr(host.h.ports.revit, "dry_run_code", measure)
    async with connect(host, accepting([])) as client:
        mapped = await call(client, "call", tool="create_wall", rows_from={
            "source": "table", "text": "x\n1", "map": {"start_x": "x", "type_name": "Generic"}})
        assert mapped["code"] == "invalid_args" and mapped["errors"][0]["fields"] == ["x"], mapped
        assert ("did_you_mean" in mapped["errors"][0]) != off
        done = await call(client, "code", task="Create one wall", code=BODY)
        assert done["state"] == "done" and ("builtin_alternatives" in done) != off, done


@pytest.mark.usefixtures("saving_cards")
@pytest.mark.parametrize("off", [False, True])
async def test_previous_failure_keeps_record_not_advice(monitored, walls, model, monkeypatch, off):
    monkeypatch.setenv(ENV, "no-context" if off else "")
    host = monitored()
    async with connect(host, accepting([])) as client:
        failed = await call(client, "code", **dict(CODE, expect=[dict(EXPECT[0], added=2)]))
        assert failed["code"] == "expect_mismatch"
        host.grants.add("*")
        model.turns.append(reply(**APPROVE))
        renamed = dict(CODE, name="make_example_wall", code="// renamed\n" + BODY.replace("axis =", "axis  ="))
        result = await call(client, "code", **renamed)
        assert result["previous_failure"]["tool"] == NAME, result
        assert (mcp_server.PREVIOUS_FAILURE_NEXT in result.get("next", "")) != off, result


@pytest.mark.parametrize("value", ["", "no-tables", "no-row-checks"])
async def test_no_advice_about_checks_that_do_not_run(server, revit, monkeypatch, value):
    monkeypatch.setenv(ENV, value)
    Rows(revit)
    host = server()
    text = host.instructions()
    assert len(text) < 2500 and (rules.text("builtin_skip") in text) == (value != "no-row-checks")
    assert ("single built-in creating calls may skip review" in text) == (value == "no-row-checks")
    assert ("harness_call, no review." in text) == (not value)
    async with connect(host, accepting([])) as client:
        measured = await call(client, "code", **dict(TITLE, code=MEASURING))
        assert (api_hints.MEASURE in measured.get("hint", "")) == (not value), measured
        rooms = await call(client, "code", **dict(TITLE, code=ROOMS))
        assert api_hints.ROOM_NAME in rooms.get("hint", ""), rooms
        planning = (await call(client, "tools", names=["planning"]))["tools"][0]["rules"]
        assert any("Poll harness_state" in r for r in planning) and any("spare" in r for r in planning) == (value != "no-row-checks")
        if value == "no-tables":
            return
        code = (await call(client, "tools", names=["code"]))["tools"][0]["rules"]
        assert "IsCreated" in code[0] and ("The monitor reviews each table." in code[0]) == bool(value), code
        suggested = await call(client, "code", **COLUMN)
        assert suggested["code"] == "use_builtin" and ("no review" in json.dumps(suggested)) == (not value)


@pytest.mark.parametrize("off", [False, True])
async def test_code_writes_get_no_stage_table(monitored, model, level_counts, monkeypatch, tmp_path, off):
    monkeypatch.setenv(ENV, "no-tables" if off else "")
    trace = tmp_path / "stages.jsonl"
    model.turns.append(reply(**APPROVE))
    async with connect(monitored(no_generalize=True, trace=trace)) as client:
        await unattended(client)
        if not off:
            await call(client, "state", plan=[{"stage": "rooms"}])
        done = await call(client, "confirm", **unattended_card(await call(client, "code", **ARGS)), **AUTO)
        assert done["monitor_reviewed"] and ("stage_next" in done) != off, done
        guides = await call(client, "tools", kind="guides")
        assert ("stages" in {row["name"] for row in guides["tools"]}) != off, guides
    steps = {r["step"] for r in records(trace) if r.get("ablation") == "no-tables"}
    assert steps >= {"stage_next", "stage_map"} if off else not steps


@pytest.mark.parametrize("limited", [False, True])
async def test_one_row(server, revit, monkeypatch, tmp_path, limited):
    monkeypatch.setenv(ENV, "one-row" if limited else "")
    doc = Rows(revit)
    trace = tmp_path / "one-row.jsonl"
    each = {"each": {"start_y": [0, 10]}, "with": {k: v for k, v in ROWS[0].items() if k != "start_y"}}
    later = dict(each, each={"start_y": [20, 30]})
    async with connect(server(trace=trace), accepting([])) as client:
        # A preview writes nothing, so it may count more than one row. Its ticket cannot write them.
        preview = await call(client, "call", tool="create_wall", rows_from=later, preview=True)
        assert preview["rows_ticket"] and "Previewed 2 rows" in preview["text"], preview
        typed = await call(client, "call", tool="create_wall", rows=ROWS[:2], preview=True)
        assert typed["rows_ticket"] and not doc.writes, typed
        for args in (dict(tool="create_wall", rows_from=later, rows_ticket=preview["rows_ticket"]),
                     dict(tool="create_wall", rows=ROWS[:2]),
                     dict(tool="create_wall", rows_from=each),
                     dict(calls=[dict(tool="create_wall", params=row) for row in ROWS[2:4]])):
            result = await call(client, "call", **args)
            if limited:
                assert "one row per call" in result["text"] and not doc.writes, result
            else:
                assert result["state"] == "done" and result["rows_ok"], result
        single = await call(client, "call", tool="create_wall", rows=ROWS[4:5])
        assert single["state"] == "done" and single["verified"] and single["count_ok"], single

    refusals = [r for r in records(trace) if r.get("kind") == "refusal"]
    assert [r["ablation"] for r in refusals] == ["one-row"] * (4 if limited else 0)
    assert all(r["time"] and r["call"].startswith("c") for r in refusals)


async def test_personal_approval_still_requires_table_review(monitored, revit, model, monkeypatch):
    monkeypatch.setenv(ENV, "no-row-checks")
    doc = Rows(revit)
    model.turns.extend([reply(**APPROVE), reply(**REJECT)])
    async with connect(monitored(), accepting([])) as client:
        done = await call(client, "call", tool="create_wall", rows=ROWS[:1])
        assert done["state"] == "done" and done["monitor_reviewed"], done
        blocked = await call(client, "call", tool="create_wall", rows=ROWS[2:3])
        assert blocked["code"] == "monitor_rejected" and len(doc.writes) == 1, blocked


@pytest.mark.parametrize("route", ["form", "chat", "blocked"])
async def test_accepted_table_with_an_open_question_reaches_one_outcome(monitored, revit, model, monkeypatch, route):
    """A designer's approval and the monitor's answer come in different calls. Neither may undo the other."""
    monkeypatch.setenv(ENV, "no-row-checks")
    doc = Rows(revit)
    doc.category = "OST_Levels"
    deleting = dict(LEVEL, code="document.Delete(new ElementId((long)height));\n" + LEVEL["code"],
                    own_function_reason="It also removes the marked level, which no built-in does.")
    if route == "blocked":  # unattended without a verdict, then the designer takes over
        model.turns.extend([text_turn("no verdict")] * 2)
    model.turns.extend([reply(**ASK)] * 6)
    chat, once = route == "chat", dict(designer_decision="once", designer_reply="Yes")
    codes = []
    async with connect(monitored(), *([] if chat else [accepting([])])) as client:
        if route == "blocked":
            mode = await unattended(client)
            card = await call(client, "code", **deleting)
            held = await call(client, "confirm", **card_ids(card), **AUTO)
            assert held["code"] == "monitor_unavailable", held
            await call(client, "mode", mode_ticket=mode["mode_ticket"], mode="ask", designer_reply="Ask me")
            result = await call(client, "confirm", **card_ids(card))
        else:
            result = await call(client, "code", **deleting)
        while result["state"] == "card" and len(codes) < 8:
            codes.append(result["code"])
            args = (dict(monitor_answer="The task marks it.") if codes[-1] == "monitor_question" else
                    once if codes[-1] == "ask_in_chat" else {})
            assert not doc.writes
            result = await call(client, "confirm", **card_ids(result), **args)
        assert codes == (["ask_in_chat", "monitor_question", "ask_in_chat", "autonomy_unavailable", "ask_in_chat"] if chat
                         else ["monitor_question", "autonomy_unavailable"])
        # The monitor left its question to the designer, whose next approval runs the card once without a third request.
        assert result["state"] == "done" and len(doc.writes) == 1 and not result.get("monitor_reviewed"), result
        assert len(model.requests) == (4 if route == "blocked" else 2)


async def test_saved_row_function_never_reuses_review(monitored, revit, model, monkeypatch):
    monkeypatch.setenv(ENV, "no-row-checks,one-row")
    host = monitored()
    host.grants.add("*")
    doc = Rows(revit)
    doc.category = "OST_Levels"
    model.turns.extend([reply(**APPROVE), reply(**APPROVE)])
    async with connect(host, accepting([])) as client:
        first = await call(client, "code", **LEVEL)
        assert first["state"] == "done" and first["monitor_reviewed"], first
        again = await call(client, "call", tool=LEVEL["name"], rows=[dict(height=2000)])
        assert again["state"] == "done" and again["monitor_reviewed"], again
        assert len(doc.writes) == len(model.requests) == 2
