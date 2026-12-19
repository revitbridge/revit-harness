"""Deferred results use the same card gate and ordered writer as foreground requests."""
import asyncio
from dataclasses import replace

import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import board, monitor
from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_chat_approval import asked
from tests.test_grants_and_review import accepting, identities
from tests.test_late_forms import conversations
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, DERIVED, REJECT, monitored, reply
from tests.test_probe import TITLE
from tests.test_template_review import CALL, approve_code
from tests.test_write_batch import entries, floors
from tests.test_write_code import ARGS, LEVELS_UNCHANGED, call, compiling, level_counts, publication, ran

pytestmark = pytest.mark.anyio


async def collect(client, ticket):
    return await call(client, "result", id=ticket["id"], wait_s=5)


@pytest.mark.parametrize("kind", ["read", "batch", "probe"])
@pytest.mark.parametrize("late", [False, True])
async def test_read_or_probe_waits_for_after(monitored, compiling, revit, monkeypatch, conversations, kind, late):
    host = monitored()
    host.grants.add("*")
    read = dict(tool="query_levels", params={})
    args = {"read": read, "batch": dict(calls=[read]), "probe": TITLE}[kind]
    async with connect(host, accepting([])) as client:
        state = conversations[-1]
        prior = state.board.start("unpublished")
        if late:
            # The early lock classification is provisional. A read recognized during
            # validation must still release the write lock before waiting for after.
            monkeypatch.setattr(host, "call_lock", lambda state, params: state.write_lock)
        before = len(revit.requests)
        pending = asyncio.create_task(call(client, "code" if kind == "probe" else "call",
                                           **args, after=[prior.id]))
        try:
            async with asyncio.timeout(2):
                while len(state.board.calls) == 1 and not pending.done():
                    await asyncio.sleep(.01)
            await asyncio.sleep(.05)
            assert not pending.done() and not state.write_lock.locked()
        finally:
            state.board.finish(prior, dict(state="error", code="monitor_rejected"))
        result = await pending
        assert result.get("code") == "dependency_failed" and len(revit.requests) == before, result


@pytest.mark.parametrize("batch", [False, True])
async def test_autonomy_ready_keeps_original_after(monitored, model, revit, batch):
    host = monitored()
    floors(revit)
    model.turns.append(reply(**APPROVE))
    async with connect(host) as client:
        await unattended(client)
        await call(client, "call", tool="missing", params={})
        failed, = (await call(client, "state"))["done"]
        args = dict(calls=entries()) if batch else DERIVED
        card = await call(client, "call", **args, after=[failed["id"]])
        assert card.get("code") == "autonomy_ready", card["text"]
        ids = unattended_card(card)
        done = await call(client, "confirm", **ids, **AUTO)
        assert done.get("code") == "dependency_failed" and not identities(), done
        assert not host.granted_runs and (await call(client, "status"))["grant_scope"] == "none"


@pytest.mark.usefixtures("saving_cards", "no_durable_approvals")
async def test_failed_chain_cannot_pass_template_reuse(monitored, model, level_counts, revit, monkeypatch):
    host = monitored()
    host.grants.add("*")
    second_review, release, checking = asyncio.Event(), asyncio.Event(), asyncio.Event()
    reuse = host.reuse_template

    async def review(operation, brief, **kwargs):
        if brief["task"] == "first":
            await second_review.wait()
            return monitor.Review(**REJECT), None
        second_review.set()
        await release.wait()
        return monitor.Review(**APPROVE), None

    async def during_reuse(state, spec):
        answer = await reuse(state, spec)
        assert answer
        checking.set()
        release.set()
        # The second review exits without reacquiring the lock held by this call.
        await asyncio.wait_for(state.board.lookup(second["id"]).event.wait(), 2)
        return answer

    async with connect(host, accepting([])) as client:
        saved = await publication(client, await approve_code(client, model))
        assert saved["saved"], saved
        monkeypatch.setattr(monitor, "ask", review)
        monkeypatch.setattr(host, "reuse_template", during_reuse)
        try:
            first = await call(client, "call", **DERIVED, task="first", wait=False)
            second = await call(client, "call", **DERIVED, task="second", wait=False, after=[first["id"]])
            assert (await collect(client, first))["code"] == "monitor_rejected"
            third = await call(client, "call", **CALL, wait=False, after=[second["id"]])
            await asyncio.wait_for(checking.wait(), 2)
        finally:
            release.set()
        assert (await collect(client, second))["code"] == "dependency_failed"
        result = await collect(client, third)
        assert result.get("code") == "dependency_failed" and "execution" not in result, result
        assert len(ran(revit)) == 1 and host.granted_runs == 1


