"""Write batches over MCP and the private TCP fake."""
import asyncio
import json
from collections import Counter
from copy import deepcopy
from dataclasses import replace

import pytest
from mcp import types
from revit_bridge.evidence.ledger import Ledger
from revit_bridge.mention_cache import DOCUMENT_STAMP

from revit_harness import batch_results, mcp_server
from revit_harness.cards import CardSpec
from revit_harness.errors import ApiError, ProjectCheckError
from revit_harness.service import Approved, GRANT_IDENTITY
from revit_harness.project_grants import project_from_roots
from revit_harness.write_batch import BatchSpec
from tests.fake_model import tool_turn
from tests.fake_revit import SNAPSHOT_RESULT
from tests.test_document_changes import CAPS, CHANGES, CODE, FLOOR, STATE, change_snapshot_fingerprint, floors
from tests.test_grants_and_review import accepting
from tests.test_lean import run
from tests.test_mcp_server import anyio_backend, approval_options, ask_each_then, call, connect, server
from tests.test_project_grants import URI, designer


pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("individual_entries")]
REVIEW = {"review": "approve", "review_reason": "The designer requested the floor at each of these offsets."}


def entries(count=2):
    return [{"tool": "create_floor", "params": {**FLOOR, "x": i * 2000}} for i in range(count)]


def batch_evidence(record):
    return json.loads((Ledger().directory / f"batch-{record['id']}.json").read_text(encoding="utf-8"))


def card_ids(result):
    assert result["state"] == "card", result
    return {"session_id": result["session_id"], "card_id": result["card"]["card_id"]}


async def test_five_entries_share_review_but_keep_gate_validator_ledger_and_wire_counts(server, revit, monkeypatch):
    """Mutation: issue five cards or reuse one token, approval identity, or validation receipt."""
    revit.document_changes = True
    floors(revit)
    calls = [{**row, "derived": ["x"]} for row in entries(5)]
    counts = []
    for grouped in (False, True):
        host, prompts = server(), []
        host.grants.add("*")
        gate = host.h.ports.revit.gate
        issued = []
        issue = gate.issue

        def tracked(*args, **kwargs):
            confirmation = issue(*args, **kwargs)
            issued.append(confirmation.token)
            return confirmation

        monkeypatch.setattr(gate, "issue", tracked)
        revit.requests.clear()
        async with connect(host, accepting(prompts)) as client:
            for index, group in enumerate([calls] if grouped else [[e] for e in calls]):
                card = await call(client, "call", **({"calls": group, "task": "Five floors"} if grouped else group[0]))
                assert card["confirm"]["reason"] == "agent_review_required"
                done = await call(client, "confirm", **card_ids(card), **REVIEW)
                assert done["agent_reviewed"] and done["state"] == "answered" and not done["usage"], done
                if not grouped and index == 0:
                    assert revit.request_counts == {CAPS: 1, STATE: 3, CODE: 5, "get_available_family_types": 1}
            counts.append(revit.request_counts)
            assert not prompts and host.granted_runs == 5
            rows = list(reversed(Ledger().recent(5)))
            assert all(r["confirmed_by"] == "agent:mcp-review" and r["validation"]["passed"] for r in rows)
            assert len(set(issued)) == 5 and [r["token_prefix"] for r in rows] == [t[:6] for t in issued]
            if grouped:
                shown = card["card"]
                assert shown["kind"] == "batch" and card["task"] == "Five floors"
                assert shown["snapshot_document_state"]["document_id"] == revit.document_id
                for index, (entry, original, receipt, row) in enumerate(zip(shown["entries"], calls, done["results"], rows), 1):
                    assert entry == {"index": index, **original, "lines": entry["lines"]}
                    assert any("agent:derived" in line for line in entry["lines"])
                    assert row["batch"] == {"card_id": shown["card_id"], "index": index, "of": 5}
                    assert row["document"]["document_state"]["basis"] == ("reread" if index == 1 else "batch")
                    assert receipt == dict(index=index, ids=[4242])
                    full = batch_evidence(row)
                    assert full["status"] == "done" and full["execution"]["evidence_id"] == row["id"]
                    assert full["execution"]["validation"]["validator"] == "created_ids"
                assert done["text"] == "Completed 5 of 5 writes." and len(host.agent_reviewed) == 1
            else:
                assert all("batch" not in row for row in rows) and len(host.agent_reviewed) == 5
    assert counts == [Counter({CAPS: 1, STATE: 15, CHANGES: 4, CODE: 25, "get_available_family_types": 5}),
                      Counter({CAPS: 1, STATE: 11, CODE: 17, "get_available_family_types": 5})]


@pytest.mark.parametrize("scope", ["none", "tool", "conversation", "project"])
@pytest.mark.parametrize("derived", [False, True])
async def test_strictest_entry_controls_entire_batch_approval(server, revit, scope, derived):
    """Mutation: accept a per-tool grant, ignore a later derived mark, or weaken its review identity."""
    host, prompts = server(), []
    floors(revit)
    if scope == "project":
        host.project_grants.allow(project_from_roots([URI], str), "Fake designer")
    if scope in ("conversation", "tool"):
        host.grants.add("*" if scope == "conversation" else "create_floor")
    calls = entries()
    if derived:
        calls[1]["derived"] = ["width"]
    async with designer(host, ask_each_then(accepting(prompts)), uris=[URI]) as client:
        card = await call(client, "call", calls=calls)
        ids = card_ids(card)
        assert not Ledger().recent()
        wide = scope in ("conversation", "project")
        if derived and wide:
            assert card["confirm"]["reason"] == "agent_review_required"
            refused = await call(client, "confirm", **ids, review="approve")
            assert refused["confirm"]["reason"] == "agent_review_required" and not Ledger().recent()
        done = await call(client, "confirm", **ids, **REVIEW)
        assert done["state"] == "answered", done
        if not wide:
            prompt, = prompts
            assert "2 writes" in prompt.requested_schema["properties"]["decision"]["title"]
            assert approval_options(prompt) == {"decline", "once", "all"}
            assert "1. Tool: create_floor" in prompt.message and "2. Tool: create_floor" in prompt.message
            assert ("agent:derived" in prompt.message) == derived
            who = "designer:mcp-call"
        else:
            assert not prompts
            who = ("agent:mcp-review" if derived else "designer:mcp-call-project-grant" if scope == "project"
                   else "designer:mcp-call-grant")
            assert done["agent_reviewed" if derived else "granted"]
        assert [r["confirmed_by"] for r in Ledger().recent()] == [who, who]
        assert host.granted_runs == (2 if wide else 0)


