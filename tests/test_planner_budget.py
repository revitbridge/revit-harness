"""The planner's time budget where a calling agent waits, the planner-free tool list, and the routing texts."""
import argparse
import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from revit_harness import cli, mcp_server, ports
from revit_harness.config_file import ConfigError
from revit_harness.entry import Entry
from revit_harness.ports import TurnOptions
from revit_harness.service import Approvals, Service
from tests.fake_model import FAKE_KEY, text_turn, tool_turn
from tests.test_engine import data, harness
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_write_code import call, tool_result

REQUEST = "Add a floor along the exterior walls."
NO_REPEAT = "Do not send this request again."
REAL_STREAM = ports.stream
STALL_SECONDS = 30
QUERY = tool_turn(("query", {"kind": "levels", "args": {}}))


class Stalled:
    """A model port whose calls never finish after the first ``after`` calls; ``slow`` delays the
    calls that do finish. Counts the streams it opened and the ones that were closed."""

    def __init__(self, after=0, slow=0.0):
        self.real, self.after, self.slow = REAL_STREAM, after, slow
        self.calls = self.opened = self.closed = 0
        self.hung = 0.0  # seconds the last stalled call was left running

    def __call__(self, target, context, *, tools, stats, memory):
        self.calls += 1
        if self.calls <= self.after:
            return self.delayed(self.real(target, context, tools=tools, stats=stats, memory=memory))
        return self.hang()

    async def delayed(self, source):
        await asyncio.sleep(self.slow)
        async for item in source:
            yield item

    async def hang(self):
        self.opened += 1
        began = time.monotonic()
        try:
            yield "Thinking about wall geometry"
            await asyncio.sleep(STALL_SECONDS)  # a removed deadline fails the test instead of hanging the run
            raise AssertionError("the planner's deadline did not cancel this model call")
        finally:
            self.closed += 1
            self.hung = time.monotonic() - began


@pytest.fixture
def stall(monkeypatch):
    def make(after=0, slow=0.0):
        stalled = Stalled(after, slow)
        monkeypatch.setattr(ports, "stream", stalled)                        # the MCP server's model port
        monkeypatch.setattr(ports.FileModels, "stream", staticmethod(stalled))  # the engine fixture's
        return stalled
    return make


# -- T1: the budget ------------------------------------------------------------------------------------

def test_a_planner_that_never_finishes_is_cancelled_at_the_budget(harness, runner, model, stall):
    """Mutations: wait for the model call to end, leave its stream open, end the turn as an error or
    with an exception, count the cancelled call nowhere, or tell the agent nothing about what to do."""
    stalled = stall()
    log = ports.MemoryCallLog()
    h = harness(options=TurnOptions(entry=Entry.mcp(), planner_budget=0.3), call_log=log)
    session = h.session()
    started = time.monotonic()
    events = runner.run(h.collect(h.message, session, REQUEST))
    elapsed = time.monotonic() - started
    assert 0.25 <= elapsed < 2.3 and stalled.calls == 1 and (stalled.opened, stalled.closed) == (1, 1)
    stopped, = data(events, "planner_stopped")
    assert stopped["reason"] == "planner_budget" and stopped["budget_s"] == 0.3 and not stopped["ran_tools"]
    assert not data(events, "error") and not data(events, "spec") and h.pending(session) is None
    assert events[-1].name == "done"
    text = "".join(data(events, "token"))
    assert "did not settle in 0.3 s" in text and NO_REPEAT in text and "Thinking about" not in text
    assert "Call a listed tool with harness_call" in text and "submit it with harness_code" in text
    for row in stopped["nearest_tools"]:
        assert set(row) == {"name", "description", "parameters"} and row["name"] in text
    row, = log.rows
    assert row["role"] == "planner" and row["ms"] >= 250 and len(data(events, "usage")) == 1
    # The next turn of the session works: nothing is left locked or half-open.
    stall(after=1)
    model.script("planner", text_turn("Two levels."))
    assert "Two levels." in "".join(data(runner.run(h.collect(h.message, session, "Count the levels.")), "token"))


