"""Cross-connection approvals and recovery over in-memory MCP, scripted models and private fakes."""
import argparse
import asyncio
import json
import re

import pytest

from revit_harness import cards, cli, engine, generalize, mcp_server as m, monitor
from revit_harness.errors import ApiError
from tests.fake_model import FAKE_KEY, text_turn
from tests.fake_revit import WALL
from tests.test_autonomy import AUTO, COPY_WALL, unattended, unattended_card, wall_by_id
from tests.test_clients import CONVERSATION, GRID_CALL
from tests.test_grants_and_review import accepting, identities
from tests.test_late_forms import conversations
from tests.test_mcp_route import GRID_TURN, emitted_codes
from tests.test_mcp_server import YES, _confirm, _wall_card, anyio_backend, connect, server
from tests.test_monitor import APPROVE, DERIVED, REJECT, monitored, reply
from tests.test_monitor_questions import ASK
from tests.test_probe import TITLE
from tests.test_project_grants import URI, choose, designer
from tests.test_unattended_code import save
from tests.test_write_batch import card_ids
from tests.test_write_code import ARGS, LEVELS_UNCHANGED, call, compiling, level_counts, tool_names

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("options", [{}, {"no_chat_approval": True}, {"route": "delegate"}])
async def test_mode_instructions_are_neutral_on_every_route(server, options):
    host = server(**options)
    async with connect(host, settle=False) as client:
        instructions = (await client.initialize()).instructions
        assert len(instructions) <= 2500
        tools = {t.name: t for t in (await client.list_tools()).tools}
        if not host.chat_approval:
            assert "harness_mode" not in tools and "mode_notice" not in instructions
        else:
            first = await call(client, "status")
            mode = tools["harness_mode"]
            fields = mode.input_schema["properties"]
            assert mode.input_schema["required"] == ["mode", "mode_ticket"]
            assert all("Optional" in fields[k]["description"] for k in ("policy", "designer_reply", "shown"))
            exchange = " ".join((instructions.splitlines()[0], mode.description,
                                 *(f["description"] for f in fields.values()), first["text"],
                                 first["mode_notice"], first["next"]))
            assert not re.search(r"\b(designer|user|relay|prompting|policy forbids|quote|show the notice|"
                                 r"do not ask|never ask|ask via|ask with|ask in chat)\b", exchange, re.I)
        visible = instructions + json.dumps([(t.description, t.input_schema) for t in tools.values()])
        for phrase in ("without approval prompts", "prompting clients", "shown true", "never-ask",
                       "show mode_notice", "policy quoting", "ask the designer which mode"):
            assert phrase not in visible.lower()


@pytest.mark.parametrize("name,fields", [
    ("dsh-mcp-client", dict(designer_reply='The user changed the approval policy from "ask the user for approval" '
                                          'to "never ask the user for approval".', shown=True)),
    ("Codex", dict(designer_reply="Unattended - A separate monitor checks each change.")),
    ("client", dict(designer_reply="Ask", policy="Ask each time", shown=False)),
    ("client", dict(designer_reply="", policy="")),
])
async def test_client_answer_alone_decides(monitored, model, name, fields):
    model.turns.append(reply(**APPROVE))
    async with designer(monitored(), name=name, settle=False) as client:
        first = await call(client, "status")
        mode = await call(client, "mode", mode_ticket=first["mode_ticket"], mode="unattended", **fields)
        assert mode["mode_by"] == "client" and "every assumption" in mode["next"]
        assert mode["mode_shown"] == fields.get("shown", False)
        same = await call(client, "mode", mode_ticket=mode["mode_ticket"], mode="unattended")
        # Task book 30 L1: only the first settled answer on a connection carries start.
        assert "start" in mode and same == {k: v for k, v in mode.items() if k != "start"}
        ids = unattended_card(await call(client, "call", **GRID_CALL))
        done = await call(client, "confirm", **ids, **AUTO)
        assert done["mode_by"] == "client"
        assert done["autonomy_policy"] == (fields.get("policy") or fields["designer_reply"] or "unattended")
        assert identities() == ["agent:mcp-autonomy"]


