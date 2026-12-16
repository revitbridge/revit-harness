"""Evidence for repeated calls is connection-local and bound to the exact published file."""
import asyncio

import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import cli, mcp_server
from tests.test_autonomy import AUTO, IDENTITY as AUTONOMY, unattended, unattended_card
from tests.test_clients import GRID_CALL
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, IDENTITY, brief, monitored, reply
from tests.test_parameterize import PARAMS, REQUEST
from tests.test_write_code import (
    ARGS, DELETING, LEVEL_DELETED, LEVELS_UNCHANGED, call, compiling, level_counts, publication, ran,
)

pytestmark = pytest.mark.anyio
NAME = ARGS["name"]
CALL = dict(tool=NAME, params={"prefix": "B"}, expect=LEVELS_UNCHANGED)


async def approve_code(client, model, *, autonomy=False, args=ARGS, expect=LEVELS_UNCHANGED):
    model.turns.append(reply(**APPROVE))
    if autonomy:
        await unattended(client)
    done = await call(client, "code", **args, expect=expect)
    if autonomy:
        done = await call(client, "confirm", **unattended_card(done), **AUTO)
    assert done.get("monitor_reviewed") and done["execution"]["success"], done
    return done


def check_evidence(row, evidence):
    assert row.get("monitor") == "template_approved" and row["monitor_evidence_id"] == evidence, row


@pytest.mark.parametrize("autonomy", [True, False])
async def test_verified_template_skips_review_and_records_evidence(monitored, model, level_counts, revit, autonomy):
    host = monitored()
    if not autonomy:
        host.grants.add("*")
    async with connect(host, None if autonomy else accepting([])) as client:
        done = await approve_code(client, model, autonomy=autonomy)
        evidence = done["execution"]["evidence_id"]
        result = await call(client, "call", **CALL)
        check_evidence(result, evidence)
        check_evidence(result["execution"], evidence)
        assert "monitor_reviewed" not in result and len(model.requests) == 1
        assert host.granted_runs == (1 if autonomy else 2)
        assert len(ran(revit)) == 2 and 'prefix = "B"' in ran(revit)[-1]["params"]["code"]
        latest = Ledger().recent()[0]
        assert latest["confirmed_by"] == (AUTONOMY if autonomy else IDENTITY)
        check_evidence(latest, evidence)
        status = await call(client, "status")
        check_evidence(status["unattended_report"]["runs"][-1], evidence)
        check_evidence(status["monitor_reviewed"][-1], evidence)
        if autonomy:
            check_evidence(status["autonomy_runs"][-1], evidence)
        assert status["monitor"]["skipped"] == 1 and status["monitor"]["calls"] == 1


@pytest.mark.parametrize("kind", ["applied", "not_proven_equal"])
async def test_proof_controls_reuse_of_written_approval(monitored, model, level_counts, kind):
    host = monitored()
    host.grants.add("*")
    model.turns.extend([reply(**APPROVE), reply(parameters=PARAMS if kind == "applied" else PARAMS[:1], leave=[])])
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **REQUEST, expect=LEVELS_UNCHANGED)
        saved = await publication(client, done)
        assert (await call(client, "status"))["tool_changes"][0]["parameterization"] == kind
        if kind == "not_proven_equal":
            model.turns.append(reply(**APPROVE))
        result = await call(client, "call", tool=NAME, params={}, expect=LEVELS_UNCHANGED)
        if kind == "applied":
            assert saved["parameterized"]["added"]
            check_evidence(result, done["execution"]["evidence_id"])
        else:
            assert result["monitor_reviewed"]
            again = await call(client, "call", tool=NAME, params={}, expect=LEVELS_UNCHANGED)
            check_evidence(again, result["execution"]["evidence_id"])


