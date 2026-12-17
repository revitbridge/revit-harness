"""Measured rollback, background review, and the designer's final decision."""
import asyncio

import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import cli, generalize, monitor, written_code
from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_clients import GRID_CALL
from tests.test_grants_and_review import accepting
from tests.test_late_forms import conversations
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, REJECT, brief, monitored, reply
from tests.test_probe import dry_runs
from tests.test_write_code import call, compiling, publication, ran

pytestmark = pytest.mark.anyio

NAME = "make_sample_wall"
BODY = """// LabelMarker
var level = new FilteredElementCollector(document).OfClass(typeof(Level)).Cast<Level>().First();
var axis = Line.CreateBound(XYZ.Zero, XYZ.BasisX);
return new { ElementId = Wall.Create(document, axis, level.Id, false).Id.Value };"""
EXPECT = [{"category": "OST_Walls", "added": 1}]
CODE = dict(task="Create one sample wall", name=NAME, code=BODY, expect=EXPECT, parameters=[],
            description="Creates one sample wall and returns its id.",
            considered=["create_wall: this uses the first level in the document"])
CALL = dict(tool=NAME, params={}, expect=EXPECT)


@pytest.fixture
def walls(revit, compiling):
    original = revit.handler

    def handler(request):
        code = request.get("params", {}).get("code", "")
        if (request["method"] == "send_code_to_revit" and "GetElementCount" in code
                and 'Enum.Parse(typeof(BuiltInCategory), "OST_Walls")' in code):
            return revit.code_result(request["id"], len(ran(revit)))
        return original(request)

    revit.handler = handler
    return revit


def waiting_monitor(monkeypatch, verdict=APPROVE):
    entered, release = asyncio.Event(), asyncio.Event()

    async def review(operation, data, **options):
        assert operation == "review"
        entered.set()
        await release.wait()
        if verdict is None:
            return None, "timeout"
        if verdict == "fail":
            raise RuntimeError("broken provider")
        return monitor.Review(**verdict), None

    monkeypatch.setattr(monitor, "ask", review)
    return entered, release


@pytest.mark.parametrize("autonomy", [True, False])
async def test_add_only_returns_before_review_then_reuses(monitored, walls, monkeypatch, autonomy):
    host = monitored()
    if not autonomy:
        host.grants.add("*")
    entered, release = waiting_monitor(monkeypatch)
    async with connect(host, None if autonomy else accepting([])) as client:
        if autonomy:
            await unattended(client)
            ids = unattended_card(await call(client, "code", **CODE))
            pending = call(client, "confirm", **ids, **AUTO)
        else:
            pending = call(client, "code", **CODE)
        try:
            done = await asyncio.wait_for(pending, 3)
            assert done["monitor"] == "after" and done["review_state"] == "pending", done
            assert not done.get("monitor_reviewed") and done["execution"]["success"]
            assert len(ran(walls)) == len(dry_runs(walls)) == 1
            dry, = dry_runs(walls)
            assert BODY in dry["code"] and "HarnessCount0" in dry["code"]
            write, probe = Ledger().recent()
            assert probe["action"] == "review_dry_run" and write["monitor"] == "after"
            assert write["review_state"] == "pending"
            assert (await publication(client, done))["saved"]
            await asyncio.wait_for(entered.wait(), 2)
            status = await call(client, "status")
            assert status["monitor"]["after"] == 1 and status["monitor"]["after_rejected"] == 0
            assert status["unattended_report"]["runs"][0]["review_state"] == "pending"
        finally:
            release.set()
        await call(client, "review_tools")
        status = await call(client, "status")
        for row in [status["monitor_reviewed"][0], status["unattended_report"]["runs"][0],
                    *status.get("autonomy_runs", [])]:
            assert row["monitor"] == "after" and row["review_state"] == "approved"
            assert row["monitor_reason"] == APPROVE["reason"]
        final = Ledger().recent()[0]
        assert final["action"] == "after_review" and final["evidence_id"] == write["id"]
        result = await call(client, "call", **CALL)
        assert result["monitor"] == "template_approved" and result["monitor_evidence_id"] == write["id"]
        assert host.granted_runs == (1 if autonomy else 2)


