"""Only rollback-confirmed, monitor-approved preparations may publish."""
import asyncio

import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import generalize, monitor, preparing, template_review
from tests.test_after_review import CALL, CODE, NAME, begin_autonomy, walls
from tests.test_async_calls import collect
from tests.test_autonomy import unattended
from tests.test_grants_and_review import accepting, identities
from tests.test_late_forms import conversations
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, REJECT, brief, monitored, reply
from tests.test_parameterize import PARAMS, REQUEST
from tests.test_probe import dry_runs
from tests.test_write_code import ARGS, LEVELS_UNCHANGED, call, compiling, level_counts, ran

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("autonomy", [False, True])
async def test_prepare_requires_expect_before_acceptance(monitored, model, revit, autonomy):
    host = monitored()
    if not autonomy:
        host.grants.add("*")
    async with connect(host, None if autonomy else accepting([])) as client:
        if autonomy:
            await unattended(client)
        before = list(revit.requests)
        result = await call(client, "code", **ARGS, prepare=True)
        assert result.get("code") == "expect_required" and "accepted" not in result
        assert not model.requests and revit.requests == before


@pytest.mark.parametrize("reason", ["unexpected_additions", "expect_mismatch", "expect_unverified",
                                    "no_additions", "unknown_counts", "document_changed"])
async def test_prepare_measures_defaults_before_saving(monitored, model, walls, monkeypatch, conversations, reason):
    host = monitored()
    host.grants.add("*")
    port = host.h.ports.revit
    run = port.dry_run_code

    async def measure(*args):
        data = await run(*args)
        if reason == "unexpected_additions":
            data["changes"]["added"]["count"] = 2
        elif reason == "expect_mismatch":
            data["result"]["After"] = data["result"]["Before"]
            data["changes"]["modified"]["count"] = 1
        elif reason == "expect_unverified":
            del data["result"]["After"]
        elif reason == "no_additions":
            data["changes"]["added"]["count"] = 0
        elif reason == "unknown_counts":
            del data["changes"]["deleted"]
        else:
            data["result"]["Changed"] = True
        return data

    monkeypatch.setattr(port, "dry_run_code", measure)
    model.turns.append(reply(**APPROVE))
    async with connect(host, accepting([])) as client:
        result = await collect(client, await call(client, "code", **CODE, prepare=True))
        assert result.get("code") == reason, result
        assert "HarnessCount0" in dry_runs(walls)[0]["code"]
        assert not ran(walls) and not port.store.path_of(NAME) and not port.new_tools.pending()
        assert not conversations[-1].templates
        snapshot = await call(client, "state")
        assert snapshot["done"][-1]["code"] == reason
        assert snapshot["tools"][0]["state"] == "failed"
        assert snapshot["tools"][0]["review"] == "unreviewed"


@pytest.mark.parametrize("effect", ["modified", "deleted"])
async def test_prepare_non_additive_needs_first_real_review(monitored, model, walls, monkeypatch, conversations, effect):
    host = monitored()
    host.grants.add("*")
    port = host.h.ports.revit
    run = port.dry_run_code

    async def measure(*args):
        data = await run(*args)
        data["changes"][effect]["count"] = 1
        if effect == "deleted":
            data["result"].update(Before=[3, 4], After=[4, 3])
        return data

    monkeypatch.setattr(port, "dry_run_code", measure)
    model.turns.extend([reply(**APPROVE), reply(**REJECT)])
    async with connect(host, accepting([])) as client:
        request = CODE if effect == "modified" else dict(
            CODE, expect=[*CODE["expect"], {"category": "OST_Floors", "deleted": 1}])
        saved = await collect(client, await call(client, "code", **request, prepare=True))
        assert saved.get("prepared") and port.store.path_of(NAME), saved
        assert NAME not in conversations[-1].templates
        result = await call(client, "call", **CALL)
        assert result.get("code") == "monitor_rejected" and not ran(walls)
        assert len(dry_runs(walls)) == 1 and len(model.requests) == 2


