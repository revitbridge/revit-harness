"""Monitor concurrency through the in-memory MCP transport and private Revit port."""
import asyncio

import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import cli, monitor
from tests.fake_revit import model_handler
from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_grants_and_review import accepting, identities
from tests.test_late_forms import conversations
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, DERIVED, REJECT, monitored
from tests.test_write_batch import change_snapshot_fingerprint, entries, floors
from tests.test_write_code import ARGS, LEVELS_UNCHANGED, call, compiling, level_counts

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("parallel", [1, 4])
async def test_confirm_reviews_overlap_but_writes_follow_arrival(monitored, monkeypatch, revit, parallel):
    host = monitored(**({"monitor_parallel": 1} if parallel == 1 else {}))
    floors(revit)
    start, end = [], []
    second_done = asyncio.Event()
    loop = asyncio.get_running_loop()

    async def delay(operation, brief, **kwargs):
        assert operation == "review"
        start.append(loop.time())
        index = len(start)
        await asyncio.sleep(.5)
        if parallel > 1 and index == 1:
            await asyncio.wait_for(second_done.wait(), 1)
        end.append((index, loop.time()))
        if index == 2:
            second_done.set()
        return monitor.Review(**APPROVE), None

    monkeypatch.setattr(monitor, "ask", delay)
    async with connect(host) as client:
        await unattended(client)
        cards = [unattended_card(await call(client, "call", **entry)) for entry in entries()]
        results = await asyncio.gather(*(call(client, "confirm", **ids, **AUTO) for ids in cards))
        assert all(r.get("autonomous") for r in results), results
        if parallel == 1:
            assert start[1] >= end[0][1]
        else:
            assert [i for i, _ in end] == [2, 1]
            assert end[-1][1] - start[0] < .9
        assert [r["execution"]["evidence_id"] for r in results] == [row["id"] for row in reversed(Ledger().recent())]
        assert sum("Floor.Create(" in r["params"].get("code", "") for r in revit.requests) == 2


@pytest.mark.usefixtures("individual_entries")
async def test_structured_and_batch_reviews_overlap(monitored, monkeypatch, revit):
    host = monitored()
    host.grants.add("*")
    floors(revit)
    both = asyncio.Event()
    sizes = []

    async def review(operation, brief, **kwargs):
        sizes.append(len(brief.get("entries", [brief])))
        if len(sizes) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 2)
        return monitor.Review(**APPROVE), None

    monkeypatch.setattr(monitor, "ask", review)
    async with connect(host, accepting([])) as client:
        a, b, c = [dict(row, derived=["x"]) for row in entries(3)]
        single, batch = await asyncio.gather(call(client, "call", **a), call(client, "call", calls=[b, c]))
        assert sizes == [1, 2]
        assert single["execution"]["success"] and batch["results"] == [dict(index=1, ids=[4242]), dict(index=2, ids=[4242])]
        assert host.granted_runs == 3


@pytest.mark.parametrize("change", ["decline", "document", "fingerprint", "proposal", "grant"])
async def test_review_rechecks_before_applying_verdict(monitored, revit, monkeypatch, change, conversations):
    host = monitored()
    host.grants.add("*")
    entered, release = asyncio.Event(), asyncio.Event()

    async def review(*args, **kwargs):
        entered.set()
        await release.wait()
        return monitor.Review(**REJECT), None

    monkeypatch.setattr(monitor, "ask", review)
    async with connect(host, accepting([])) as client:
        running = asyncio.create_task(call(client, "call", **DERIVED))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            row, = (await call(client, "status"))["in_flight"]
            sid = row["session_id"]
            if change == "decline":
                declined = await asyncio.wait_for(call(client, "decline", session_id=sid), 1)
                assert declined["state"] == "answered"
            elif change == "document":
                revit.handler = model_handler(document_id="switched")
            elif change == "fingerprint":
                change_snapshot_fingerprint(revit, "title")
            elif change == "proposal":
                host.service.invalidate_proposal_tickets(sid)
            else:
                conversations[-1].conversation_grant = None
        finally:
            release.set()
        result = await running
        expected = {"decline": "declined_while_queued", "grant": "grant_budget"}
        assert result["code"] == expected.get(change, "card_changed")
        assert not identities() and not host.granted_runs
        assert [review.reason for review in conversations[-1].rejections.values()] == [REJECT["reason"]]