@pytest.mark.parametrize("verdict, state", [(dict(REJECT, reason="r" * 2000), "rejected"),
                                            (None, "unavailable"), ("fail", "failed")])
async def test_after_review_problem_requires_designer_and_blocks_reuse(monitored, walls, monkeypatch, verdict, state):
    host = monitored()
    entered, release = waiting_monitor(monkeypatch, verdict)
    async with connect(host) as client:
        await unattended(client)
        ids = unattended_card(await call(client, "code", **CODE))
        done = await asyncio.wait_for(call(client, "confirm", **ids, **AUTO), 3)
        await asyncio.wait_for(entered.wait(), 2)
        release.set()
        end = await call(client, "review_tools")
        run_id = done["execution"]["evidence_id"]
        assert run_id in end["notice"]
        status = await call(client, "status")
        assert "notice" not in status
        row, = status["ran_before_review"]
        assert row == status["unattended_report"]["ran_before_review"][0] == end["ran_before_review"][0]
        assert row["ids"] == [4242] and row["task"] == CODE["task"] and row["time"]
        assert row["ids_source"] == "result"
        assert row["review_state"] == state and row["evidence_id"] == run_id
        assert all(word in row["next"].lower() for word in ("keep", "undo", "remove", "approval"))
        if state == "rejected":
            assert row["grounds"] == "mismatch" and row["reason"] == "r" * 2000
            assert status["monitor"]["after_rejected"] == 1
        entered, release = waiting_monitor(monkeypatch)
        second = asyncio.create_task(call(client, "call", **CALL))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            assert not second.done() and len(ran(walls)) == 1
        finally:
            release.set()
        assert (await second)["review_first_because"] == "prior_review"
        assert len(dry_runs(walls)) == 1


async def test_fourth_run_waits_for_a_review(monitored, walls, monkeypatch):
    host = monitored()
    host.grants.add("*")
    entered, release = waiting_monitor(monkeypatch)
    async with connect(host, accepting([])) as client:
        try:
            for i in range(3):
                run = call(client, "call", **CALL) if i else call(client, "code", **CODE)
                assert (await asyncio.wait_for(run, 3))["monitor"] == "after"
            entered.clear()
            fourth = asyncio.create_task(call(client, "call", **CALL))
            await asyncio.wait_for(entered.wait(), 3)
            await asyncio.wait([fourth], timeout=.2)
            assert not fourth.done() and len(ran(walls)) == len(dry_runs(walls)) == 3
        finally:
            release.set()
        done = await fourth
        assert done["monitor_reviewed"] and done["review_first_because"] == "three_unfinished"


@pytest.mark.parametrize("reason", ["deleted", "modified", "no_additions", "expect_mismatch", "careful_code",
                                    "review_first", "review_every_call", "dry_run_too_slow", "probe_refused",
                                    "expect_unverified"])
async def test_ineligible_changes_review_first(monitored, walls, model, monkeypatch, reason):
    host = monitored(**({reason: True} if reason in ("review_first", "review_every_call") else {}))
    host.grants.add("*")
    port = host.h.ports.revit
    run = port.dry_run_code

    async def measure(*args):
        data = await run(*args)
        if reason in ("deleted", "modified"):
            data["changes"][reason]["count"] = 1
        elif reason == "no_additions":
            data["changes"]["added"]["count"] = 0
        elif reason == "expect_mismatch":
            data["result"]["After"] = data["result"]["Before"]
        elif reason == "expect_unverified":
            del data["result"]["After"]
        return data

    monkeypatch.setattr(port, "dry_run_code", measure)
    if reason == "dry_run_too_slow":
        for ms in (0, 0, 15000):
            host.trace.rows.append(dict(role="monitor", operation="review", ms=ms, outcome="approve", session_id="past"))
    body = {"careful_code": "// document.Delete(id);\n", "probe_refused": "document.Save();\n"}.get(reason, "") + BODY
    model.turns.append(reply(**REJECT))
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **dict(CODE, code=body))
        assert done.get("code") == "monitor_rejected" and not ran(walls), done
        assert done["review_first_because"] == reason
        assert len(dry_runs(walls)) == int(reason in ("deleted", "modified", "no_additions",
                                                      "expect_mismatch", "expect_unverified", "dry_run_too_slow"))