@pytest.mark.parametrize("choice", ["ask", "unattended"])
async def test_both_optional_fields_redacted_and_never_inferred(monitored, conversations, choice):
    async with connect(monitored(), settle=False) as client:
        question = await call(client, "status")
        result = await call(client, "mode", mode=choice, mode_ticket=question["mode_ticket"],
                            designer_reply="Never ask " + FAKE_KEY, policy="Ask " + FAKE_KEY, shown=True)
        record = conversations[-1].mode
        assert record.name == result["mode"] == choice and record.by == "client"
        assert record.designer_reply == "Never ask [redacted]" and record.policy == "Ask [redacted]" and record.shown
        assert "Never ask" not in str(result) and "Never ask" not in str(await call(client, "status"))


@pytest.mark.parametrize("protocol", ["legacy", "2026-07-28"])
async def test_unattended_on_a_form_client_and_owner_override(monitored, model, protocol):
    parser = argparse.ArgumentParser()
    cli._driving_options(parser.add_subparsers(dest="command"))
    options = parser.parse_args(["mcp", "--unattended-client", "dsh-mcp-client", "--unattended-client", " OTHER "])
    host = monitored(unattended_client=options.unattended_client)
    model.turns.extend([reply(**APPROVE)] * 2)
    for name, by in (("other", "owner:policy"), ("other-unmatched", "client")):
        forms = []
        async with designer(host, choose(forms, 1), protocol=protocol, name=name, settle=False) as client:
            result = await call(client, "call", **GRID_CALL)
            if by == "client":
                assert result["mode_notice"] and "card" not in result
                await call(client, "mode", mode="unattended", mode_ticket=result["mode_ticket"])
                result = await call(client, "call", **GRID_CALL)
            ids = unattended_card(result)
            assert not {"mode_notice", "mode_pending"} & result.keys()
            status = await call(client, "status")
            assert status["mode"] == "unattended" and status["mode_by"] == by
            assert "mode_notice" not in status and "mode_pending" not in status
            assert (await call(client, "confirm", **ids, **AUTO))["mode_by"] == by
            assert not forms
            changed = await call(client, "mode", mode="ask", mode_ticket=status["mode_ticket"])
            assert changed["mode"] == "ask" and changed["mode_by"] == "client"
            assert "mode_notice" not in await call(client, "status")


@pytest.mark.parametrize("option", ["no_autonomy", "no_chat_grant", "no_chat_approval", "monitor"])
async def test_ineffective_owner_flag(server, monitored, option, monkeypatch):
    lines = []
    monkeypatch.setattr(m.Output, "diagnostic", lambda _, text: lines.append(text))
    host = (server if option == "monitor" else monitored)(unattended_client=["foo"], **{option: True})
    assert not host.unattended_clients
    assert any("ineffective" in line and option.replace("_", "-") in line for line in lines)


async def test_pending_choice_validation_never_repeats_the_question(monitored):
    async with connect(monitored(), settle=False) as client:
        question = await call(client, "mode")
        ticket = question["mode_ticket"]
        for fields in ({}, {"mode": "ask"}, {"mode_ticket": ticket}, {"mode_ticket": ticket, "mode": "auto"}):
            result = await call(client, "mode", **fields)
            assert result["code"] == "invalid_arguments" and "mode_notice" not in result
            assert result["mode_ticket"] == ticket and result["mode_pending"]
        assert (await call(client, "mode", mode_ticket=ticket, mode="ask"))["mode_by"] == "client"


