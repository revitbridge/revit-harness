"""The owner chooses who drives an MCP turn. Both routes use the same approval gate."""
import argparse
import ast
import json
from pathlib import Path

import pytest

from revit_harness import cli, mcp_server
from revit_harness.cards import CodeSpec
from revit_harness.errors import TURN_ERROR_CODES
from tests.fake_model import text_turn, tool_turn
from tests.fake_revit import WALL, model_handler, with_check_code
from tests.test_command_line import writes
from tests.test_grants_and_review import GRID, accepting, grid_card, identities
from tests.test_mcp_server import LEVEL_FORM, anyio_backend, call, connect, server
from tests.test_planner_budget import stall
from tests.test_session_results import declared_reader, run_turn
from tests.test_write_code import ARGS, checked, compiling, ran, tool_names


DIRECT = Path(__file__).with_name("mcp_direct_protocol.json")
READ = tool_turn(("query", {"kind": "views"}), content="Intermediate planner text.")
READ_MARKER = "private-view-"


@pytest.mark.anyio
@pytest.mark.parametrize("flags", [[], ["--route", "direct"]])
async def test_direct_protocol_matches_820badd_byte_for_byte(server, flags, capsys):
    """Mutation: change any advertised instruction or tool description by even one byte."""
    baseline = json.loads(DIRECT.read_text(encoding="utf-8"))
    async with connect(server(**({"route": "direct"} if flags else {}))) as client:
        instructions = (await client.initialize()).instructions.encode()
        tools = (await client.list_tools()).tools
    assert instructions == baseline["instructions"].encode()
    assert {t.name: t.description.encode() for t in tools} == {
        name: description.encode() for name, description in baseline["descriptions"].items()}
    assert cli.main(["mcp", *flags, "--print-instructions"]) == 0
    assert capsys.readouterr().out.encode() == instructions + b"\n"


@pytest.mark.anyio
async def test_delegate_protocol_routes_first_and_preserves_schemas_and_rule(server, capsys):
    """Mutations: retain direct routing, omit a fallback condition, drop RULE or change a tool schema."""
    async with connect(server(route="delegate")) as client:
        instructions = (await client.initialize()).instructions
        delegated = {t.name: t for t in (await client.list_tools()).tools}
    async with connect(server()) as client:
        direct = {t.name: t for t in (await client.list_tools()).tools}
    assert cli.main(["mcp", "--print-instructions", "--route", "delegate"]) == 0
    assert capsys.readouterr().out == instructions + "\n"
    assert len(instructions) < 2500 and "which is slow" not in instructions
    for phrase in ("in their own words to harness_request first", "context items", "reads Revit",
                   "chooses tools and writes code", "re-derive", "harness_answer", "agent_review_required",
                   "review_reason", "harness_decline", "harness_review_tools", "derived value as stated"):
        assert phrase in instructions
    assert delegated.keys() == direct.keys()
    for name, tool in delegated.items():
        expected = direct[name].model_dump(exclude={"description"})
        if name in ("harness_request", "harness_answer"):
            description = tool.output_schema["properties"]["wrote"]["description"]
            assert "reports false" in description and "never write" in description
            expected["output_schema"]["properties"]["wrote"]["description"] = description
        assert tool.model_dump(exclude={"description"}) == expected
        assert tool.description.endswith(mcp_server.RULE) and "which is slow" not in tool.description
        if name == "harness_request":
            assert "First send the designer's message" in tool.description and "If you already know" not in tool.description
            for phrase in ("A harness_request answer by itself never changes Revit",
                           "Report a change only from a harness_confirm, harness_call or harness_code result that carries an execution",
                           "read the code and confirm it does only what the designer asked"):
                assert phrase in instructions and phrase in tool.description
        elif name in ("harness_call", "harness_code"):
            for phrase in (*mcp_server.DELEGATE_STOPS,
                           "single follow-up check the designer requested"):
                assert phrase in instructions and phrase in tool.description
        else:
            assert tool.description == direct[name].description