@pytest.mark.parametrize("mode", ["auto", "client"])
async def test_unattended_rejects_one_derived_entry_before_any_revit_contact(server, revit, mode):
    """Mutation: approve the derived sibling, spend its reservation, or refuse the all-stated batch."""
    host = server(mode)
    floors(revit)
    calls = entries()
    async with connect(host) as client:
        refused = await call(client, "call", calls=[calls[0], {**calls[1], "derived": ["width"]}])
        assert refused["code"] == "lean_needs_person" and not revit.requests and not Ledger().recent()
        card = await call(client, "call", calls=calls)
        assert "harness_confirm" in card["next"] and not Ledger().recent()
        done = await call(client, "confirm", **card_ids(card))
        assert done["state"] == "answered"
        assert [r["confirmed_by"] for r in Ledger().recent()] == ["designer:mcp-call-" + mode] * 2
        assert host.budget is None or host.budget.used == 2


@pytest.mark.parametrize("bad,detail", [
    ({"tool": "query_levels", "params": {}}, "reads first"),
    ({"tool": "delete_elements", "params": {"element_ids": "101"}}, "deletes"),
    ({"tool": "move_elements", "params": {"x": 1, "y": 0, "z": 0}}, "selection"),
    ({"tool": "execute_code", "params": {}}, "execute_code"),
    ({"tool": "new_pack", "params": {}}, "new_pack"),
    ({"tool": "create_floor", "params": FLOOR, "dry_run": True}, "dry_run"),
    ({"tool": "create_floor", "params": FLOOR, "derived": ["missing"]}, "missing"),
    ({"tool": "create_floor", "params": {**FLOOR, "width": "five"}}, "width"),
    ({"tool": "create_floor", "params": {**FLOOR, "bogus": 1}}, "bogus"),
    ({"tool": "create_floor", "params": {**FLOOR, "level_name": "   "}}, "level_name"),
])
async def test_ineligible_entry_never_prepares_or_executes_a_sibling(server, revit, bad, detail):
    """Mutation: prepare the first valid write before rejecting an ineligible or malformed sibling."""
    host = server()
    host.h.ports.revit.store.solidify(name="new_pack", code="return 1;", description="Pending pack")
    async with connect(host) as client:
        result = await call(client, "call", calls=[*entries(1), bad])
        assert result["code"] == "invalid_args" and detail in result["text"] and bad["tool"] in result["text"]
        assert "card" not in result and not revit.requests and not Ledger().recent()


async def test_multiple_invalid_live_choices_are_reported_together(server, revit):
    """Mutation: release a partial card or report only the first invalid Revit choice."""
    floors(revit)
    calls = entries(3)
    calls[1]["params"]["type_name"] = "Missing slab"
    calls[2]["params"]["level_name"] = "Missing level"
    async with connect(server()) as client:
        result = await call(client, "call", calls=calls)
        assert result["code"] == "invalid_args" and "card" not in result
        assert all(f"{i} (create_floor)" in result["text"] for i in (2, 3))
        assert not Ledger().recent()


async def test_legacy_write_batches_stop_at_twenty(server, revit):
    async with connect(server(no_chat_approval=True), accepting([])) as client:
        for count in (21, 50):
            result = await call(client, "call", calls=entries(count))
            assert result.get("code") == "invalid_args" and "card" not in result
            assert result["text"] == "A batch card takes at most 20 writes. " + mcp_server.CALL_HELP
        assert not revit.requests and not Ledger().recent()
        floors(revit)
        assert len((await call(client, "call", calls=entries(20)))["card"]["entries"]) == 20


@pytest.mark.parametrize("route", ["direct", "delegate"])
async def test_write_batch_receipt_by_protocol(server, revit, route):
    floors(revit)
    async with connect(server(route=route, no_chat_approval=True), accepting([])) as client:
        card = await call(client, "call", calls=entries(1))
        done = await call(client, "confirm", **card_ids(card))
        row, = done["results"]
        if route == "delegate":
            assert row == {"index": 1, "ids": [4242]}
            assert done["text"] == "Completed 1 of 1 writes." and done["counts"] == {"OST_Floors": 1}
        else:
            assert row["status"] == "done" and row["execution"]["evidence_id"] == Ledger().recent()[0]["id"]
            assert row["params"] == entries(1)[0]["params"] and row["tool"] == "create_floor"
            assert done["text"] == "Completed 1 of 1 writes. Entry 1 created element IDs 4242."
            assert "counts" not in done


async def test_compact_write_keeps_notices_and_all_ids_before_cut(server, revit, monkeypatch):
    floors(revit)
    host = server()
    execute = host.h.execute_batch

    async def with_notices(*args, **kwargs):
        rows, _ = await execute(*args, **kwargs)
        rows[0]["execution"].update(result={"Message": "x" * 30000, "ElementIds": [41, 42]}, notices=["Check height"])
        return rows, ["Check offset"]

    monkeypatch.setattr(host.h, "execute_batch", with_notices)
    async with connect(host, accepting([])) as client:
        done = await call(client, "confirm", **card_ids(await call(client, "call", calls=entries())))
        assert done["results"] == [dict(index=1, ids=[41, 42], notices=["Check height"]), dict(index=2, ids=[4242])]
        assert done["notices"] == ["Check offset"] and done["text"] == "Completed 2 of 2 writes."


@pytest.mark.parametrize("count", [21, 50])
async def test_large_write_batch_keeps_every_entry(server, revit, count):
    floors(revit)
    async with connect(server(), accepting([])) as client:
        assert "Send one kind per call" in (await client.initialize()).instructions
        tool = next(t for t in (await client.list_tools()).tools if t.name == "harness_call")
        assert "writes of the same kind (up to 50)" in tool.description
        batch = await call(client, "call", calls=entries(count))
        assert [r["params"] for r in batch["card"]["entries"]] == [e["params"] for e in entries(count)]
        assert not Ledger().recent()
        done = await call(client, "confirm", **card_ids(batch))
        assert done["results"] == [dict(index=i, ids=[4242]) for i in range(1, count + 1)]
        assert len(Ledger().recent(count)) == count


@pytest.mark.parametrize("mode,count", [("ask", 51), ("auto", 3)])
async def test_entire_batch_must_fit_write_and_remaining_run_limits(server, revit, mode, count):
    """Mutation: count a batch as one run, truncate entry 51, or issue an unaffordable card."""
    host = server(mode, auto_budget=2 if mode == "auto" else None)
    host.granted_runs = 18
    async with connect(host) as client:
        refused = await call(client, "call", calls=entries(count))
        assert refused["code"] == ("invalid_args" if count == 51 else "auto_budget")
        assert "card" not in refused and not revit.requests and not Ledger().recent()