@pytest.mark.parametrize("delta,deletions", [(-1, 1), (1, 1), (-1, 2)])
async def test_prepare_checks_each_signed_category(monitored, model, walls, monkeypatch, conversations, delta, deletions):
    host = monitored()
    host.grants.add("*")
    port = host.h.ports.revit
    run = port.dry_run_code

    async def measure(*args):
        data = await run(*args)
        data["changes"]["deleted"]["count"] = deletions
        data["result"].update(Before=[3, 4], After=[4, 4 + delta])
        return data

    monkeypatch.setattr(port, "dry_run_code", measure)
    model.turns.append(reply(**APPROVE))
    request = dict(CODE, expect=[*CODE["expect"], {"category": "OST_Floors", "deleted": 1}])
    async with connect(host, accepting([])) as client:
        result = await collect(client, await call(client, "code", **request, prepare=True))
        code = dry_runs(walls)[0]["code"]
        assert "HarnessCount1" in code and "OST_Floors" in code and "OST_Walls" in code
        if delta == -1 and deletions == 1:
            assert result.get("prepared") and port.store.path_of(NAME)
        else:
            assert result.get("code") == "expect_mismatch" and not port.store.path_of(NAME)
        assert not conversations[-1].templates and not ran(walls)


@pytest.mark.parametrize("revoke", [False, True])
async def test_preparation_revocations_use_proposed_save_name(monitored, walls, monkeypatch, conversations, revoke):
    host = monitored()
    host.grants.add("*")
    propose = preparing.proposal

    async def resolved(host, args, work):
        return await propose(host, args.model_copy(update={"name": NAME}), work)

    async def review(*args, **kwargs):
        if revoke:
            state.revoke_template(NAME)
        return monitor.Review(**APPROVE), None

    monkeypatch.setattr(preparing, "proposal", resolved)
    monkeypatch.setattr(monitor, "ask", review)
    async with connect(host, accepting([])) as client:
        state = conversations[-1]
        state.revoke_template(NAME)
        job = await call(client, "code", **dict(CODE, name="requested_wall"), prepare=True)
        result = await collect(client, job)
        if revoke:
            assert result.get("code") == "monitor_rejected" and not dry_runs(walls)
            assert not host.h.ports.revit.store.path_of(NAME)
        else:
            assert result["prepared"] and state.templates[NAME].evidence_id == result["evidence_id"]
        assert [row["name"] for row in (await call(client, "state"))["tools"]] == [NAME]


async def test_preparation_reports_repaired_source(monitored, model, walls):
    from tests.test_api_hints import compiler, diagnostic

    host = monitored()
    host.grants.add("*")
    model.turns.append(reply(**APPROVE))
    prefix = "Autodesk.Revit.DB.Architecture.Room"
    calls = compiler(walls, lambda src: [] if prefix in src else [diagnostic(src, "Room", "CS0246")])
    async with connect(host, accepting([])) as client:
        job = await call(client, "code", **dict(CODE, code="Room room = null;\n" + CODE["code"]), prepare=True)
        saved = await collect(client, job)
        assert saved["prepared"] and len(calls) == 2
        assert prefix in str(saved["auto_fixed"]) and prefix in host.h.ports.revit.store.load(NAME).code_template


@pytest.mark.parametrize("proven", [False, True])
async def test_prepare_publishes_without_write_and_reuses_only_with_proof(monitored, model, walls, monkeypatch, proven):
    host = monitored()
    async with connect(host) as client:
        await begin_autonomy(client, monkeypatch)
        model.turns.append(reply(**APPROVE))
        if not proven:
            monkeypatch.setattr(template_review, "same_defaults", lambda *args: False)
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
        if not proven:
            model.turns.append(reply(**APPROVE))
        result = await call(client, "call", **CALL)
        assert result["execution"]["success"] and len(ran(walls)) == 1
        if proven:
            # Task book 29 K6: the preparation's approval is recorded for the published bytes.
            assert result["monitor"] == "tool_approved" and result["monitor_evidence_id"] == saved["evidence_id"]
        else:
            assert result["monitor_reviewed"] and len(model.requests) == 2 and len(dry_runs(walls)) == 1
        assert "prepared, never run" not in str(await call(client, "review_tools"))
        assert (await call(client, "status"))["tools_to_review"][0]["saved_in_this_document"] is True


