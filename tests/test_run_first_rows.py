"""A new row function runs first in unattended mode and is saved once the monitor approves it."""
import asyncio

import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import after_review, monitor
from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_element_rows import LEVEL, Rows
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, REJECT, monitored
from tests.test_probe import dry_runs
from tests.test_write_code import call, compiling

pytestmark = pytest.mark.anyio
NAME = LEVEL["name"]
STOREY = dict(tool=NAME, rows=[dict(height=2000)])


@pytest.fixture
def levels(revit):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    return doc


@pytest.fixture
def reviews(monkeypatch):
    """Each review waits for ``release``; ``verdicts`` answers them in order, then approves."""
    class Reviews(list):
        release, verdicts = asyncio.Event(), []

    seen = Reviews()

    async def ask(operation, data, **options):
        assert operation == "review"
        seen.append((data, options.get("kind")))
        await seen.release.wait()
        return monitor.Review(**(seen.verdicts.pop(0) if seen.verdicts else APPROVE)), None

    monkeypatch.setattr(monitor, "ask", ask)
    return seen


async def first(client, **changes):
    await unattended(client)
    card = await call(client, "code", **{**LEVEL, **changes})
    return await asyncio.wait_for(call(client, "confirm", **unattended_card(card), **AUTO), 3)


def saved(host):
    return host.h.ports.revit.store.path_of(NAME)


async def test_runs_then_saves_after_approval(monitored, revit, levels, reviews):
    host = monitored()
    async with connect(host) as client:
        done = await first(client)
        assert (done["state"], done["monitor"], done["review_state"], done["tool"]) == ("done", "after", "pending", NAME), done
        assert len(levels.writes) == len(dry_runs(revit)) == 1 and not saved(host)
        # The next storeys use the function by name, or its unchanged code, without waiting either.
        listed, = (await call(client, "tools", names=[NAME]))["tools"]
        assert listed["state"] == "saving" and listed["parameters"][0]["name"] == "height"
        for tool, args in (("call", STOREY), ("code", dict(LEVEL, rows=[dict(height=3000)]))):
            again = await asyncio.wait_for(call(client, tool, **args), 3)
            assert again["state"] == "done" and again["review_state"] == "pending", again
        assert len(levels.writes) == 3 and not saved(host)
        reviews.release.set()
        await call(client, "review_tools")
        # The later runs share the review of the first: it is the same function.
        assert [kind for _, kind in reviews] == ["after_review"] and saved(host)
        later = await call(client, "call", **dict(STOREY, rows=[dict(height=4000)]))
        assert later["state"] == "done" and later["monitor"] == "tool_approved", later
        assert later["monitor_evidence_id"] == done["evidence_id"]
        assert len(reviews) == 1
        tool, = (await call(client, "tools", names=[NAME]))["tools"]
        assert tool["pending_review"] and tool.get("state") != "saving"
        status = await call(client, "status")
        rows = [r for r in Ledger().recent() if r["action"] == "after_review"]
        assert len(rows) == 3 and all(r["success"] for r in rows)
        assert status["run_first"]["after"] == 3 and not status["run_first"]["review_first_because"]


async def test_rejection_keeps_rows_and_never_saves(monitored, revit, levels, reviews):
    reviews.verdicts[:] = [REJECT, REJECT]
    reviews.release.set()
    host = monitored()
    async with connect(host) as client:
        done = await first(client)
        assert done["state"] == "done" and done["review_state"] == "pending", done
        end = await call(client, "review_tools")
        problem, = end["ran_before_review"]
        assert problem["review_state"] == "rejected" and problem["ids"] == done["ids"]
        assert "was not saved" in problem["next"] and "Keep the change" in problem["next"]
        assert not saved(host) and set(done["ids"]) <= levels.current.keys()
        unknown = await call(client, "call", **STOREY)
        assert unknown["state"] == "error" and "Unknown tool" in unknown["text"], unknown
        denied = await call(client, "code", **dict(LEVEL, rows=[dict(height=3000)]))
        assert denied["code"] == "monitor_rejected" and denied["review_first_because"] == "prior_review", denied
        assert len(levels.writes) == 1 and [kind for _, kind in reviews] == ["after_review", None]


@pytest.mark.parametrize("kind", ["failed", "unverified"])
async def test_a_run_without_a_usable_function(monitored, revit, levels, reviews, kind):
    """A table that changed nothing is not reviewed. One that changed the model is, but is not saved."""
    reviews.release.set()
    if kind == "failed":
        levels.fail = {0: "exception"}
    else:
        levels.missing = 1
    host = monitored()
    async with connect(host) as client:
        done = await first(client)
        if kind == "unverified":
            levels.edit(modified=[levels.current[41]])
            done = await call(client, "code", **dict(LEVEL, rows=[dict(height=2000)]))
        assert done["state"] == ("partial" if kind == "failed" else "check") and "tool" not in done, done
        end = await call(client, "review_tools")
        assert not saved(host) and not end.get("ran_before_review")
        assert len(reviews) == (kind == "unverified"), reviews
        if kind == "failed":
            assert done["review_state"] == "not_reviewed" and done["failed"][0]["error"] == "bad row"
            levels.fail = {}
            fixed = await call(client, "code", **dict(LEVEL, code="return Level.Create(document, height / 304.80);"))
            assert fixed["state"] == "done" and fixed["review_state"] == "pending", fixed
        assert host.run_differs is False


@pytest.mark.parametrize("known", [False, True])
async def test_only_internal_deletions_run_first(monitored, revit, levels, reviews, known):
    reviews.release.set()
    gone = [77, "OST_Walls", "East wall", "C:0,5000,0/3200,5000,0@7"]
    if known:
        levels.baseline = [*levels.baseline, gone]
        levels.current[77] = gone
    levels.edit(deleted=[77])
    async with connect(monitored()) as client:
        done = await first(client)
        assert done["state"] == ("check" if known else "done"), done
        assert done.get("review_first_because") == ("deleted" if known else None), done
        assert [kind for _, kind in reviews][:1] == [None] if known else done["monitor"] == "after"


async def test_changed_code_and_callers_wait_for_the_first_review(monitored, levels, reviews):
    host = monitored()
    async with connect(host) as client:
        await first(client)
        wrapper = dict(LEVEL, name="make_named_storey", code="return MakeStorey(height);", rows=[dict(height=5000)])
        waiting = asyncio.create_task(call(client, "code", **wrapper))
        await asyncio.sleep(0.2)
        assert not waiting.done() and len(levels.writes) == 1
        reviews.release.set()
        result = await waiting
        assert result["state"] == "done" and saved(host), result
        changed = await call(client, "code", **dict(LEVEL, code="return Level.Create(document, height);"))
        assert "already has these parameters" in changed["text"], changed


@pytest.mark.parametrize("change,reason", [
    (dict(builtin=True), "installed_tool"), (dict(publish=False), "installed_tool"), (dict(calls=[{}]), "batch"),
    (dict(derived=["x"]), "derived_values"), (dict(programs=[1, 2]), "several_programs"), ({}, None)])
def test_tables_reviewed_first(change, reason):
    plan = dict(builtin=False, publish=True, calls=[], derived=[], programs=[1])
    assert after_review.table_reason(plan | change) == reason
