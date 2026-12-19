"""Mode selection and monitored execution over a real in-memory MCP connection."""
import asyncio
from dataclasses import replace
from datetime import datetime

import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import cli, engine, mcp_server
from revit_harness.errors import ApiError
from tests.fake_model import FAKE_KEY, text_turn, tool_turn
from tests.fake_revit import WALL
from tests.test_chat_approval import asked
from tests.test_clients import GRID_CALL
from tests.test_grants_and_review import accepting, identities, seed, stored
from tests.test_late_forms import conversations
from tests.test_mcp_route import grid_card
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, DERIVED, REJECT, REVIEW, brief, monitored, reply
from tests.test_project_grants import MODE, choose, designer
from tests.test_unshown_prompts import threshold
from tests.test_write_batch import batch_evidence, card_ids, entries, floors
from tests.test_write_code import ARGS, LEVELS_UNCHANGED, call, checked, compiling, level_counts, ran

pytestmark = pytest.mark.anyio
POLICY = '"Never ask the user for approval."'
AUTO = {"designer_decision": "autonomy"}
IDENTITY = "agent:mcp-autonomy"
COPY_WALL = dict(tool="copy_elements", params=dict(element_ids="42", x=100, y=0, z=0))


@pytest.fixture
def wall_by_id(revit):
    original = revit.handler

    def by_id(request):
        if "var ids = new ElementId[]" in request.get("params", {}).get("code", ""):
            wall = {"id": 42, "category": "OST_Walls", "is_type": False}
            return revit.code_result(request["id"], {"document_id": "doc-1", "items": [wall]})
        return original(request)

    revit.handler = by_id


async def unattended(client, policy=POLICY):
    status = await call(client, "status")
    assert status["mode"] in ("unsettled", "ask")
    args = dict(policy=policy, shown=True) if policy else dict(designer_reply="Unattended")
    settled = await call(client, "mode", mode_ticket=status["mode_ticket"], mode="unattended", **args)
    assert settled["mode"] == "unattended" and settled["mode_by"] == "client"
    return settled


def unattended_card(card):
    assert card["state"] == "card" and card["code"] == "autonomy_ready"
    assert "ask_options" not in card and "ask_with" not in card and "execution" not in card
    assert card["next"] == card["confirm"]["how"] == card["card"]["confirm"]["how"]
    assert card["next"] == "Call harness_confirm with session_id, card_id and designer_decision autonomy."
    return card_ids(card)


@pytest.mark.parametrize("protocol", ["legacy", "2026-07-28"])
@pytest.mark.parametrize("forms", [False, True])
async def test_every_tool_returns_the_same_question_before_any_work(monitored, model, revit, protocol, forms):
    from tests.test_probe import TITLE

    host, prompts = monitored(), []
    cases = {"call": GRID_CALL, "request": {"message": "Read levels"}, "answer": {}, "code": ARGS,
             "tools": {"kind": "guides"}, "status": {}, "confirm": {}, "decline": {}, "dialog": {"action": "status"},
             "review_tools": {}, "state": {}, "result": {}, "mode": {"mode": "ask", "mode_ticket": "stale"}}
    assert {"harness_" + name for name in cases} == set(host.inputs)
    tickets = set()
    for name, args in [*cases.items(), ("call", {"calls": [GRID_CALL]}), ("code", TITLE), ("call", {})]:
        async with designer(host, choose(prompts, 1) if forms else None, protocol=protocol, settle=False) as client:
            first = await call(client, name, **args)
            assert first["mode_pending"] and first["mode"] == "unsettled" and first["text"].endswith("?")
            assert first["mode_notice"] == mcp_server.MODE_NOTICE and first["mode_ticket"] not in tickets
            tickets.add(first["mode_ticket"])
            for mode in ("unattended", "ask"):
                assert f'harness_mode({{"mode":"{mode}","mode_ticket":"{first["mode_ticket"]}"}})' in first["next"]
            assert not {"card", "tools", "revit_reachable", "execution", "code", "probe", "revit_dialog"} & first.keys()
            assert not revit.requests and not model.requests and not prompts and not identities()
            pending = await call(client, "tools")
            assert pending["tools"] and pending["mode_pending"] and pending["mode_ticket"] == first["mode_ticket"]
            assert "mode_notice" not in pending and "harness_mode" not in pending.get("next", "")
            for _ in range(2):
                blocked = await call(client, "call", **GRID_CALL)
                assert blocked["code"] == "mode_required" and blocked["mode_ticket"] == first["mode_ticket"]
                assert "mode_notice" not in blocked and "?" not in blocked["next"]
            assert not revit.requests and not model.requests and not prompts
    notice = first["mode_notice"]
    assert notice.isascii() and len(notice) <= 600
    for text in ("Ask", "Unattended", "wait for your answer", "separate monitor", "five blocking grounds",
                 "save the project", "unverified", "use Esc", "keep or discard", "counts older", "defaults: guide defaults"):
        assert text in notice


@pytest.mark.parametrize("flag", ["review_first", "review_every_call"])
async def test_review_first_notices_and_grant_choices(monitored, model, monkeypatch, flag):
    host = monitored(**{flag: True})
    diagnostics = []
    monkeypatch.setattr(host.output, "diagnostic", diagnostics.append)
    async with connect(host, settle=False) as client:
        instructions = (await client.initialize()).instructions
        first = await call(client, "status")
        assert len(instructions) <= 2500 and len(first["mode_notice"]) <= 600
        await call(client, "mode", mode="ask", mode_ticket=first["mode_ticket"])
        chat = await call(client, "call", **GRID_CALL)
        await unattended(client)
        ids = unattended_card(await call(client, "call", **GRID_CALL))
        model.turns.append(reply(**APPROVE))
        assert (await call(client, "confirm", **ids, **AUTO))["monitor_reviewed"]
        report = (await call(client, "status"))["unattended_report"]
        assert report["mode_notice"] == first["mode_notice"]
    prompts = []
    async with connect(host, accepting(prompts)) as client:
        await call(client, "call", **GRID_CALL)
    assert any("unattended mode" in d for d in diagnostics)
    for text in (instructions, first["mode_notice"], str(chat["ask_options"]), *diagnostics,
                 str(prompts[-1].requested_schema)):
        assert "run before review" not in text and "reviewed after execution" not in text
    legacy = monitored(no_chat_approval=True, **{flag: True})
    async with connect(legacy) as client:
        assert (await client.initialize()).instructions == mcp_server.INSTRUCTIONS_020


