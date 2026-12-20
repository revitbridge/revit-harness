"""Public progress on an in-memory MCP session."""
import asyncio
import json
import pytest
from revit_harness import board, monitor
from tests.test_grants_and_review import accepting
from tests.test_late_forms import conversations
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, DERIVED, monitored, reply
from tests.test_write_batch import entries, floors
from tests.test_write_code import ARGS, LEVELS_UNCHANGED, call, compiling, level_counts, publication

pytestmark = pytest.mark.anyio


@pytest.mark.usefixtures("individual_entries")
async def test_gate_medians_are_per_connection_and_per_entry(monitored, model, revit, monkeypatch, conversations):
    host = monitored()
    host.grants.add("*")
    floors(revit)
    model.turns.extend([reply(**APPROVE)] * 3)
    async with connect(host, accepting([])) as client, connect(host, accepting([])) as other:
        state = conversations[0]
        now = 0
        times = iter([1, 8, 3, 4, 2, 6])
        dispatch = host.h.ports.revit.run_pack

        async def timed_dispatch(*args, **kwargs):
            nonlocal now
            now += next(times)
            return await dispatch(*args, **kwargs)

        monkeypatch.setattr(host.h.ports.revit, "run_pack", timed_dispatch)
        monkeypatch.setattr(state.board, "clock", lambda: now)
        for i in range(3):
            batch = [dict(e, derived=["x"]) for e in entries()]
            result = await call(client, "call", calls=batch)
            assert result["review_waited_s"] >= 0 and result["monitor_reviewed"]
            assert result["results"] == [dict(index=1, ids=[4242]), dict(index=2, ids=[4242])]
            gates = (await call(client, "state"))["gates"]
            assert gates["write_s_per_entry"] == [4.5, 3.5, 3.5][i]
            assert ("review_s" in gates) == (i == 2)
        assert len(state.after.review_ms) == 3
        assert gates["review_s"] == sorted(state.after.review_ms)[1] / 1000
        assert not {"review_s", "write_s_per_entry"} & (await call(other, "state"))["gates"].keys()


async def test_review_wait_is_returned_even_on_failure(monitored, monkeypatch):
    verdict = None
    host = monitored()
    host.grants.add("*")

    async def review(*args, **kwargs):
        await asyncio.sleep(.05)
        return (monitor.Review(**verdict), None) if verdict else (None, "timeout")

    monkeypatch.setattr(monitor, "ask", review)
    async with connect(host, accepting([])) as client:
        accepted = await call(client, "call", **DERIVED, wait=False)
        assert "review_waited_s" not in accepted
        done = await call(client, "result", id=accepted["id"], wait_s=3)
        assert done["review_waited_s"] >= .04
        assert "review_waited_s" not in (await call(client, "state"))["done"][-1]


def test_board_bounds_retention_priority_and_stage_estimates():
    now = 0
    b = board.Board(lambda: now)
    b.mode, b.gates = "unattended", {"open_calls_max": 8}
    for i in range(51):
        c = b.start("frame")
        c.move("review")
        now += 10
        b.finish(c, dict(execution=dict(success=True, changes={"added": 3}, result="secret body")))
    assert len(b.done) == 50 and b.done[0][1]["id"] == "c2"
    rows = b.snapshot(0)["done"]
    assert len(rows) == 20 and rows[-1] == dict(id="c51", tool="frame", added=3, ok=True)
    for i in range(30):
        b.touch(f"slabs_{i}", params=["storey", "thickness_mm"])
    assert b.snapshot(0)["tools"][0]["name"] == "slabs_29"
    since = b.seq
    for i in range(20):
        b.start("frame").move("review")
    now += 3
    result = b.snapshot(0)
    assert len(json.dumps(result)) <= 3000 and result["more"] and not result["done"]
    assert len(result["calls"]) == 20 and result["calls"][0]["eta_s"] == 7
    assert not b.snapshot(since)["tools"]
    for call_row in b.calls.values():
        call_row.move("write", "long_name" * 10)
    assert len(json.dumps(b.snapshot(0))) <= 3000


@pytest.mark.usefixtures("saving_cards")
async def test_board_waits_for_review_and_never_returns_body_or_reason(monitored, level_counts, monkeypatch, revit):
    host = monitored()
    host.grants.add("*")
    entered, release = asyncio.Event(), asyncio.Event()

    async def review(*args, **kwargs):
        entered.set()
        await release.wait()
        return monitor.Review(**APPROVE), None

    monkeypatch.setattr(monitor, "ask", review)
    async with connect(host, accepting([])) as client:
        task = asyncio.create_task(call(client, "code", **ARGS, expect=LEVELS_UNCHANGED))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            count = len(revit.requests)
            current = await call(client, "state")
            assert current["calls"][0]["stage"] == "review" and current["gates"]["review_slots_free"] == 3
            seq = current["seq"]
            wait = asyncio.create_task(call(client, "state", since=seq, wait_s=5))
            await asyncio.sleep(.05)
            assert not wait.done() and len(revit.requests) == count
        finally:
            release.set()
        assert (await asyncio.wait_for(wait, 1))["seq"] > seq
        done = await task
        await publication(client, done)
        snapshot = await call(client, "state", since=seq)
        assert snapshot["seq"] >= done["state_seq"] and not snapshot["calls"]
        assert snapshot["tools"] == [dict(name=ARGS["name"], state="ready", runs=1, review="approved",
                                         params=["prefix", "factor"])]
        assert snapshot["done"][0]["monitor"] == "approve"
        assert "LabelMarker" not in str(snapshot) and APPROVE["reason"] not in str(snapshot)
        assert await call(client, "state", since=seq) == snapshot
        idle = await call(client, "state", since=snapshot["seq"], wait_s=.01)
        assert not any(idle[k] for k in ("calls", "done", "tools"))