@pytest.mark.parametrize("kind", ["delete", "opaque", "lingers", "derived", "owner", "rendered", "hard", "excluded"])
async def test_careful_or_owner_forced_calls_always_reviewed(monitored, model, level_counts, kind, monkeypatch):
    host = monitored(no_generalize=True, review_every_call=kind == "owner")
    host.grants.add("*")
    args, entry, expect = ARGS, CALL, LEVELS_UNCHANGED
    if kind == "delete":
        args, expect = DELETING, LEVEL_DELETED
        entry = dict(tool=DELETING["name"], params={}, expect=expect)
    if kind in ("opaque", "lingers"):
        risk = "Enum.Parse(typeof(Example), name)" if kind == "opaque" else "button.Click += handler;"
        args = dict(ARGS, code=ARGS["code"] + "\n// " + risk)
    if kind == "derived":
        entry = dict(CALL, derived=["prefix"])
    if kind == "rendered":
        entry = dict(CALL, params={"prefix": "delete"})
    async with connect(host, accepting([])) as client:
        await approve_code(client, model, args=args, expect=expect)
        if kind == "hard":
            monkeypatch.setitem(mcp_server.CAREFUL, NAME, "hard to undo")
        if kind == "excluded":
            host.excluded = {NAME}
        model.turns.extend([reply(**APPROVE)] * 2)
        for _ in range(2):
            result = await call(client, "call", **entry)
            assert result.get("monitor_reviewed"), result
        assert len(model.requests) == 3 and (await call(client, "status"))["monitor"]["skipped"] == 0


async def test_expect_and_prior_mismatch_require_fresh_review(monitored, model, level_counts):
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        await approve_code(client, model)
        assert (await call(client, "call", tool=NAME, params={}))["code"] == "expect_required"
        failed = await call(client, "call", **dict(CALL, expect=LEVEL_DELETED))
        assert failed["code"] == "expect_mismatch" and failed["monitor"] == "template_approved"
        model.turns.append(reply(**APPROVE))
        reviewed = await call(client, "call", **CALL)
        assert reviewed["monitor_reviewed"] and brief(model.requests[-1])["previous_failure"]
        check_evidence(await call(client, "call", **CALL), reviewed["execution"]["evidence_id"])


async def test_twentieth_call_refreshes_under_concurrent_arrival(monitored, model, level_counts):
    host = monitored()
    async with connect(host) as client:
        done = await approve_code(client, model, autonomy=True)
        for i in range(18):
            check_evidence(await call(client, "call", **dict(CALL, params={"factor": i + 2})),
                           done["execution"]["evidence_id"])
        model.turns.append(reply(**APPROVE))
        a, b = await asyncio.gather(*(call(client, "call", **dict(CALL, params={"factor": n})) for n in (20, 21)))
        check_evidence(a, done["execution"]["evidence_id"])
        assert b["monitor_reviewed"] and len(model.requests) == 2
        assert (await call(client, "status"))["monitor"]["skipped"] == 19
        assert host.granted_runs == 20


@pytest.mark.parametrize("change", ["digest", "version", "mode", "connection"])
async def test_template_evidence_does_not_cross_change(monitored, model, level_counts, change):
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        done = await approve_code(client, model)
        await publication(client, done)
        model.turns.append(reply(**APPROVE))
        if change == "mode":
            mode = await unattended(client)
            await call(client, "mode", mode="ask", mode_ticket=mode["mode_ticket"], designer_reply="Ask again")
        elif change == "connection":
            async with connect(host, accepting([])) as other:
                assert (await call(other, "call", **CALL))["monitor_reviewed"]
            return
        else:
            path = host.h.ports.revit.store.path_of(NAME)
            data = path.read_bytes()
            changed = data + b"\n# changed\n" if change == "digest" else data.replace(b"1.0.0", b"1.0.1")
            assert changed != data
            path.write_bytes(changed)
        result = await call(client, "call", **CALL)
        assert result.get("monitor_reviewed") and len(model.requests) == 2, result
        check_evidence(await call(client, "call", **CALL), result["execution"]["evidence_id"])


@pytest.mark.parametrize("mixed_entry", [dict(CALL, derived=["prefix"]), GRID_CALL])
async def test_batch_reuses_all_entries_or_reviews_whole_card(monitored, model, level_counts, mixed_entry):
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        done = await approve_code(client, model)
        evidence = done["execution"]["evidence_id"]
        result = await call(client, "call", calls=[CALL, dict(CALL, params={"prefix": "C"})])
        check_evidence(result, [evidence, evidence])
        for row in result["results"]:
            check_evidence(row["execution"], evidence)
        for row in Ledger().recent()[:2]:
            check_evidence(row, evidence)
        assert host.granted_runs == 3 and len(model.requests) == 1
        model.turns.append(reply(**APPROVE))
        mixed = await call(client, "call", calls=[CALL, mixed_entry])
        assert mixed["monitor_reviewed"] and len(brief(model.requests[-1])["entries"]) == 2
        assert len(model.requests) == 2 and host.granted_runs == 5


def test_review_every_call_cli():
    assert cli.main(["mcp", "--print-instructions", "--review-every-call"]) == 0
