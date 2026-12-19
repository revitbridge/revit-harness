"""Regression cases for ordered reviews, background publication and personal decisions."""
import asyncio

import pytest

from revit_harness import generalize, mcp_server, monitor, saving, written_code
from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_evolution import EXTEND
from tests.test_grants_and_review import accepting, identities, seed
from tests.test_late_forms import Delayed, conversations
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, DERIVED, REJECT, REVIEW, brief, monitored, reply
from tests.test_template_review import CALL, NAME, approve_code
from tests.test_write_batch import card_ids, entries, floors
from tests.test_write_code import ARGS, LEVEL_DELETED, LEVELS_UNCHANGED, call, compiling, level_counts, publication

pytestmark = pytest.mark.anyio


async def test_resumed_legacy_form_waits_for_earlier_review(monitored, monkeypatch, revit):
    host = monitored(form_wait=.05)
    floors(revit)
    answer = Delayed({"decision": "once"})
    entered, release = asyncio.Event(), asyncio.Event()

    async def review(*args, **kwargs):
        entered.set()
        await release.wait()
        return monitor.Review(**APPROVE), None

    monkeypatch.setattr(monitor, "ask", review)
    async with connect(host, answer) as client:
        late, first = [dict(row, derived=["x"]) for row in entries()]
        held = await call(client, "call", **late)
        assert held["code"] == "approval_unanswered"
        await answer.deliver(client)
        host.grants.add("*")
        ahead = asyncio.create_task(call(client, "call", **first))
        await asyncio.wait_for(entered.wait(), 3)
        resumed = asyncio.create_task(call(client, "call", **late))
        try:
            await asyncio.wait([resumed], timeout=.3)
            assert not resumed.done() and not identities()
        finally:
            release.set()
        assert (await ahead)["execution"]["success"]
        assert (await resumed)["session_id"] == held["session_id"]
        assert identities() == ["designer:mcp-call", "monitor:mcp-review"]


async def test_one_slot_waits_through_verification(monitored, monkeypatch, revit):
    host = monitored(monitor_parallel=1)
    host.grants.add("*")
    floors(revit)
    events = []
    record = host.service.on_run

    def verified(*args, **kwargs):
        events.append("verified")
        return record(*args, **kwargs)

    async def review(*args, **kwargs):
        events.append("review")
        await asyncio.sleep(.15)
        return monitor.Review(**APPROVE), None

    monkeypatch.setattr(host.service, "on_run", verified)
    monkeypatch.setattr(monitor, "ask", review)
    async with connect(host, accepting([])) as client:
        await asyncio.gather(*(call(client, "call", **row, derived=["x"]) for row in entries()))
        assert events == ["review", "verified"] * 2


@pytest.mark.parametrize("unavailable", [False, True])
@pytest.mark.usefixtures("saving_cards")
async def test_negative_batch_review_revokes_template(monitored, model, level_counts, unavailable):
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        await publication(client, await approve_code(client, model))
        model.turns.extend([reply(bad=True)] * 2 if unavailable else [reply(**REJECT)])
        result = await call(client, "call", calls=[CALL, dict(CALL, derived=["prefix"]), DERIVED])
        assert result["code"] == ("agent_review_required" if unavailable else "monitor_rejected"), result
        model.turns.append(reply(**APPROVE))
        single = await call(client, "call", **CALL)
        if unavailable:  # Task book 29 K6: only a rejection removes the recorded approval of these bytes
            assert single["monitor"] == "tool_approved", single
        else:
            assert single.get("monitor_reviewed"), single