@pytest.mark.parametrize("derived", [False, True])
async def test_grant_with_two_runs_left_prompts_for_three_writes(server, revit, derived):
    """H4: refuse an unaffordable grant batch or route its marked entry to agent review."""
    floors(revit)
    host, prompts = server(), []
    host.grants.add("*")
    host.granted_runs = 18
    calls = entries(3)
    if derived:
        calls[-1]["derived"] = ["x"]
    async with connect(host, accepting(prompts)) as client:
        card = await call(client, "call", calls=calls)
        assert card["card"]["confirm"]["allowed"] and "review" not in card
        done = await call(client, "confirm", **card_ids(card))
    assert done["results"] == [dict(index=i, ids=[4242]) for i in range(1, 4)]
    assert len(prompts) == 1 and host.granted_runs == 18
    assert [r["confirmed_by"] for r in Ledger().recent()] == ["designer:mcp-call"] * 3


async def test_seven_designer_approved_batches_pass_the_grant_cap(server, revit):
    """H4: charge once approvals and refuse the seventh batch of three."""
    floors(revit)
    host, prompts = server(), []
    async with connect(host, accepting(prompts)) as client:
        for _ in range(7):
            ids = card_ids(await call(client, "call", calls=entries(3)))
            done = await call(client, "confirm", **ids)
            assert done["results"] == [dict(index=i, ids=[4242]) for i in range(1, 4)]
    assert len(prompts) == 7 and host.granted_runs == 0
    assert [r["confirmed_by"] for r in Ledger().recent(21)] == ["designer:mcp-call"] * 21


async def test_another_named_approval_must_fund_the_whole_batch(server, revit, monkeypatch):
    """H4-a: exempt an owner-listed approval identity missing from a list of charged identities."""
    async def grant(*args):
        return Approved(GRANT_IDENTITY)

    host = server()
    monkeypatch.setattr(host.service, "approvals", replace(host.service.approvals, prompt=grant))
    floors(revit)
    async with connect(host, accepting([])) as client:
        ids = card_ids(await call(client, "call", calls=entries(3)))
        host.granted_runs = 18
        refused = await call(client, "confirm", **ids)
        assert refused["confirm"]["reason"] == "grant_budget" and not Ledger().recent()
        host.service.grant_budget.renew()
        done = await call(client, "confirm", **ids)
    assert done["granted"] and host.granted_runs == 3
    assert [row["confirmed_by"] for row in Ledger().recent()] == [GRANT_IDENTITY] * 3


@pytest.mark.parametrize("failure", ["execute", "validator"])
async def test_third_failure_keeps_receipts_and_stops_remaining_writes(server, revit, failure):
    """Mutation: proceed past a failed validator or retry a partially executed sequence."""
    floors(revit)
    host = server("auto", auto_budget=5)
    original = revit.handler
    count = 0

    def fail_third(request):
        nonlocal count
        code = request["params"].get("code", "")
        if "Floor.Create(" in code:
            count += 1
            if count == 3 and failure == "execute":
                return revit.code_result(request["id"], "Floor failed", success=False)
        if count == 3 and failure == "validator" and "Exists = exists" in code:
            return revit.code_result(request["id"], [])
        return original(request)

    revit.handler = fail_third
    async with connect(host) as client:
        ids = card_ids(await call(client, "call", calls=entries(5)))
        done = await call(client, "confirm", **ids)
        assert done["state"] == "partial" and [r["status"] for r in done["results"]] == [
            "done", "done", "failed", "not_run", "not_run"]
        assert done["results"][2]["error"]["evidence_id"] and "4242" in done["text"] and "4-5" in done["next"]
        assert len(Ledger().recent()) == count == host.budget.used == 3
        assert (await call(client, "confirm", **ids))["code"] == "not_ready"


async def test_interrupt_between_entries_refunds_unstarted_writes_and_skips_their_rows(server, revit, monkeypatch):
    """Mutation: ignore a batch stop, charge unused reservations, or log entries that never ran."""
    floors(revit)
    host = server("auto", auto_budget=3)
    execute = host.h._execute
    async with connect(host) as client:
        ids = card_ids(await call(client, "call", calls=entries(3)))

        async def interrupt_after_first(*args, **kwargs):
            result = await execute(*args, **kwargs)
            if kwargs["batch"]["index"] == 1:
                assert host.budget.used == 3
                assert await host.service.turn_interrupt(ids["session_id"]) == {"interrupted": True}
            return result

        monkeypatch.setattr(host.h, "_execute", interrupt_after_first)
        done = await call(client, "confirm", **ids)
        assert (await call(client, "confirm", **ids))["code"] == "not_ready"
    assert done["state"] == "partial" and "Interrupted" in done["next"]
    assert [r["status"] for r in done["results"]] == ["done", "not_run", "not_run"]
    row, = Ledger().recent()
    assert row["batch"] == {"card_id": ids["card_id"], "index": 1, "of": 3}
    assert host.budget.used == 1 and host.budget.reserved == 0
    assert sum("Floor.Create(" in r["params"].get("code", "") for r in revit.requests) == 1


@pytest.mark.parametrize("watch,switch,checked_client", [
    (True, "document", True), (True, "watcher", True), (False, "document", True), (False, "edit", True),
    (False, "document", False),
])
async def test_batch_checks_document_on_each_addin_and_revision_when_watched(server, revit, monkeypatch,
                                                                            watch, switch, checked_client):
    """Accept a document/watcher switch, reject a legacy edit, or lose the snapshot-only document marker (Z12)."""
    floors(revit)
    revit.document_changes = watch
    host = server("client")
    if not checked_client:
        monkeypatch.setattr(host.h.ports.revit, "checked_client", None)
    original = revit.handler
    bodies = []

    def switched(request):
        code = request["params"].get("code", "")
        if code == DOCUMENT_STAMP:
            return revit.code_result(request["id"], {"document": revit.document_id})
        result = original(request)
        if "Floor.Create(" in code:
            bodies.append(revit.document_id)
        if len(bodies) == 1 and "Exists = exists" in code:
            {"document": revit.switch_document, "watcher": revit.restart_bridge, "edit": revit.outside_edit}[switch]()
        return result

    revit.handler = switched
    async with connect(host) as client:
        done = await call(client, "confirm", **card_ids(await call(client, "call", calls=entries(3))))
        if switch == "edit":
            assert bodies == ["doc-1"] * 3 and [r["status"] for r in done["results"]] == ["done"] * 3
        else:
            assert bodies == ["doc-1"] and done["state"] == "partial"
            assert [r["status"] for r in done["results"]] == ["done", "failed", "not_run"]
            assert done["results"][1]["error"]["error"] == "card_changed"
            if not checked_client:
                assert done["results"][1]["error"]["message"] == "The active document changed during the batch."
                assert done["next"].endswith("Check the model, then send only the unrun entries as a new call.")


