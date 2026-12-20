"""Deferred results use the same card gate and ordered writer as foreground requests."""
import asyncio
import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import monitor
from tests.test_autonomy import unattended
from tests.test_chat_approval import asked
from tests.test_grants_and_review import accepting, identities
from tests.test_late_forms import conversations
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, DERIVED, REJECT, monitored
from tests.test_write_batch import entries, floors
from tests.test_write_code import ARGS, call, compiling, level_counts

pytestmark = pytest.mark.anyio


async def collect(client, ticket):
    return await call(client, "result", id=ticket["id"], wait_s=5)


async def test_async_code_decline_and_sync_receipt(monitored, level_counts, monkeypatch):
    host = monitored()
    host.grants.add("*")
    release, started = asyncio.Event(), asyncio.Event()

    async def review(*args, **kwargs):
        started.set()
        await release.wait()
        return monitor.Review(**APPROVE), None

    monkeypatch.setattr(monitor, "ask", review)
    async with connect(host, accepting([])) as client:
        try:
            failed = await call(client, "code", **ARGS, prepare=True, wait=False)
            assert failed["code"] == "expect_required" and "accepted" not in failed
            job = await call(client, "code", **ARGS, wait=False)
            await asyncio.wait_for(started.wait(), 2)
            assert (await call(client, "decline", session_id=job["session_id"], card_id=job["card_id"]))["state"] == "answered"
        finally:
            release.set()
        assert (await collect(client, job))["code"] == "declined_while_queued" and not identities()
        done = await call(client, "call", **DERIVED)
        row = (await call(client, "state"))["done"][-1]
        assert done == await collect(client, row)


@pytest.mark.parametrize("reject", [False, True])
async def test_background_order_dependencies_and_receipts(monitored, revit, monkeypatch, reject):
    host = monitored()
    host.grants.add("*")
    floors(revit)
    release, second = asyncio.Event(), asyncio.Event()

    async def review(operation, brief, **kwargs):
        if brief["task"] == "first":
            await release.wait()
            if reject:
                return monitor.Review(**REJECT), None
        else:
            second.set()
        return monitor.Review(**APPROVE), None

    monkeypatch.setattr(monitor, "ask", review)
    async with connect(host, accepting([])) as client:
        a, b, c = entries(3)
        try:
            first = await asyncio.wait_for(call(client, "call", **a, derived=["x"], task="first", wait=False), 2)
            assert first["accepted"] and first["card_id"]
            assert not (await call(client, "result", id=first["id"]))["finished"]
            next_call = await call(client, "call", **b, task="second", derived=["x"], wait=False, after=[first["id"]])
            independent = await call(client, "call", **c, task="third", derived=["x"], wait=False)
            await asyncio.wait_for(second.wait(), 1)
            pending = await call(client, "state")
            assert pending["calls"][1]["after"] == [first["id"]] and not identities()
        finally:
            release.set()
        x, y, z = [await collect(client, ticket) for ticket in (first, next_call, independent)]
        if reject:
            assert x["code"] == "monitor_rejected" and x["reason"] == REJECT["reason"]
            assert y["code"] == "dependency_failed" and "execution" not in y
        else:
            assert x["execution"]["success"] and y["execution"]["success"]
        assert z["execution"]["success"] and z["monitor_reviewed"]
        assert z == await collect(client, independent)
        assert [r["execution"]["evidence_id"] for r in (x, y, z) if "execution" in r] == [
            row["id"] for row in reversed(Ledger().recent())]


async def test_open_limit_and_unknown_ids(monitored, monkeypatch, revit):
    host = monitored()
    floors(revit)
    host.grants.add("*")
    release = asyncio.Event()

    async def review(*args, **kwargs):
        await release.wait()
        return monitor.Review(**APPROVE), None

    monkeypatch.setattr(monitor, "ask", review)
    async with connect(host, accepting([])) as client:
        try:
            assert (await call(client, "result", id="c999"))["code"] == "unknown_call"
            assert (await call(client, "call", **DERIVED, wait=False, after=["c999"]))["code"] == "unknown_call"
            jobs = [await call(client, "call", **row, derived=["x"], wait=False) for row in entries(8)]
            assert len({job["id"] for job in jobs}) == 8
            assert (await call(client, "call", **DERIVED, wait=False))["code"] == "too_many_open_calls"
        finally:
            release.set()
        assert (await collect(client, jobs[-1]))["execution"]["success"]


async def test_numbered_before_worker_starts(monitored, monkeypatch, conversations):
    tool = "confirm"
    wait = True
    host = monitored()
    started, release = asyncio.Event(), asyncio.Event()
    run = host.run_call

    async def paused(ctx, params, *args, **kwargs):
        if params.name == "harness_" + tool:
            started.set()
            await release.wait()
        return await run(ctx, params, *args, **kwargs)

    async with connect(host) as client:
        state = conversations[-1]
        args = {"call": DERIVED, "code": ARGS, "confirm": {"session_id": "missing"}}[tool]
        monkeypatch.setattr(host, "run_call", paused)
        task = asyncio.create_task(call(client, tool, **args, wait=wait))
        try:
            await asyncio.wait_for(started.wait(), 2)
            await unattended(client)
            assert list(state.board.calls) == ["c1"] and len(state.order.waiters) == 1
        finally:
            release.set()
        result = await task
        assert result.get("code") == "mode_required" and not identities(), result
        assert not state.order.waiters and not state.board.calls


async def test_confirmation_reserved_before_decline_or_cancellation(monitored, monkeypatch, conversations):
    cancel = True
    host = monitored()
    started, release = asyncio.Event(), asyncio.Event()
    run = host.run_call

    async def paused(ctx, params, *args, **kwargs):
        if params.name == "harness_confirm":
            started.set()
            await release.wait()
        return await run(ctx, params, *args, **kwargs)

    async with connect(host) as client:
        state = conversations[-1]
        ids = asked(await call(client, "call", **DERIVED))
        monkeypatch.setattr(host, "run_call", paused)
        task = asyncio.create_task(call(client, "confirm", **ids, designer_reply="Once"))
        try:
            await asyncio.wait_for(started.wait(), 2)
            assert len(state.order.waiters) == 1
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            async with asyncio.timeout(2):
                while state.order.waiters:
                    await asyncio.sleep(.01)
        finally:
            release.set()
        assert state.board.done[-1][1]["code"] == ("turn_interrupted" if cancel else "declined_while_queued")
        assert not state.order.waiters and not state.board.calls and not identities()