def test_the_budget_covers_all_planner_calls_of_a_turn_and_is_off_by_default(harness, runner, model, stall):
    """Mutations: give every model call the whole budget again, or apply a budget where none is set."""
    stalled = stall(after=1, slow=0.8)
    model.script("planner", QUERY)
    h = harness(options=TurnOptions(entry=Entry.mcp(), planner_budget=1.0))
    events = runner.run(h.collect(h.message, h.session(), REQUEST))
    assert stalled.calls == 2 and stalled.closed == 1 and stalled.hung < 0.6  # 0.2 s were left, not 1.0
    stopped, = data(events, "planner_stopped")
    assert stopped["reason"] == "planner_budget" and [row["tool"] for row in stopped["ran_tools"]] == ["query"]

    stall(after=1, slow=0.4)
    model.script("planner", text_turn("Two levels."))
    plain = harness(options=TurnOptions(entry=Entry.mcp()))
    events = runner.run(plain.collect(plain.message, plain.session(), "Count the levels."))
    assert "".join(data(events, "token")) == "Two levels." and not data(events, "planner_stopped")
    with pytest.raises(ValueError):
        TurnOptions(planner_budget=0)


def test_only_the_owners_command_line_sets_the_budget(monkeypatch, tmp_path, harness, runner):
    """Mutations: budget the terminal or the bench, drop the default under mcp or app-server, read 0
    as "stop at once", accept a negative budget, or let a thread's entry change the budget."""
    monkeypatch.chdir(tmp_path)
    for name, value in (("LLM_API_KEY", FAKE_KEY), ("LLM_MODEL", "scripted"), ("LLM_BASE_URL", "https://fake.example/v1")):
        monkeypatch.setenv(name, value)

    def budget(command, **fields):
        options = cli.BuildOptions.from_cli(SimpleNamespace(command=command, **fields))
        return cli.build(options)[0].options.planner_budget

    assert [budget(c, planner_budget=5.0) for c in ("run", "chat", "bench")] == [None, None, None]
    assert (budget("mcp"), budget("app-server")) == (60.0, 60.0)
    assert (budget("mcp", planner_budget=0.0), budget("app-server", planner_budget=0.0)) == (None, None)
    assert (budget("mcp", planner_budget=7.5), budget("app-server", planner_budget=90.0)) == (7.5, 90.0)
    for bad in (-1.0, float("nan")):
        with pytest.raises(ConfigError, match="--planner-budget"):
            budget("mcp", planner_budget=bad)
    parser = argparse.ArgumentParser()
    cli._driving_options(parser.add_subparsers(dest="command"))
    assert parser.parse_args(["mcp", "--planner-budget", "0"]).planner_budget == 0.0
    assert parser.parse_args(["app-server", "--planner-budget", "12.5"]).planner_budget == 12.5
    assert parser.parse_args(["mcp"]).planner_budget is None
    assert not hasattr(parser.parse_args(["chat"]), "planner_budget")

    h = harness(options=TurnOptions(planner_budget=7.5))
    service = Service(h, Approvals("person", "designer:test"))
    for name in ("terminal", "mcp", "neutral"):
        sid = runner.run(service.thread_start(entry=name))["thread_id"]
        assert h.session(sid).service_thread.harness.options.planner_budget == 7.5