async def test_prepared_first_run_without_header_stays_unidentified(monitored, model, walls, monkeypatch):
    host = monitored()
    async with connect(host) as client:
        await begin_autonomy(client, monkeypatch)
        model.turns.append(reply(**APPROVE))
        saved = await collect(client, await call(client, "code", **CODE, prepare=True))
        assert saved["prepared"]
        with monkeypatch.context() as patch:
            patch.setattr(host.h.ports.writes.history, "observe", lambda state: False)
            assert (await call(client, "call", **CALL))["execution"]["success"]
        assert (await call(client, "call", **CALL))["execution"]["success"]
        status = await call(client, "status")
        assert "document" in status and "saved_in_this_document" not in status["tools_to_review"][0]
        assert "document_id" not in host.h.ports.revit.new_tools.pending()[0]


@pytest.mark.parametrize("reject", [True, False])
async def test_preparation_denial_or_missing_rollback_never_publishes(monitored, model, walls, monkeypatch, reject):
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
        if reject:
            assert failure["reason"] == REJECT["reason"] and not dry_runs(walls)
        else:
            assert generalize.QUEUE.halted and NAME in (await call(client, "status"))["notice"]


async def test_prepare_needs_authority_and_never_exposes_a_write_card(monitored, model, level_counts, revit, monkeypatch):
    host = monitored()
    entered, release = asyncio.Event(), asyncio.Event()

    async def review(operation, data, **kwargs):
        assert operation == "review" and [p["name"] for p in data["parameters"]] == ["prefix", "factor"]
        entered.set()
        await release.wait()
        return monitor.Review(**APPROVE), None

    monkeypatch.setattr(monitor, "ask", review)
    async with connect(host) as client:
        refused = await call(client, "code", **ARGS, prepare=True)
        assert refused["code"] == "mode_required" and not revit.requests and not model.requests
        mode = await unattended(client)
        try:
            job = await asyncio.wait_for(call(client, "code", **ARGS, expect=LEVELS_UNCHANGED, prepare=True), 1)
            await asyncio.wait_for(entered.wait(), 3)
            assert not host.service.threads
            assert (await call(client, "state"))["tools"][0]["state"] == "preparing"
            await call(client, "mode", mode="ask", mode_ticket=mode["mode_ticket"])
        finally:
            release.set()
        assert (await collect(client, job))["code"] == "mode_required"
        assert not dry_runs(revit) and not identities() and not host.h.ports.revit.store.path_of(ARGS["name"])


@pytest.mark.parametrize("switch", [False, True])
async def test_preparation_waits_for_atomic_parameterized_save(monitored, level_counts, monkeypatch, revit, switch):
    host = monitored()
    host.grants.add("*")
    name = REQUEST["name"]
    entered, release = asyncio.Event(), asyncio.Event()

    async def review(operation, data, **kwargs):
        if operation == "review":
            return monitor.Review(**APPROVE), None
        assert operation == "parameterize"
        entered.set()
        await release.wait()
        return monitor.Parameterization(parameters=PARAMS, leave=[]), None

    monkeypatch.setattr(monitor, "ask", review)
    async with connect(host, accepting([])) as client:
        try:
            job = await call(client, "code", **REQUEST, expect=LEVELS_UNCHANGED, prepare=True)
            await asyncio.wait_for(entered.wait(), 3)
            assert not host.h.ports.revit.store.path_of(name)
            board = await call(client, "state")
            assert board["calls"][0]["stage"] == "save" and board["tools"][0]["state"] == "saving"
            assert not (await call(client, "result", id=job["id"]))["finished"]
            if switch:
                await unattended(client)
        finally:
            release.set()
        result = await collect(client, job)
        assert not ran(revit)
        if switch:
            assert result["code"] == "save_failed" and not host.h.ports.revit.store.path_of(name)
        else:
            assert result["prepared"] and "x" in (await call(client, "state"))["tools"][0]["params"]
            real = await call(client, "call", tool=name, params={"x": 22}, expect=LEVELS_UNCHANGED)
            assert real["monitor_reviewed"] and "XYZ(22," in ran(revit)[0]["params"]["code"]
