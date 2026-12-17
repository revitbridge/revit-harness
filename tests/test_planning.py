"""Batch capability planning from installed tools without execution."""
import json

import pytest

from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import brief, monitored, reply
from tests.test_write_code import call

pytestmark = pytest.mark.anyio


async def test_needs_matches_installed_tools_in_one_request(monitored, model, revit):
    host = monitored()
    store = host.h.ports.revit.store
    store.solidify(name="grid_labels", code="return {count};", description="Label grid lines.",
                   parameters=[dict(name="count", type="int", default=1, description="Grid line count.")])
    needs = ["create a wall", "label grid lines", "weave a tapestry", "design shoes"]
    model.turns.append(reply(tools=["create_wall", "grid_labels", None, "invented"]))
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


async def test_planning_guide_is_short_and_on_demand(server, model):
    async with connect(server()) as client:
        guide, = (await call(client, "tools", kind="guides", names=["planning"]))["tools"]
        assert not guide["when"] and len(json.dumps(guide)) < 1800
        for word in ("needs", "prepare: true", "one storey", "wait: false", "after", "harness_state",
                     "wait_s", "harness_result", "expect"):
            assert word in " ".join(guide["rules"])
        assert "planning" in (await call(client, "status"))["guides_read"]
    assert not model.requests