@pytest.mark.parametrize("batch", [False, True])
async def test_dispatch_checks_dependencies_even_if_prompt_bypassed(server, revit, batch):
    host = server()
    if batch:
        floors(revit)
        host.grants.add("*")
    async with connect(host, accepting([])) as client:
        await call(client, "call", tool="missing", params={})
        failed, = (await call(client, "state"))["done"]
        assert not failed["ok"]

        async def bypass(*args):
            return None

        host.service.approvals = replace(host.service.approvals, prompt=bypass)
        request = {"calls": [dict(row, derived=["x"]) for row in entries()]} if batch else DERIVED
        result = await call(client, "call", **request, after=[failed["id"]])
        assert result.get("code") == "dependency_failed" and not identities(), result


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


async def test_one_slot_orders_preparation_and_background_reviews(monitored, monkeypatch, level_counts, revit):
    host = monitored(monitor_parallel=1)
    host.grants.add("*")
    floors(revit)
    release = asyncio.Event()
    events = []
    record = host.service.on_run
    dry_run = host.h.ports.revit.dry_run_code

    def verified(*args):
        events.append("verified")
        record(*args)

    async def measured(*args):
        events.append("dry run")
        return await dry_run(*args)

    async def review(operation, brief, **kwargs):
        assert operation == "review"
        events.append(brief["task"])
        if brief["task"] == "first":
            await release.wait()
        return monitor.Review(**APPROVE), None

    monkeypatch.setattr(host.service, "on_run", verified)
    monkeypatch.setattr(host.h.ports.revit, "dry_run_code", measured)
    monkeypatch.setattr(monitor, "ask", review)
    async with connect(host, accepting([])) as client:
        a, b = entries()
        try:
            first = await call(client, "call", **a, wait=False, derived=["x"], task="first")
            prep = await call(client, "code", **ARGS, expect=LEVELS_UNCHANGED, prepare=True)
            last = await call(client, "call", **b, wait=False, derived=["x"], task="last")
            assert first["accepted"] and prep["accepted"] and last["accepted"]
        finally:
            release.set()
        assert (await collect(client, first))["execution"]["success"]
        assert (await collect(client, prep))["prepared"]
        assert (await collect(client, last))["execution"]["success"]
        assert events == ["first", "verified", ARGS["task"], "dry run", "last", "verified"]


@pytest.mark.parametrize("tool", ["call", "code", "confirm"])
@pytest.mark.parametrize("wait", [True, False])
async def test_numbered_before_worker_starts(monitored, monkeypatch, conversations, tool, wait):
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


@pytest.mark.parametrize("cancel", [False, True])
async def test_confirmation_reserved_before_decline_or_cancellation(monitored, monkeypatch, conversations, cancel):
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
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                async with asyncio.timeout(2):
                    while state.order.waiters:
                        await asyncio.sleep(.01)
            else:
                assert (await call(client, "decline", **ids))["state"] == "answered"
        finally:
            release.set()
        if not cancel:
            assert (await task)["code"] == "declined_while_queued"
        assert state.board.done[-1][1]["code"] == ("turn_interrupted" if cancel else "declined_while_queued")
        assert not state.order.waiters and not state.board.calls and not identities()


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