@pytest.mark.parametrize("edit,poll", [(True, False), (True, True), (False, True)])
async def test_batch_compares_its_own_post_write_observation(server, revit, monkeypatch, edit, poll):
    """H3: ignore an edit, accept another session's poll, reject a UI-only change, or lose the stop reason."""
    floors(revit)
    revit.document_changes = True
    host = server("client")
    execute = host.h._execute
    async with connect(host) as client, connect(host) as observer:
        ids = card_ids(await call(client, "call", calls=entries(3)))
        observer_sid = (await host.service.thread_start())["thread_id"]

        async def between_entries(*args, **kwargs):
            result = await execute(*args, **kwargs)
            if kwargs["batch"]["index"] == 1:
                if edit:
                    revit.outside_edit(modified=[2])
                if poll:
                    revit.change_selection(12)
                    observed = await call(observer, "status", session_id=observer_sid)
                    assert observed["document"]["change_seq"] == 1 + int(edit)
            return result

        monkeypatch.setattr(host.h, "_execute", between_entries)
        done = await call(client, "confirm", **ids)
    rows = done["results"]
    assert [r["status"] for r in rows] == (["done", "failed", "not_run"] if edit else ["done"] * 3)
    if edit:
        assert rows[1]["error"]["error"] == "card_changed"
        assert rows[1]["error"]["message"] == "The project changed or could not be verified between writes."
        assert done["next"] == ("Entry 2 did not run; see results[1].error (zero-based index). "
                                "Entry 1 was kept. Entries 2-3 were not run. "
                                "Check the model, then send only the unrun entries as a new call.")
    assert sum("Floor.Create(" in r["params"].get("code", "") for r in revit.requests) == (1 if edit else 3)


@pytest.mark.parametrize("failures", [1, 2])
@pytest.mark.parametrize("bad_reply", ["error", "malformed"])
async def test_post_write_state_poll_retries_once_before_stopping(server, revit, failures, bad_reply):
    """H3-b: skip or repeat the retry, accept a missing baseline, or list the refused last entry twice."""
    floors(revit)
    revit.document_changes = True
    host = server("auto", auto_budget=3)
    async with connect(host) as client:
        ids = card_ids(await call(client, "call", calls=entries(3)))
        original = revit.handler
        polls = 0

        def transient(request):
            nonlocal polls
            reply = original(request)
            if request["method"] == STATE and revit.change_seq == 2:
                polls += 1
                if polls <= failures:
                    if bad_reply == "error":
                        return revit.error(request["id"], -32000, "State unavailable")
                    del reply["result"]["change_seq"]
            return reply

        revit.handler = transient
        done = await call(client, "confirm", **ids)
    assert polls == 3  # Two post-write attempts and one independent pre-write check.
    assert [r["status"] for r in done["results"]] == ["done", "done", "done" if failures == 1 else "failed"]
    assert host.budget.used == sum("Floor.Create(" in r["params"].get("code", "") for r in revit.requests)
    if failures == 1:
        assert done["state"] == "answered" and host.budget.used == 3
    else:
        assert host.budget.used == 2 and done["results"][-1]["error"]["error"] == "card_changed"
        assert done["next"] == ("Entry 3 did not run; see results[2].error (zero-based index). "
                                "Entries 1-2 were kept. "
                                "Check the model, then send only the unrun entries as a new call.")


@pytest.mark.parametrize("other_watcher", ["batch", "observer"])
async def test_batch_checks_card_watcher_even_when_its_post_and_pre_revisions_match(server, revit, monkeypatch,
                                                                                   other_watcher):
    """Mutation: drop the card check against the current poll or the last watcher seen by another session."""
    revit.document_changes = True
    floors(revit)
    host = server("client")
    # This port has the snapshot document-ID guard, but no ConfirmReads watcher guard.
    monkeypatch.setattr(host.h.ports.revit, "checked_client", None)
    execute = host.h._execute
    async with connect(host) as client, connect(host) as observer:
        ids = card_ids(await call(client, "call", calls=entries()))
        original = revit.handler
        approved_watch = revit.watch_id

        def first_write(request):
            reply = original(request)
            if other_watcher == "batch" and "Floor.Create(" in request["params"].get("code", ""):
                revit.watch_id = "other-watcher"
            return reply

        async def observe_between(*args, **kwargs):
            result = await execute(*args, **kwargs)
            if kwargs["batch"]["index"] == 1:
                batch_watch = revit.watch_id
                revit.watch_id = approved_watch if other_watcher == "batch" else "other-watcher"
                await call(observer, "status")
                assert host.h.ports.writes.history.latest.watch_id == revit.watch_id
                revit.watch_id = batch_watch
            return result

        revit.handler = first_write
        monkeypatch.setattr(host.h, "_execute", observe_between)
        done = await call(client, "confirm", **ids)
    assert [r["status"] for r in done["results"]] == ["done", "failed"]
    assert done["results"][1]["error"]["error"] == "card_changed"
    assert sum("Floor.Create(" in r["params"].get("code", "") for r in revit.requests) == 1


@pytest.mark.parametrize("changed", [False, True])
async def test_outside_edit_before_confirmation_compares_fresh_project(server, revit, changed):
    """Mutation: treat any outside edit as approved or refuse an unchanged fresh fingerprint."""
    floors(revit)
    revit.document_changes = True
    async with connect(server("client")) as client:
        ids = card_ids(await call(client, "call", calls=entries()))
        revit.outside_edit(modified=[2])
        original = revit.handler

        def edited(request):
            if changed and "CategoryNames" in request["params"].get("code", ""):
                return revit.code_result(request["id"], {**SNAPSHOT_RESULT, "Levels": []})
            return original(request)

        revit.handler = edited
        done = await call(client, "confirm", **ids)
        assert done["state"] == ("partial" if changed else "answered")
        assert sum("Floor.Create(" in r["params"].get("code", "") for r in revit.requests) == (0 if changed else 2)


@pytest.mark.parametrize("field", ["title", "elevation"])
@pytest.mark.parametrize("checked_client", [True, False])
async def test_matching_clock_checks_batch_starting_fingerprint(server, revit, monkeypatch, field, checked_client):
    """H1: trust the clock before entry one or misclassify a failed starting fingerprint check."""
    floors(revit)
    revit.document_changes = True
    host = server("client")
    if not checked_client:
        monkeypatch.setattr(host.h.ports.revit, "checked_client", None)
    async with connect(host) as client:
        ids = card_ids(await call(client, "call", calls=entries()))
        change_snapshot_fingerprint(revit, field)
        done = await call(client, "confirm", **ids)
    first, second = done["results"]
    assert (first["status"], first["error"]["error"], second["status"]) == ("failed", "card_changed", "not_run")
    assert first["error"]["message"] == "The active project changed. Request a new card."
    assert "project_check" not in first and "project_check" not in first["error"]
    assert done["next"].endswith("Check the model, then send only the unrun entries as a new call.")
    assert not any("Floor.Create(" in r["params"].get("code", "") for r in revit.requests)
    row, = Ledger().recent()
    assert row["batch"]["index"] == 1 and row["success"] is False


