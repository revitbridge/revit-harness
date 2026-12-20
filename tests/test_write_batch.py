"""Write batches over MCP and the private TCP fake."""
import asyncio
import json
from collections import Counter
import pytest
from mcp import types
from revit_bridge.evidence.ledger import Ledger
from revit_harness import batch_results
from revit_harness.project_grants import project_from_roots
from tests.test_document_changes import CAPS, CHANGES, CODE, FLOOR, STATE, change_snapshot_fingerprint, floors
from tests.test_grants_and_review import accepting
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


@pytest.mark.parametrize("scope", ["project"])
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


async def test_unattended_rejects_one_derived_entry_before_any_revit_contact(server, revit):
    """Mutation: approve the derived sibling, spend its reservation, or refuse the all-stated batch."""
    mode = "auto"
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


async def test_grant_with_two_runs_left_prompts_for_three_writes(server, revit):
    """H4: refuse an unaffordable grant batch or route its marked entry to agent review."""
    floors(revit)
    host, prompts = server(), []
    host.grants.add("*")
    host.granted_runs = 18
    calls = entries(3)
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


@pytest.mark.parametrize("exc,check_model", [(OSError("I/O detail from the port"), False)], ids=["os-error"])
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


@pytest.mark.parametrize("batch,derived,changed_options,decision", [
    (False, False, False, "once"),
    (True, True, False, "once"),
    (True, False, True, "once"),
    (True, False, False, "decline"),
    (True, True, False, "expired"),
    (True, False, False, "missing"),
])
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


@pytest.mark.parametrize("mode,count", [("ask", 51), ("auto", 3)])
async def test_entire_batch_must_fit_write_and_remaining_run_limits(server, revit, mode, count):
    """Mutation: count a batch as one run, truncate entry 51, or issue an unaffordable card."""
    host = server(mode, auto_budget=2 if mode == "auto" else None)
    host.granted_runs = 18
    async with connect(host) as client:
        refused = await call(client, "call", calls=entries(count))
        assert refused["code"] == ("invalid_args" if count == 51 else "auto_budget")
        assert "card" not in refused and not revit.requests and not Ledger().recent()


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
