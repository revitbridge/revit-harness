"""Batch capability planning from installed tools without execution."""
import json

import pytest

from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_write_code import call, compiling

pytestmark = pytest.mark.anyio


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
        assert "together" in guide["rules"][0]
        assert any("in order" in rule and "dependent work" in rule for rule in guide["rules"])
        assert any("prepare: true" in rule and "expect" in rule for rule in guide["rules"])
        for word in ("needs", "prepare: true", "one kind per call", "LevelElements", "CopyToLevel", "TopsNotAtALevel",
                     "wait: false", "after", "harness_state",
                     "wait_s", "harness_result", "expect", "review_s", "write_s_per_entry", "synchronously",
                     "two or more", "write order", "second per entry", "rows_from",
                     "builtin_left", "grant_left", "500"):
            assert word in " ".join(guide["rules"])
        assert "planning" in (await call(client, "status"))["guides_read"]
    assert not model.requests