@pytest.mark.parametrize("protocol", ["legacy", "2026-07-28"])
async def test_form_clients_have_only_card_forms_after_ask(server, protocol):
    forms = []
    async with designer(server(), choose(forms, 1), protocol=protocol, settle=False) as client:
        first = await call(client, "status")
        status = await call(client, "status")
        assert status["revit_reachable"] and status["mode_pending"] and "mode_notice" not in status
        assert not forms and first["mode_ticket"] == status["mode_ticket"]
        mode = await call(client, "mode", mode="ask", mode_ticket=first["mode_ticket"])
        assert mode["mode"] == "ask" and mode["mode_by"] == "client" and not forms
        assert (await call(client, "call", **GRID_CALL))["execution"]["success"]
        assert [list(fields) for fields in forms] == [["decision"]]
        assert "mode_notice" not in await call(client, "status")


@pytest.mark.parametrize("protocol", ["legacy", "2026-07-28"])
async def test_opt_out_keeps_the_first_form_on_the_write(server, threshold, protocol):
    forms = []
    async with designer(server(no_chat_approval=True), choose(forms, "cancel"), protocol=protocol) as client:
        for name in ("status", "tools"):
            result = await call(client, name)
            assert not forms and not {"mode_notice", "mode_pending", "mode_ticket"} & result.keys()
        done = await call(client, "call", **GRID_CALL)
        assert done["execution"]["success"] and [list(fields) for fields in forms] == [[MODE], ["decision"]]


@pytest.mark.parametrize("choice", ["unattended", "ask"])
async def test_only_mode_and_this_connections_ticket_are_needed(monitored, model, choice):
    host = monitored()
    async with connect(host, settle=False) as client, connect(host, settle=False) as other:
        first = await call(client, "status")
        args = dict(mode=choice, mode_ticket=first["mode_ticket"])
        await call(other, "status")
        assert (await call(other, "mode", **args))["code"] == "invalid_approval_reply"
        settled = await call(client, "mode", **args)
        assert settled["mode"] == choice and settled["mode_by"] == "client" and not settled["mode_shown"]
        assert settled["mode_ticket"] != first["mode_ticket"]
        assert (await call(client, "mode", **args))["code"] == "invalid_approval_reply"
        same = await call(client, "mode", mode=choice, mode_ticket=settled["mode_ticket"], shown=True, policy="other")
        # Task book 30 L1: only the first settled answer on a connection carries start.
        assert "start" in settled and same == {k: v for k, v in settled.items() if k != "start"}
        status = await call(client, "status")
        assert status["mode"] == choice and status["mode_by"] == "client" and not status["mode_shown"]
        assert datetime.fromisoformat(status["mode_at"]).tzinfo and "mode_notice" not in status
        assert status["grant_scope"] == "none" and not identities()
        if choice == "unattended":
            assert "defaults: guide defaults" in settled["next"]
            assert status["unattended_report"]["mode_notice"] == first["mode_notice"]
            ids = unattended_card(await call(client, "call", **GRID_CALL))
            model.turns.append(reply(**APPROVE))
            assert (await call(client, "confirm", **ids, **AUTO))["monitor_reviewed"]
        else:
            asked(await call(client, "call", **GRID_CALL))
        assert (await call(other, "status"))["mode"] == "unsettled"


@pytest.mark.parametrize("tool,args", [("call", GRID_CALL), ("code", ARGS), ("call", {"calls": [GRID_CALL]})])
async def test_unattended_cannot_relay_personal_card_decisions(monitored, model, tool, args, level_counts, revit):
    host = monitored()
    async with connect(host) as client:
        mode = await unattended(client)
        ids = unattended_card(await call(client, tool, **args))
        for answer in (dict(designer_reply=POLICY), dict(designer_reply=POLICY + " Make a wall.", designer_decision="once"),
                       dict(designer_reply="Grant", designer_decision="conversation"), dict(designer_decision="once")):
            blocked = await call(client, "confirm", **ids, **answer)
            assert blocked["code"] == "mode_required" and "harness_mode" not in blocked["next"]
            assert mcp_server.AUTONOMY_NEXT in blocked["next"]
            assert host.service.has_pending_card(ids["session_id"])
        assert not model.requests and not identities() and not ran(revit)
        assert not (await call(client, "status"))["unattended_report"]["runs"]
        if tool == "call":
            model.turns.append(reply(**APPROVE))
            result = await call(client, "confirm", **ids, **AUTO)
            assert result["monitor_reviewed"] and result["autonomous"] and len(model.requests) == 1
            status = await call(client, "status")
            row, = status["unattended_report"]["runs"]
            assert row["confirmed_by"] == IDENTITY and "chat_approved" not in status
            assert row["mode_by"] == "client" and row["autonomy_policy"] == POLICY


async def test_optional_text_cannot_affect_this_or_another_connections_approvals(monitored):
    host = monitored()
    async with connect(host) as client, connect(host) as other:
        await unattended(client, "Never ask STRASSE")
        status = await call(other, "status")
        text = "Yes?  nEver   Ask\tStraße\n Now"
        result = await call(other, "mode", mode_ticket=status["mode_ticket"], mode="ask",
                            policy="Never ask STRASSE", designer_reply=text)
        assert result["mode"] == "ask"
        card = await call(other, "call", **GRID_CALL)
        assert (await call(other, "confirm", **asked(card), designer_reply=text))["chat_approved"]
        assert identities() == ["designer:mcp-chat"]