@pytest.mark.parametrize("unavailable", [False, True])
@pytest.mark.usefixtures("saving_cards")
async def test_declined_during_review_revokes_template(monitored, model, level_counts, monkeypatch, unavailable):
    host = monitored()
    host.grants.add("*")
    entered, release = asyncio.Event(), asyncio.Event()

    async def review(*args, **kwargs):
        entered.set()
        await release.wait()
        return (None, "timeout") if unavailable else (monitor.Review(**REJECT), None)

    async with connect(host, accepting([])) as client:
        await publication(client, await approve_code(client, model))
        with monkeypatch.context() as patch:
            patch.setattr(monitor, "ask", review)
            # The rendered body triggers review even with a reusable template.
            entry = dict(CALL, params={"prefix": "delete"}, derived=["prefix"])
            running = asyncio.create_task(call(client, "call", **entry))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                row, = (await call(client, "status"))["in_flight"]
                assert (await call(client, "decline", session_id=row["session_id"]))["state"] == "answered"
            finally:
                release.set()
            assert (await running)["code"] == "declined_while_queued"
        model.turns.append(reply(**APPROVE))
        later = await call(client, "call", **dict(CALL, params={"prefix": "C"}))
        # Task book 29 K6: a rejection removes the recorded approval; unavailability does not.
        assert later.get("monitor") == "tool_approved" if unavailable else later.get("monitor_reviewed"), later


async def test_declined_code_rejection_still_counts(monitored, level_counts, monkeypatch, conversations):
    host = monitored()
    host.grants.add("*")
    entered, release = asyncio.Event(), asyncio.Event()

    async def review(*args, **kwargs):
        entered.set()
        await release.wait()
        return monitor.Review(**REJECT), None

    monkeypatch.setattr(monitor, "ask", review)
    async with connect(host, accepting([])) as client:
        running = asyncio.create_task(call(client, "code", **ARGS, expect=LEVELS_UNCHANGED))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            row, = (await call(client, "status"))["in_flight"]
            await call(client, "decline", session_id=row["session_id"])
        finally:
            release.set()
        assert (await running)["code"] == "declined_while_queued"
        state = conversations[-1]
        assert state.code_rejections[row["tool"]] == 1 and row["tool"].startswith("run_once_")
        assert len(state.code_rejections) == 2
        assert len(state.rejections) == 1


@pytest.mark.usefixtures("saving_cards")
async def test_final_question_rejection_revokes_and_counts(monitored, model, level_counts, monkeypatch, conversations):
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        await publication(client, await approve_code(client, model))
        state = conversations[-1]

        async def review(*args, **kwargs):
            # The question limit is reached before the host applies the returned question.
            state.questions.extend([state.executed_cards] * 5)
            return monitor.Review(**dict(REJECT, verdict="ask", question="Which offset is intended?")), None

        monkeypatch.setattr(monitor, "ask", review)
        denied = await call(client, "code", **EXTEND)
        assert denied["code"] == "monitor_rejected"
        assert NAME not in state.templates and not state.after.stop_reason(host)
        assert state.code_rejections[NAME] == 1 and len(state.code_rejections) == 2
        assert [r.verdict for r in state.rejections.values()] == ["reject"]
        assert state.after.blocked == set(state.code_rejections)