@pytest.mark.parametrize("exc,check_model", [
    (ProjectCheckError(409, "card_changed", "Reworded project check"), True),
    (ApiError(409, "card_changed", ProjectCheckError.PROJECT_CHANGED), False),
    (ApiError(409, "document_changed", "Document detail from the port"), True),
    (ApiError(500, "snapshot_failed", "Snapshot detail from the port"), True),
    (OSError("I/O detail from the port"), False),
], ids=["reworded-marker", "same-display-text", "document-code", "snapshot-code", "os-error"])
async def test_batch_refusal_advice_uses_exception_type_or_code_and_references_the_error(server, revit, monkeypatch,
                                                                                        exc, check_model):
    """Classify by display text, drop either project code (Z14), leak the marker, or copy port text into next."""
    floors(revit)
    host = server("client")
    port = host.h.ports.revit

    async def fail_snapshot(*args):
        raise exc

    async with connect(host) as client:
        ids = card_ids(await call(client, "call", calls=entries(1)))
        monkeypatch.setattr(port, "checked_client", None)
        monkeypatch.setattr(port, "snapshot_now", fail_snapshot)
        refused = await call(client, "confirm", **ids)
    row, = refused["results"]
    assert row["status"] == "failed" and row["index"] == 1
    assert row["error"]["message"] == str(exc)
    assert "project_check" not in row and "project_check" not in row["error"]
    advice = ("Check the model, then send only the unrun entries as a new call." if check_model else
              "Re-sending the same entry will be refused until the cause is resolved.")
    assert refused["next"] == f"Entry 1 did not run; see results[0].error (zero-based index). {advice}"


@pytest.mark.parametrize("checked_client", [True, False])
async def test_batch_continues_after_its_own_write_changes_fingerprint(server, revit, monkeypatch, checked_client):
    """H1: compare later entries with the starting fingerprint or reuse it as their ledger fingerprint."""
    revit.document_changes = True
    floors(revit)
    host = server("client")
    if not checked_client:
        monkeypatch.setattr(host.h.ports.revit, "checked_client", None)
    async with connect(host) as client:
        card = await call(client, "call", calls=entries())
        original = revit.handler

        def first_write(request):
            reply = original(request)
            if "Floor.Create(" in request["params"].get("code", ""):
                revit.handler = original
                change_snapshot_fingerprint(revit, "elevation")
            return reply

        revit.handler = first_write
        done = await call(client, "confirm", **card_ids(card))
    assert [entry["status"] for entry in done["results"]] == ["done", "done"]
    second, first = [row["document"] for row in Ledger().recent()]
    assert first["fingerprint"] == card["card"]["snapshot_fingerprint"] != second["fingerprint"]
    assert [d["document_state"]["basis"] for d in (first, second)] == ["reread", "batch"]


@pytest.mark.parametrize("writer", ["external", "select_elements", "batch"])
async def test_silent_selection_change_refuses_pending_move(server, model, revit, writer):
    """H2: confirm a move using an unchanged selection_seq after a manual, single or batched API selection."""
    revit.document_changes = True
    revit.change_selection(42)
    original = revit.handler

    def selecting(request):
        code = request["params"].get("code", "")
        if "details = true" in code:
            return revit.code_result(request["id"], {"document_id": "doc-1", "items": [
                {"id": "99", "name": "Wall", "category": "OST_Walls", "family": "Basic", "level": "L1"}]})
        if ".SetElementIds(" in code:
            revit.selected = [99]
        return original(request)

    revit.handler = selecting
    async with connect(server("ask"), accepting([])) as client:
        model.script("planner", tool_turn(run({"x": 50, "y": 0, "z": 0}, "move_elements")))
        pending = await call(client, "request", message="Move my selection 50 mm.")
        assert pending["card"]["spec"]["selection"]["element_ids"] == [42]
        if writer == "external":
            revit.selected = [99]
        else:
            entry = {"tool": "select_elements", "params": {"element_ids": "99", "mode": "replace"}}
            if writer == "batch":
                selected = await call(client, "confirm", **card_ids(await call(client, "call", calls=[entry])))
                assert selected["results"] == [dict(index=1, ids=[4242])]
                assert batch_evidence(Ledger().recent()[0])["execution"]["success"]
            else:
                assert (await call(client, "call", **entry))["execution"]["success"]
        assert revit.selected == [99] and (revit.selection_seq, revit.change_seq) == (1, 0)
        refused = await call(client, "confirm", **card_ids(pending))
        assert refused.get("code") == "selection_changed", refused
    assert not any("MoveElements(" in r["params"].get("code", "") for r in revit.requests)


async def test_order_values_and_derived_marks_bind_confirmation_to_entire_card(server, revit):
    """Mutation: hash only the first entry, ignore ordering or marks, or trust a modified stored proposal."""
    host = server("client")
    floors(revit)
    async with connect(host) as client:
        ids = card_ids(await call(client, "call", calls=entries()))
        pending = host.h.find_session(ids["session_id"]).ready_card[1]
        for mutation in ("order", "params", "derived"):
            altered = deepcopy(pending)
            if mutation == "order":
                altered["entries"].reverse()
            elif mutation == "params":
                altered["entries"][1]["params"]["width"] += 1
            else:
                altered["entries"][1]["derived"] = ["x"]
            assert BatchSpec.model_validate(altered).spec_hash() != ids["card_id"]
        pending["entries"].reverse()
        refused = await call(client, "confirm", **ids)
        assert refused["confirm"]["reason"] == "card_changed" and not Ledger().recent()


async def test_decline_expired_form_and_once_leave_future_batches_unapproved(server, revit):
    """Mutation: consume a late form, change its card on retry, or turn once into a standing grant."""
    host = server(form_wait=120)
    floors(revit)
    async with designer(host, accepting([]), protocol="2026-07-28") as client:
        ids = card_ids(await call(client, "call", calls=entries()))

        async def prompt(**retry):
            return await client.session.call_tool("harness_confirm", ids, allow_input_required=True, **retry)

        def reply(ticket, decision):
            return {"request_state": ticket.request_state, "input_responses": {
                "approve": types.ElicitResult(action="accept", content={"decision": decision})}}

        ticket = await prompt()
        host.issued[ticket.request_state].expires = asyncio.get_running_loop().time() - 1
        late = (await prompt(**reply(ticket, "once"))).structured_content
        assert late["code"] == "approval_unanswered" and late["card"]["card_id"] == ids["card_id"]
        declined = (await prompt(**reply(await prompt(), "decline"))).structured_content
        assert declined["confirm"]["reason"] == "declined" and not Ledger().recent()
        assert (await prompt(**reply(await prompt(), "once"))).structured_content["state"] == "answered"
        ids = card_ids(await call(client, "call", calls=entries()))
        assert "approve" in (await prompt()).input_requests and len(Ledger().recent()) == 2
        await call(client, "decline", session_id=ids["session_id"])
        assert (await call(client, "confirm", **ids))["code"] == "not_ready" and not host.grants