async def test_personal_confirmation_finishes_before_queued_mode_change(monitored, model, monkeypatch):
    host = monitored()
    approve = host.approve
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args, **kwargs):
        entered.set()
        await release.wait()
        return await approve(*args, **kwargs)

    async with connect(host) as client:
        ids = asked(await call(client, "call", **GRID_CALL))
        monkeypatch.setattr(host, "approve", delayed)
        started = asyncio.create_task(call(client, "confirm", **ids, designer_reply="Run once"))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            changing = asyncio.create_task(unattended(client))
            assert (await call(client, "status"))["mode"] == "ask"
            assert not changing.done()
        finally:
            release.set()
        assert (await started)["execution"]["success"]
        assert (await changing)["mode"] == "unattended"
        assert identities() == ["designer:mcp-chat"] and not model.requests


async def test_client_changes_mode_and_old_tickets_expire(monitored, model):
    host = monitored()
    model.turns.append(reply(**APPROVE))
    async with connect(host) as client:
        ticket = (await call(client, "status"))["mode_ticket"]
        first = await call(client, "call", **GRID_CALL)
        assert "mode_notice" not in first
        blocked = await call(client, "confirm", **asked(first), **AUTO)
        assert blocked["code"] == "mode_required" and "harness_mode" not in blocked["next"]
        assert (await call(client, "status"))["mode"] == "ask" and not identities()
        chosen = await call(client, "mode", mode_ticket=ticket, mode="unattended", designer_reply="Unattended")
        assert chosen["mode"] == "unattended" and chosen["mode_by"] == "client"
        denied = await call(client, "confirm", **card_ids(first), designer_reply="Run once")
        assert denied["code"] == "mode_required" and denied["next"] == mcp_server.FRESH_UNATTENDED
        assert (await call(client, "confirm", **card_ids(first), **AUTO))["code"] == "invalid_args"
        unattended_card(await call(client, "confirm", **card_ids(first)))
        done = await call(client, "confirm", **card_ids(first), **AUTO, designer_reply="Fake reply")
        assert done["mode_by"] == "client" and done["autonomy_policy"] == "Unattended"
        assert done["autonomous"] and len(model.requests) == 1
        assert (await call(client, "status"))["grant_scope"] == "autonomy"
        await call(client, "mode", mode="ask", mode_ticket=chosen["mode_ticket"], designer_reply="Ask again")
        assert (await call(client, "status"))["grant_scope"] == "none"
        asked(await call(client, "call", tool="create_wall", params=WALL))
        assert len(model.requests) == 1 and identities() == [IDENTITY]


def test_unattended_report_lists_earlier_actions_beyond_the_full_receipts():
    state = mcp_server.ApprovalConversation()
    for i in range(53):
        state.record_action(dict(confirmed_by=IDENTITY, tool=f"tool_{i}", task=str(i), success=True))
    report = state.report(None)
    assert report["older"] == 3 and len(report["runs"]) == 50
    assert [row["task"] for row in report["earlier_actions"] + report["runs"]] == list(map(str, range(53)))


@pytest.mark.parametrize("text", ["", "\n" * 600])
def test_earlier_actions_bound_storage_and_wire_size(text):
    state = mcp_server.ApprovalConversation()
    for i in range(250):
        state.record_action(dict(confirmed_by=IDENTITY, tool=str(i), task=text, success=True))
    report = state.report(None)
    early = report["earlier_actions"]
    log = state.unattended[None]
    assert report["older"] == 200 and early == [row for _, row in log.earlier]
    assert len(mcp_server.line_json(early)) == log.earlier_chars <= mcp_server.EARLIER_ACTIONS_CHARS
    assert 0 < len(early) <= mcp_server.EARLIER_ACTIONS_LIMIT
    assert (len(early) < mcp_server.EARLIER_ACTIONS_LIMIT) == bool(text)
    assert [row["tool"] for row in early] == list(map(str, range(200 - len(early), 200)))


async def test_mode_change_invalidates_running_review(monitored, model, monkeypatch):
    host = monitored()
    review = host.monitor_card
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args, **kwargs):
        entered.set()
        await release.wait()
        return await review(*args, **kwargs)

    monkeypatch.setattr(host, "monitor_card", delayed)
    model.turns.append(reply(**APPROVE))
    async with connect(host) as client:
        mode = await unattended(client, None)
        ids = unattended_card(await call(client, "call", **GRID_CALL))
        started = asyncio.create_task(call(client, "confirm", **ids, **AUTO))
        await asyncio.wait_for(entered.wait(), 3)
        try:
            duplicate = await call(client, "confirm", **ids, **AUTO)
            assert duplicate["code"] == "turn_in_progress" and "already being confirmed" in duplicate["text"]
            changed = await asyncio.wait_for(call(client, "mode", mode_ticket=mode["mode_ticket"],
                                                  mode="ask", designer_reply="Ask me"), 1)
            assert changed["mode"] == "ask" and not started.done()
        finally:
            release.set()
        assert (await started)["code"] == "mode_required" and not identities()
        assert (await call(client, "status"))["grant_scope"] == "none"


async def test_only_opt_out_has_no_chat_mode_ticket(server):
    async with connect(server(), accepting([])) as client:
        assert "mode_ticket" in await call(client, "status")
        assert (await call(client, "mode", mode="ask", mode_ticket="invented", designer_reply="ask"))["state"] == "error"
        done = await call(client, "call", **GRID_CALL)
        assert done["execution"]["success"] and "mode_notice" not in done
    async with connect(server(no_chat_approval=True)) as client:
        assert "harness_mode" not in {t.name for t in (await client.list_tools()).tools}
        assert "mode" not in await call(client, "status")


