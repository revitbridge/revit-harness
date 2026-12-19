"""Fourth review: follow-ups on the planner budget and harness_tools, and pins of behaviour that is right."""
import json
from dataclasses import replace

import pytest

from revit_harness import mcp_server, ports
from revit_harness.entry import Entry
from revit_harness.ports import TurnOptions
from tests.fake_model import text_turn, tool_turn
from tests.test_code_entries import BRACE_ARGS, DECLINE, REASON
from tests.test_command_line import cli
from tests.test_engine import data, harness
from tests.test_grants_and_review import relay, seed
from tests.test_lean import run
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_provider_compat import provider
from tests.test_write_code import call, checked, compiling, propose, tool_result

REQUEST = "Add a floor along the exterior walls."
RESPONSES = ("models: {main: {base_url: https://fake.example/v1, model: response-model, api_key_env: LLM_API_KEY, "
             "api: responses}}\nroles: {planner: main}\n")


# -- R4-1 ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("budget", [None, 30.0])
def test_a_timeout_inside_the_model_stream_is_not_the_budget(budget, harness, runner, monkeypatch):
    """Mutation: report any TimeoutError raised while a budget is set as planner_budget, although
    the budget had not run out."""
    async def broken(target, context, *, tools, stats, memory):
        yield "Thinking"
        raise TimeoutError("the socket timed out")

    monkeypatch.setattr(ports.FileModels, "stream", staticmethod(broken))
    h = harness(options=TurnOptions(entry=Entry.mcp(), planner_budget=budget))
    # The error goes up exactly as it does without a budget; it is not turned into a stopped planner.
    with pytest.raises(TimeoutError, match="the socket timed out"):
        runner.run(h.collect(h.message, h.session(), REQUEST))


# -- R4-3 ----------------------------------------------------------------------------------------------

@pytest.mark.anyio
async def test_harness_tools_marks_excluded_tools_and_tools_awaiting_review(server, monkeypatch):
    """Mutations: leave an owner-excluded tool or a tool awaiting review unmarked, mark every tool,
    or say an excluded tool "deletes" when the owner's list is the reason."""
    monkeypatch.setenv("AUTO_RUN_EXCLUDE", "create_wall")
    host = server("ask")
    seed(host, "tool_new")
    async with connect(host) as client:
        schema = {tool.name: tool for tool in (await client.list_tools()).tools}["harness_tools"].output_schema
        row_schema, helper, guide, source = schema["properties"]["tools"]["items"]["oneOf"]
        assert source["properties"]["kind"] == {"const": "source"}
        assert not {"excluded", "pending_review"} & set(source["properties"])
        assert guide["properties"]["kind"] == {"const": "guide"}
        assert not {"excluded", "pending_review"} & set(guide["properties"])
        assert helper["properties"]["kind"] == {"const": "helper"}
        assert not {"excluded", "pending_review"} & set(helper["properties"])
        assert {"excluded", "pending_review"} <= set(row_schema["properties"])
        assert not {"excluded", "pending_review"} & set(row_schema["required"])
        rows = {row["name"]: row for row in (await call(client, "tools", limit=50))["tools"]}
        wall = (await call(client, "tools", query="create_wall", limit=1))["tools"][0]
        assert wall["excluded"] is True and wall["careful"] is True
        assert wall["careful_reason"] == mcp_server.EXCLUDED_WHY and "deletes" not in wall["careful_reason"]
        new = (await call(client, "tools", query="tool_new", limit=1))["tools"][0]
        assert new["pending_review"] is True and new["careful_reason"] == "pending review" and "excluded" not in new
        plain = rows["create_level"]
        assert "excluded" not in plain and "pending_review" not in plain and plain["careful"] is False
        assert sum(1 for row in rows.values() if row.get("pending_review")) <= 1
        await relay(client, keep=["tool_new"])
        kept = (await call(client, "tools", query="tool_new", limit=1))["tools"][0]
        assert "pending_review" not in kept and "kept" not in kept and kept["careful"] is True


