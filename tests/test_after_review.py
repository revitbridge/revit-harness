"""Measured rollback, background review, and the designer's final decision."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import after_review, cli, generalize, monitor, saving, written_code
from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_clients import GRID_CALL
from tests.test_grants_and_review import accepting
from tests.test_late_forms import conversations
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, DERIVED, REJECT, brief, monitored, reply
from tests.test_probe import dry_runs
from tests.test_write_batch import entries, floors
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
    revit.document_changes = True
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
        if operation == "relation":
            return monitor.Relation(relation="new", tool=None, why="This tool uses a different setup."), None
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


async def begin_autonomy(client, monkeypatch):
    await unattended(client)
    ids = unattended_card(await call(client, "call", **GRID_CALL))
    with monkeypatch.context() as patch:
        _, release = waiting_monitor(patch)
        release.set()
        assert (await call(client, "confirm", **ids, **AUTO))["monitor_reviewed"]


@pytest.mark.parametrize("renewal", [False, True])
async def test_first_run_once_and_renewal_can_run_before_review(monitored, model, walls, monkeypatch, renewal):
    host = monitored()
    async with connect(host) as client:
        if renewal:
            await begin_autonomy(client, monkeypatch)
            host.granted_runs = host.service.grant_budget.limit
        else:
            await unattended(client)
        ids = unattended_card(await call(client, "code", **CODE))
        model.turns.append(reply(**REJECT))
        done = await call(client, "confirm", **ids, **AUTO)
        assert done.get("monitor") == "after" and len(ran(walls)) == 1, done
        assert (await call(client, "review_tools"))["ran_before_review"][0]["review_state"] == "rejected"
        assert len(dry_runs(walls)) == 1 and brief(model.requests[-1])["task"] == CODE["task"]


@pytest.mark.usefixtures("saving_cards")
async def test_derived_additive_call_waits_for_approval(monitored, model, walls):
    host = monitored()
    parameter = dict(name="length", type="int", default=1, description="Wall length in feet")
    code = dict(CODE, parameters=[parameter], code=BODY.replace("XYZ.BasisX", "XYZ.BasisX * {length}"))
    async with connect(host, accepting([])) as client:
        assert (await publication(client, await call(client, "code", **code)))["saved"]
        host.grants.add("*")
        model.turns.append(reply(**REJECT))
        denied = await call(client, "call", **dict(CALL, params={"length": 2}, derived=["length"]))
        assert denied.get("code") == "monitor_rejected" and len(ran(walls)) == 1, denied
        assert denied["review_first_because"] == "derived_values" and "derived_unreviewed" not in denied
        assert not dry_runs(walls)


@pytest.mark.parametrize("autonomy", [True, False])
@pytest.mark.usefixtures("saving_cards")
async def test_add_only_returns_before_review_then_reuses(monitored, walls, monkeypatch, autonomy):
    host = monitored()
    if not autonomy:
        host.grants.add("*")
    entered, release = waiting_monitor(monkeypatch)
    async with connect(host, None if autonomy else accepting([])) as client:
        if autonomy:
            await begin_autonomy(client, monkeypatch)
        try:
            done = await asyncio.wait_for(call(client, "code", **CODE), 3)
            assert done["monitor"] == "after" and done["review_state"] == "pending", done
            assert not done.get("monitor_reviewed") and done["execution"]["success"]
            assert len(ran(walls)) == len(dry_runs(walls)) == 1
            dry, = dry_runs(walls)
            assert BODY in dry["code"] and "HarnessCount0" in dry["code"]
            write, probe = Ledger().recent()[:2]
            assert probe["action"] == "review_dry_run" and write["monitor"] == "after"
            assert write["review_state"] == "pending"
            assert (await publication(client, done))["saved"]
            await asyncio.wait_for(entered.wait(), 2)
            status = await call(client, "status")
            assert status["monitor"]["after"] == 1 and status["monitor"]["after_rejected"] == 0
            assert status["run_first"]["enabled"] and "disabled_because" not in status["run_first"]
            assert status["run_first"]["after"] == 1
            assert status["run_first"]["review_first_because"] == ({"fresh": 1} if autonomy else {})
            assert status["unattended_report"]["runs"][-1]["review_state"] == "pending"
        finally:
            release.set()
        await call(client, "review_tools")
        status = await call(client, "status")
        for row in [status["monitor_reviewed"][-1], status["unattended_report"]["runs"][-1],
                    *status.get("autonomy_runs", [])[-1:]]:
            assert row["monitor"] == "after" and row["review_state"] == "approved"
            assert row["build"] == status["build"]["label"]
            assert row["monitor_reason"] == APPROVE["reason"]
        final = Ledger().recent()[0]
        assert final["action"] == "after_review" and final["evidence_id"] == write["id"]
        assert final["build"] == write["build"] == status["build"]["label"]
        result = await call(client, "call", **CALL)
        # Task book 29 K6: the after-review approval is recorded for these exact bytes.
        assert result["monitor"] == "tool_approved" and result["monitor_evidence_id"] == write["id"]
        assert host.granted_runs == (1 if autonomy else 2)  # no grant run under autonomy, as for built-ins


@pytest.mark.parametrize("verdict, state", [(dict(REJECT, reason="r" * 2000), "rejected"),
                                            (None, "unavailable"), ("fail", "failed")])
@pytest.mark.usefixtures("saving_cards")
async def test_after_review_problem_requires_designer_and_blocks_reuse(monitored, walls, monkeypatch, verdict, state):
    host = monitored()
    diagnostics = []
    monkeypatch.setattr(host.output, "diagnostic", diagnostics.append)
    entered, release = waiting_monitor(monkeypatch, verdict)
    async with connect(host) as client:
        await begin_autonomy(client, monkeypatch)
        done = await asyncio.wait_for(call(client, "code", **CODE), 3)
        await asyncio.wait_for(entered.wait(), 2)
        release.set()
        end = await call(client, "review_tools")
        run_id = done["execution"]["evidence_id"]
        ground = {"rejected": "mismatch", "unavailable": "timeout", "failed": "failed"}[state]
        assert any(NAME in line and run_id in line and ground in line for line in diagnostics)
        assert run_id in end["notice"]
        status = await call(client, "status")
        assert "notice" not in status
        row, = status["ran_before_review"]
        assert row == status["unattended_report"]["ran_before_review"][0] == end["ran_before_review"][0]
        assert row["build"] == status["build"]["label"]
        assert row["ids"] == [4242] and row["task"] == CODE["task"] and row["time"]
        assert row["ids_source"] == "document_changes"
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


@pytest.mark.usefixtures("saving_cards")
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
async def test_ineligible_changes_review_first(monitored, walls, model, monkeypatch, reason, conversations):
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
    body = {"careful_code": "// document.Delete(id);\n", "probe_refused": "document.Save();\n"}.get(reason, "") + BODY
    model.turns.append(reply(**REJECT))
    async with connect(host, accepting([])) as client:
        if reason == "dry_run_too_slow":
            conversations[-1].after.review_ms.extend([0, 0, 15000])
        done = await call(client, "code", **dict(CODE, code=body))
        if reason == "modified":
            assert done.get("monitor") == "after" and len(ran(walls)) == len(dry_runs(walls)) == 1
            assert (await call(client, "status"))["run_first"]["disabled_because"] == after_review.DIFFERS
            return
        assert done.get("code") == "monitor_rejected" and not ran(walls), done
        assert done["review_first_because"] == reason
        assert len(dry_runs(walls)) == int(reason in ("review_first", "review_every_call", "deleted", "modified", "no_additions",
                                                      "expect_mismatch", "expect_unverified", "dry_run_too_slow"))


@pytest.mark.parametrize("source", ["other_connection", "generalize", "parameterize"])
async def test_card_threshold_excludes_other_requests(monitored, model, walls, source):
    host = monitored()
    host.grants.add("*")
    host.h.ports = replace(host.h.ports, clock=SimpleNamespace(monotonic=lambda: 100.0))
    model.turns.extend([reply(**APPROVE)] * 4)
    async with connect(host, accepting([])) as client:
        if source == "other_connection":
            async with connect(host, accepting([])) as other:
                for _ in range(3):
                    assert (await call(other, "call", **DERIVED))["monitor_reviewed"]
        else:
            async with host.h.bound():
                for _ in range(3):
                    if source == "generalize":
                        answer, _ = await monitor.ask("review", {"task": "Review rewrite."}, kind="generalize")
                    else:
                        model.turns.insert(0, reply(parameters=[], leave=[]))
                        answer, _ = await monitor.ask("parameterize", {"task": "Choose inputs."})
                    assert answer
        done = await call(client, "code", **CODE)
        assert done.get("monitor") == "after", done
        await call(client, "review_tools")
        assert (await call(client, "status"))["monitor"]["calls"] == 4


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
        assert status["run_first"]["disabled_because"] == "dry_run_not_rolled_back"
        assert "run_once_" in status["notice"] and "notice" not in await call(client, "status")
    async with connect(host, accepting([])) as other:
        model.turns.append(reply(**REJECT))
        denied = await call(other, "code", **CODE)
        assert denied["review_first_because"] == "dry_run_not_rolled_back" and len(dry_runs(walls)) == 1


async def test_after_review_schema_has_no_question(monitored, walls, model, monkeypatch):
    host = monitored()
    model.turns.append(reply(**APPROVE, notes=["v" * 800]))
    async with connect(host) as client:
        await begin_autonomy(client, monkeypatch)
        done = await call(client, "code", **CODE)
        assert done["monitor"] == "after"
        await call(client, "review_tools")
        request, = model.requests
        props = request["tools"][0]["function"]["parameters"]["properties"]
        assert props["verdict"]["enum"] == ["approve", "reject"] and "question" not in props
        assert brief(request)["task"] == CODE["task"]
        status = await call(client, "status")
        run = status["autonomy_runs"][-1]
        assert run["monitor_notes"] == ["v" * 160 + "..."] and run["cut"] is True
        assert status["monitor"]["approvals"] == 1
        full = await call(client, "status", report="full")
        assert full["autonomy_runs"][-1]["monitor_notes"] == ["v" * 800]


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
        await begin_autonomy(client, monkeypatch)
        await asyncio.wait_for(call(client, "code", **CODE), 3)
        await asyncio.wait_for(entered.wait(), 2)
        try:
            end = await asyncio.wait_for(call(client, "review_tools"), 2)
        finally:
            release.set()
        assert end["ran_before_review"][0]["review_state"] == "unreviewed"
        assert "notice" in end
        again = await call(client, "review_tools")
        assert again["ran_before_review"] == end["ran_before_review"] and "notice" not in again
        assert (await call(client, "status"))["monitor_reviewed"][-1]["review_state"] == "unreviewed"


@pytest.mark.parametrize("change_mode", [False, True])
@pytest.mark.usefixtures("saving_cards")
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
        await begin_autonomy(client, monkeypatch)
        try:
            done = await call(client, "code", **CODE)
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


@pytest.mark.usefixtures("saving_cards")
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


@pytest.mark.usefixtures("saving_cards")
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
        assert len(dry_runs(walls)) == 2  # Qualification, then replacement size check.


@pytest.mark.usefixtures("saving_cards")
async def test_add_only_does_not_bypass_previous_failure(monitored, walls, model, conversations):
    host = monitored()
    host.grants.add("*")
    model.turns.extend([reply(**APPROVE), reply(**APPROVE)])
    async with connect(host, accepting([])) as client:
        await publication(client, await call(client, "code", **CODE))
        await conversations[-1].after.wait(2)
        mismatch = await call(client, "call", **dict(CALL, expect=[dict(EXPECT[0], added=2)]))
        assert mismatch["code"] == "expect_mismatch" and mismatch["monitor"] == "tool_approved"
        checked = await call(client, "call", **CALL)
        assert checked["review_first_because"] == "previous_failure" and checked["monitor_reviewed"]
        assert brief(model.requests[-1])["previous_failure"] and len(dry_runs(walls)) == 1


@pytest.mark.usefixtures("saving_cards")
@pytest.mark.parametrize("same_name", [False, True])
async def test_rejected_written_tokens_cannot_be_renamed_to_run_first(monitored, walls, model, same_name):
    host = monitored()
    host.grants.add("*")
    model.turns.extend([reply(**REJECT), reply(**APPROVE)])
    async with connect(host, accepting([], {"keep": []})) as client:
        await publication(client, await call(client, "code", **CODE))
        answer = await call(client, "review_tools")
        assert answer["discarded"] == [NAME]
        renamed = dict(CODE, name="make_example_wall", code="// different comment\n" + BODY.replace("axis =", "axis  ="))
        if same_name:
            renamed = dict(CODE, code=BODY.replace("BasisX", "BasisY"))
        checked = await asyncio.wait_for(call(client, "code", **renamed), 4)
        assert checked.get("review_first_because") == "prior_review" and checked["monitor_reviewed"], checked
        assert len(dry_runs(walls)) == 1


async def test_unattended_review_first_executes_once_without_a_size_probe(monitored, walls, model):
    model.turns.append(reply(**APPROVE))
    async with connect(monitored(review_first=True)) as client:
        await unattended(client)
        card = await call(client, "code", **CODE)
        done = await call(client, "confirm", **unattended_card(card), **AUTO)
        assert done.get("monitor_reviewed") and done["execution"]["success"], done
        assert len(ran(walls)) == 1 and not dry_runs(walls)
        assert "HarnessRowLimit" in ran(walls)[0]["params"]["code"]


async def test_personal_approval_checks_size_without_review(monitored, walls, model):
    async with connect(monitored(), accepting([])) as client:
        done = await call(client, "code", **CODE)
        assert done.get("execution", {}).get("success") and "monitor" not in done and "review_first_because" not in done, done
        assert len(dry_runs(walls)) == 1 and not model.requests
        assert Ledger().recent()[1]["action"] == "rows_dry_run"


def test_review_first_owner_flag():
    assert cli.main(["mcp", "--print-instructions", "--review-first"]) == 0


@pytest.mark.usefixtures("saving_cards")
async def test_renamed_written_code_keeps_failed_check(monitored, walls, model):
    host = monitored()
    async with connect(host, accepting([])) as client:
        failed = await call(client, "code", **dict(CODE, expect=[dict(EXPECT[0], added=2)]))
        assert failed["code"] == "expect_mismatch"
        host.grants.add("*")
        model.turns.append(reply(**APPROVE))
        renamed = dict(CODE, name="make_example_wall", code="// renamed\n" + BODY.replace("axis =", "axis  ="))
        result = await call(client, "code", **renamed)
        assert result.get("review_first_because") == "previous_failure" and not dry_runs(walls), result
        assert result["previous_failure"] == brief(model.requests[-1])["previous_failure"]
        assert result["previous_failure"]["tool"] == NAME and not host.previous_failures


@pytest.mark.parametrize("extra", ["total", "category", "other_only", "samples"])
async def test_dry_run_rejects_unexpected_additions(monitored, walls, model, monkeypatch, extra):
    host = monitored()
    host.grants.add("*")
    port = host.h.ports.revit
    run = port.dry_run_code

    async def additional(*args):
        data = await run(*args)
        added = data["changes"]["added"]
        if extra == "total":
            added["count"] = 2
        elif extra == "category":
            added["by_category"] = {"OST_Walls": 1, "OST_Doors": 1}
            added["count"] = 2
        elif extra == "other_only":
            added["by_category"] = {"OST_Doors": 1}
        else:
            data["result"].update(Before={"OST_Walls": 0, "OST_Doors": 1},
                                  After={"OST_Walls": 1, "OST_Doors": 2})
        return data

    monkeypatch.setattr(port, "dry_run_code", additional)
    model.turns.append(reply(**REJECT))
    async with connect(host, accepting([])) as client:
        denied = await call(client, "code", **CODE)
        assert denied.get("review_first_because") == "unexpected_additions", denied
        assert denied["code"] == "monitor_rejected" and not ran(walls)


@pytest.mark.usefixtures("saving_cards", "no_durable_approvals")
async def test_dry_run_exception_preserves_rewrites_and_future_measurements(monitored, walls, model, monkeypatch):
    host = monitored()
    host.grants.add("*")
    monkeypatch.setattr(generalize, "QUEUE", generalize.Queue())

    async def fail(*args):
        raise RuntimeError("no dry-run result")

    model.turns.extend([reply(**APPROVE)] * 2)
    async with connect(host, accepting([])) as client:
        with monkeypatch.context() as patch:
            patch.setattr(host.h.ports.revit, "dry_run_code", fail)
            checked = await call(client, "code", **CODE)
        assert checked.get("review_first_because") == "dry_run_failed" and checked["monitor_reviewed"], checked
        assert not generalize.QUEUE.halted and (await publication(client, checked))["saved"]
    async with connect(host, accepting([])) as other:
        assert (await call(other, "call", **CALL))["monitor"] == "after"
        assert len(dry_runs(walls)) == 1


@pytest.mark.parametrize("watcher", ["absent", "false", "invalid_header", "lost_header"])
@pytest.mark.usefixtures("saving_cards", "no_durable_approvals")
async def test_run_first_requires_live_journal(monitored, walls, model, monkeypatch, watcher):
    host = monitored()
    host.grants.add("*")
    walls.document_changes = watcher != "absent"
    original = walls.handler
    check = host.h.check_review_document
    checked = False

    async def checked_document(spec):
        nonlocal checked
        await check(spec)
        checked = True

    def handler(request):
        response = original(request)
        if watcher == "false" and request["method"] == "get_bridge_capabilities":
            response["result"]["features"]["document_changes"] = False
        if request["method"] == "get_document_state" and (
                watcher == "invalid_header" or watcher == "lost_header" and checked):
            response["result"]["watch_id"] = ""
        return response

    monkeypatch.setattr(host.h, "check_review_document", checked_document)
    walls.handler = handler
    model.turns.append(reply(**APPROVE))
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **CODE)
        assert done.get("review_first_because") == "no_change_journal" and done["monitor_reviewed"], done
        assert not dry_runs(walls) and len(ran(walls)) == 1
        assert (await publication(client, done))["saved"]
        status = await call(client, "status")
        assert "ran_before_review" not in status and not host.run_differs
        assert status["run_first"]["disabled_because"] == "no_change_journal"
        assert status["run_first"]["review_first_because"] == {"no_change_journal": 1}
        if watcher == "invalid_header":
            walls.handler = original
            assert (await call(client, "status"))["run_first"]["enabled"]
            mode = await unattended(client)
            await call(client, "mode", mode="ask", mode_ticket=mode["mode_ticket"])
            model.turns.append(reply(**APPROVE))
            assert (await call(client, "call", **CALL))["monitor"] == "after"


async def test_failed_receipt_differs_even_with_equal_totals(monitored, walls, monkeypatch, conversations):
    host = monitored()
    host.grants.add("*")
    original = walls.handler

    def unchanged_count(request):
        code = request.get("params", {}).get("code", "")
        if request["method"] == "send_code_to_revit" and "GetElementCount" in code and "OST_Walls" in code:
            return walls.code_result(request["id"], 0)
        return original(request)

    walls.handler = unchanged_count
    entered, release = waiting_monitor(monkeypatch)
    async with connect(host, accepting([])) as client:
        try:
            done = await call(client, "code", **CODE)
            assert done["code"] == "expect_mismatch" and done["monitor"] == "after"
            await asyncio.wait_for(entered.wait(), 2)
            status = await call(client, "status")
            problem, = status["ran_before_review"]
            assert problem["changes"] == problem["dry_run_changes"] == dict(added=1, modified=0, deleted=0)
            assert problem["grounds"] == "run_differs_from_dry_run" and problem["review_state"] == "pending"
            assert "expect_mismatch" in problem["reason"]
            assert status["run_first"]["disabled_because"] == "run_differs_from_dry_run"
        finally:
            release.set()
        await conversations[-1].after.wait(2)
        assert Ledger().recent()[0]["run_problem"] == "run_differs_from_dry_run"


@pytest.mark.parametrize("difference", ["deleted", "modified", "added", "missing", "truncated"])
@pytest.mark.usefixtures("saving_cards")
async def test_real_write_mismatch_reported_before_verdict(monitored, walls, monkeypatch, conversations, difference):
    host = monitored()
    host.grants.add("*")
    original = walls.outside_edit

    def changed(**event):
        if difference == "missing":
            return  # A valid watcher at measurement, but no event for the real write.
        if difference == "truncated":
            event["truncated"] = True
        else:
            event[difference] = [*event.get(difference, []), 4243]
        original(**event)

    monkeypatch.setattr(walls, "outside_edit", changed)
    entered, release = waiting_monitor(monkeypatch)
    async with connect(host, accepting([])) as client:
        try:
            done = await call(client, "code", **CODE)
            assert (await publication(client, done))["saved"]
            await asyncio.wait_for(entered.wait(), 2)
            status = await call(client, "status")
            problem, = status["ran_before_review"]
            assert problem["grounds"] == "run_differs_from_dry_run"
            assert problem["evidence_id"] == done["execution"]["evidence_id"]
            assert problem["ids_source"] == ("result" if difference in ("missing", "truncated") else "document_changes")
        finally:
            release.set()
        await conversations[-1].after.wait(2)
        assert NAME not in conversations[-1].templates
        status = await call(client, "status")
        assert status["unattended_report"]["runs"][0]["review_state"] == "approved"
        assert status["ran_before_review"][0]["grounds"] == "run_differs_from_dry_run"
        async with connect(host, accepting([])) as other:
            info = (await call(other, "status"))["run_first"]
            assert info["disabled_because"] == "run_differs_from_dry_run" and info["after"] == 0
            assert (await call(other, "call", **CALL))["monitor_reviewed"]
            assert len(dry_runs(walls)) == 1 and not generalize.QUEUE.halted


@pytest.mark.parametrize("background,verdict", [(False, REJECT), (True, REJECT), (False, None), (True, None),
                                               (False, "fail"), (True, "fail"), (True, "expire")])
@pytest.mark.usefixtures("saving_cards", "no_durable_approvals")
async def test_negative_review_allows_unrelated_run_first(monitored, walls, monkeypatch, background, verdict):
    host = monitored(monitor_budget=.1 if verdict == "expire" else 20)
    host.grants.add("*")
    _, release = waiting_monitor(monkeypatch, verdict)
    if verdict != "expire":
        release.set()
    async with connect(host, accepting([], {"keep": []})) as client:
        if background:
            await publication(client, await call(client, "code", **CODE))
            assert (await call(client, "review_tools"))["discarded"] == [NAME]
        else:
            denied = await call(client, "call", **DERIVED)
            assert denied["code"] == ("monitor_rejected" if verdict == REJECT else "agent_review_required")
        _, release = waiting_monitor(monkeypatch)
        release.set()
        renamed = dict(CODE, name="make_example_wall", code=BODY.replace("axis", "line"))
        result = await call(client, "code", **renamed)
        assert result.get("monitor") == "after" and len(dry_runs(walls)) == int(background) + 1, result
        await publication(client, result)
        mode = await unattended(client)
        await call(client, "mode", mode="ask", mode_ticket=mode["mode_ticket"])
        later = await call(client, "call", **dict(CALL, tool=renamed["name"]))
        assert later.get("monitor") == "after", later
        assert len(dry_runs(walls)) == int(background) + 2


@pytest.mark.parametrize("verdict,earlier", [(REJECT, "floor"), (REJECT, "wall"), (REJECT, "replacement"),
                                             (None, "floor"), ("fail", "floor")])
@pytest.mark.usefixtures("saving_cards", "no_durable_approvals")
async def test_cancel_after_verdict_preserves_review(monitored, walls, model, monkeypatch, conversations,
                                                    verdict, earlier):
    host = monitored()
    floors(walls)
    host.grants.add("*")
    model.turns.extend([reply(**APPROVE), reply(**APPROVE)])
    first_review, second_review = asyncio.Event(), asyncio.Event()
    writing, returned, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    method = "run_code" if earlier == "replacement" else "run_pack"
    write = getattr(host.h.ports.revit, method)

    async def slow_write(**kwargs):
        writing.set()
        await release.wait()
        return await write(**kwargs)

    async def review(*args, **kwargs):
        if not first_review.is_set():
            first_review.set()
            await second_review.wait()
            return monitor.Review(**APPROVE), None
        second_review.set()
        await writing.wait()
        returned.set()
        if verdict == "fail":
            raise RuntimeError("broken provider")
        return (monitor.Review(**verdict), None) if verdict else (None, "timeout")

    async with connect(host, accepting([])) as client:
        state = conversations[-1]
        assert (await publication(client, await call(client, "code", **CODE)))["saved"]
        await state.after.wait(2)
        assert NAME in state.templates
        with monkeypatch.context() as patch:
            patch.setattr(host.h.ports.revit, method, slow_write)
            patch.setattr(monitor, "ask", review)
            if earlier == "wall":
                state.templates[NAME].skipped = 19  # The twentieth call has its own review.
                request = call(client, "call", **CALL)
            elif earlier == "replacement":
                request = call(client, "code", **dict(CODE, replaces=NAME, code=BODY.replace("axis", "line")))
            else:
                request = call(client, "call", **entries(1)[0], derived=["x"])
            first = asyncio.create_task(request)
            try:
                await asyncio.wait_for(first_review.wait(), 3)
                update = dict(CODE, replaces=NAME, code=BODY.replace("XYZ.BasisX", "XYZ.BasisY"))
                second = asyncio.create_task(call(client, "code", **update))
                await asyncio.wait_for(returned.wait(), 3)
                assert not second.done() and state.write_lock.locked()
                assert len(state.order.waiters) == 2
                second.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await second
                async with asyncio.timeout(3):
                    while len(state.order.waiters) > 1:
                        await asyncio.sleep(.01)
                assert NAME not in state.templates and NAME in state.after.blocked
                if verdict == REJECT:
                    assert [r.reason for r in state.rejections.values()] == [REJECT["reason"]]
                    assert state.code_rejections[NAME] == 1 and list(state.code_rejections.values()) == [1, 1]
                else:
                    assert not state.rejections and not state.code_rejections
            finally:
                release.set()
                done = await first
        assert done["execution"]["success"]
        if earlier == "replacement":
            assert (await publication(client, done))["saved"]
        assert NAME not in state.templates
        later = await call(client, "call", **CALL)
        assert later.get("monitor_reviewed") and later["review_first_because"] == "prior_review", later
        assert len(dry_runs(walls)) == 2 + int(earlier == "replacement")


async def test_cancel_during_review_stops_run_first(monitored, walls, model, monkeypatch, conversations):
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        with monkeypatch.context() as patch:
            entered, _ = waiting_monitor(patch)
            task = asyncio.create_task(call(client, "call", **DERIVED))
            await asyncio.wait_for(entered.wait(), 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            state = conversations[-1]
            async with asyncio.timeout(3):
                while state.order.waiters:
                    await asyncio.sleep(.01)
            assert not state.after.stop_reason(host) and not state.rejections and not state.code_rejections
        model.turns.append(reply(**APPROVE))
        later = await call(client, "code", **CODE)
        assert later.get("monitor") == "after" and len(dry_runs(walls)) == 1, later


@pytest.mark.usefixtures("saving_cards")
async def test_after_review_starts_during_shutdown(monitored, walls, monkeypatch, conversations):
    host = monitored()
    host.grants.add("*")
    diagnostics = []
    monkeypatch.setattr(host.output, "diagnostic", diagnostics.append)
    entered, release = waiting_monitor(monkeypatch)
    record = host.service.on_run

    def close_before_receipt(*args):
        state.closing = True
        state.after.expire_all()
        record(*args)

    monkeypatch.setattr(host.service, "on_run", close_before_receipt)
    async with connect(host, accepting([])) as client:
        state = conversations[-1]
        try:
            done = await call(client, "code", **CODE)
            evidence = done["execution"]["evidence_id"]
            assert not state.after.active and not entered.is_set()
            assert done["review_state"] == host.monitor_reviewed[-1]["review_state"] == "unreviewed"
            assert state.after.blocked and state.after.problems[0]["review_state"] == "unreviewed"
            assert any(NAME in line and evidence in line and "unreviewed" in line for line in diagnostics)
            await state.after.drain_records()
            row, = [r for r in Ledger().recent() if r["action"] == "after_review"]
            assert row["evidence_id"] == evidence and row["review_state"] == "unreviewed"
        finally:
            release.set()


@pytest.mark.parametrize("flag", ["review_first", "review_every_call"])
async def test_run_first_status_owner_switch(monitored, walls, flag):
    async with connect(monitored(**{flag: True})) as client:
        info = (await call(client, "status"))["run_first"]
        assert info["enabled"] is False and info["disabled_because"] == "owner_flag"
        assert info["review_first_because"] == {}


async def test_run_first_status_uses_watcher_from_busy_card(monitored, walls, monkeypatch):
    host = monitored()
    host.grants.add("*")
    entered, release = waiting_monitor(monkeypatch)
    async with connect(host, accepting([])) as client:
        task = asyncio.create_task(call(client, "call", **DERIVED))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            count = len(walls.requests)
            info = (await asyncio.wait_for(call(client, "status"), 1))["run_first"]
            assert len(walls.requests) == count
            assert info["enabled"] and info["review_first_because"] == {"not_user_code": 1}
        finally:
            release.set()
            await task


@pytest.mark.usefixtures("saving_cards")
async def test_run_first_status_counts_by_connection(monitored, walls, model):
    host = monitored()
    host.grants.add("*")
    model.turns.extend([reply(**APPROVE), reply(**REJECT), reply(**APPROVE)])
    async with connect(host, accepting([])) as client:
        first = await call(client, "call", **DERIVED)
        info = (await call(client, "status", session_id=first["session_id"]))["run_first"]
        assert info["enabled"] is True and "disabled_because" not in info
        assert info["review_first_because"] == {"not_user_code": 1}
        assert (await call(client, "call", **DERIVED))["code"] == "monitor_rejected"
        later = await call(client, "code", **CODE)
        assert later["monitor"] == "after"
        await publication(client, later)
        mode = await unattended(client)
        info = (await call(client, "status"))["run_first"]
        assert mode["mode"] == "unattended" and info["enabled"] is True
        assert "disabled_because" not in info and info["after"] == 1
        assert info["review_first_because"] == {"not_user_code": 2}
        async with connect(host) as other:
            fresh = (await call(other, "status"))["run_first"]
            assert fresh["enabled"] is True and fresh["after"] == 0 and fresh["review_first_because"] == {}


@pytest.mark.usefixtures("saving_cards")
async def test_shutdown_expires_review_before_waiting_for_save(monitored, walls, monkeypatch):
    host = monitored()
    host.grants.add("*")
    entered, release = waiting_monitor(monkeypatch)
    save = written_code.save
    started = asyncio.Event()
    shutdown = saving.shutdown

    async def finish_save(state):
        release.set()
        await shutdown(state)

    async def delayed(*args, **kwargs):
        started.set()
        await release.wait()
        return await save(*args, **kwargs)

    monkeypatch.setattr(written_code, "save", delayed)
    monkeypatch.setattr(saving, "shutdown", finish_save)
    try:
        async with connect(host, accepting([])) as client:
            done = await call(client, "code", **CODE)
            await asyncio.wait_for(entered.wait(), 2)
            await asyncio.wait_for(started.wait(), 2)
        row = Ledger().recent()[0]
        assert row["evidence_id"] == done["execution"]["evidence_id"] and row["review_state"] == "unreviewed"
    finally:
        release.set()


@pytest.mark.parametrize("reason", ["never_kept", "changed", "changed_pending", "unreadable_pending", "unreadable_kept"])
@pytest.mark.usefixtures("saving_cards")
async def test_only_pending_user_tools_may_run_first(monitored, walls, model, reason):
    host = monitored()
    port = host.h.ports.revit
    registry = port.new_tools
    async with connect(host, accepting([])) as client:
        await publication(client, await call(client, "code", **CODE))
        if reason == "never_kept":
            registry.review_selection(port.store, registry.pending(), [NAME], late=False, limit=1, relayed=True)
        elif reason in ("changed", "changed_pending"):
            registry.trust(port.store, NAME, pending=registry.pending()[0] if reason == "changed" else None)
            path = port.store.path_of(NAME)
            path.write_bytes(path.read_bytes().replace(b"XYZ.BasisX", b"XYZ.BasisY"))
        else:
            target = registry.file if reason == "unreadable_pending" else registry.kept_file
            target.path.write_text("{", encoding="utf-8")
        host.grants.add("*")
        model.turns.append(reply(**REJECT))
        result = await call(client, "call", **CALL)
        assert result.get("code") == "monitor_rejected" and len(ran(walls)) == 1, result
        assert not dry_runs(walls)


@pytest.mark.usefixtures("saving_cards")
async def test_shutdown_records_unreviewed_before_return(monitored, walls, monkeypatch):
    host = monitored()
    host.grants.add("*")
    diagnostics = []
    monkeypatch.setattr(host.output, "diagnostic", diagnostics.append)
    entered, release = waiting_monitor(monkeypatch)
    record = after_review.Deferred.record

    async def delayed(job, fields):
        await asyncio.sleep(.05)
        await record(job, fields)

    monkeypatch.setattr(after_review.Deferred, "record", delayed)
    try:
        async with connect(host, accepting([])) as client:
            done = await call(client, "code", **CODE)
            await publication(client, done)
            await asyncio.wait_for(entered.wait(), 2)
            evidence = done["execution"]["evidence_id"]
        row = Ledger().recent()[0]
        assert row["action"] == "after_review" and row["review_state"] == "unreviewed"
        assert row["evidence_id"] == evidence
        assert any(NAME in d and evidence in d and "unreviewed" in d for d in diagnostics)
    finally:
        release.set()


@pytest.mark.usefixtures("saving_cards")
async def test_local_threshold_includes_background_card_reviews(monitored, model, walls):
    host = monitored()
    host.grants.add("*")
    host.h.ports = replace(host.h.ports, clock=SimpleNamespace(monotonic=lambda: 100.0))
    model.turns.extend([reply(**APPROVE)] * 4)
    async with connect(host, accepting([], {"keep": []})) as client:
        for _ in range(2):
            assert (await call(client, "call", **DERIVED))["monitor_reviewed"]
        done = await call(client, "code", **CODE)
        assert done["monitor"] == "after" and (await publication(client, done))["saved"]
        assert (await call(client, "review_tools"))["discarded"] == [NAME]
        # The third completed card sets a zero median. No duration is strictly below it.
        later = await call(client, "code", **CODE)
        assert later.get("review_first_because") == "dry_run_too_slow" and later["monitor_reviewed"], later