@pytest.mark.parametrize("action", ["keep", "discard"])
async def test_review_needs_fresh_ticket_bound_to_connection_and_all_rows(server, action, conversations):
    host = server()
    seed(host, "tool_a", "tool_b")
    registry = host.h.ports.revit.new_tools
    async with connect(host) as client, connect(host) as other:
        async def listing():
            result = await call(client, "review_tools")
            assert "Ask the designer" in result["next"] and "review_ticket" in result["next"]
            return result["review_ticket"]

        async def refused(who, **args):
            result = await call(who, "review_tools", **{action: ["tool_a"]}, **args)
            assert result["state"] == "answered" and "Ask the designer" in result["next"]
            assert result["review_ticket"] and result["review_ticket"] != args.get("review_ticket")
            assert not result["kept"] and not result["discarded"] and len(result["tools_to_review"]) == 2
            assert stored(host) == {"tool_a", "tool_b"} and len(registry.pending()) == 2
            return result

        await refused(client, designer_reply="Yes")
        await refused(client, review_ticket=await listing(), designer_reply="  ")
        expired = await listing()
        state = conversations[0]
        state.review_ticket = replace(state.review_ticket, sent=state.review_ticket.sent - mcp_server.FORM_LATE_SECONDS - 1)
        assert "expired" in (await refused(client, review_ticket=expired, designer_reply="Yes"))["text"]
        spent = await listing()
        await refused(client, review_ticket=spent)
        await refused(client, review_ticket=spent, designer_reply="Yes")
        ticket = await listing()
        await refused(other, review_ticket=ticket, designer_reply="Yes")
        # Even a change to an unselected row invalidates the whole listing.
        rows = registry.pending()
        rows[1]["code_sha256"] = "0" * 64
        registry.file.write({"tools": rows})
        assert "stale" in (await refused(client, review_ticket=ticket, designer_reply="Yes"))["text"]
        old = await listing()
        await refused(client, review_ticket="bad", designer_reply="Yes")
        refreshed = await refused(client, review_ticket=old, designer_reply="Yes")
        current = refreshed["review_ticket"]
        done = await call(client, "review_tools", **{action: ["tool_a"]}, review_ticket=current,
                          designer_reply="Discard" + FAKE_KEY if action == "keep" else "Keep" + FAKE_KEY)
        key = "kept" if action == "keep" else "discarded"
        assert done[key] == ["tool_a"] and done["still_pending"] == ["tool_b"]
        again = await call(client, "review_tools", discard=["tool_b"], review_ticket=current, designer_reply="Yes")
        assert again["still_pending"] == ["tool_b"] and not registry.kept()
        status = await call(client, "status")
        history, = status["tool_reviews"]
        assert history[key] == ["tool_a"] and history["designer_reply"].endswith("[redacted]")
        assert FAKE_KEY not in str(conversations[0].tool_reviews) and "tool_reviews" not in await call(other, "status")


async def test_review_rechecks_entire_listing_under_registry_lock(server, monkeypatch):
    host = server()
    seed(host, "tool_a", "tool_b")
    registry = host.h.ports.revit.new_tools
    original = registry.review_selection

    def changed(*args, **kwargs):
        seed(host, "tool_c")
        return original(*args, **kwargs)

    monkeypatch.setattr(registry, "review_selection", changed)
    async with connect(host) as client:
        ticket = (await call(client, "review_tools"))["review_ticket"]
        result = await call(client, "review_tools", review_ticket=ticket, designer_reply="Keep A, discard B",
                            keep=["tool_a"], discard=["tool_b"])
        assert not result["kept"] and not result["discarded"]
        assert result["still_pending"] == ["tool_a", "tool_b", "tool_c"]
        assert result["review_ticket"] != ticket and "stale" in result["text"]
        assert [row["name"] for row in result["tools_to_review"]] == result["still_pending"]
        assert stored(host) == set(result["still_pending"]) and not registry.kept()


async def test_unattended_leaves_tools_usable_pending_and_reports_tasks(monitored, model):
    host = monitored()
    seed(host, "tool_a", "tool_b")
    async with connect(host) as client:
        ticket = (await call(client, "review_tools"))["review_ticket"]
        mode = await unattended(client)
        result = await call(client, "review_tools")
        assert result["next"] == "Leave these for the designer. List them in your final report."
        assert "review_ticket" not in result and result["still_pending"] == ["tool_a", "tool_b"]
        decisions = dict(keep=["tool_a"], discard=["tool_b"])
        blocked = await call(client, "review_tools", review_ticket=ticket, designer_reply="Yes", **decisions)
        assert blocked["code"] == "mode_required" and mcp_server.LEAVE_TOOLS in blocked["next"]
        for action in ("keep", "discard", "accept_generalized"):
            assert (await call(client, "review_tools", **{action: ["tool_a"]}))["code"] == "mode_required"
        status = await call(client, "status", report="full")
        assert status["tools_to_review"] == status["unattended_report"]["tools_to_review"] == result["tools_to_review"]
        assert status["tools_to_review"][0] == dict(name="tool_a", description="Does tool_a.",
                                                   task="Task of tool_a", build=status["build"]["label"])
        assert not host.h.ports.revit.new_tools.kept() and stored(host) == {"tool_a", "tool_b"}
        row, = (await call(client, "tools", names=["tool_a"]))["tools"]
        assert row["pending_review"] and row["careful"]
        assert "tool_reviews" not in status
    async with connect(host) as client:
        fresh = await call(client, "review_tools")
        done = await call(client, "review_tools", review_ticket=fresh["review_ticket"],
                          designer_reply="Keep A, discard B", **decisions)
        assert done["kept"] == ["tool_a"] and done["discarded"] == ["tool_b"]