# -- R4-5: pins ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("calls", [(run(), DECLINE["tool_calls"][0]), (DECLINE["tool_calls"][0], run())])
def test_a_card_and_no_tool_fits_in_one_planner_message_are_rejected(calls, harness, runner, model):
    """Mutation: stop counting no_tool_fits as turn-ending, so a card is proposed and the agent is
    also told that no tool fits."""
    turn = tool_turn(*[(c["name"], c["arguments"]) if isinstance(c, dict) else c for c in calls])
    h = harness(options=TurnOptions(entry=Entry.mcp()))
    session = h.session()
    model.script("planner", turn, text_turn("unused"))
    events = runner.run(h.collect(h.message, session, REQUEST))
    error, = data(events, "error")
    assert error["code"] == "lean_unsupported" and "more than one write" in error["detail"]
    assert not data(events, "spec") and not data(events, "no_tool_fits") and h.pending(session) is None
    assert len(model.requests) == 1


def test_brace_code_resubmitted_under_another_name_is_a_duplicate(harness, runner, model, revit):
    """Mutation: compare the submitted code with the saved templates as typed, so code whose braces
    were respelled on saving is accepted again under a new name."""
    h = harness()
    session, events = propose(h, runner, model, BRACE_ARGS)
    assert data(events, "spec")
    assert data(runner.run(h.collect(h.confirm, session)), "execution")[0]["saved_tool"]["saved"] is True
    saved = h.ports.revit.store.load(BRACE_ARGS["name"])
    assert saved.code_template != BRACE_ARGS["code"]  # respelled, so a plain comparison would miss it
    before = len(checked(revit))
    propose(h, runner, model, {**BRACE_ARGS, "name": "floor_from_loops_again"})
    refusal = tool_result(model)
    assert refusal["error"] == "duplicate_code" and refusal["candidates"][0]["name"] == BRACE_ARGS["name"]
    assert len(checked(revit)) == before


@pytest.mark.parametrize("output", [
    [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "The floor needs"}]}],
    [{"type": "function_call", "call_id": "c1", "name": "query", "arguments": json.dumps({"kind": "levels", "args": {}})}],
])
def test_a_cut_responses_reply_ends_the_turn_whatever_it_holds(output, cli, provider, tmp_path, revit):
    """Mutation: set the cut flag on the responses api only for an empty reply, so cut text is
    shown as the answer or a function call from a cut reply runs."""
    (tmp_path / "models.yml").write_text(RESPONSES, encoding="ascii")
    provider.replies.append({"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
                             "output": output, "usage": {"input_tokens": 9, "output_tokens": 16384}})
    result = cli("run", REQUEST, "--json")
    error, = [event.data for event in result.events if event.name == "error"]
    assert error["error"] == "planner_output_cut" and len(provider.responses_bodies()) == 1
    assert not [event for event in result.events if event.name in ("token", "tool", "spec")]
    assert "The floor needs" not in result.out


def test_an_app_server_turn_gets_the_nearest_tools_and_the_advice(harness, runner, model):
    """Mutation: give the advice and the nearest tools only to the entry named mcp, leaving the
    app-server's calling program (planner code off, neutral wording) without them."""
    entry = replace(Entry.neutral(), planner_code=False)
    h = harness(options=TurnOptions(entry=entry))
    model.script("planner", {"content": "The floor needs", "finish": "length"})
    error, = data(runner.run(h.collect(h.message, h.session(), REQUEST)), "error")
    assert error["error"] == "planner_output_cut" and isinstance(error["nearest_tools"], list)
    assert "Do not send this request again. Call a listed tool directly, or write the code and submit it." in error["detail"]
    assert "harness_call" not in error["detail"] and "harness_code" not in error["detail"]
    model.requests.clear(), model.turns.clear()
    model.script("planner", DECLINE, text_turn("unused"))
    events = runner.run(h.collect(h.message, h.session(), REQUEST))
    assert data(events, "no_tool_fits")[0]["reason"] == REASON and len(model.requests) == 1


# -- R4-6 ----------------------------------------------------------------------------------------------

def test_the_refusal_of_unkeepable_braces_reads_as_a_sentence():
    """Mutation: write "a interpolated" before a context that starts with a vowel."""
    from revit_harness import written_code

    gap = chr(10)
    kept, problems = written_code.shielded('return $$"""' + gap + "  {missing}" + gap + '  """;', set())
    assert kept is None and "{missing} inside an interpolated raw string literal cannot be kept" in problems[0]
    kept, verbatim = written_code.shielded('return @"{missing}";', set())
    assert kept is None and "inside a verbatim string literal" in verbatim[0]
