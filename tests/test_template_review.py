"""Evidence for repeated calls is bound to the exact published file.

Task book 29 K6: a monitor approval of a user tool is recorded durably and later calls run as
`tool_approved` across connections and modes. Connection-local template reuse remains for calls the
durable record does not cover; `no_durable_approvals` keeps that path under test."""
import asyncio

import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import cli, mcp_server
from tests.test_autonomy import AUTO, IDENTITY as AUTONOMY, unattended, unattended_card
from tests.test_clients import GRID_CALL
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, DERIVED, IDENTITY, brief, monitored, reply
from tests.test_parameterize import PARAMS, REQUEST
from tests.test_write_batch import batch_evidence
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


def check_evidence(row, evidence, kind="template_approved"):
    assert row.get("monitor") == kind and row["monitor_evidence_id"] == evidence, row


def check_approved(row, evidence):
    check_evidence(row, evidence, "tool_approved")


@pytest.mark.parametrize("autonomy", [True, False])
@pytest.mark.usefixtures("saving_cards")
async def test_verified_template_skips_review_and_records_evidence(monitored, model, level_counts, revit, autonomy):
    host = monitored()
    if not autonomy:
        host.grants.add("*")
    async with connect(host, None if autonomy else accepting([])) as client:
        done = await approve_code(client, model, autonomy=autonomy)
        evidence = done["execution"]["evidence_id"]
        result = await call(client, "call", **CALL)
        check_approved(result, evidence)
        check_approved(result["execution"], evidence)
        assert "monitor_reviewed" not in result and len(model.requests) == 1
        # Under autonomy an approved tool, like a built-in creating tool, spends no grant run.
        assert host.granted_runs == (0 if autonomy else 2)
        assert len(ran(revit)) == 2 and 'prefix = "B"' in ran(revit)[-1]["params"]["code"]
        latest = Ledger().recent()[0]
        assert latest["confirmed_by"] == (AUTONOMY if autonomy else IDENTITY)
        check_approved(latest, evidence)
        status = await call(client, "status")
        check_approved(status["unattended_report"]["runs"][-1], evidence)
        if autonomy:
            check_approved(status["autonomy_runs"][-1], evidence)
        else:
            check_approved(status["monitor_reviewed"][-1], evidence)
        assert status["monitor"]["tool_approved"] == 1 and status["monitor"]["calls"] == 1
        assert status["monitor"]["skipped"] == 0
        assert "derived_unreviewed" not in result and "derived_unreviewed" not in status["unattended_report"]


@pytest.mark.parametrize("autonomy", [True, False])
@pytest.mark.usefixtures("saving_cards")
async def test_derived_template_reuse_requires_expect_and_records_names(monitored, model, level_counts, autonomy):
    host = monitored()
    if not autonomy:
        host.grants.add("*")
    prefix, factor = ARGS["parameters"]
    args = dict(ARGS, code=ARGS["code"].replace("{prefix}", "{story}"),
                parameters=[dict(prefix, name="story"), factor])
    entry = dict(tool=NAME, params={"story": "F2"}, derived=["story"])
    async with connect(host, None if autonomy else accepting([])) as client:
        done = await approve_code(client, model, autonomy=autonomy, args=args)
        assert (await call(client, "call", **entry))["code"] == "expect_required"
        model.turns.append(reply(**APPROVE))
        result = await call(client, "call", **entry, expect=LEVELS_UNCHANGED)
        assert "monitor_reviewed" not in result and len(model.requests) == 1
        assert result["checks"][0]["passed"] and "review_first_because" not in result
        assert result["card"]["inputs"]["story"]["evidence"] == "agent:derived"
        assert "agent:derived" in result["card"]["card"]
        status = await call(client, "status")
        assert "derived_values" not in status["run_first"]["review_first_because"]
        report = status["unattended_report"]
        assert report["tool_approved"] == (
            "1 call to user tools ran on an earlier monitor approval of the same bytes (1 with derived values); "
            "checked by the harness's own checks and expect only")
        latest = Ledger().recent()[0]
        rows = [result, result["execution"], latest, report["runs"][-1]]
        for row in rows + ([] if autonomy else [status["monitor_reviewed"][-1]]):
            check_approved(row, done["execution"]["evidence_id"])
            assert row["derived_unreviewed"] == ["story"]
        assert latest["parameter_evidence"] == {"story": "agent:derived"}
        if autonomy:
            assert status["autonomy_runs"][-1]["derived_unreviewed"] == ["story"]
        builtin = await call(client, "call", **DERIVED)
        if autonomy:
            assert builtin["monitor"] == "builtin" and builtin["derived_unreviewed"] == ["start_x"]
            assert len(model.requests) == 1
        else:
            assert builtin["monitor_reviewed"] and "derived_unreviewed" not in builtin
            assert len(model.requests) == 2