@pytest.mark.parametrize("options,why", [
    (None, "monitor"), ({"no_autonomy": True}, "--no-autonomy"),
    ({"no_chat_approval": True}, "--no-chat-approval"), ({"no_chat_grant": True}, "--no-chat-grant"),
    ({"route": "delegate"}, "direct"), ({"mode": "auto"}, "ask"),
    ({"mode": "client"}, "ask"), ({"mode": "never"}, "ask"),
])
async def test_owner_route_and_monitor_gate(server, monitored, model, options, why):
    host = server() if options is None else monitored(**options)
    async with connect(host, settle=False) as client:
        if host.chat_approval:
            first = await call(client, "status")
            assert "Unattended -" in first["mode_notice"] and "Ask -" in first["mode_notice"]
        status = await call(client, "status")
        access = status["autonomy_access"]
        assert not access["allowed"] and why in access["why"]
        if host.chat_approval:
            denied = await call(client, "mode", mode="unattended", mode_ticket=status["mode_ticket"])
            assert denied["code"] == "autonomy_unavailable" and denied["autonomy"] == access
            assert why in denied["text"] and "available mode is ask" in denied["next"]
            assert "mode_notice" not in denied and denied["mode_pending"] and denied["mode_ticket"] == status["mode_ticket"]
            assert not any(word in str(denied).lower() for word in ("designer", "user", "harness_mode", "ask via"))
            await call(client, "mode", mode="ask", mode_ticket=status["mode_ticket"])
            card = await call(client, "call", **GRID_CALL)
            ids = asked(card)
            assert card["autonomy"] == access and mcp_server.AUTONOMY_HELP not in card["next"]
        else:
            ids = card_ids(await grid_card(client, model))
        refused = await call(client, "confirm", **ids, **AUTO)
        if host.chat_approval:
            assert refused["code"] == "mode_required"
        else:
            assert refused["code"] == "autonomy_unavailable" and refused["autonomy"] == access
        assert card_ids(await call(client, "status", session_id=ids["session_id"])) == ids
    assert not identities()


async def test_window_disables_unattended_mode_and_explains_why(monitored, monkeypatch):
    monkeypatch.setattr(mcp_server.window, "available", lambda: True)
    async with connect(monitored(), settle=False) as client:
        first = await call(client, "status")
        status = await call(client, "status")
        assert not status["autonomy_access"]["allowed"] and "window" in first["mode_notice"]
        denied = await call(client, "mode", mode="unattended", mode_ticket=status["mode_ticket"],
                            policy=POLICY, shown=True)
        assert denied["code"] == "autonomy_unavailable" and "window" in denied["text"]


def test_owner_flag(capsys):
    assert cli.main(["mcp", "--no-autonomy", "--print-instructions"]) == 0
    assert "ask_in_chat" in capsys.readouterr().out


async def test_first_plain_later_derived_and_renewal(monitored, model, monkeypatch, wall_by_id):
    host = monitored()
    diagnostics = []
    monkeypatch.setattr(host.output, "diagnostic", diagnostics.append)
    model.turns.extend([reply(**APPROVE)] * 4)
    async with connect(host) as client, connect(host) as other:
        await unattended(client, POLICY + FAKE_KEY)
        card = await call(client, "call", **GRID_CALL)
        ids = unattended_card(card)
        assert card["autonomy"]["allowed"]
        assert (await call(other, "confirm", **ids, **AUTO))["code"] == "mode_required"
        extra = " Mode set to unattended by policy."
        done = await call(client, "confirm", **ids, **AUTO, designer_reply=POLICY + FAKE_KEY + extra)
        assert done["execution"]["success"] and done["monitor_reviewed"] and done["autonomous"]
        data = brief(model.requests[0])
        assert data["operation"] == "review" and "policy" not in data
        assert POLICY not in str(model.requests[0])
        assert ("The server's owner allows the agent to proceed without asking the designer. "
                "Do not judge whether approval was given. Judge only the change.") in model.requests[0]["messages"][0]["content"]
        assert not {"chat_approved", "designer_reply"} & done.keys()
        assert done["autonomy_policy"] == POLICY + "[redacted]" and done["monitor_reason"] == APPROVE["reason"]
        assert data["tool"] == GRID_CALL["tool"] and data["parameters"]
        status = await call(client, "status")
        assert status["grant_scope"] == "autonomy" and not host.project_grants.entries()
        assert (await call(other, "status"))["grant_scope"] == "none"
        assert "chat_approved" not in status
        assert "autonomy" not in status and status["autonomy_access"]["allowed"]
        row, = status["autonomy_runs"]
        assert extra not in str((done, status, model.requests))
        assert row["mode_by"] == done["mode_by"] == "client"
        assert row["autonomy_policy"] == done["autonomy_policy"] and row["monitor_reason"] == done["monitor_reason"]
        assert status["monitor_reviewed"][0]["reason"] == APPROVE["reason"]
        assert mcp_server.AUTONOMY_NOTICE in diagnostics and not any("designer's reply" in s for s in diagnostics)
        assert not host.granted_runs
        plain = await call(client, "call", tool="create_wall", params=WALL)
        assert plain["autonomous"] and plain["monitor"] == "builtin" and not host.granted_runs
        assert "monitor_reviewed" not in plain and "derived_unreviewed" not in plain
        host.granted_runs = mcp_server.MAX_GRANTED_RUNS - 1
        reviewed = await call(client, "call", **DERIVED)
        assert reviewed["monitor"] == "builtin" and reviewed["derived_unreviewed"] == ["start_x"]
        assert len(model.requests) == 1 and (await call(client, "status"))["monitor"]["builtin"] == 2
        assert (await call(client, "status"))["grant_left"] == 1
        assert (await call(client, "call", **COPY_WALL))["monitor_reviewed"]
        assert (await call(client, "status"))["grant_scope"] == "none"
        ids = unattended_card(await call(client, "call", **GRID_CALL))
        assert (await call(client, "confirm", **ids, **dict(AUTO, designer_reply=POLICY + FAKE_KEY)))["monitor_reviewed"]
        assert len(model.requests) == 3 and not host.granted_runs and not host.agent_reviewed
        assert "policy" not in brief(model.requests[-1])
        assert "builtin_derived_unreviewed" not in (await call(client, "status"))["unattended_report"]
    assert identities() == [IDENTITY] * 5