@pytest.mark.anyio
async def test_the_mcp_result_of_a_stopped_planner_is_prompt_and_says_what_to_do(server, model, stall, tmp_path):
    """Mutations: return an MCP error, leave out planner_budget, budget_s or the nearest tools with
    their parameters, drop the read that already ran, skip the trace row of the cancelled call, or
    let a client argument change the budget."""
    stalled = stall(after=1)
    host = server("ask", planner_budget=0.3, trace=tmp_path / "calls")
    assert server("ask").h.options.planner_budget == 60.0 and server("ask", planner_budget=0).h.options.planner_budget is None
    async with connect(host) as client:
        model.script("planner", QUERY)
        started = time.monotonic()
        result = await call(client, "request", message=REQUEST)
        assert time.monotonic() - started < 2.5 and stalled.closed == 1
        assert result["state"] == "answered" and result["code"] == "planner_budget"
        assert result["planner_budget"] is True and result["budget_s"] == 0.3 and "errors" not in result
        assert "did not settle in 0.3 s" in result["text"] and NO_REPEAT in result["text"]
        assert "harness_call" in result["text"] and "harness_code" in result["text"] and "card" not in result
        ran, = result["ran_tools"]
        assert ran["tool"] == "query" and "evidence_id" in json.loads(ran["result"])
        assert isinstance(result["nearest_tools"], list)
        assert all(isinstance(row["parameters"], list) for row in result["nearest_tools"])
        assert (await call(client, "status", session_id=result["session_id"]))["state"] == "answered"
        first, cancelled = [json.loads(line) for line in (tmp_path / "calls").read_text().splitlines()]
        assert not first.get("failed") and cancelled["failed"] is True and cancelled["ms"] >= 250
        assert cancelled["role"] == "planner" and cancelled["round"] == 2
        for extra in ({"planner_budget": 600}, {"budget_s": 600}):
            refused = await call(client, "request", message=REQUEST, **extra)
            assert refused["code"] == "invalid_arguments" and stalled.calls == 2
        assert host.h.options.planner_budget == 0.3
        schema = {tool.name: tool for tool in (await client.list_tools()).tools}["harness_request"].output_schema
        assert {"planner_budget", "budget_s", "nearest_tools", "ran_tools", "code"} <= set(schema["properties"])
        assert "parameters" in schema["properties"]["nearest_tools"]["items"]["properties"]


@pytest.mark.anyio
async def test_a_run_reserved_under_a_grant_is_refunded_when_the_planner_is_stopped(server, stall):
    """Mutation: keep a reserved granted run counted after a turn that sent nothing to Revit."""
    stall()
    host = server("ask", planner_budget=0.2)
    turn_start = host.service.turn_start

    def reserving(*args, **kwargs):
        host.asking.get()["spent"] = True
        host.granted_runs += 1
        return turn_start(*args, **kwargs)

    host.service.turn_start = reserving
    async with connect(host) as client:
        result = await call(client, "request", message=REQUEST)
        assert result["planner_budget"] is True and "execution" not in result and host.granted_runs == 0


# -- T2: harness_tools ---------------------------------------------------------------------------------

@pytest.mark.anyio
async def test_harness_tools_lists_tools_and_parameters_without_a_model(server, model, revit, monkeypatch):
    """Mutations: ask the model or Revit, need a session, drop a parameter field, list a reader as a
    write or a deletion as not careful, ignore the query or the limit, or refuse without a model."""
    for var in ("LLM_API_KEY", "LLM_MODEL", "LLM_BASE_URL"):
        monkeypatch.delenv(var)
    host = server()
    assert host.model_error
    async with connect(host) as client:
        tool = {tool.name: tool for tool in (await client.list_tools()).tools}["harness_tools"]
        assert list(tool.input_schema["properties"]) == ["query", "limit", "names", "detail", "task", "wait_s", "kind",
                                                        "needs", "session_id", "on_generalizing"]
        assert "default" not in tool.input_schema["properties"]["kind"]
        assert "required" not in tool.input_schema
        assert tool.annotations.read_only_hint is True and tool.annotations.destructive_hint is False
        assert "Only task or needs may ask a configured monitor" in tool.description
        assert tool.output_schema["oneOf"] == [
            {"required": ["tools", "total", "matched", "text"]},
            {"required": ["text", "mode_notice", "mode_ticket", "mode_pending"]},
            {"required": ["needs", "picked_by"]},
        ]
        before = len(revit.requests)
        listed = await call(client, "tools")
        assert len(listed["tools"]) == 20 and listed["total"] == listed["matched"] > 20
        assert [row["name"] for row in listed["tools"]] == sorted(row["name"] for row in listed["tools"])
        assert "session_id" not in listed and "usage" not in listed and "harness_call" in listed["text"]
        walls = await call(client, "tools", query="wall", limit=2)
        assert len(walls["tools"]) == 2 < walls["matched"] < walls["total"] and "2 of" in walls["text"]
        assert all("wall" in (row["name"] + row["description"]).lower() for row in walls["tools"])
        found = await call(client, "tools", query="element parameters", limit=3)
        assert 1 <= len(found["tools"]) <= 3 and found["matched"] < found["total"]
        names = [row["name"] for row in found["tools"]]
        assert names[0] == "get_element_parameters" and "set_parameter" not in names[:1]
        reader = found["tools"][0]
        assert set(reader) == {"name", "description", "writes", "careful", "parameters", "origin"}
        assert reader["writes"] is False and reader["careful"] is False and len(reader["description"]) <= 300
        for parameter in reader["parameters"]:
            assert {"name", "type", "required"} <= set(parameter) <= {"name", "type", "required", "unit", "default", "description"}
            assert isinstance(parameter["required"], bool) and ("default" in parameter or parameter["required"])
        by_name = {row["name"]: row for row in (await call(client, "tools", limit=50))["tools"]}
        wall = (await call(client, "tools", query="create_wall", limit=1))["tools"][0]
        assert wall["name"] == "create_wall" and wall["writes"] is True and wall["careful"] is False
        assert any(p.get("unit") for p in wall["parameters"]) and all(p.get("description") for p in wall["parameters"])
        setter = (await call(client, "tools", query="set_parameter", limit=1))["tools"][0]
        assert setter["careful"] is True and setter["careful_reason"] == mcp_server.CAREFUL["set_parameter"]
        assert len(by_name) == min(50, listed["total"])
        assert (await call(client, "tools", query="zzzz qqqq"))["tools"] == []
        for bad in ({"limit": 0}, {"limit": 1.5}, {"limit": "five"}, {"limit": True}):
            assert (await call(client, "tools", **bad))["code"] == "invalid_arguments", bad
        assert len(revit.requests) == before and not model.requests


