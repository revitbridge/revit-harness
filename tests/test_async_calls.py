"""Deferred results use the same card gate and ordered writer as foreground requests."""
import asyncio

import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import board, monitor
from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_chat_approval import asked
from tests.test_grants_and_review import accepting, identities
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, DERIVED, REJECT, monitored
from tests.test_write_batch import entries, floors
from tests.test_write_code import ARGS, LEVELS_UNCHANGED, call, compiling, level_counts

pytestmark = pytest.mark.anyio


async def collect(client, ticket):
    return await call(client, "result", id=ticket["id"], wait_s=5)


async def test_full_receipt_is_retained_for_exactly_fifty_completions():
    from revit_harness.errors import ApiError
    b = board.Board(lambda: 0)
    first = b.start("tool")
    receipt = dict(execution=dict(success=True, evidence_id="ev_test", result="full result"), monitor_notes=["note"])
    b.finish(first, receipt)
    for i in range(49):
        b.finish(b.start("another"), receipt)
    assert await b.result(first.id, 0) == receipt
    b.finish(b.start("last"), receipt)
    with pytest.raises(ApiError) as exc:
        await b.result(first.id, 0)
    assert exc.value.payload["error"] == "unknown_call"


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
            failed = await call(client, "code", **ARGS, wait=False)
            assert failed["code"] == "expect_required" and "accepted" not in failed
            job = await call(client, "code", **ARGS, expect=LEVELS_UNCHANGED, wait=False)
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


async def test_shutdown_cancels_background_review(monitored, monkeypatch):
    host = monitored()
    host.grants.add("*")
    reviewing, cancelled = asyncio.Event(), asyncio.Event()

    async def review(*args, **kwargs):
        reviewing.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(monitor, "ask", review)
    async with connect(host, accepting([])) as client:
        job = await call(client, "call", **DERIVED, wait=False)
        assert job["accepted"]
        await asyncio.wait_for(reviewing.wait(), 2)
    assert cancelled.is_set() and not identities()


async def test_serial_monitor_accepts_queued_call_and_failed_dependency(monitored, monkeypatch, revit):
    floors(revit)
    host = monitored(monitor_parallel=1)
    host.grants.add("*")
    release = asyncio.Event()
    reviews = []

    async def review(operation, brief, **kwargs):
        reviews.append(brief["task"])
        await release.wait()
        return monitor.Review(**REJECT), None

    monkeypatch.setattr(monitor, "ask", review)
    async with connect(host, accepting([])) as client:
        a, b, c = entries(3)
        try:
            first = await call(client, "call", **a, wait=False, derived=["x"], task="first")
            second = await asyncio.wait_for(call(client, "call", **b, wait=False, derived=["x"], task="second"), 2)
            assert second["accepted"] and reviews == ["first"]
        finally:
            release.set()
        assert (await collect(client, second))["code"] == "monitor_rejected"
        third = await call(client, "call", **c, wait=False, after=[first["id"]])
        assert (await collect(client, third))["code"] == "dependency_failed"
        assert not identities()


async def test_personal_wait_and_background_confirm_mode_change(monitored, monkeypatch, level_counts):
    release, started = asyncio.Event(), asyncio.Event()

    async def review(*args, **kwargs):
        started.set()
        await release.wait()
        return monitor.Review(**APPROVE), None

    monkeypatch.setattr(monitor, "ask", review)
    async with connect(monitored()) as client:
        personal = asked(await call(client, "code", **ARGS, wait=False))
        await call(client, "decline", **personal)
        mode = await unattended(client)
        ids = unattended_card(await call(client, "code", **ARGS, expect=LEVELS_UNCHANGED, wait=False))
        try:
            job = await call(client, "confirm", **ids, **AUTO, wait=False)
            assert job["card_id"] == ids["card_id"]
            await asyncio.wait_for(started.wait(), 2)
            await call(client, "mode", mode_ticket=mode["mode_ticket"], mode="ask")
        finally:
            release.set()
        assert (await collect(client, job))["code"] == "mode_required"
        assert not identities()