@pytest.mark.anyio
@pytest.mark.parametrize("flags,route,code,budget", [
    ([], "direct", False, 60),
    (["--planner-code"], "direct", True, 60),
    (["--route", "delegate"], "delegate", True, 300),
    (["--no-planner-code", "--route", "delegate"], "delegate", False, 300),
    (["--planner-budget", "60", "--route", "delegate"], "delegate", True, 60),
    (["--route", "delegate", "--planner-budget", "0"], "delegate", True, None),
])
async def test_owner_flags_reach_planner_and_status(server, model, compiling, flags, route, code, budget):
    """Mutations: override explicit off, replace an explicit 60 or zero, or advertise the wrong route."""
    parser = argparse.ArgumentParser()
    cli._driving_options(parser.add_subparsers(dest="command"))
    host = server(**vars(parser.parse_args(["mcp", *flags])))
    assert host.h.options.planner_budget == budget
    async with connect(host) as client:
        model.script("planner", text_turn("Done."))
        result = await call(client, "request", message="Count the views.")
        for scope in ({}, {"session_id": result["session_id"]}):
            status = await call(client, "status", **scope)
            assert status["route"] == route and status["planner_code"] is code
        assert ("write_code" in tool_names(model.requests[0])) is code


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["direct", "delegate"])
@pytest.mark.parametrize("mode", ["ask", "auto"])
async def test_same_planner_wall_requires_designer_approval_in_either_route(server, revit, model, route, mode):
    """Mutations: dispatch a planner write as structured, execute before confirmation or bypass auto refusal."""
    prompts = []
    model.script("planner", tool_turn(("run", {"tool": "create_wall", "params": WALL, "task": "One wall"})))
    async with connect(server(mode, route=route), accepting(prompts)) as client:
        result = await call(client, "request", message="Build one wall.")
        card = result["card"]
        assert result["state"] == "card" and not prompts and not writes(revit)
        done = await call(client, "confirm", session_id=result["session_id"], card_id=card["card_id"])
        if mode == "ask":
            assert card["confirm"]["allowed"] and "harness_confirm" in result["next"]
            assert len(prompts) == 1 and done["execution"]["success"]
            assert len(writes(revit)) == 1 and identities() == ["designer:mcp"]
        else:
            assert card["confirm"]["reason"] == done["confirm"]["reason"] == "lean_needs_person"
            assert "execution" not in done and not writes(revit) and not prompts and not identities()


@pytest.fixture
def large_view_list(revit):
    rows = [{"Id": i, "Name": READ_MARKER + str(i) + "x" * 100, "Type": "FloorPlan", "Level": None}
            for i in range(1, 1001)]
    revit.handler = with_check_code(model_handler(view_rows=rows))


def measured_result(reply, ceiling):
    # Measure both representations a client receives, including JSON escaping in the text block.
    structured = reply.content[0].text
    wire = reply.model_dump_json(by_alias=True, exclude_none=True)
    assert json.loads(structured) == reply.structured_content
    assert READ_MARKER not in wire and "Intermediate planner text" not in wire
    sizes = (len(structured.encode()), len(wire.encode()))
    print(f"UTF-8 bytes (result, MCP result envelope): {sizes}")
    assert sizes[0] < ceiling and sizes[1] < 3 * ceiling
    return reply.structured_content


@pytest.mark.anyio
@pytest.mark.parametrize("read_after_failure", [False, True])
async def test_delegate_answer_cannot_claim_a_write_or_hide_last_failed_run(server, model, revit, read_after_failure):
    """Mutation: trust the model's completion claim, lose the tool failure or report a stale failure after a read."""
    claim = "Done: 12 doors renumbered."
    bad = tool_turn(("run", {"tool": "nonexistent_tool", "params": {}, "task": "Renumber the doors"}))
    model.turns.extend([bad, *([READ] if read_after_failure else []), text_turn(claim)])
    async with connect(server(route="delegate")) as client:
        result = await call(client, "request", message="Renumber 12 doors.")
    assert result["state"] == "answered" and result["text"] == claim
    assert result["wrote"] is False and "execution" not in result and not writes(revit)
    assert "stop_code" not in result
    if read_after_failure:
        assert "last_tool_error" not in result
    else:
        assert "unknown tool nonexistent_tool" in result["last_tool_error"]


@pytest.mark.anyio
@pytest.mark.parametrize("tool,arguments,code", [
    ("request", {"message": "Inspect", "context": [{"type": "text", "text": "x" * 4001}]}, "invalid_arguments"),
    ("answer", {"answers": ["1"]}, "no_open_form"),
    ("request", {"message": "Inspect", "profile": "missing"}, "unknown_profile"),
], ids=["oversize-context", "answer-without-form", "unknown-profile"])
async def test_delegate_error_points_to_confirmable_card(server, model, revit, tool, arguments, code):
    """Mutation: hand off after a caller error while the original card can still run under a wide grant."""
    host = server(route="delegate")
    host.grants = {mcp_server.ALL_TOOLS}
    async with connect(host, accepting([])) as client:
        card = await grid_card(client, model)
        sid, cid = card["session_id"], card["card"]["card_id"]
        result = await call(client, tool, session_id=sid, **arguments)
        assert result["code"] == code and result["session_id"] == sid and "stop_code" not in result
        for word in (sid, cid, "still pending", "harness_confirm", "harness_decline", "first"):
            assert word in result["next"]
        assert "harness_code" not in result["next"] and not ran(revit, "Grid.Create(")
        done = await call(client, "confirm", session_id=sid, card_id=cid)
        assert done["granted"] and done["execution"]["success"] and len(ran(revit, "Grid.Create(")) == 1