@pytest.mark.parametrize("kind", ["applied", "not_proven_equal"])
@pytest.mark.usefixtures("saving_cards")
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
            assert saved["parameterized"]["added"] and saved["approval_carried"]
            check_approved(result, done["execution"]["evidence_id"])
        else:
            assert result["monitor_reviewed"] and "approval_carried" not in saved
            again = await call(client, "call", tool=NAME, params={}, expect=LEVELS_UNCHANGED)
            check_approved(again, result["execution"]["evidence_id"])


@pytest.mark.parametrize("kind", ["delete", "opaque", "lingers", "derived", "owner", "owner_derived",
                                  "rendered", "hard", "excluded"])
@pytest.mark.usefixtures("saving_cards")
async def test_careful_or_owner_forced_calls_always_reviewed(monitored, model, level_counts, kind, monkeypatch):
    host = monitored(no_generalize=True, review_every_call=kind.startswith("owner"))
    host.grants.add("*")
    args, entry, expect = ARGS, CALL, LEVELS_UNCHANGED
    if kind == "delete":
        args, expect = DELETING, LEVEL_DELETED
        entry = dict(tool=DELETING["name"], params={}, expect=expect)
    if kind in ("opaque", "lingers"):
        risk = "Enum.Parse(typeof(Example), name)" if kind == "opaque" else "button.Click += handler;"
        args = dict(ARGS, code=ARGS["code"] + "\n// " + risk)
    if kind in ("derived", "owner_derived"):
        entry = dict(CALL, derived=["prefix"])
    if kind == "rendered":
        entry = dict(CALL, params={"prefix": "delete"})
    async with connect(host, accepting([])) as client:
        done = await approve_code(client, model, args=args, expect=expect)
        if kind == "derived":
            await publication(client, done)
            port = host.h.ports.revit
            port.new_tools.trust(port.store, NAME, pending=port.new_tools.pending()[0])
        if kind == "hard":
            monkeypatch.setitem(mcp_server.CAREFUL, NAME, "hard to undo")
        if kind == "excluded":
            host.excluded = {NAME}
        model.turns.extend([reply(**APPROVE)] * 2)
        if kind == "derived":
            # Task book 29 K6: the calling agent owns derived values on an approved tool, as on a built-in.
            for _ in range(2):
                result = await call(client, "call", **entry)
                check_approved(result, done["execution"]["evidence_id"])
                assert result["derived_unreviewed"] == ["prefix"]
            assert len(model.requests) == 1 and (await call(client, "status"))["monitor"]["skipped"] == 0
            return
        for _ in range(2):
            result = await call(client, "call", **entry)
            assert result.get("monitor_reviewed"), result
            assert "derived_unreviewed" not in result
        assert len(model.requests) == 3 and (await call(client, "status"))["monitor"]["skipped"] == 0


@pytest.mark.usefixtures("saving_cards")
async def test_expect_and_prior_mismatch_require_fresh_review(monitored, model, level_counts):
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        await approve_code(client, model)
        assert (await call(client, "call", tool=NAME, params={}))["code"] == "expect_required"
        failed = await call(client, "call", **dict(CALL, expect=LEVEL_DELETED))
        assert failed["code"] == "expect_mismatch" and failed["monitor"] == "tool_approved"
        model.turns.append(reply(**APPROVE))
        reviewed = await call(client, "call", **CALL)
        assert reviewed["monitor_reviewed"] and brief(model.requests[-1])["previous_failure"]
        check_approved(await call(client, "call", **CALL), reviewed["execution"]["evidence_id"])