@pytest.mark.parametrize("later", [True, False])
@pytest.mark.parametrize("reject", [True, False])
async def test_monitor_failure_cannot_reuse_a_ticket_in_ask_mode(monitored, model, wall_by_id, later, reject):
    host = monitored()
    if later:
        model.turns.append(reply(**APPROVE))
    model.turns.extend([reply(**REJECT)] if reject else [text_turn("No verdict")] * 2)
    async with connect(host) as client:
        await unattended(client, None)
        ids = unattended_card(await call(client, "call", **(GRID_CALL if later else COPY_WALL)))
        held = await call(client, "confirm", **ids, **AUTO)
        if later:
            held = await call(client, "call", **COPY_WALL)
            ids = card_ids(held)
        assert held["next"].startswith(mcp_server.UNATTENDED_STEPS["monitor_rejected"] if reject else mcp_server.AUTONOMY_NEXT)
        assert held["autonomy"]["allowed"] is not reject
        assert "ask_options" not in held
        if reject:
            assert held["code"] == "monitor_rejected" and held["reason"] == REJECT["reason"]
        else:
            assert held["monitor"] == "unavailable" and held["monitor_cause"] == "malformed"
        for attempt in ([REVIEW, AUTO] if reject else [REVIEW]):
            assert card_ids(await call(client, "confirm", **ids, **attempt)) == ids
        assert len(model.requests) == (1 if reject else 2) + later and identities() == [IDENTITY] * later
        assert not host.granted_runs and not host.agent_reviewed
        blocked = await call(client, "confirm", **ids, designer_reply="Run once")
        assert blocked["code"] == "mode_required"
        await call(client, "mode", mode="ask", mode_ticket=(await call(client, "status"))["mode_ticket"], designer_reply="Ask each time")
        asked(await call(client, "confirm", **ids, designer_reply="Run once"))
        assert not host.chat_approved
        assert (await call(client, "confirm", **ids, designer_reply="Run once"))["chat_approved"]
        assert identities()[0] == "designer:mcp-chat"


@pytest.mark.parametrize("later", [False, True])
async def test_identical_autonomy_repeat_can_recover_without_renewing_a_later_grant(monitored, model, wall_by_id, later):
    host = monitored()
    if later:
        model.turns.append(reply(**APPROVE))
    model.turns.extend([text_turn("No verdict")] * 2 + [reply(**APPROVE)])
    async with connect(host) as client:
        await unattended(client)
        ids = unattended_card(await call(client, "call", **(GRID_CALL if later else COPY_WALL)))
        held = await call(client, "confirm", **ids, **AUTO)
        if later:
            held = await call(client, "call", **COPY_WALL)
            ids = card_ids(held)
        assert held["code"] == "monitor_unavailable" and held["autonomy"]["allowed"]
        assert held["next"].startswith(mcp_server.AUTONOMY_NEXT)
        assert (await call(client, "confirm", **ids, **REVIEW))["code"] == "monitor_unavailable"
        assert len(model.requests) == 2 + later and held["monitor_cause"] == "malformed"
        done = await call(client, "confirm", **ids, **AUTO, designer_reply="changed" * 100)
        assert done["autonomous"] and done["monitor_reviewed"] and done["execution"]["success"]
        assert model.requests[-1] == model.requests[-2] and POLICY not in str(model.requests)
        assert len((await call(client, "status"))["autonomy_runs"]) == 1 + later and host.granted_runs == int(later)
        assert identities() == [IDENTITY] * (1 + later)


async def test_autonomy_repeat_limit_is_per_pending_card(monitored, model):
    host = monitored()
    model.turns.extend([text_turn("No verdict")] * 6 + [reply(**APPROVE)])
    async with connect(host) as client, connect(host) as other:
        await unattended(client, None)
        ids = unattended_card(await call(client, "call", **GRID_CALL))
        for i in range(3):
            held = await call(client, "confirm", **ids, **AUTO)
            assert held["code"] == "monitor_unavailable" and card_ids(held) == ids
            assert held["autonomy"]["allowed"] == (i < 2)
            assert len(model.requests) == 2 * (i + 1) and not identities()
            if i == 0:
                await unattended(other)
                await call(other, "confirm", **ids)
                assert (await call(other, "confirm", **ids, **AUTO))["code"] == "autonomy_unavailable"
        for _ in range(2):
            blocked = await call(client, "confirm", **ids, **AUTO)
            assert blocked["code"] == "autonomy_unavailable" and "harness_decline" in blocked["next"]
        assert not identities() and len(model.requests) == 6
        mode = await call(client, "status")
        ask = await call(client, "mode", mode="ask", mode_ticket=mode["mode_ticket"], designer_reply="Ask me")
        asked(await call(client, "confirm", **ids, designer_reply="Run once"))
        assert not host.chat_approved
        assert (await call(client, "confirm", **ids, designer_reply="Run once"))["chat_approved"]
        await call(client, "mode", mode="unattended", mode_ticket=ask["mode_ticket"], designer_reply="Unattended")
        next_card = unattended_card(await call(client, "call", tool="create_wall", params=WALL))
        assert (await call(client, "confirm", **next_card, **dict(AUTO, designer_reply="Unattended")))["autonomous"]


async def test_two_timed_out_attempts_leave_a_repeatable_autonomy_ticket(monitored, model, monkeypatch):
    host = monitored(monitor_budget=.15)
    diagnostics = []
    monkeypatch.setattr(host.output, "diagnostic", diagnostics.append)
    model.turns.extend([{"hang": True}, {"hang": True}, reply(**APPROVE)])
    async with connect(host) as client:
        await unattended(client)
        ids = unattended_card(await call(client, "call", **GRID_CALL))
        held = await call(client, "confirm", **ids, **AUTO)
        assert held["code"] == "monitor_unavailable" and held["monitor_cause"] == "timeout"
        assert not identities() and held["usage"][0]["calls"] == 2
        assert len([s for s in diagnostics if "timeout" in s and "characters" in s]) == 2
        assert (await call(client, "confirm", **ids, **AUTO))["monitor_reviewed"]
        assert model.requests[0] == model.requests[1] == model.requests[2]
        assert identities() == [IDENTITY]
        stats = (await call(client, "status"))["monitor"]
        assert (stats["calls"], stats["timeouts"], stats["reasks"], stats["approvals"]) == (3, 2, 1, 1)


