"""Only rollback-confirmed, monitor-approved preparations may publish."""
import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import generalize
from tests.test_run_first import CALL, CODE, NAME, begin_autonomy, walls
from tests.test_async_calls import collect
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, REJECT, brief, monitored, reply
from tests.test_monitor_questions import ASK, QUESTION
from tests.test_probe import dry_runs
from tests.test_write_code import call, compiling, ran

pytestmark = pytest.mark.anyio


async def test_prepare_publishes_without_write_and_reuses_only_with_proof(monitored, model, walls, monkeypatch):
    host = monitored()
    async with connect(host) as client:
        await begin_autonomy(client, monkeypatch)
        model.turns.append(reply(**APPROVE))
        job = await call(client, "code", **CODE, prepare=True)
        assert job["accepted"]
        saved = await collect(client, job)
        assert saved.get("prepared") and saved["rolled_back"], saved
        assert not ran(walls) and len(dry_runs(walls)) == 1
        assert Ledger().recent()[0]["action"] == "prepare_dry_run"
        assert saved["evidence_id"] == Ledger().recent()[0]["id"]
        assert brief(model.requests[0])["task"] == CODE["task"]
        status = await call(client, "status", report="full")
        row, = (await call(client, "state"))["tools"]
        assert row == dict(name=NAME, state="ready", review="approved", params=[], runs=0)
        for result in (status["unattended_report"], await call(client, "review_tools")):
            assert result["tools_to_review"][0]["usage"] == "prepared, never run"
        result = await call(client, "call", **CALL)
        assert result["execution"]["success"] and len(ran(walls)) == 1
        assert result["monitor"] == "tool_approved" and result["monitor_evidence_id"] == saved["evidence_id"]
        assert "prepared, never run" not in str(await call(client, "review_tools"))
        assert (await call(client, "status"))["tools_to_review"][0]["saved_in_this_document"] is True


async def test_preparation_denial_or_missing_rollback_never_publishes(monitored, model, walls, monkeypatch):
    reject = True
    host = monitored()
    host.grants.add("*")
    monkeypatch.setattr(generalize, "QUEUE", generalize.Queue())
    run = host.h.ports.revit.dry_run_code

    async def uncertain(*args):
        return {**await run(*args), "rolled_back": False}

    monkeypatch.setattr(host.h.ports.revit, "dry_run_code", uncertain)
    model.turns.append(reply(**(REJECT if reject else APPROVE)))
    async with connect(host, accepting([])) as client:
        failure = await collect(client, await call(client, "code", **CODE, prepare=True))
        assert failure["code"] == ("monitor_rejected" if reject else "dry_run_not_rolled_back"), failure
        assert not host.h.ports.revit.store.path_of(NAME) and not ran(walls)
        assert not host.h.ports.revit.new_tools.pending()
        row, = (await call(client, "state"))["tools"]
        assert row["state"] == ("rejected" if reject else "failed")
        assert failure["reason"] == REJECT["reason"] and not dry_runs(walls)
    # A question that stays open on code that may delete prepares nothing either. There is no card to decline.
    model.turns.extend([reply(**ASK)] * 6)
    host.grants.clear()
    risky = dict(CODE, name="risky_walls", code="// removes nothing\n" + CODE["code"])
    async with connect(host) as client:
        await begin_autonomy(client, monkeypatch)
        for code in ["monitor_question"] * 5 + ["autonomy_unavailable"]:
            failure = await collect(client, await call(client, "code", **risky, prepare=True))
            assert failure["code"] == code, failure
        assert failure["monitor_question"] == QUESTION and failure["next"].startswith("Nothing was prepared")
        assert "harness_decline" not in failure["next"] and "final report" in failure["next"] and not ran(walls)