@pytest.mark.usefixtures("saving_cards", "no_durable_approvals")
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


@pytest.mark.parametrize("durable", [True, False])
@pytest.mark.parametrize("change", ["digest", "version", "mode", "connection"])
@pytest.mark.usefixtures("saving_cards")
async def test_template_evidence_does_not_cross_change(monitored, model, level_counts, change, durable, monkeypatch):
    if not durable:
        monkeypatch.setattr(mcp_server.MCPHost, "approve_tool", lambda self, name, evidence, file_sha256=None: None)
    check = check_approved if durable else check_evidence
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
                result = await call(other, "call", **CALL)
                if durable:  # K6: the approval of these bytes holds on another connection
                    check_approved(result, done["execution"]["evidence_id"])
                else:
                    assert result["monitor_reviewed"]
            return
        else:
            path = host.h.ports.revit.store.path_of(NAME)
            data = path.read_bytes()
            changed = data + b"\n# changed\n" if change == "digest" else data.replace(b"1.0.0", b"1.0.1")
            assert changed != data
            path.write_bytes(changed)
        result = await call(client, "call", **CALL)
        if durable and change == "mode":  # K6: and after a mode change
            check_approved(result, done["execution"]["evidence_id"])
            return
        assert result.get("monitor_reviewed") and len(model.requests) == 2, result
        check(await call(client, "call", **CALL), result["execution"]["evidence_id"])


@pytest.mark.parametrize("mixed_entry", [dict(CALL, derived=["prefix"]), CALL])
@pytest.mark.usefixtures("saving_cards")
@pytest.mark.usefixtures("individual_entries")
async def test_batch_reuses_all_entries_or_reviews_whole_card(monitored, model, level_counts, mixed_entry):
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        done = await approve_code(client, model)
        evidence = done["execution"]["evidence_id"]
        result = await call(client, "call", calls=[CALL, dict(CALL, params={"prefix": "C"})])
        check_evidence(result, [evidence, evidence])
        assert result["results"] == [dict(index=1, ids=[4242]), dict(index=2, ids=[4242])]
        for row in Ledger().recent()[:2]:
            check_evidence(batch_evidence(row)["execution"], evidence)
            check_evidence(row, evidence)
        assert host.granted_runs == 3 and len(model.requests) == 1
        model.turns.append(reply(**APPROVE))
        mixed = await call(client, "call", calls=[mixed_entry, GRID_CALL])
        assert mixed["monitor_reviewed"] and "derived_unreviewed" not in mixed
        assert len(brief(model.requests[-1])["entries"]) == 2
        assert len(model.requests) == 2 and host.granted_runs == 5


@pytest.mark.usefixtures("saving_cards")
@pytest.mark.usefixtures("individual_entries")
async def test_batch_reuse_records_only_derived_entries(monitored, model, level_counts):
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        done = await approve_code(client, model)
        model.turns.append(reply(**APPROVE))
        result = await call(client, "call", calls=[CALL, dict(CALL, derived=["prefix"]),
                                                  dict(CALL, params={"factor": 3}, derived=["factor"])])
        evidence = done["execution"]["evidence_id"]
        check_evidence(result, [evidence] * 3)
        assert result["derived_unreviewed"] == ["prefix", "factor"] and len(model.requests) == 1
        report = (await call(client, "status"))["unattended_report"]
        assert report["derived_unreviewed"] == (
            "2 calls reused an approved template with derived values; checked by expect only")
        records = Ledger().recent(3)[::-1]
        for rows in ([batch_evidence(r)["execution"] for r in records], records, report["runs"][-3:]):
            assert [r.get("derived_unreviewed") for r in rows] == [None, ["prefix"], ["factor"]]


def test_review_every_call_cli(capsys):
    assert cli.main(["mcp", "--print-instructions", "--review-every-call"]) == 0
    capsys.readouterr()
    with pytest.raises(SystemExit) as help_exit:
        cli.main(["mcp", "--help"])
    assert help_exit.value.code == 0
    assert "built-in creating tools" in " ".join(capsys.readouterr().out.split())