@pytest.mark.usefixtures("saving_cards")
async def test_cancelled_batch_review_revokes_and_blocks_without_rejection(
        monitored, model, level_counts, monkeypatch, conversations):
    host = monitored()
    host.grants.add("*")
    entered = asyncio.Event()

    async def review(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    async with connect(host, accepting([])) as client:
        await publication(client, await approve_code(client, model))
        state = conversations[-1]
        with monkeypatch.context() as patch:
            patch.setattr(monitor, "ask", review)
            task = asyncio.create_task(call(client, "call", calls=[CALL, DERIVED]))
            await asyncio.wait_for(entered.wait(), 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            async with asyncio.timeout(3):
                while state.order.waiters:
                    await asyncio.sleep(.01)
        assert NAME not in state.templates and NAME in state.after.blocked
        assert not state.after.stop_reason(host) and not state.rejections and not state.code_rejections
        # Task book 29 K6: a cancelled review says nothing about the recorded approval of these bytes.
        assert (await call(client, "call", **CALL))["monitor"] == "tool_approved"


@pytest.mark.usefixtures("saving_cards")
async def test_failed_replacement_only_fails_waiters(monitored, model, level_counts, monkeypatch):
    host = monitored()
    host.grants.add("*")
    release = asyncio.Event()

    async def fail(*args, **kwargs):
        await release.wait()
        return dict(saved=False, error="Replacement failed", name=NAME)

    async with connect(host, accepting([])) as client:
        await publication(client, await approve_code(client, model))
        monkeypatch.setattr(written_code, "save", fail)
        model.turns.append(reply(**APPROVE))
        replaced = await call(client, "code", **EXTEND)
        waiting = asyncio.create_task(call(client, "call", **CALL))
        await asyncio.sleep(.1)
        release.set()
        assert not (await publication(client, replaced))["saved"]
        assert (await waiting)["code"] == "save_failed"
        assert (await call(client, "call", **CALL))["execution"]["success"]


@pytest.mark.usefixtures("saving_cards")
async def test_code_waits_for_save_without_write_lock(monitored, level_counts, monkeypatch, conversations):
    host = monitored()
    release, waiting = asyncio.Event(), asyncio.Event()
    save = written_code.save
    require = host.saves.require

    async def slow(*args, **kwargs):
        await release.wait()
        return await save(*args, **kwargs)

    async def observed(*args, **kwargs):
        waiting.set()
        return await require(*args, **kwargs)

    monkeypatch.setattr(written_code, "save", slow)
    monkeypatch.setattr(host.saves, "require", observed)
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        replacement = asyncio.create_task(call(client, "code", **EXTEND))
        try:
            await asyncio.wait_for(waiting.wait(), 2)
            assert not conversations[-1].write_lock.locked()
        finally:
            release.set()
        assert (await replacement)["execution"]["success"]


@pytest.mark.parametrize("verdict", ["approve", "reject", "unavailable"])
@pytest.mark.usefixtures("saving_cards")
async def test_queued_review_reloads_failure_history(monitored, model, level_counts, monkeypatch, verdict):
    host = monitored(review_every_call=True)
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        await publication(client, await approve_code(client, model))
        briefs = []
        started, both = asyncio.Event(), asyncio.Event()

        async def review(operation, data, **kwargs):
            briefs.append(data)
            started.set()
            if len(briefs) == 2:
                both.set()
                if verdict == "reject":
                    return monitor.Review(**REJECT), None
                if verdict == "unavailable":
                    return None, "timeout"
            await asyncio.wait_for(both.wait(), 3)
            return monitor.Review(**APPROVE), None

        monkeypatch.setattr(monitor, "ask", review)
        first = asyncio.create_task(call(client, "call", **dict(CALL, expect=LEVEL_DELETED, derived=["prefix"])))
        await asyncio.wait_for(started.wait(), 3)
        failure, done = await asyncio.gather(first, call(client, "call", **CALL, derived=["prefix"]))
        assert failure["code"] == "expect_mismatch"
        if verdict == "approve":
            assert done["execution"]["success"]
            assert len(briefs) == 3 and briefs[-1]["previous_failure"] == done["previous_failure"]
        else:
            assert done["code"] == ("monitor_rejected" if verdict == "reject" else "agent_review_required")
            assert len(briefs) == 2


async def test_shutdown_finishes_saves_before_closing_rewrites(monkeypatch):
    events = []

    async def saves(state):
        assert state.closing
        await asyncio.sleep(0)
        events.append("saves stopped")

    async def rewrites(state):
        events.append("rewrites stopped")

    monkeypatch.setattr(saving, "shutdown", saves)
    monkeypatch.setattr(generalize, "shutdown", rewrites)
    async with mcp_server.approval_conversation(None):
        assert not events
    assert events == ["saves stopped", "rewrites stopped"]


async def test_late_save_cannot_start_rewrite_after_shutdown(monitored, monkeypatch):
    host = monitored()
    async with mcp_server.approval_conversation(None) as state:
        work = generalize.Request(host, state, None)
    called = []
    def claim(job):
        called.append(job)
        return False
    monkeypatch.setattr(generalize.disk, "claim", claim)
    assert not await work.queue(object())
    assert not called


@pytest.mark.usefixtures("saving_cards")
async def test_review_waits_for_save_and_keeps_ticket_on_refusal(monitored, compiling, monkeypatch):
    host = monitored()
    seed(host, "existing_tool")
    release = asyncio.Event()

    async def fail(*args, **kwargs):
        await release.wait()
        return dict(saved=False, error="Failure", name=NAME)

    monkeypatch.setattr(written_code, "save", fail)
    async with connect(host) as client:
        ticket = (await call(client, "review_tools"))["review_ticket"]
        card = await call(client, "code", **ARGS)
        await call(client, "confirm", **card_ids(card), designer_reply="once")
        args = dict(review_ticket=ticket, designer_reply="Keep it", keep=["existing_tool"])
        pending = asyncio.create_task(call(client, "review_tools", **dict(args, keep=["unknown"])))
        try:
            await asyncio.wait([pending], timeout=.1)
            assert not pending.done()
        finally:
            release.set()
        assert (await pending)["code"] == "unknown_tools"
        assert (await call(client, "review_tools", **args))["kept"] == ["existing_tool"]


async def test_cancelled_retry_is_charged(monitored, monkeypatch):
    host = monitored()
    started = asyncio.Event()
    async def review(*args, **kwargs):
        if proposal.autonomy_retry:
            started.set()
            await asyncio.Event().wait()
        return None, "timeout"

    monkeypatch.setattr(monitor, "ask", review)
    async with connect(host) as client:
        await unattended(client)
        ids = unattended_card(await call(client, "call", **DERIVED))
        proposal = host.service.pending_proposal(ids["session_id"])
        assert (await call(client, "confirm", **ids, **AUTO))["code"] == "monitor_unavailable"
        task = asyncio.create_task(call(client, "confirm", **ids, **AUTO))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert proposal.autonomy_retry.remaining == 1


@pytest.mark.parametrize("personal", [False, True])
@pytest.mark.usefixtures("saving_cards")
async def test_only_monitor_creates_template_evidence(monitored, model, level_counts, personal):
    host = monitored()
    async with connect(host, accepting([])) as client:
        if not personal:
            host.grants.add("*")
            model.turns.extend([reply(bad=True)] * 2)
        done = await call(client, "code", **ARGS, expect=LEVELS_UNCHANGED)
        if not personal:
            done = await call(client, "confirm", **card_ids(done), **REVIEW)
            assert done["agent_reviewed"]
        await publication(client, done)
        host.grants.add("*")
        model.turns.append(reply(**APPROVE))
        assert (await call(client, "call", **CALL))["monitor_reviewed"]


@pytest.mark.usefixtures("saving_cards")
async def test_replaces_needs_its_own_review(monitored, model, level_counts):
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        await publication(client, await approve_code(client, model))
        model.turns.append(reply(**APPROVE))
        done = await call(client, "code", **EXTEND)
        assert done["monitor_reviewed"] and len(model.requests) == 2
        assert (await publication(client, done))["changed_from"] == "1.0.0"


@pytest.mark.usefixtures("saving_cards")
async def test_long_relation_explanation_allows_new_tool(monitored, model, level_counts):
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        await publication(client, await approve_code(client, model))
        other = dict(EXTEND, name="other_counter", task=ARGS["task"])
        del other["replaces"]
        model.turns.extend([reply(relation="new", tool=None, why="x" * 3000), reply(**APPROVE)])
        done = await call(client, "code", **other)
        assert brief(model.requests[1])["operation"] == "relation"
        assert done.get("monitor_reviewed") and (await publication(client, done))["saved"]