@pytest.mark.anyio
async def test_invalid_answer_preserves_form_and_wrong_session_does_not_claim_it(server, model):
    """Mutation: stop on a bad answer or look for pending work across unrelated session IDs."""
    model.turns.extend([tool_turn(LEVEL_FORM), text_turn("Answered.")])
    async with connect(server(route="delegate")) as client:
        form = await call(client, "request", message="Choose a level.")
        sid, fid = form["session_id"], form["form"]["ask_id"]
        invalid = await call(client, "answer", session_id=sid, answers=[])
        assert invalid["code"] == "invalid_answers" and "stop_code" not in invalid
        assert all(word in invalid["next"] for word in (sid, fid, "still pending", "harness_answer", "first"))
        unknown = await call(client, "answer", session_id="missing", answers=["L2"])
        assert unknown["code"] == "unknown_session" and "stop_code" not in unknown
        assert "Correct the call" in unknown["next"] and fid not in unknown["next"]
        assert (await call(client, "answer", session_id=sid, answers=["L2"]))["text"] == "Answered."


@pytest.mark.anyio
async def test_pending_form_precedes_model_failure_and_busy_turn(server, model, monkeypatch):
    """Mutation: hand off on a model failure with an open form, or require an idle session to find it."""
    host = server(route="delegate")
    model.turns.append(tool_turn(LEVEL_FORM))
    async with connect(host) as client:
        form = await call(client, "request", message="Choose a level.")
        sid, fid = form["session_id"], form["form"]["ask_id"]
        with host.h.find_session(sid).bridge_turn:
            busy = await call(client, "answer", session_id=sid, answers=["L2"])
        assert busy["code"] == "turn_in_progress" and "Wait" in busy["next"]
        monkeypatch.delenv("LLM_API_KEY")
        failed = await call(client, "answer", session_id=sid, answers=["L2"])
        assert failed["code"] == "model_not_configured"
        for result in (busy, failed):
            assert "stop_code" not in result and all(s in result["next"] for s in (sid, fid, "harness_answer"))


@pytest.mark.anyio
async def test_invalid_context_total_retries_without_coder_handoff(server, model):
    """Mutation: classify the caller's aggregate context limit as the coder's invalid_args stop."""
    async with connect(server(route="delegate")) as client:
        options = {"message": "Inspect", "context": [{"type": "text", "text": "x" * 3000}] * 3}
        result = await call(client, "request", **options)
        assert result["code"] == "invalid_arguments" and "stop_code" not in result and not model.requests
        assert "send it again" in result["next"]
        model.turns.append(text_turn("Done."))
        fixed = await call(client, "request", session_id=result["session_id"], message="Inspect")
        assert fixed["text"] == "Done."


@pytest.mark.anyio
async def test_delegate_takeover_cannot_also_confirm_previous_card(server, model, revit):
    """Mutation: preserve the previous planner card past a genuine stop and allow two granted writes."""
    host = server(route="delegate")
    host.grants = {mcp_server.ALL_TOOLS}
    async with connect(host, accepting([])) as client:
        card = await grid_card(client, model)
        sid = card["session_id"]
        model.turns.extend([READ] * 4)
        stopped = await call(client, "request", session_id=sid, message="Inspect levels.")
        assert stopped["stop_code"] == "model_calls" and stopped["next"] == mcp_server.NEXT_NO_PLANNER
        replacement = await call(client, "call", tool="create_grid", params=GRID)
        assert replacement["execution"]["success"] and replacement["granted"]
        stale = await call(client, "confirm", session_id=sid, card_id=card["card"]["card_id"])
        assert stale["code"] == "not_ready" and len(ran(revit, "Grid.Create(")) == 1