async def test_unconfirmed_review_rollback_disables_process(monitored, walls, model, monkeypatch):
    host = monitored()
    host.grants.add("*")
    monkeypatch.setattr(generalize, "QUEUE", generalize.Queue())
    run = host.h.ports.revit.dry_run_code

    async def uncertain(*args):
        return {**await run(*args), "rolled_back": False}

    monkeypatch.setattr(host.h.ports.revit, "dry_run_code", uncertain)
    async with connect(host, accepting([])) as client:
        stopped = await call(client, "code", **CODE)
        assert stopped["code"] == "dry_run_not_rolled_back" and not ran(walls)
        assert generalize.QUEUE.halted and not model.requests
        status = await call(client, "status")
        assert status["tool_changes"][-1]["check"] == "dry_run_not_rolled_back"
        assert NAME in status["notice"] and "notice" not in await call(client, "status")
    async with connect(host, accepting([])) as other:
        model.turns.append(reply(**REJECT))
        denied = await call(other, "code", **CODE)
        assert denied["review_first_because"] == "dry_run_not_rolled_back" and len(dry_runs(walls)) == 1


async def test_after_review_schema_has_no_question(monitored, walls, model):
    host = monitored()
    model.turns.append(reply(**APPROVE, notes=["v" * 800]))
    async with connect(host) as client:
        await unattended(client)
        ids = unattended_card(await call(client, "code", **CODE))
        done = await call(client, "confirm", **ids, **AUTO)
        assert done["monitor"] == "after"
        await call(client, "review_tools")
        request, = model.requests
        props = request["tools"][0]["function"]["parameters"]["properties"]
        assert props["verdict"]["enum"] == ["approve", "reject"] and "question" not in props
        assert brief(request)["task"] == CODE["task"]
        status = await call(client, "status")
        assert status["autonomy_runs"][0]["monitor_notes"] == ["v" * 800]
        assert status["monitor"]["approvals"] == 1


async def test_review_tools_marks_never_finished_review(monitored, walls, monkeypatch):
    host = monitored(monitor_budget=.05)
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_to_cancel(*args, **kwargs):
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()
        return monitor.Review(**APPROVE), None

    monkeypatch.setattr(monitor, "ask", slow_to_cancel)
    async with connect(host) as client:
        await unattended(client)
        ids = unattended_card(await call(client, "code", **CODE))
        await asyncio.wait_for(call(client, "confirm", **ids, **AUTO), 3)
        await asyncio.wait_for(entered.wait(), 2)
        try:
            end = await asyncio.wait_for(call(client, "review_tools"), 2)
        finally:
            release.set()
        assert end["ran_before_review"][0]["review_state"] == "unreviewed"
        assert "notice" in end
        again = await call(client, "review_tools")
        assert again["ran_before_review"] == end["ran_before_review"] and "notice" not in again
        assert (await call(client, "status"))["monitor_reviewed"][0]["review_state"] == "unreviewed"


@pytest.mark.parametrize("change_mode", [False, True])
async def test_approval_before_publication_is_bound_to_mode(monitored, walls, monkeypatch, conversations, change_mode):
    host = monitored()
    release = asyncio.Event()
    original = written_code.save

    async def delayed(*args, **kwargs):
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(written_code, "save", delayed)
    entered, finish = waiting_monitor(monkeypatch)
    async with connect(host) as client:
        await unattended(client)
        ids = unattended_card(await call(client, "code", **CODE))
        try:
            done = await call(client, "confirm", **ids, **AUTO)
            await asyncio.wait_for(entered.wait(), 2)
            state = conversations[-1]
            job, = state.after.active
            finish.set()
            await asyncio.wait_for(job.task, 2)
            assert not state.templates
            if change_mode:
                ticket = (await call(client, "status"))["mode_ticket"]
                changed = await call(client, "mode", mode="ask", mode_ticket=ticket, designer_reply="Ask me")
                assert changed["mode"] == "ask"
        finally:
            release.set()
            finish.set()
        assert (await publication(client, done))["saved"]
        if change_mode:
            assert not state.templates
        else:
            assert state.templates[NAME].evidence_id == done["execution"]["evidence_id"]