# -- T3: the texts the calling agent reads -------------------------------------------------------------

@pytest.mark.anyio
async def test_the_descriptions_route_the_agent_past_the_planner(server, revit):
    """Mutations: drop a routing sentence from harness_request, or refuse bad harness_call values
    without naming the tool that lists the parameters."""
    async with connect(server()) as client:
        tools = {tool.name: " ".join(tool.description.split()) for tool in (await client.list_tools()).tools}
        for sentence in ("If you already know the tool, use harness_call",
                         "list tools and their parameters with harness_tools",
                         "if no tool fits, write code and submit it with harness_code",
                         "harness_request asks the harness's own planner model: its model calls are bounded by the planner budget",
                         "the reads of Revit around them add to that",
                         "do not send the same request again"):
            assert sentence in tools["harness_request"], sentence
        assert "harness_tools lists each pack's declared parameters" in tools["harness_call"]
        assert "harness_tools" in (await client.initialize()).instructions
        refused = await call(client, "call", tool="get_element_parameters", params={})
        assert refused["code"] == "invalid_args" and "harness_tools lists every installed tool" in refused["text"]
        unknown = await call(client, "call", tool="no_such_tool", params={})
        assert unknown["state"] == "error" and "harness_tools" in unknown["text"]


@pytest.mark.parametrize("entry,agent", [(Entry.mcp(), True), (Entry.terminal(), False)])
def test_a_cut_reply_and_the_call_limit_tell_an_agent_not_to_ask_again(entry, agent, harness, runner, model):
    """Mutations: leave the sentence or the nearest tools out where an agent waits, or show them to a
    person at the terminal."""
    h = harness(options=TurnOptions(entry=entry))
    model.script("planner", {"content": "The floor needs", "finish": "length"})
    error, = data(runner.run(h.collect(h.message, h.session(), REQUEST)), "error")
    assert error["error"] == "planner_output_cut" and (NO_REPEAT in error["detail"]) == agent
    assert ("nearest_tools" in error) == agent

    model.requests.clear(), model.turns.clear()
    model.script("planner", QUERY, QUERY, QUERY, QUERY, text_turn("unused"))
    events = runner.run(h.collect(h.message, h.session(), REQUEST))
    text = "".join(data(events, "token"))
    assert len(model.requests) == 4 and "limit of 4 model requests" in text and (NO_REPEAT in text) == agent
    stopped = data(events, "planner_stopped")
    assert len(stopped) == (1 if agent else 0)
    if agent:
        assert stopped[0]["reason"] == "model_calls" and len(stopped[0]["ran_tools"]) == 4
        assert isinstance(stopped[0]["nearest_tools"], list)