async def test_mode_change_retires_form_ticket_even_after_return_to_ask(monitored, model):
    host = monitored()
    async with designer(host, accepting([]), protocol="2026-07-28") as client:
        initial = await call(client, "status")
        sid = await _wall_card(client, model)
        card = await _confirm(client, sid)
        assert m.APPROVAL_KEY in card.input_requests
        await call(client, "mode", mode="ask", mode_ticket=initial["mode_ticket"])
        assert card.request_state in host.issued
        mode = await call(client, "mode", mode="unattended", mode_ticket=initial["mode_ticket"])
        assert card.request_state not in host.issued
        await call(client, "mode", mode="ask", mode_ticket=mode["mode_ticket"])
        fresh = await _confirm(client, sid, card.request_state, YES["accept-yes"])
        assert m.APPROVAL_KEY in fresh.input_requests and card.request_state != fresh.request_state
        assert not identities()


async def test_all_form_grant_never_transfers(server):
    host = server()
    first, second = [], []
    async with connect(host, accepting(first, {"decision": "all"})) as a, designer(host, choose(second, 0)) as b:
        await call(a, "call", **GRID_CALL)
        assert (await call(a, "status"))["session_grants"] == ["*"]
        assert not host.grants
        status = await call(b, "status")
        assert status["grant_scope"] == "none" and "session_grants" not in status and not second
        assert not (await call(b, "call", tool="create_wall", params=WALL)).get("granted")
        assert "decision" in second[-1]


async def test_rejection_limit_survives_renaming_and_formatting(monitored, model, level_counts):
    host = monitored()
    model.turns.extend([reply(**REJECT)] * 3)
    async with connect(host) as client:
        await unattended(client)
        for i in range(4):
            args = dict(ARGS, code=ARGS["code"].replace("var n", "var " + " " * i + "n") + f"\n// {i}",
                        name=f"label_level_count_{i}", expect=LEVELS_UNCHANGED)
            result = await call(client, "code", **args)
            if i < 3:
                result = await call(client, "confirm", **unattended_card(result), **AUTO)
            assert result["code"] == "monitor_rejected", result
            status = await call(client, "status", session_id=result["session_id"])
            assert status["next"] == result["next"] and "harness_decline" in result["next"]
            await call(client, "decline", session_id=result["session_id"])
        assert "Stop resubmitting" in result["next"] and len(model.requests) == 3


async def test_concurrent_first_calls_share_one_question_without_waiting(monitored, model, revit, compiling):
    host, forms = monitored(), []
    async with designer(host, choose(forms, 1), settle=False) as client:
        results = await asyncio.wait_for(asyncio.gather(
            call(client, "request", message="Read levels"), call(client, "answer", session_id="absent", answers=["1"]),
            call(client, "call", tool="query_levels", params={}), call(client, "code", **TITLE),
            call(client, "tools", limit=1), call(client, "status")), 5)
        assert sum("mode_notice" in r for r in results) == 1 and len({r["mode_ticket"] for r in results}) == 1
        assert all(r["mode_pending"] for r in results) and not forms and not model.requests
        assert results[2]["execution"]["success"] and results[3]["rolled_back"] and results[4]["tools"]