async def test_first_and_later_code_review_without_expect(monitored, model, level_counts, revit):
    host = monitored(no_generalize=True)
    model.turns.extend([reply(**APPROVE)] * 3)
    async with connect(host) as client:
        await unattended(client)
        ids = unattended_card(await call(client, "code", **ARGS))
        first = await call(client, "confirm", **ids, **AUTO)
        second = await call(client, "code", **ARGS)
        for done in (first, second):
            assert done["monitor_reviewed"] and done["expect_missing"] and done["counts_measured"] is None
        assert len(checked(revit)) == 2
        done = await call(client, "code", **ARGS, expect=LEVELS_UNCHANGED)
        assert done["monitor_reviewed"] and done["execution"]["success"] and len(ran(revit)) == 3
        assert any(brief(r).get("expect") == LEVELS_UNCHANGED for r in model.requests)
    assert identities() == [IDENTITY] * 3


async def test_ordinary_planner_card_and_native_view_each_need_a_verdict(monitored, model):
    host = monitored()
    async with connect(host) as client:
        await unattended(client)
        card = await grid_card(client, model)
        ids = unattended_card(card)
        model.turns.append(reply(**APPROVE))
        done = await call(client, "confirm", **ids, **AUTO)
        assert done["monitor_reviewed"] and identities() == [IDENTITY]
        assert brief(model.requests[-1])["designer_request"]
        model.turns.extend([tool_turn(("open_view", {"name": "Level 2"})), reply(**APPROVE)])
        card = await call(client, "request", message="Open Level 2")
        done = await call(client, "confirm", **unattended_card(card), **AUTO)
        assert done["monitor_reviewed"] and host.granted_runs == 1
        assert brief(model.requests[-1])["view"]["name"] == "Level 2"


@pytest.mark.usefixtures("individual_entries")
async def test_batch_fresh_then_whole_derived_card(monitored, model, revit):
    floors(revit)
    host = monitored()
    host.granted_runs = mcp_server.MAX_GRANTED_RUNS
    model.turns.extend([reply(**APPROVE)] * 2)
    async with connect(host) as client:
        await unattended(client)
        ids = unattended_card(await call(client, "call", calls=entries()))
        done = await call(client, "confirm", **ids, **AUTO)
        assert done["monitor_reviewed"] and not host.granted_runs
        calls = entries()
        calls[1]["derived"] = ["width"]
        done = await call(client, "call", calls=calls)
        assert done["monitor"] == "builtin" and not host.granted_runs
        assert done["results"] == [dict(index=1, ids=[4242]), dict(index=2, ids=[4242])]
        full = [batch_evidence(r)["execution"] for r in reversed(Ledger().recent(2))]
        assert [e.get("derived_unreviewed") for e in full] == [None, ["width"]]
        assert [len(brief(r)["entries"]) for r in model.requests] == [2]
    assert identities() == [IDENTITY] * 4


@pytest.mark.parametrize("decision", [AUTO, {}])
@pytest.mark.usefixtures("individual_entries")
async def test_unmarked_creating_batch_only_needs_confirmation_at_renewal(monitored, model, revit, decision):
    floors(revit)
    host = monitored()
    model.turns.extend([reply(**APPROVE)] * 2)
    async with connect(host) as client:
        await unattended(client)
        first = unattended_card(await call(client, "call", calls=entries()))
        assert (await call(client, "confirm", **first, **AUTO))["autonomous"]
        done = await call(client, "call", calls=entries())
        assert done["autonomous"] and done["monitor"] == "builtin"
        assert not host.granted_runs and len(model.requests) == 1
        host.granted_runs = mcp_server.MAX_GRANTED_RUNS
        later = unattended_card(await call(client, "call", calls=entries()))
        assert len(model.requests) == 1 and identities() == [IDENTITY] * 4
        result = await call(client, "confirm", **later, **decision)
        if not decision:
            later = unattended_card(result)
            result = await call(client, "confirm", **later, **AUTO)
        assert result["monitor_reviewed"] and not host.granted_runs and len(model.requests) == 2


async def test_rejected_policy_card_offers_no_personal_approval(monitored, model):
    model.turns.append(reply(**REJECT))
    async with connect(monitored()) as client:
        await unattended(client)
        ids = unattended_card(await call(client, "call", **GRID_CALL))
        held = await call(client, "confirm", **ids, **AUTO)
        assert held["code"] == "monitor_rejected" and not held["autonomy"]["allowed"]
        assert held["next"] == held["confirm"]["how"] == mcp_server.UNATTENDED_STEPS["monitor_rejected"]
        assert "ask_options" not in held and not identities()


async def test_changed_prompt_and_failed_preflight_cannot_grant(monitored, model, monkeypatch):
    host = monitored()
    model.turns.append(reply(**APPROVE))
    async with connect(host) as client:
        await unattended(client)
        ids = unattended_card(await call(client, "call", **GRID_CALL))
        original = mcp_server.approval_prompt
        monkeypatch.setattr(mcp_server, "approval_prompt", lambda *a, **kw: original(*a, **kw) + "!")
        assert unattended_card(await call(client, "confirm", **ids, **AUTO)) == ids and not model.requests

        def invalid(*args):
            raise ApiError(422, "invalid_spec", "Failed preflight.")

        monkeypatch.setattr(engine, "_validate_card", invalid)
        assert (await call(client, "confirm", **ids, **AUTO))["code"] == "invalid_spec"
        assert (await call(client, "status"))["grant_scope"] == "none"
    assert not host.chat_approved and not identities()


