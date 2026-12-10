"""The owner chooses who drives an MCP turn. Both routes use the same approval gate."""
import argparse
import json
from pathlib import Path

import pytest

from revit_harness import cli, mcp_server
from revit_harness.cards import CodeSpec
from tests.fake_model import text_turn, tool_turn
from tests.fake_revit import WALL, model_handler, with_check_code
from tests.test_command_line import writes
from tests.test_grants_and_review import accepting, identities
from tests.test_mcp_server import LEVEL_FORM, anyio_backend, call, connect, server
from tests.test_planner_budget import stall
from tests.test_session_results import declared_reader, run_turn
from tests.test_write_code import ARGS, checked, compiling, tool_names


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
        assert tool.model_dump(exclude={"description"}) == direct[name].model_dump(exclude={"description"})
        assert tool.description.endswith(mcp_server.RULE) and "which is slow" not in tool.description
        if name == "harness_request":
            assert "First send the designer's message" in tool.description and "If you already know" not in tool.description
            for phrase in ("A harness_request answer by itself never changes Revit",
                           "Report a change only from a harness_confirm or harness_call result that carries an execution",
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