async def test_kept_tool_still_needs_review_after_rejection(monitored, walls, model):
    host = monitored()
    host.grants.add("*")
    walls.document_changes = True
    model.turns.extend([reply(**REJECT), reply(**APPROVE)])
    async with connect(host, accepting([], {"keep": ["t1"]})) as client:
        done = await call(client, "code", **CODE)
        assert (await publication(client, done))["saved"]
        reviewed = await call(client, "review_tools")
        assert reviewed["kept"] == [NAME] and reviewed["ran_before_review"][0]["ids"] == [4242]
        assert reviewed["ran_before_review"][0]["ids_source"] == "document_changes"
        assert walls.request_counts["get_document_changes"] > 0
        assert host.user_review(NAME) == (None, True)
        later = await call(client, "call", **CALL)
        assert later.get("review_first_because") == "prior_review" and later["monitor_reviewed"], later
        assert len(dry_runs(walls)) == 1


async def test_additive_replacement_and_batch_review_first(monitored, walls, model):
    host = monitored()
    host.grants.add("*")
    model.turns.extend([reply(**APPROVE), reply(**APPROVE), reply(**APPROVE)])
    async with connect(host, accepting([])) as client:
        assert (await publication(client, await call(client, "code", **CODE)))["saved"]
        update = dict(CODE, replaces=NAME, code=BODY.replace("XYZ.BasisX", "XYZ.BasisY"))
        replacement = await call(client, "code", **update)
        assert replacement.get("review_first_because") == "replacement" and replacement["monitor_reviewed"], replacement
        assert (await publication(client, replacement))["saved"]
        batch = await call(client, "call", calls=[CALL, GRID_CALL])
        assert batch.get("review_first_because") == "batch" and batch["monitor_reviewed"], batch
        assert len(dry_runs(walls)) == 1


async def test_add_only_does_not_bypass_previous_failure(monitored, walls, model, conversations):
    host = monitored()
    host.grants.add("*")
    model.turns.extend([reply(**APPROVE), reply(**APPROVE)])
    async with connect(host, accepting([])) as client:
        await publication(client, await call(client, "code", **CODE))
        await conversations[-1].after.wait(2)
        mismatch = await call(client, "call", **dict(CALL, expect=[dict(EXPECT[0], added=2)]))
        assert mismatch["code"] == "expect_mismatch" and mismatch["monitor"] == "template_approved"
        checked = await call(client, "call", **CALL)
        assert checked["review_first_because"] == "previous_failure" and checked["monitor_reviewed"]
        assert brief(model.requests[-1])["previous_failure"] and len(dry_runs(walls)) == 1


async def test_rejected_written_tokens_cannot_be_renamed_to_run_first(monitored, walls, model):
    host = monitored()
    host.grants.add("*")
    model.turns.extend([reply(**REJECT), reply(**APPROVE)])
    async with connect(host, accepting([], {"keep": []})) as client:
        await publication(client, await call(client, "code", **CODE))
        answer = await call(client, "review_tools")
        assert answer["discarded"] == [NAME]
        renamed = dict(CODE, name="make_example_wall", code="// different comment\n" + BODY.replace("axis =", "axis  ="))
        checked = await call(client, "code", **renamed)
        assert checked.get("review_first_because") == "prior_review" and checked["monitor_reviewed"], checked
        assert len(dry_runs(walls)) == 1


async def test_personal_approval_never_measures(monitored, walls, model):
    async with connect(monitored(), accepting([])) as client:
        done = await call(client, "code", **CODE)
        assert done.get("execution", {}).get("success") and "monitor" not in done and "review_first_because" not in done, done
        assert not dry_runs(walls) and not model.requests


def test_review_first_owner_flag():
    assert cli.main(["mcp", "--print-instructions", "--review-first"]) == 0