async def test_rejections_count_in_arrival_order(monitored, monkeypatch, conversations, level_counts):
    host = monitored(review_first=True)
    host.grants.add("*")
    entered, release = asyncio.Event(), asyncio.Event()

    async def reject(operation, brief, **kwargs):
        if not entered.is_set():
            entered.set()
            await release.wait()
        else:
            release.set()
        return monitor.Review(**REJECT), None

    monkeypatch.setattr(monitor, "ask", reject)
    async with connect(host, accepting([])) as client:
        first = dict(ARGS, expect=LEVELS_UNCHANGED)
        second = dict(first, code=ARGS["code"].replace("{factor}", "({factor} + 1)"))
        results = await asyncio.wait_for(asyncio.gather(
            call(client, "code", **first), call(client, "code", **second)), 4)
        assert [r["code"] for r in results] == ["monitor_rejected"] * 2
        state = conversations[-1]
        identities_seen = [r["card"]["spec"]["save"]["name"] for r in results]
        assert len(set(identities_seen)) == 2 and ARGS["name"] not in state.code_rejections
        assert all(state.code_rejections[key] == 1 for key in identities_seen)
        assert len(state.rejections) == 2 and not identities()


async def test_cancelled_review_releases_its_turn_and_slot(monitored, monkeypatch):
    host = monitored(monitor_parallel=1)
    host.grants.add("*")
    entered, closed = asyncio.Event(), asyncio.Event()

    async def review(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            try:
                await asyncio.sleep(5)
            finally:
                closed.set()
        return monitor.Review(**APPROVE), None

    monkeypatch.setattr(monitor, "ask", review)
    async with connect(host, accepting([])) as client:
        task = asyncio.create_task(call(client, "call", **DERIVED))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(closed.wait(), 2)
        done = await asyncio.wait_for(call(client, "call", **DERIVED), 3)
        assert done["monitor_reviewed"] and len(identities()) == 1


async def test_shared_review_limit_and_plain_grant_order(monitored, monkeypatch, revit):
    host = monitored(monitor_parallel=1)
    host.grants.add("*")
    floors(revit)
    entered, release = asyncio.Event(), asyncio.Event()
    order = []

    async def review(operation, brief, **kwargs):
        order.append(brief["task"])
        entered.set()
        await release.wait()
        return monitor.Review(**REJECT), None

    monkeypatch.setattr(monitor, "ask", review)
    async with connect(host, accepting([])) as client, connect(host, accepting([])) as other:
        a, b, c = entries(3)
        first = asyncio.create_task(call(client, "call", **a, derived=["x"], task="first"))
        await asyncio.wait_for(entered.wait(), 2)
        plain = asyncio.create_task(call(client, "call", **b))
        second = asyncio.create_task(call(other, "call", **c, derived=["x"], task="second"))
        try:
            async with asyncio.timeout(2):
                while not host.monitor_slots.reviews:
                    await asyncio.sleep(.01)
            assert order == ["first"] and not plain.done() and not identities()
        finally:
            release.set()
        assert (await first)["code"] == (await second)["code"] == "monitor_rejected"
        assert (await plain)["granted"] and order == ["first", "second"]


def test_monitor_parallel_range():
    for value in ("0", "9", "1.5"):
        assert cli.main(["mcp", "--print-instructions", "--monitor-parallel", value]) == 2
    for value in ("1", "8"):
        assert cli.main(["mcp", "--print-instructions", "--monitor-parallel", value]) == 0