@pytest.mark.anyio
async def test_every_delegate_error_class_checks_the_live_session_before_handoff(server, model):
    """Mutation: add an unclassified turn error, hand off on a retry, or skip the pending guard on any stop."""
    # Other entry points, the direct-only looker limit, and an intermediate planner tool diagnostic.
    other_operations = {
        "approval_misconfigured", "approvals_off", "auto_budget", "blocked_code", "client_cannot_ask",
        "code_too_long", "compile_failed", "declined", "duplicate_code", "excluded_tool", "execution_failed",
        "grant_budget", "invalid_choice", "invalid_session", "invalid_tool", "invalid_tool_name", "model_call_budget",
        "name_taken", "not_compiled", "not_ready", "prompt_too_long", "prompt_unsafe", "secret_in_code",
        "selection_target", "similar_tools", "unknown_tool", "unsupported_addin", "write_code_off", "unknown_tools",
        "already_initialized", "not_initialized", "look_limit",
    }
    emitted = set(TURN_ERROR_CODES) | {"no_tool_fits", "planner_budget", "request_failed"}
    for source in Path(mcp_server.__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "ApiError":
                if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
                    emitted.add(node.args[1].value)
            elif isinstance(node, ast.Dict):
                emitted.update(v.value for k, v in zip(node.keys, node.values)
                               if isinstance(k, ast.Constant) and k.value == "code" and isinstance(v, ast.Constant))
    stops = set(mcp_server.DELEGATE_STOPS)
    host_errors = {"revit_unreachable", "snapshot_failed", "turn_error", "bad_reply", "harness_error",
                   "capture_failed", "no_dry_run", "views_read_failed"}
    retry = emitted - other_operations - stops - host_errors
    assert mcp_server.DELEGATE_HOST_FAILURES == host_errors and mcp_server.DELEGATE_RETRY == retry
    assert stops.isdisjoint(host_errors) and retry.isdisjoint(stops | host_errors)
    host = server(route="delegate")
    async with connect(host) as client:
        card = await grid_card(client, model)
        model.turns.append(tool_turn(LEVEL_FORM))
        form = await call(client, "request", message="Choose a level.")
        for code in stops | host_errors | retry | {"custom_port_error"}:
            result = {"state": "error", "code": code, "session_id": None}
            host.delegate_next(result)
            if code in stops | host_errors:
                assert result["stop_code"] == (code if code in stops else "request_failed")
                assert result["next"] == mcp_server.NEXT_NO_PLANNER
            else:
                assert "stop_code" not in result and "harness_code" not in result["next"]
                if code in retry:
                    assert "again" in result["next"]
            for item, ident in ((card, card["card"]["card_id"]), (form, form["form"]["ask_id"])):
                result = {"state": "error", "code": code, "session_id": item["session_id"]}
                host.delegate_next(result)
                assert "stop_code" not in result and ident in result["next"] and "first" in result["next"]


@pytest.mark.anyio
async def test_delegate_consume_records_successful_execution_only(server):
    """Mutation: hard-code wrote to false, count failed execution, or clear a previous successful write."""
    host = server(route="delegate")
    delegate = {"wrote": False}
    host.asking.set({"delegate_request": delegate})

    async def frames(success):
        yield {"event": "execution", "data": {"success": success}}
        yield {"event": "turn_completed", "data": {"state": "answered"}}

    for success, wrote in ((False, False), (True, True), (False, True)):
        await host.consume(None, frames(success))
        assert delegate["wrote"] is wrote


@pytest.mark.anyio
async def test_delegate_answer_at_call_limit_bounds_last_error_after_redaction(server, model, monkeypatch):
    """Mutation: omit answer metadata at exhaustion or let an expanded redaction exceed 500 characters."""
    key = "fake-123"
    monkeypatch.setenv("REVIT_BRIDGE_TOKEN", key)
    bad = tool_turn(("unknown_" + key * 100, {}))
    model.turns.extend([tool_turn(LEVEL_FORM), READ, READ, READ, bad])
    async with connect(server(route="delegate")) as client:
        form = await call(client, "request", message="Choose a level.")
        result = await call(client, "answer", session_id=form["session_id"], answers=["L2"])
    assert result["wrote"] is False and result["stop_code"] == "model_calls"
    assert result["next"] == mcp_server.NEXT_NO_PLANNER and len(result["last_tool_error"]) == 500
    assert key not in result["last_tool_error"] and "[redacted]" in result["last_tool_error"]


@pytest.mark.anyio
@pytest.mark.parametrize("ending", ["answer", "form", "limit", "code"])
async def test_delegate_returns_final_text_or_full_card_without_large_reads(server, model, revit, large_view_list, ending):
    """Mutations: echo tool results, intermediate text or the last read on exhaustion, or truncate the code card."""
    # Large code and bound arguments exercise all copies the designer or reviewer must see.
    body = ("// " + "a" * 360 + "\n") * 21 + ARGS["code"].replace("{prefix}", "{p1}{p2}{p3}")
    labels = [{"name": f"p{i}", "type": "string", "description": "label", "default": str(i) * 3500}
              for i in (1, 2, 3)]
    proposal = {**ARGS, "code": body, "parameters": [*labels, ARGS["parameters"][1]]}
    turns = {"answer": [text_turn("There are 1000 views.")], "form": [tool_turn(LEVEL_FORM)],
             "limit": [READ] * 3, "code": [tool_turn(("write_code", proposal))]}
    model.script("planner", READ, *turns[ending])
    async with connect(server(route="delegate")) as client:
        reply = await client.call_tool("harness_request", {"message": "Inspect the views."})
        result = measured_result(reply, 61_000 if ending == "code" else 1500)
        read = model.requests[1]["messages"][-1]["content"]
        assert READ_MARKER in read and len(read.encode()) > 3000
        assert result["usage"][0]["calls"] == len(model.requests)
        if ending == "answer":
            assert result["text"] == "There are 1000 views."
        elif ending == "form":
            assert result["state"] == "form" and result["form"]["questions"][0]["text"] == "Which level?"
        elif ending == "limit":
            assert "limit of 4 model requests" in result["text"] and "ran_tools" not in result
        else:
            card = result["card"]
            assert card["spec"]["save"]["code_template"] == body
            assert card["card"] == CodeSpec.model_validate(card["spec"]).card(confirmation=False)
            action = card["spec"]["action"]
            assert action["code"] == checked(revit)[0]["params"]["code"] and len(action["code"]) > 7500
            assert action["code_parameters"] == [p["default"] for p in proposal["parameters"]]
            for param in labels:
                assert param["default"] in card["card"].replace("\n    | ", "")
            assert card["reconcile"]["ready"] and not card["errors"]


@pytest.mark.anyio
async def test_delegate_budget_returns_fallback_and_usage_without_read_receipts(server, model, large_view_list, stall):
    """Mutation: echo ran_tools on timeout, or hide the reason and tools needed for fallback."""
    stalled = stall(after=1)
    model.script("planner", READ)
    async with connect(server(route="delegate", planner_budget=0.5)) as client:
        reply = await client.call_tool("harness_request", {"message": "Count the views."})
        result = measured_result(reply, 6000)
        assert stalled.closed == 1 and result["code"] == "planner_budget" and result["usage"][0]["calls"] == 2
        assert result["nearest_tools"] and result["next"] == mcp_server.NEXT_NO_PLANNER
        assert "ran_tools" not in result


@pytest.mark.anyio
async def test_delegate_repeat_keeps_previous_receipt_with_planner(server, model):
    """Mutation: echo the previous receipt back to the caller or hide the receipt from the planner."""
    host = server(route="delegate")
    declared_reader(host.h.ports.revit.store)
    async with connect(host, accepting([])) as client:
        model.script("planner", run_turn("read_tops"))
        first = await call(client, "request", message="Read wall tops.")
        sid = first["session_id"]
        done = await call(client, "confirm", session_id=sid)
        assert done["execution"]["result"]["ElementId"] == 4242
        model.script("planner", run_turn("read_tops"), text_turn("Already read."))
        again = await call(client, "request", session_id=sid, message="Check the same tops.")
        assert "4242" in model.requests[-1]["messages"][-1]["content"] and "4242" not in again["text"]
        assert again["repeated_run"] and again["earlier_result"] == {"tool": "read_tops", "success": True}
        assert "already ran" in again["next"] and "attached" not in again["text"]


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["direct", "delegate"])
async def test_trace_labels_model_and_call_rows_without_request_content(server, model, tmp_path, route):
    """Mutation: mix routes in a shared trace, leak request text or count timing as model usage."""
    path = tmp_path / "calls.jsonl"
    async with connect(server(route=route, trace=path)) as client:
        model.script("planner", text_turn("private response"))
        turn = await call(client, "request", message="private question")
        assert turn["usage"][0]["calls"] == 1
        await call(client, "call", tool="query_levels", params={})
    trace = path.read_text(encoding="utf-8")
    usage, timing = map(json.loads, trace.splitlines())
    assert usage["role"] == "planner" and timing["event"] == "harness_call"
    assert usage["route"] == timing["route"] == route and "private" not in trace