@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
@pytest.mark.parametrize("derived,changed_options", [(False, False), (True, False), (False, True)],
                         ids=["stated", "derived", "changed-options"])
@pytest.mark.parametrize("decision", ["decline", "once", "expired", "missing"])
async def test_card_ticket_decides_before_a_new_or_renewed_grant(server, revit, monkeypatch, batch, derived,
                                                                 changed_options, decision):
    """P13/P23: let a renewed grant override a refusal, expiry or stale once, or drop the resumed call's card."""
    host = server()
    revit.document_changes = True
    floors(revit)
    calls = entries(3 if batch else 1)
    if derived:
        calls[-1]["derived"] = ["x"]
    async with designer(host, accepting([]), protocol="2026-07-28") as client:
        if batch:
            if not changed_options:
                host.grants.add("*")
                host.granted_runs = 18
            args = card_ids(await call(client, "call", calls=calls))
            tool = "harness_confirm"
        else:
            args = calls[0]
            tool = "harness_call"

        async def invoke(ticket=None, **answer):
            return await client.session.call_tool(tool, args, allow_input_required=True,
                                                  request_state=ticket.request_state if ticket else None,
                                                  input_responses=answer or None)

        with monkeypatch.context() as restricted:
            if changed_options:
                restricted.setattr(host, "grantable", lambda *args: False)
            ticket = await invoke()
        prompt = ticket.input_requests["approve"].params
        if changed_options:
            assert not host.grants and approval_options(prompt) == {"decline", "once"}
        card_id = args["card_id"] if batch else host.issued[ticket.request_state].binding["card_id"]
        host.grants.add("*")
        host.service.grant_budget.renew()
        if decision == "expired":
            host.issued[ticket.request_state].expires = asyncio.get_running_loop().time() - 1
        revit.requests.clear()
        content = {} if decision == "missing" else {"decision": "once" if decision == "expired" else decision}
        reply = types.ElicitResult(action="accept", content=content)
        response = await invoke(ticket, approve=reply)
        assert ticket.request_state not in host.issued
        if changed_options and decision == "once":
            fresh = response
            assert isinstance(fresh, types.InputRequiredResult) and fresh.request_state != ticket.request_state
            current = fresh.input_requests["approve"].params
            assert current.message == prompt.message and approval_options(current) == {"decline", "once", "all"}
            assert not revit.requests and not Ledger().recent() and host.granted_runs == 0
            response = await invoke(fresh, approve=reply)
        done = response.structured_content
        assert host.grants == {"*"} and host.granted_runs == 0
        assert not done.get("granted") and not done.get("agent_reviewed")
        if decision == "once":
            assert done["state"] == "answered"
            if not batch:
                assert done["card"]["card_id"] == card_id
            assert sum("Floor.Create(" in r["params"].get("code", "") for r in revit.requests) == len(calls)
            assert [row["confirmed_by"] for row in Ledger().recent()] == ["designer:mcp-call"] * len(calls)
        else:
            assert done["confirm"]["reason"] == ("approval_unanswered" if decision == "expired" else "declined")
            assert not revit.requests and not Ledger().recent()


async def test_card_keeps_complete_display_lines_and_refuses_an_oversized_card(server, revit):
    """Mutation: cut escaped params or display lines, hide derived marks, or publish a card over 60,000 characters."""
    host = server()
    values = ['A"\\' * 790, 'B"\\' * 790]
    calls = [{"tool": "create_level", "params": {"name": text, "elevation": i}, "derived": ["name"]}
             for i, text in enumerate(values)]
    async with connect(host, accepting([])) as client:
        card = (await call(client, "call", calls=calls))["card"]
        assert len(json.dumps(card, ensure_ascii=False)) <= 60_000
        for entry, supplied in zip(card["entries"], calls):
            assert entry["params"] == supplied["params"] and entry["derived"] == ["name"]
            assert json.dumps(supplied["params"]["name"]) in "\n".join(entry["lines"])
        refused = await call(client, "call", calls=calls * 5)
        assert refused["code"] == "invalid_args" and "60000" in refused["text"]
        assert "card" not in refused and not Ledger().recent()


async def test_batch_form_shows_whole_defaults_and_counts_omitted_entries(server, revit):
    """Only cut between entries. Preserve every derived mark on the card."""
    host, prompts = server(), []
    port = host.h.ports.revit
    name = "annotate_floor"
    params = [{"name": f"field_{i}", "type": "string", "default": "abcdef" * 50} for i in range(3)]
    params.extend([{"name": "note", "type": "string", "default": "ok"}, {"name": "tag", "type": "string"}])
    port.store.solidify(name=name, code="return 1;", description="Annotate a floor", parameters=params)
    port.new_tools.trust(port.store, name)
    calls = [{"tool": name, "params": {"tag": str(i)}, "derived": ["tag"]} for i in range(20)]
    async with connect(host, accepting(prompts, {"decision": "decline"})) as client:
        oversize = await call(client, "call", calls=calls)
        assert len(oversize["card"]["entries"]) == 20 and not prompts
        assert (await call(client, "confirm", **card_ids(oversize)))["confirm"]["reason"] == "declined"
        message = prompts.pop().message
        shown = message.count(". Tool: ")
        assert 0 < shown < 20 and len(message) <= 30_000
        assert f"{20 - shown} more entries" in message and "[cut by the host:" in message
        assert message.count("agent:derived") == shown
        assert f'{shown}. Tool: {name}' in message and 'tag = "19"' not in message
        card = await call(client, "call", calls=calls[:5])
        refused = await call(client, "confirm", **card_ids(card))
    assert refused["confirm"]["reason"] == "declined" and not Ledger().recent()
    prompt, = prompts
    assert "5 writes" in prompt.requested_schema["title"]
    assert "5 writes" in prompt.requested_schema["properties"]["decision"]["title"]
    assert len(prompt.message) <= 30_000 and prompt.message.count('field_0 = "' + "abcdef" * 50 + '"') == 5
    assert prompt.message.count('  note = "ok" (default, not set by the request)') == 5
    headers = [line for line in prompt.message.splitlines() if ". Tool: " in line]
    assert headers == [f"{i}. Tool: {name}" for i in range(1, 6)]
    marked = [line for line in prompt.message.splitlines() if "agent:derived" in line]
    assert marked == [f'  tag = "{i}" (source: agent, agent:derived)' for i in range(5)]


