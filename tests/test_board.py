"""Public progress on an in-memory MCP session."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from mcp import types
from mcp.client import Client

from revit_harness import board, monitor
from revit_harness.errors import ApiError
from tests.test_grants_and_review import accepting
from tests.test_late_forms import conversations
from tests.test_mcp_server import anyio_backend, connect, server, start_ask
from tests.test_monitor import APPROVE, DERIVED, REJECT, monitored, reply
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


@pytest.mark.parametrize("verdict", [APPROVE, REJECT, None])
async def test_review_wait_is_returned_even_on_failure(monitored, monkeypatch, verdict):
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


@pytest.mark.parametrize("reason", [None, "ask_in_chat", "autonomy_ready"])
def test_pending_card_is_not_an_execution_failure(reason):
    b = board.Board(lambda: 0)
    confirm = dict(allowed=not reason)
    if reason:
        confirm["reason"] = reason
    b.finish(b.start("tool"), dict(state="card", card=dict(confirm=confirm)))
    row, = b.snapshot(0)["done"]
    assert row == dict(id="c1", tool="tool", ok=False, code=reason or "card")


async def test_input_request_is_recorded_on_board(server):
    host = server()
    async with Client(host.server, mode="2026-07-28", elicitation_callback=accepting([])) as client:
        await start_ask(client)
        reply = await client.session.call_tool("harness_call", DERIVED, allow_input_required=True)
        assert isinstance(reply, types.InputRequiredResult)
        row, = (await call(client, "state"))["done"]
        assert not row["ok"] and row["code"] == "input_required"
        assert (await call(client, "result", id=row["id"]))["code"] == "input_required"


async def test_summary_error_releases_dependents(monkeypatch):
    b = board.Board(lambda: 0)
    first = b.start("tool")
    second = b.start("other", after=[first.id])

    def broken(*args):
        raise ValueError("bad summary")

    monkeypatch.setattr(board, "summary", broken)
    with pytest.raises(ValueError, match="bad summary"):
        b.finish(first, {})
    assert first.completion.event.is_set()
    with pytest.raises(ApiError, match="did not succeed"):
        await second.check_dependencies()


async def test_shutdown_releases_board_and_result_waits():
    b = board.Board(lambda: 0)
    call_id = b.start("tool").id
    seq = b.seq

    def wait():
        return asyncio.gather(b.read(seq, 60), b.result(call_id, 120))

    pending = wait()
    await asyncio.sleep(0)
    assert not pending.done()
    await b.shutdown()
    for snapshot, result in await asyncio.wait_for(asyncio.gather(pending, wait()), 1):
        assert snapshot["seq"] == seq and result == dict(id=call_id, finished=False)


def test_board_keeps_recent_samples_and_changed_tools():
    now = 0
    b = board.Board(lambda: now)
    for i in range(205):
        c = b.start("tool")
        now += i
        b.finish(c, {})
    assert list(b.samples["queued"]) == list(range(5, 205))
    for i in range(100):
        b.touch(f"tool_{i}")
    b.touch("tool_0", ran=True)
    b.touch("tool_1")
    b.touch("newest")
    assert len(b.tools) == 100 and "tool_1" not in b.tools
    assert list(b.tools)[-2:] == ["tool_0", "newest"]


async def test_slot_changes_do_not_wake_board_waiters():
    b = board.Board(lambda: 0)
    state = SimpleNamespace(mode=SimpleNamespace(name="ask"), remaining=lambda: dict(grant_left=0, builtin_left=500),
                            after=SimpleNamespace(status=lambda host: {"enabled": True}, review_ms=[]))
    host = SimpleNamespace(monitor_slots=SimpleNamespace(free=4))
    b.sync(state, host)
    seq = b.seq
    waiter = asyncio.create_task(b.read(seq, 5))
    await asyncio.sleep(0)
    host.monitor_slots.free = 3
    b.sync(state, host)
    await asyncio.sleep(0)
    assert not waiter.done() and b.seq == seq
    assert b.snapshot(seq)["gates"]["review_slots_free"] == 3
    state.mode.name = "unattended"
    b.sync(state, host)
    assert (await asyncio.wait_for(waiter, 1))["seq"] == seq + 1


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