async def test_dsh_parameterless_user_tool_one_confirm(monitored, model, level_counts):
    from tests.test_project_grants import designer

    host = monitored()
    port = host.h.ports.revit
    tool = "make_slab_type"
    body = '// LabelMarker\nreturn document.GetElement(new ElementId(42)).Duplicate("Slab");'
    description = "Duplicate the requested floor type."
    port.store.solidify(name=tool, code=body, description=description)
    model.turns.append(reply(**APPROVE))
    async with designer(host, name="dsh-mcp-client") as client:
        await unattended(client)
        args = {"tool": tool, "params": {}, "task": description}
        proposal = await call(client, "call", **args)
        ids = unattended_card(proposal)
        assert (await call(client, "confirm", **ids, **AUTO))["code"] == "expect_required"
        assert not model.requests and not identities()
        proposal = await call(client, "call", **args, expect=LEVELS_UNCHANGED)
        assert "ask_with" not in proposal and proposal["next"] == mcp_server.AUTONOMY_NEXT
        assert proposal["card"]["card_id"] != ids["card_id"]
        assert "Expect:" in proposal["text"] and "Expect:" in proposal["card"]["card"]
        done = await call(client, "confirm", **unattended_card(proposal), **AUTO)
        assert done["checks"][0]["passed"] and identities() == [IDENTITY]
        assert done["autonomous"] and "chat_approved" not in done and "designer_reply" not in done
        data = brief(model.requests[0])
        assert data["description"] == description and data["expect"] == LEVELS_UNCHANGED
        assert data["parameters"] == [] and "declared_parameters" not in data
        assert data["flagged"] == [{"line": 2, "literals": ["42"]}]
        assert data["code"] == ["  1: // LabelMarker", '  2: ' + body.splitlines()[1]]
        assert POLICY not in str(model.requests)
        assert (await call(client, "call", **args))["code"] == "expect_required"


@pytest.mark.parametrize("exclude", ["create_grid", "no_such_pack"])
async def test_autonomy_requires_readable_exclusions_and_eligible_tool(monitored, model, monkeypatch, exclude):
    monkeypatch.setenv("AUTO_RUN_EXCLUDE", exclude)
    host = monitored()
    async with connect(host) as client:
        status = await call(client, "status")
        mode = await call(client, "mode", mode_ticket=status["mode_ticket"], mode="unattended", policy=POLICY, shown=True)
        card = await call(client, "call", **GRID_CALL)
        if mode.get("mode"):
            assert card["code"] == "excluded_tool" and "card" not in card
        else:
            assert not card["autonomy"]["allowed"]
            assert (await call(client, "confirm", **card_ids(card), **AUTO))["code"] == "mode_required"
        assert not model.requests and not identities()


async def test_autonomy_renewal_cannot_refill_another_connection(monitored, model, monkeypatch, wall_by_id):
    from tests.test_clients import CONVERSATION

    monkeypatch.setattr(mcp_server, "MAX_GRANTED_RUNS", 1)
    host = monitored()
    model.turns.extend([reply(**APPROVE)] * 3)
    async with connect(host) as personal, connect(host) as agent:
        await unattended(agent)
        for client, decision in ((personal, CONVERSATION), (agent, AUTO)):
            ids = (asked if client is personal else unattended_card)(await call(client, "call", **GRID_CALL))
            assert "execution" in await call(client, "confirm", **ids, **decision)
            assert "execution" in await call(client, "call", **COPY_WALL)
            assert (await call(client, "status"))["grant_scope"] == "none"
        renewal = unattended_card(await call(agent, "call", **GRID_CALL))
        assert (await call(agent, "confirm", **renewal, **AUTO))["autonomous"]
        assert (await call(agent, "status"))["grant_scope"] == "autonomy"
        assert (await call(personal, "status"))["grant_scope"] == "none"
        asked(await call(personal, "call", **GRID_CALL))


def test_approval_and_background_contracts_are_documented():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    for name in ("CLAUDE.md", "CHANGELOG.md"):
        text = (root / name).read_text(encoding="utf-8").split("## [0.2.0]", 1)[0]
        for term in ("harness_call", "expect", "autonomy_access", "autonomy_runs", "monitor_rejected",
                     "generalize_dry_run", "probe_refused", "dry_run_unavailable", "per connection",
                     "mode_ticket", "restore", "--no-chat-approval"):
            assert term in " ".join(text.split()), (name, term)


def test_run_first_limits_are_documented():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    for name in ("README.md", "CHANGELOG.md", "CLAUDE.md"):
        text = " ".join((root / name).read_text(encoding="utf-8").split())
        for term in ("run_differs_from_dry_run", "unreviewed", "card review time", "after_review",
                     "no_change_journal", "harness_status.run_first", "review_first_because",
                     "rest of the connection"):
            assert term in text, (name, term)


def test_intervening_failure_review_rule_is_documented():
    from pathlib import Path

    spec = (Path(__file__).resolve().parents[1] / "CLAUDE.md").read_text(encoding="utf-8")
    rule = " ".join(spec.split()).split("At each call's turn", 1)[1].split("Cancel abandoned", 1)[0]
    assert "approval or question" in rule and "intervening failure" in rule
    assert "Keep rejections and unavailable verdicts" in rule


def test_owner_controls_and_save_checks_are_documented():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    readme = (root / "README.md").read_text(encoding="utf-8")
    ask = next(line for line in readme.splitlines() if line.startswith("| `ask` (default)"))
    changes = (root / "CHANGELOG.md").read_text(encoding="utf-8").split("### Added", 1)[1].split("\n##", 1)[0]
    for text in (ask, changes):
        for term in ("autonomy by default", "chat grants", "configured monitor", "--no-autonomy",
                     IDENTITY, "renewal", "save time", "token equality"):
            assert term in " ".join(text.split())