@pytest.mark.parametrize("batch", [False, True])
async def test_kept_tool_counts_supplied_values_and_remaining_defaults_once(batch, server, revit):
    """Mutation: skip a kept tool or batch entry, omit defaults, or count both a default and its override."""
    host, prompts = server(), []
    port = host.h.ports.revit
    name = "outline_floor"
    parameters = [{"name": f"loop{i}", "type": "string", "default": str(i) * 3998} for i in range(4)]
    parameters.append({"name": "end", "type": "int"})
    port.store.solidify(name=name, code='return "{loop0}";', parameters=parameters, description="Use the floor loops")
    port.new_tools.trust(port.store, name)
    async with connect(host, accepting(prompts, {"decision": "decline"})) as client:
        async def invoke(value):
            entry = {"tool": name, "params": {"loop0": value, "end": 1}, "derived": ["loop0"]}
            return await call(client, "call", **({"calls": [entry]} if batch else entry))

        for value, message in (("x" * 3999, "4001 characters as JSON; the limit is 4000"),
                               ("x" * 3998, "16001 characters as JSON; the limit is 16000")):
            refused = await invoke(value)
            assert refused["code"] == "invalid_args" and message in refused["text"]
            assert "several calls" in refused["text"] and "card" not in refused
        assert not revit.requests and not prompts
        # A batch form also includes its omitted defaults in a separate summary.
        value = "x" * 3997
        result = await invoke(value)
        if batch:
            result = await call(client, "confirm", **card_ids(result))
        assert result["confirm"]["reason"] == "declined"
        prompt = prompts[0].message.replace("\n    | ", "")
        assert json.dumps(value) in prompt and json.dumps(parameters[-2]["default"]) in prompt


async def test_read_batch_refuses_oversize_parameter_before_reading_any_entry(server, revit):
    """Mutation: validate sizes only on write paths or after dispatching the earlier read."""
    async with connect(server()) as client:
        result = await call(client, "call", calls=[{"tool": "query_levels", "params": {}},
                            {"tool": "count_by_level", "params": {"category": "x" * 3999}}])
        assert result["code"] == "invalid_args" and "4001 characters as JSON; the limit is 4000" in result["text"]
        assert not revit.requests and not Ledger().recent()


async def test_single_pack_proposal_counts_displayed_defaults_before_contacting_revit(server, revit):
    """Mutation: limit raw JSON only, or wait until a grant or prompt to refuse oversized pack data."""
    host = server()
    port = host.h.ports.revit
    value = "\u200b" * 3998
    port.store.solidify(name="tag_floor", code='return "{tag}";', description="Tag a floor",
                        parameters=[{"name": "tag", "type": "string", "default": value}])
    port.new_tools.trust(port.store, "tag_floor")
    async with connect(host, accepting([])) as client:
        refused = await call(client, "call", tool="tag_floor", params={})
        spec = CardSpec(task="tag_floor", action={"kind": "run_tool", "tool": "tag_floor"}, parameters=[], language="en")
        prompt = mcp_server.approval_prompt(spec, port.store.load("tag_floor"), host.redactor, structured=True)
        size = len(prompt)
        assert size > 2 * 3998 * 6
        assert refused["code"] == "invalid_args" and f"{size} characters" in refused["text"]
        assert "30000" in refused["text"] and "split it across calls" in refused["text"]
        assert "card" not in refused and not revit.requests and not Ledger().recent()


async def test_many_default_fields_cut_only_the_prompt(server, revit):
    """The full spec and its hash cover the entries beyond the display cap."""
    host, prompts = server(), []
    port = host.h.ports.revit
    name = "tag_floor"
    params = [{"name": f"annotation_field_{i}", "type": "string", "default": "x"} for i in range(40)]
    port.store.solidify(name=name, code="return 1;", description="Tag a floor", parameters=params)
    port.new_tools.trust(port.store, name)
    async with connect(host, accepting(prompts, {"decision": "decline"})) as client:
        calls = [{"tool": name, "params": {}}] * 10
        first = await call(client, "call", calls=calls)
        await call(client, "confirm", **card_ids(first))
        assert "[cut by the host:" in prompts[0].message and len(prompts[0].message) <= 30_000
        calls[-1] = dict(tool=name, params={"annotation_field_39": "changed"})
        second = await call(client, "call", calls=calls)
        assert card_ids(first)["card_id"] != card_ids(second)["card_id"]
        assert len(second["card"]["entries"]) == 10
    assert not Ledger().recent()


async def test_shortened_write_receipts_retain_each_complete_redacted_copy(server, revit):
    """Mutation: bound only reads, discard full write results, or charge the total limit before adding the envelope."""
    host = server("client")
    floors(revit)
    original = revit.handler
    text = 'some "floor"\\data' * 4000

    def large(request):
        if "Floor.Create(" in request["params"].get("code", ""):
            return revit.code_result(request["id"], {"ElementId": 4242, "Message": text})
        return original(request)

    revit.handler = large
    async with connect(host) as client:
        done = await call(client, "confirm", **card_ids(await call(client, "call", calls=entries(12))))
        assert done["state"] == "answered" and len(json.dumps(done, ensure_ascii=False)) <= 200_000
        for index, row in enumerate(done["results"], 1):
            assert row["cut"] and row["status"] == "done" and len(json.dumps(row, ensure_ascii=False)) <= 20_000
            ident = row["execution"]["evidence_id"]
            full = json.loads((Ledger().directory / f"batch-{ident}.json").read_text(encoding="utf-8"))
            assert full["index"] == index and full["execution"]["result"]["Message"] == text


async def test_failed_write_preserves_large_unsent_entry_without_a_ledger_run(server, revit, monkeypatch):
    """Mutation: index a nonexistent receipt while cutting a not_run row, or manufacture a token for it."""
    host = server("client")
    monkeypatch.setattr(batch_results, "BATCH_ENTRY_CHARS", 2000)
    calls = [*entries(1), {"tool": "create_level", "params": {"name": "Z" * 3000, "elevation": 5000}}]
    floors(revit)
    original = revit.handler

    def fail_first(request):
        if "Floor.Create(" in request["params"].get("code", ""):
            return revit.code_result(request["id"], "failed", success=False)
        return original(request)

    revit.handler = fail_first
    async with connect(host) as client:
        done = await call(client, "confirm", **card_ids(await call(client, "call", calls=calls)))
        assert done["state"] == "partial" and len(Ledger().recent()) == 1
        row = done["results"][1]
        assert row["cut"] and row["status"] == "not_run" and len(json.dumps(row)) <= 2000
        full = Ledger().directory / f"batch-{row['evidence_id']}.json"
        assert json.loads(full.read_text(encoding="utf-8"))["params"] == calls[1]["params"]


async def test_newer_confirm_spending_budget_cannot_leave_a_half_funded_batch(server, revit):
    """Mutations: reserve each entry late or mark a spent auto budget as a designer grant."""
    floors(revit)
    host = server("auto", auto_budget=3)
    async with connect(host) as client:
        first = card_ids(await call(client, "call", calls=entries()))
        second = card_ids(await call(client, "call", calls=entries()))
        done = await call(client, "confirm", **second)
        assert done["state"] == "answered" and "granted" not in done
        refused = await call(client, "confirm", **first)
        assert refused["confirm"]["reason"] == "auto_budget" and host.budget.used == len(Ledger().recent()) == 2


