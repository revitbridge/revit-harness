"""Batch capability planning from installed tools without execution."""
import asyncio
import json

import pytest

from revit_harness import monitor
from tests.test_autonomy import unattended
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, brief, monitored, reply
from tests.test_parameterize import REQUEST
from tests.test_write_code import LEVELS_UNCHANGED, call, compiling, level_counts, publication

pytestmark = pytest.mark.anyio


async def test_clear_needs_skip_monitor(monitored, model):
    host = monitored()
    host.h.ports.revit.store.solidify(name="label_the_grid", code="return 1;", description="Label a grid.",
                                     parameters=[])
    async with connect(host) as client:
        result = await call(client, "tools", needs=["create_wall", "create floor", "create a grid", "label the grid"])
        assert not model.requests and result["picked_by"] == "lexical"
        assert [r["tool"] for r in result["needs"]] == ["create_wall", "create_floor", "create_grid", "label_the_grid"]


@pytest.mark.parametrize("failure", ["timeout", "malformed", "unknown", "provider"])
async def test_needs_deadline_and_lexical_fallback(monitored, monkeypatch, failure):
    requests = []

    async def ask(operation, data, **options):
        requests.append((operation, options["budget"]))
        if failure == "timeout":
            await asyncio.Event().wait()
        if failure == "provider":
            raise OSError("model offline")
        if failure == "unknown":
            return monitor.Coverage(tools=["create_wall", "invented", None]), None
        return monitor.Coverage(tools=["invented"]), None

    monkeypatch.setattr(monitor, "ask", ask)
    async with connect(monitored()) as client:
        result = await asyncio.wait_for(call(client, "tools", needs=["create_wall", "wall", "zyxwvu"]), 7)
        assert requests == [("needs", 6)] and result["picked_by"] == "lexical"
        exact, ambiguous, missing = result["needs"]
        assert exact["tool"] == "create_wall" and "judged" not in exact
        assert ambiguous["tool"] and ambiguous["judged"] is False
        assert missing == dict(need="zyxwvu", missing=True, judged=False)


async def test_needs_queues_behind_waiting_review(monitored, monkeypatch):
    host = monitored(monitor_parallel=1)
    order = []

    async def ask(*args, **kwargs):
        order.append("needs")
        return monitor.Coverage(tools=[None]), None

    async def review():
        async with host.monitor_slots.slot():
            order.append("review")

    monkeypatch.setattr(monitor, "ask", ask)
    async with connect(host) as client:
        async with host.monitor_slots.slot():
            pending = asyncio.create_task(call(client, "tools", needs=["zyxwvu"]))
            async with asyncio.timeout(3):
                while not host.monitor_slots.saves and not pending.done():
                    await asyncio.sleep(0.01)
            assert not pending.done()
            waiting = asyncio.create_task(review())
            await asyncio.sleep(0)
        await waiting
        assert (await pending)["picked_by"] == "monitor" and order == ["review", "needs"]


async def test_needs_matches_installed_tools_in_one_request(monitored, model, revit):
    host = monitored()
    store = host.h.ports.revit.store
    store.solidify(name="grid_labels", code="return {count};", description="Label grid lines.",
                   parameters=[dict(name="count", type="int", default=1, description="Grid line count.")])
    needs = ["create a wall", "label grid lines", "weave a tapestry", "design shoes"]
    model.turns.append(reply(tools=["create_wall", "grid_labels", None, None]))
    async with connect(host) as client:
        before = len(revit.requests)
        result = await call(client, "tools", needs=needs)
        assert len(revit.requests) == before
        assert result.get("picked_by") == "monitor", result
        assert result["needs"] == [
            dict(need=needs[0], tool="create_wall", params=[p["name"] for p in store.load("create_wall").parameters]),
            dict(need=needs[1], tool="grid_labels", params=["count"]),
            dict(need=needs[2], missing=True), dict(need=needs[3], missing=True)]
    request, = model.requests
    assert brief(request)["needs"] == needs


async def test_needs_lexical_fallback_and_limits(server, model):
    async with connect(server()) as client:
        result = await call(client, "tools", needs=["create_wall", "zyxwvu"] * 6)
        assert result["picked_by"] == "lexical" and len(result["needs"]) == 12
        assert result["needs"][0]["tool"] == "create_wall" and result["needs"][-1]["missing"]
        for needs in ([], ["a"] * 13, ["  "], ["x" * 201]):
            assert (await call(client, "tools", needs=needs))["code"] == "invalid_arguments"
    assert not model.requests


async def test_needs_filters_exclusions_for_current_mode(monitored, model):
    host = monitored()
    host.excluded = {"create_wall"}
    needs = ["create_wall"]
    model.turns.extend([reply(tools=needs), reply(tools=needs)])
    async with connect(host) as client:
        assert (await call(client, "tools", needs=needs))["needs"][0]["tool"] == "create_wall"
        await unattended(client)
        result = await call(client, "tools", needs=needs)
        assert result["needs"] == [dict(need="create_wall", missing=True, judged=False)]
        for request in model.requests:
            assert "create_wall" not in {row["name"] for row in brief(request)["catalogue"]}


@pytest.mark.usefixtures("saving_cards")
async def test_needs_includes_saving_tool(monitored, level_counts, monkeypatch):
    host = monitored()
    host.grants.add("*")
    entered, release = asyncio.Event(), asyncio.Event()

    async def review(operation, data, **kwargs):
        if operation == "review":
            return monitor.Review(**APPROVE), None
        assert operation == "parameterize"
        entered.set()
        await release.wait()
        return monitor.Parameterization(parameters=[], leave=[]), None

    monkeypatch.setattr(monitor, "ask", review)
    async with connect(host, accepting([])) as client:
        name = REQUEST["name"]
        run = await call(client, "code", **REQUEST, expect=LEVELS_UNCHANGED)
        try:
            await asyncio.wait_for(entered.wait(), 3)
            result = await call(client, "tools", needs=[name])
            assert result["needs"] == [dict(need=name, tool=name, params=[], state="saving")]
        finally:
            release.set()
        assert (await publication(client, run))["saved"]


async def test_planning_guide_is_short_and_on_demand(server, model):
    async with connect(server()) as client:
        guide, = (await call(client, "tools", kind="guides", names=["planning"]))["tools"]
        assert not guide["when"] and len(json.dumps(guide)) < 1800
        assert "together" in guide["rules"][0]
        assert any("in order" in rule and "dependent work" in rule for rule in guide["rules"])
        assert any("prepare: true" in rule and "expect" in rule for rule in guide["rules"])
        for word in ("needs", "prepare: true", "compare the storeys", "LevelElements", "CopyToLevel", "TopsNotAtALevel",
                     "wait: false", "after", "harness_state",
                     "wait_s", "harness_result", "expect", "review_s", "write_s_per_entry", "synchronously",
                     "two or more", "write order", "second per entry", "built-in creating tools",
                     "do not spend the grant", "500"):
            assert word in " ".join(guide["rules"])
        assert "planning" in (await call(client, "status"))["guides_read"]
    assert not model.requests
