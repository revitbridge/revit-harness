"""The planner's time budget where a calling agent waits, the planner-free tool list, and the routing texts."""
import argparse
import asyncio
import time
from types import SimpleNamespace

import pytest

from revit_harness import cli, ports
from revit_harness.config_file import ConfigError
from revit_harness.entry import Entry
from revit_harness.ports import TurnOptions
from revit_harness.service import Approvals, Service
from tests.fake_model import FAKE_KEY
from tests.test_engine import harness
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_write_code import call

REQUEST = "Add a floor along the exterior walls."
REAL_STREAM = ports.stream
STALL_SECONDS = 30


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

# -- T3: the texts the calling agent reads -------------------------------------------------------------


def test_a_timeout_inside_the_model_stream_is_not_the_budget(harness, runner, monkeypatch):
    """Mutation: report any TimeoutError raised while a budget is set as planner_budget, although
    the budget had not run out."""
    budget = 30.0
    async def broken(target, context, *, tools, stats, memory):
        yield "Thinking"
        raise TimeoutError("the socket timed out")

    monkeypatch.setattr(ports.FileModels, "stream", staticmethod(broken))
    h = harness(options=TurnOptions(entry=Entry.mcp(), planner_budget=budget))
    # The error goes up exactly as it does without a budget; it is not turned into a stopped planner.
    with pytest.raises(TimeoutError, match="the socket timed out"):
        runner.run(h.collect(h.message, h.session(), "Add a floor along the exterior walls."))