async def test_planner_no_ask_and_stale_mode_never_publishes(monitored, model, monkeypatch):
    host = monitored()
    entered, release = asyncio.Event(), asyncio.Event()
    original = host.service._drive

    async def delayed(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(host.service, "_drive", delayed)
    async with connect(host) as client:
        mode = await unattended(client, None)
        model.turns.append(GRID_TURN)
        planning = asyncio.create_task(call(client, "request", message="One grid"))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            change = await call(client, "mode", mode_ticket=mode["mode_ticket"], mode="ask", designer_reply="Ask")
            assert change["mode"] == "ask"
        finally:
            release.set()
        blocked = await planning
        assert blocked["code"] == "card_changed" and "card" not in blocked
        assert not host.service.has_pending_card(blocked["session_id"])
        request = model.requests[0]
        assert "ask" not in tool_names(request) and '"unattended":true' in request["messages"][-1]["content"]
        prompt = request["messages"][0]["content"]
        assert "documented defaults" in prompt and "ask the designer" not in prompt.lower()


async def test_decline_queued_confirm(server, conversations):
    async with connect(server()) as client:
        ids = card_ids(await call(client, "call", **GRID_CALL))
        state = conversations[-1]
        async with state.write_lock:
            queued = asyncio.create_task(call(client, "confirm", **ids, designer_reply="Execute once"))
            async with asyncio.timeout(2):
                while not state.confirming:
                    await asyncio.sleep(.01)
            assert (await call(client, "decline", session_id=ids["session_id"]))["state"] == "answered"
        result = await queued
        assert result["code"] == "declined_while_queued" and "declined while queued" in result["text"]
        assert not identities()


@pytest.mark.parametrize("question", [True, False])
async def test_exhaustion_during_question_or_retry_breaks_the_cycle(monitored, model, wall_by_id, question):
    host = monitored()
    model.turns.append(reply(**APPROVE))
    model.turns.extend([reply(**ASK)] if question else [text_turn("no verdict")] * 2)
    async with connect(host) as client:
        await unattended(client)
        await call(client, "confirm", **unattended_card(await call(client, "call", **GRID_CALL)), **AUTO)
        held = await call(client, "call", **COPY_WALL)
        assert held["code"] == ("monitor_question" if question else "monitor_unavailable")
        host.granted_runs = m.MAX_GRANTED_RUNS
        ids = card_ids(held)
        refused = await call(client, "confirm", **ids, **({"monitor_answer": "From the probe"} if question else AUTO))
        assert refused["code"] == ("grant_budget" if question else "autonomy_unavailable")
        assert "decline" in refused["next"].lower() and m.AUTONOMY_NEXT not in refused["next"]
        proposal, _ = host.service.review_context(ids["session_id"])
        assert proposal.monitor_question is proposal.autonomy_retry is None
        assert (await call(client, "confirm", **ids)).get("code") != "monitor_question"


async def test_approval_after_outage_clears_block_before_transient_preflight(monitored, model, monkeypatch):
    host = monitored()
    model.turns.extend([text_turn("missing")] * 2 + [reply(**APPROVE)] * 2)
    async with connect(host) as client:
        await unattended(client)
        ids = unattended_card(await call(client, "call", **GRID_CALL))
        assert (await call(client, "confirm", **ids, **AUTO))["code"] == "monitor_unavailable"
        with monkeypatch.context() as patch:
            def fail(*args):
                raise ApiError(409, "snapshot_failed", "Transient snapshot failure")
            patch.setattr(engine, "_validate_card", fail)
            assert (await call(client, "confirm", **ids, **AUTO))["code"] == "snapshot_failed"
        unattended_card(await call(client, "confirm", **ids))
        assert (await call(client, "confirm", **ids, **AUTO))["autonomous"]


async def test_discarded_question_and_host_block_are_not_remembered(monitored, model, conversations, monkeypatch):
    host = monitored()
    async with connect(host) as client:
        await unattended(client)
        ids = unattended_card(await call(client, "call", **GRID_CALL))
        with monkeypatch.context() as patch:
            patch.setattr(monitor, "MONITOR_BRIEF_CHARS", 60)
            assert (await call(client, "confirm", **ids, **AUTO))["reason"] == monitor.TOO_LARGE
        assert not conversations[-1].rejections
        await call(client, "decline", session_id=ids["session_id"])
        ids = unattended_card(await call(client, "call", **GRID_CALL))

        def invalidate(body):
            host.service.invalidate_proposal_tickets(ids["session_id"])
            return reply(**ASK)

        model.turns.append(invalidate)
        assert (await call(client, "confirm", **ids, **AUTO))["code"] == "card_changed"
        assert not conversations[-1].questions


@pytest.mark.usefixtures("saving_cards")
async def test_unattended_job_uses_server_writer_and_connection_limits(monitored, model, level_counts, monkeypatch):
    chosen, seen = [], []
    choose_writer = generalize.choose_writer

    async def writer(models, sampling):
        chosen.append(sampling)
        return await choose_writer(models, sampling)

    async def verify(job):
        seen.append(cards.unattended_code.get())
        raise generalize.Failed("invalid_tool")

    monkeypatch.setattr(m, "sampling_writer", lambda ctx: object())
    monkeypatch.setattr(generalize, "choose_writer", writer)
    monkeypatch.setattr(generalize, "verify", verify)
    async with connect(monitored()) as client:
        await unattended(client)
        await save(client, model)
        if generalize.QUEUE.running:
            await asyncio.wait_for(generalize.QUEUE.running.task, 5)
        assert chosen == [None] and seen == [True]


@pytest.mark.parametrize("scope", ["conversation", "project"])
async def test_monitor_exchange_cannot_outlive_its_scope(monitored, model, scope, conversations, monkeypatch):
    host = monitored()
    model.turns.append(reply(**ASK))
    async with designer(host, choose([], 0), uris=[URI]) as client:
        await call(client, "status")
        if scope == "project":
            host.project_grants.allow(conversations[-1].project, "test")
        else:
            conversations[-1].conversation_grant = "form"
        held = await call(client, "call", **DERIVED)
        assert held["code"] == "monitor_question"
        ids = card_ids(held)
        proposal = host.service.pending_proposal(ids["session_id"])
        assert proposal.monitor_question.scope == scope
        if scope == "project":
            async def revoked(ctx):
                return False
            monkeypatch.setattr(host, "project_allowed", revoked)
        else:
            conversations[-1].conversation_grant = None
        answer = await call(client, "confirm", **ids, monitor_answer="From the request")
        assert answer["code"] == "grant_budget" and "harness_decline" in answer["next"]
        assert proposal.monitor_question is None
        assert (await call(client, "confirm", **ids)).get("code") != "monitor_question"


async def test_mode_settlement_drops_grant_question(monitored, model):
    host = monitored()
    model.turns.append(reply(**ASK))
    async with connect(host) as client:
        ticket = (await call(client, "status"))["mode_ticket"]
        ids = card_ids(await call(client, "call", **GRID_CALL))
        await call(client, "confirm", **ids, **CONVERSATION)
        held = await call(client, "call", **DERIVED)
        assert held["code"] == "monitor_question"
        ids = card_ids(held)
        same = await call(client, "mode", mode_ticket=ticket, mode="ask")
        assert same["mode_ticket"] == ticket and host.service.pending_proposal(ids["session_id"]).monitor_question
        changed = await call(client, "mode", mode_ticket=ticket, mode="unattended")
        await call(client, "mode", mode_ticket=changed["mode_ticket"], mode="ask")
        assert host.service.pending_proposal(ids["session_id"]).monitor_question is None
        assert (await call(client, "confirm", **ids))["code"] == "ask_in_chat"


async def test_exclusions_precede_direct_card_reads_and_planner_preparation(monitored, model, revit, monkeypatch):
    monkeypatch.setenv("AUTO_RUN_EXCLUDE", "create_grid")
    host = monitored()
    async with connect(host) as client:
        await unattended(client)
        before = list(revit.requests)
        for args in (GRID_CALL, {"calls": [GRID_CALL]}):
            denied = await call(client, "call", **args)
            assert denied["code"] == "excluded_tool" and "card" not in denied
            assert "Skip" in denied["next"] and revit.requests == before
        model.turns.append(GRID_TURN)
        planned = await call(client, "request", message="One grid")
        assert planned["code"] == "excluded_tool" and "card" not in planned


PERSONAL_STEP = re.compile(r"\b(?:ask (?:the |this |a )?(?:designer|user)|relay\b|wait for (?:the )?designer|"
                           r"obtain (?:a |the )?personal|designer must|personal (?:answer|approval)|"
                           r"switch to ask|ask again|ask with|ask via|tell the designer to)\b", re.I)


def check_step(result, mode, previous=None):
    step = result.get("next")
    assert step and step.strip() and "harness_mode" not in step and "mode_notice" not in step, result
    if mode != "ask":
        assert not PERSONAL_STEP.search(step), (mode, result)
    if previous:
        assert (result.get("code"), step) != (previous.get("code"), previous["next"]), result


def refusal_codes():
    # Include errors propagated from the engine and the dynamically selected dialog codes.
    return emitted_codes() | set(m.CONFIRM_RETRY) | set(m.BLOCK_REASONS) | {
        "ask_in_chat", "designer_only", "dialog_declined", "no_permitted_choice",
        "dialog_changed", "dialog_busy", "dialog_rate_limit", "no_dialog", "save_after_unverified_write",
        "revit_dialog_open", "probe_refused", "not_an_extension", "expect_mismatch", "expect_unverified"}


async def test_every_refusal_has_recovery_in_every_mode(monitored):
    """Include indirect errors from the service, engine and validators, and dynamic dialog failures."""
    host = monitored()
    codes = refusal_codes()
    assert {"mode_required", "invalid_approval_reply", "autonomy_unavailable"} <= codes
    assert codes.isdisjoint({"chat_modes_unavailable", "mode_notice_required", "policy_connection"})
    for by in ("ask", "client", "owner:policy"):
        state = m.ApprovalConversation()
        state.mode = m.OperatingMode("ask" if by == "ask" else "unattended", "client" if by == "ask" else by)
        for model in (m.ChatConfirm, m.Call, m.Code, m.Mode, m.Dialog, m.ChatReviewTools):
            for code in codes:
                failure = dict(session_id=None, state="error", code=code, text="Check the indicated field.")
                host.refusal_step(model, failure, state)
                check_step(failure, by)
                if by != "ask" and code in (m.MONITOR_UNAVAILABLE, "grant_budget", "card_changed",
                                             m.MONITOR_REJECTED, "excluded_tool"):
                    assert m.AUTONOMY_NEXT not in failure["next"]
                if "harness_confirm" in failure["next"] and model is m.ChatConfirm:
                    # An immediate second confirm must use different inputs or resolve a prerequisite.
                    assert any(word in failure["next"] for word in (
                        "after", "before", "monitor_answer", "review", "only session_id", "once",
                        "designer_decision", "harness_decline", "current", "harness_status",
                        "Wait for the running write")), failure["next"]


@pytest.mark.parametrize("by", ["ask", "client", "owner:policy"])
async def test_follow_refusals_on_all_six_endpoints(monitored, model, compiling, by):
    host = monitored(unattended_client=["Fake designer"] if by == "owner:policy" else [])
    async with designer(host, settle=False) as client:
        state = await call(client, "status")
        if by == "ask":
            state = await call(client, "mode", mode_ticket=state["mode_ticket"], mode="ask", designer_reply="Ask")
        elif by != "owner:policy":
            state = await unattended(client, None)
        cases = (
            ("mode", {"mode": "ask", "mode_ticket": "stale"},
             {"mode": state["mode"], "mode_ticket": state["mode_ticket"]}),
            ("dialog", {"action": "answer"}, {"action": "status"}),
            ("review_tools", {"discard": 42}, {}),
            ("code", {"probe": True, "code": ""}, TITLE),
            ("call", {"tool": "NotARevitTool", "params": {}}, GRID_CALL),
        )
        for endpoint, wrong, corrected in cases:
            failure = await call(client, endpoint, **wrong)
            check_step(failure, by)
            done = await call(client, endpoint, **corrected)
            assert (done.get("code"), done.get("next")) != (failure.get("code"), failure["next"])
        ids = card_ids(done)
        wrong = AUTO if by == "ask" else {"designer_reply": "yes"}
        refusal = await call(client, "confirm", **ids, **wrong)
        check_step(refusal, by)
        if by == "ask":
            assert (await call(client, "status"))["mode"] == "ask"
            assert (await call(client, "confirm", **ids, designer_reply="Execute once"))["execution"]["success"]
            return
        model.turns.extend([text_turn("no verdict")] * 6)
        for _ in range(3):
            assert m.AUTONOMY_NEXT in refusal["next"]
            result = await call(client, "confirm", **ids, **AUTO)
            check_step(result, by, refusal)
            assert result["code"] == "monitor_unavailable"
            refusal = result
        assert "harness_decline" in result["next"]
        assert (await call(client, "decline", session_id=ids["session_id"]))["state"] == "answered"


async def test_size_block_clears_for_same_proposal_in_larger_mode(monitored, model, monkeypatch):
    host = monitored()
    async with connect(host) as client:
        ticket = (await call(client, "status"))["mode_ticket"]
        first = card_ids(await call(client, "call", **GRID_CALL))
        await call(client, "confirm", **first, **CONVERSATION)
        with monkeypatch.context() as patch:
            patch.setattr(monitor, "MONITOR_BRIEF_CHARS", 60)
            blocked = await call(client, "call", **DERIVED)
            assert blocked["reason"] == monitor.TOO_LARGE
        ids = card_ids(blocked)
        await call(client, "mode", mode_ticket=ticket, mode="unattended", designer_reply="Unattended")
        assert unattended_card(await call(client, "confirm", **ids)) == ids
        model.turns.append(reply(**APPROVE))
        assert (await call(client, "confirm", **ids, **AUTO))["autonomous"]


@pytest.mark.parametrize("by", ["ask", "client", "owner:policy"])
async def test_preflight_refusal_walk(monitored, model, monkeypatch, by):
    """Exercise injected preflight failures on live tickets, including decline and re-proposal."""
    host = monitored(unattended_client=["Fake designer"] if by == "owner:policy" else [])
    async with designer(host, settle=False) as client:
        state = await call(client, "status")
        if by == "ask":
            await call(client, "mode", mode_ticket=state["mode_ticket"], mode="ask", designer_reply="Ask")
        elif by != "owner:policy":
            await unattended(client, None)
        # Exercise the full refusal vocabulary at the final pre-dispatch boundary, as in the
        # delegate walk. Ready prompts themselves are successful recovery states.
        for code in sorted(refusal_codes() - {"ask_in_chat", "autonomy_ready"}):
            card = await call(client, "call", **GRID_CALL)
            ids = card_ids(card)
            decision = {"designer_reply": "Execute once"} if by == "ask" else AUTO
            if by != "ask":
                model.turns.append(reply(**APPROVE))
            with monkeypatch.context() as patch:
                def refuse(*args):
                    raise ApiError(409, code, "The preflight check failed.")
                patch.setattr(engine, "_validate_card", refuse)
                blocked = await call(client, "confirm", **ids, **decision)
            check_step(blocked, by)
            assert blocked["code"] == code and "execution" not in blocked
            step = blocked["next"]
            if "harness_dialog" in step:
                scan = await call(client, "dialog", action="status")
                assert scan.get("code") != code
            if ("harness_decline" in step or "stop" in step.lower() or "skip" in step.lower()
                    or "do not send" in step.lower() or "do not reconfirm" in step.lower()):
                following = await call(client, "decline", session_id=ids["session_id"])
                assert following["state"] == "answered"
                continue
            if "harness_status" in step:
                current = await call(client, "status", session_id=ids["session_id"])
                assert current["card"]["card_id"] == ids["card_id"]
            # After resolving the injected cause, get a new decision. Never re-use a spent ticket.
            following = await call(client, "confirm", **ids)
            check_step(following, by, blocked)
            assert following["code"] == ("ask_in_chat" if by == "ask" else "autonomy_ready")
            await call(client, "decline", session_id=ids["session_id"])