async def test_budget_spent_during_preparation_prevents_card_release(server, revit, monkeypatch):
    """W8: omit the second capacity check after binding live choices."""
    floors(revit)
    host = server("auto", auto_budget=3)
    prepare = host.h.prepare_batch
    async with connect(host) as client, connect(host) as other:
        earlier = card_ids(await call(other, "call", calls=entries()))

        async def spend_while_preparing(*args):
            batch = await prepare(*args)
            assert (await call(other, "confirm", **earlier))["state"] == "answered"
            return batch

        monkeypatch.setattr(host.h, "prepare_batch", spend_while_preparing)
        refused = await call(client, "call", calls=entries())
        assert refused["code"] == "auto_budget" and "card" not in refused
        assert not host.service.has_pending_card(refused["session_id"])
    assert host.budget.used == len(Ledger().recent()) == 2


async def test_kept_tools_can_share_a_card_and_cannot_change_before_dispatch(server, revit):
    """Mutation: ban a matching keep, run a replaced template, or skip independent entry eligibility."""
    host = server("client")
    port = host.h.ports.revit
    floors(revit)
    name = "kept_mark"
    port.store.solidify(name=name, code="return 1;", description="Kept test pack")
    port.new_tools.trust(port.store, name)
    calls = [{"tool": name, "params": {}}, *entries(1)]
    async with connect(host) as client:
        done = await call(client, "confirm", **card_ids(await call(client, "call", calls=calls)))
        assert [r["status"] for r in done["results"]] == ["done", "done"]
        ids = card_ids(await call(client, "call", calls=calls))
        port.store.solidify(name=name, code="return 2;", description="Replacement")
        revit.requests.clear()
        refused = await call(client, "confirm", **ids)
        assert [r["status"] for r in refused["results"]] == ["failed", "not_run"] and not revit.requests


@pytest.mark.parametrize("mode", ["client", "ask"])
async def test_keep_revoked_after_card_blocks_execution_and_prompt(server, revit, mode):
    """W21/W15: skip the keep check, show an ask-mode form, or report a revoked keep as a project change."""
    host, prompts = server(mode), []
    port = host.h.ports.revit
    name = "revoked_mark"
    port.store.solidify(name=name, code="return 41;", description="Kept test pack")
    port.new_tools.trust(port.store, name)
    calls = [{"tool": name, "params": {}}] * 2
    async with connect(host, accepting(prompts)) as client:
        ids = card_ids(await call(client, "call", calls=calls))
        port.new_tools.untrust(name)
        revit.requests.clear()
        refused = await call(client, "confirm", **ids)
    if mode == "client":
        assert [r["status"] for r in refused["results"]] == ["failed", "not_run"]
        assert refused["results"][0]["error"]["message"] == "tool not built in"
        assert refused["next"] == ("Entry 1 did not run; see results[0].error (zero-based index). Entries 1-2 were not run. "
                                   "Re-sending the same entry will be refused until the cause is resolved.")
    else:
        assert refused["confirm"]["reason"] == "card_changed" and not Ledger().recent()
    assert not prompts and not revit.requests


async def test_kept_code_with_replaced_preconditions_fails_approved_pack_hash(server, revit):
    """W4: execute a changed pack or recommend re-sending it as though the project check failed."""
    host = server("client")
    port = host.h.ports.revit
    pack = {"name": "kept_conditions", "code": "return 42;", "description": "Kept test pack"}
    port.store.solidify(**pack)
    port.new_tools.trust(port.store, pack["name"])
    async with connect(host) as client:
        ids = card_ids(await call(client, "call", calls=[{"tool": pack["name"], "params": {}}]))
        port.store.solidify(**pack, preconditions=[{"kind": "levels_min", "value": 1}])
        revit.requests.clear()
        refused = await call(client, "confirm", **ids)
    row, = refused["results"]
    assert row["status"] == "failed" and row["error"]["error"] == "card_changed"
    assert row["error"]["message"] == "The approved pack kept_conditions changed." and not revit.requests
    assert refused["next"] == ("Entry 1 did not run; see results[0].error (zero-based index). "
                               "Re-sending the same entry will be refused until the cause is resolved.")


async def test_batch_all_choice_charges_only_later_granted_entries(server, revit):
    """H4: charge the batch that grants, treat all as once, or charge later batches as one run."""
    host, prompts = server(), []
    floors(revit)
    async with connect(host, accepting(prompts, {"decision": "all"})) as client:
        first = await call(client, "confirm", **card_ids(await call(client, "call", calls=entries())))
        second = await call(client, "confirm", **card_ids(await call(client, "call", calls=entries())))
        assert first["state"] == second["state"] == "answered" and second["granted"]
        assert "granted" not in first and not host.grants and len(prompts) == 1 and host.granted_runs == 2
        assert [r["confirmed_by"] for r in Ledger().recent()] == ["designer:mcp-call-grant"] * 2 + ["designer:mcp-call"] * 2


async def test_never_mode_cannot_confirm_a_batch_and_auto_honours_owner_exclusions(server, revit, monkeypatch):
    """Mutation: let batch confirmation bypass never mode or dispatch an owner-excluded auto entry."""
    floors(revit)
    async with connect(server("never")) as client:
        card = await call(client, "call", calls=entries())
        assert card["card"]["confirm"]["reason"] == "never"
        assert (await call(client, "confirm", **card_ids(card)))["confirm"]["reason"] == "never"
    monkeypatch.setenv("AUTO_RUN_EXCLUDE", "create_floor")
    revit.requests.clear()
    async with connect(server("auto")) as client:
        denied = await call(client, "call", calls=entries())
        assert denied["code"] == "excluded_tool" and not revit.requests and not Ledger().recent()


async def test_exhausted_auto_budget_cannot_hide_a_derived_write_refusal(server, revit):
    """Mutation: test capacity before the single-call rule for an unattended derived write."""
    async with connect(server("auto", auto_budget=0)) as client:
        denied = await call(client, "call", calls=[{**entries(1)[0], "derived": ["x"]}])
        assert denied["code"] == "lean_needs_person" and not revit.requests and not Ledger().recent()


async def test_observed_document_switch_cannot_be_hidden_by_returning_to_original(server, revit):
    """Mutation: forget a different document observed after the first write when the next poll sees the original."""
    floors(revit)
    revit.document_changes = True
    host = server("client")
    async with connect(host) as client:
        ids = card_ids(await call(client, "call", calls=entries()))
        original = revit.handler
        polls = 0

        def briefly_switched(request):
            nonlocal polls
            reply = original(request)
            if request["method"] == STATE:
                polls += 1
                if polls == 2:
                    reply["result"]["document_id"] = "other-document"
            return reply

        revit.handler = briefly_switched
        done = await call(client, "confirm", **ids)
        assert [row["status"] for row in done["results"]] == ["done", "failed"]
        assert done["results"][1]["error"]["error"] == "card_changed"
