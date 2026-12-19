"""One designer decision relayed in chat, on the direct MCP route."""
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from mcp import types

from revit_harness import cli, engine, mcp_server
from revit_harness.errors import ApiError
from tests.fake_model import FAKE_KEY
from tests.fake_revit import WALL
from tests.test_command_line import writes
from tests.test_document_changes import change_snapshot_fingerprint, floors
from tests.test_grants_and_review import identities
from tests.test_late_forms import Delayed, conversations
from tests.test_mcp_route import DIRECT_020, GRID, GRID_REQUEST, GRID_TURN, grid_card
from tests.test_mcp_server import start_ask, _confirm, _wall_card, anyio_backend, ask_each_then, connect, server
from tests.test_unshown_prompts import Window, answering, threshold
from tests.test_write_batch import card_ids, entries
from tests.test_write_code import ARGS, DELETING, call, checked, compiling, ran


pytestmark = pytest.mark.anyio
CHAT = "designer:mcp-chat"


def asked(result):
    assert result["state"] == "card" and result["code"] == "ask_in_chat", result
    decision = result["card"]["confirm"]
    assert result["confirm"] == decision and decision["allowed"] is False
    assert decision["reason"] == "ask_in_chat" and decision["how"]
    assert "execution" not in result and "results" not in result and "granted" not in result
    for part in ("full text in chat", "ask_options", "wait", "designer's own answer", "never answer for the designer",
                 "harness_confirm", "session_id", "card_id", "designer_reply", "exact words", "selected option",
                 "designer_decision", "decline", "harness_decline", "careful changes", "review", "server process"):
        assert part in result["next"].lower()
    assert [o["decision"] for o in result["ask_options"]] in (["once", "decline"], ["once", "conversation", "decline"])
    if "ask_with" not in result:
        assert "question or choice tool" in result["next"] and "otherwise in chat" in result["next"]
    assert "grant" not in result["text"].lower()
    return card_ids(result)


@pytest.mark.parametrize("mode", ["ask", "auto", "client", "never"])
@pytest.mark.parametrize("route", ["direct", "delegate"])
def test_owner_can_opt_out_in_every_mode_and_route(mode, route, capsys):
    flags = ["mcp", "--confirm", mode, "--route", route, "--print-instructions"]
    for extra in ([], ["--no-chat-approval"], ["--no-chat-grant"], ["--no-chat-approval", "--no-chat-grant"]):
        assert cli.main([*flags, *extra]) == 0
        result = capsys.readouterr()
        active = mode == "ask" and route == "direct" and "--no-chat-approval" not in extra
        assert not result.err and result.out == mcp_server.instructions_for(route, active) + "\n"
        assert ("ask_in_chat" in result.out) == active


@pytest.mark.parametrize("mode", ["ask", "auto", "client", "never"])
@pytest.mark.parametrize("route", ["direct", "delegate"])
async def test_only_direct_ask_exposes_chat(server, mode, route):
    for opt_out in (False, True):
        active = mode == "ask" and route == "direct" and not opt_out
        async with connect(server(mode, route=route, no_chat_approval=opt_out)) as client:
            status = await call(client, "status")
            assert status["chat_approval"] is status["chat_grant"] is active
            tools = (await client.list_tools()).tools
            confirm = next(t for t in tools if t.name == "harness_confirm")
            assert ("designer_reply" in confirm.input_schema["properties"]) == active
            assert ("designer_decision" in confirm.input_schema["properties"]) == active
            assert ("designer_reply" in confirm.description) == active
            if not opt_out:
                default = tools
            elif route != "direct":
                assert tools == default
            elif mode != "ask":
                # The opt-out keeps the old direct catalogue even outside ask mode.
                baseline = json.loads(DIRECT_020.read_text(encoding="utf-8"))["descriptions"]
                assert [t.name for t in tools] == [t.name for t in default]
                for tool in tools:
                    if tool.name in ("harness_code", "harness_tools"):
                        assert tool.description == baseline[tool.name]
                        enhanced = next(t for t in default if t.name == tool.name)
                        assert mcp_server.CODE_SIZE_ADVICE in enhanced.description
                    elif tool.name == "harness_call":
                        assert tool.description == baseline[tool.name]
                        enhanced = next(t for t in default if t.name == tool.name)
                        assert enhanced.description == tool.description
                        assert "(up to 20)" in enhanced.description
                    else:
                        assert tool.description == next(t.description for t in default if t.name == tool.name)


async def test_only_the_owner_can_disable_the_chat_protocol(server, capsys):
    from tests.test_tool_search import before_t53
    baseline = json.loads(DIRECT_020.read_text(encoding="utf-8"))
    async with connect(server()) as client:
        instructions = (await client.initialize()).instructions
        enabled = {t.name: t for t in before_t53((await client.list_tools()).tools)}
        status = await call(client, "status")
        assert status["chat_approval"] is status["chat_grant"] is True
        for key in ("chat_grant", "no_chat_grant"):
            assert (await call(client, "status", **{key: True}))["code"] == "invalid_arguments"
        assert len(instructions) < 2500 and "ask_in_chat" in instructions and "designer_reply" in instructions
        assert "Never ask the designer in chat" not in instructions
        assert cli.main(["mcp", "--print-instructions"]) == 0
        assert capsys.readouterr().out == instructions + "\n"
    async with connect(server(no_chat_approval=True)) as client:
        assert (await client.initialize()).instructions == baseline["instructions"]
        disabled = {t.name: t for t in (await client.list_tools()).tools}
        for name in ("harness_code", "harness_call", "harness_confirm"):
            context = disabled[name].input_schema["properties"]["context"]
            assert list(context) == ["description", "maxLength", "title", "type"]
        for key in ("query", "task"):
            field = disabled["harness_tools"].input_schema["properties"][key]["anyOf"][0]
            assert list(field) == ["maxLength", "type"]
        assert (await call(client, "status"))["chat_approval"] is False
        assert (await call(client, "status", no_chat_approval=True))["code"] == "invalid_arguments"
        assert (await call(client, "status", chat_approval=True))["code"] == "invalid_arguments"
        injected = await call(client, "confirm", session_id="s", designer_reply="yes")
        assert injected["code"] == "invalid_arguments"
    for name, tool in disabled.items():
        assert tool.description == baseline["descriptions"][name]
        assert "designer_reply" not in str(tool.input_schema) and "chat_approval" not in str(tool.output_schema)
        if name != "harness_confirm":
            assert enabled[name].input_schema == tool.input_schema
            description = enabled[name].description
            if name == "harness_code":
                assert mcp_server.REUSE_ADVICE in description
                description = description.replace(mcp_server.REUSE_ADVICE, mcp_server.SAVE_ADVICE_020)
                for addition in (mcp_server.HELPER_DESCRIPTION, mcp_server.CODE_SIZE_ADVICE):
                    assert addition in description
                    description = description.replace(addition + " ", "")
            if name == "harness_call":
                assert "(up to 50)" in description
                description = description.replace("(up to 50)", "(up to 20)")
            assert description == tool.description
        else:
            assert "designer_reply" in enabled[name].description
            assert enabled[name].input_schema["required"] == ["session_id"]
            field = enabled[name].input_schema["properties"]["designer_reply"]
            assert field["type"] == "string" and (field["minLength"], field["maxLength"]) == (1, 400)
            properties = enabled[name].input_schema["properties"]
            assert set(properties) == (set(tool.input_schema["properties"]) - {"context"}) | {"designer_reply", "designer_decision"}
            assert properties["designer_decision"]["enum"] == ["once", "conversation", "autonomy"]
            assert mcp_server.AUTONOMY_HELP in properties["designer_decision"]["description"]
            assert properties["designer_decision"]["default"] == "once"
        if name in ("harness_call", "harness_code", "harness_confirm"):
            fields = enabled[name].output_schema["properties"]
            assert "ask_with" not in fields
            option = fields["ask_options"]["items"]
            assert set(option["required"]) == {"decision", "label", "description"}
            assert option["properties"]["decision"]["enum"] == ["once", "conversation", "decline"]
        elif name != "harness_status":
            assert enabled[name].output_schema == tool.output_schema


@pytest.mark.parametrize("fast", [False, True])
async def test_opt_out_refusals_explain_how_to_restore_chat(server, fast, threshold):
    async with connect(server(no_chat_approval=True), answering(("cancel", None)) if fast else None) as client:
        refused = await call(client, "call", tool="create_grid", params=GRID)
        assert refused["confirm"]["reason"] == ("client_did_not_show" if fast else "client_cannot_ask")
        assert refused["confirm"]["how"] == mcp_server.HOW["ask"]
        for phrase in ("Nothing was written", "without --no-chat-approval", "client's chat",
                       "REVIT_HARNESS_WINDOW=1", "harness window", "call harness_confirm again"):
            assert phrase in refused["text"] and phrase in refused["next"]
        assert "execution" not in refused and not identities()


@pytest.mark.parametrize("fast", [False, True])
@pytest.mark.parametrize("opt_out", [False, True])
async def test_delegate_refusals_keep_020_wording(server, fast, opt_out, threshold):
    host = server(route="delegate", no_chat_approval=opt_out)
    async with connect(host, answering(("cancel", None)) if fast else None) as client:
        result = await call(client, "call", tool="create_grid", params=GRID)
    if fast:
        reason = "client_did_not_show"
        text = ("The client answered the approval form itself without showing it to the designer. Nothing was "
                "written and the card is still pending. The owner can enable the harness's own approval window "
                "by setting REVIT_HARNESS_WINDOW=1 for this server; then call harness_confirm again.")
        block = ("this client answered the approval form itself without showing it, so nothing was "
                 "written; the owner can set REVIT_HARNESS_WINDOW=1 for this server to approve in the "
                 "harness's own window")
    else:
        reason = "client_cannot_ask"
        text = "Confirmation refused (client_cannot_ask)."
        block = "this client cannot show an approval form"
    decision = {"allowed": False, "reason": reason,
                "how": "Calling harness_confirm asks the designer to choose in the MCP client's approval prompt."}
    if fast:
        decision["detail"] = text
    assert result["confirm"] == result["card"]["confirm"] == decision
    assert result["text"] == text and result["code"] == reason and result["stop_code"] == "needs_person"
    assert result["next"] == ("Decline this card first with harness_decline. Tell the designer " + block
                              + ". Do not resend and do not call harness_call for this change.")
    assert "--no-chat-approval" not in str(result) and not identities()


async def test_structured_write_asks_again_then_records_only_the_designers_reply(server, revit, monkeypatch):
    host = server()
    diagnostics = []
    monkeypatch.setattr(host.output, "diagnostic", diagnostics.append)
    async with connect(host) as client:
        card = await call(client, "call", tool="create_wall", params=WALL, derived=["height"])
        ids = asked(card)
        assert "Tool: create_wall" in card["text"] and "agent:derived" in card["text"]
        again = await call(client, "confirm", **ids)
        assert asked(again) == ids and again["text"] == card["text"]
        assert not writes(revit) and not identities()
        done = await call(client, "confirm", **ids, designer_reply="  Yes\nonce\t" + FAKE_KEY + "  ")
        assert done["execution"]["success"] and done["chat_approved"] is True
        assert done["designer_reply"] == r"Yes\nonce\t[redacted]"
        assert "granted" not in done and "agent_reviewed" not in done
        status = await call(client, "status", session_id=ids["session_id"])
        assert status["chat_approval"] and status["chat_approved"] == host.chat_approved
        entry, = host.chat_approved
        assert entry == {**ids, "reply": done["designer_reply"], "decision": "once", "tool": "create_wall",
                         "success": True, "time": entry["time"], "build": status["build"]["label"]} and entry["time"]
        assert (await call(client, "confirm", **ids, designer_reply="yes"))["code"] == "not_ready"
    assert "Executed on the designer's reply relayed in chat: create_wall." in diagnostics
    assert len(writes(revit)) == 1 and identities() == [CHAT]
    assert not host.agent_reviewed and not host.grants and host.granted_runs == 0


@pytest.mark.parametrize("fast", [False, True])
async def test_first_confirm_cannot_preanswer_its_own_ticket(server, model, threshold, fast):
    designer = answering(("decline", None))
    host = server()
    async with connect(host, designer if fast else None) as client:
        card = await grid_card(client, model)
        ids = card_ids(card)
        how = card["card"]["confirm"]["how"]
        if fast:
            assert how == mcp_server.HOW["ask"]
        else:
            assert "harness_confirm" in how and "approval text" in how and "show the designer in chat" in how
            assert "approval prompt" not in how
        first = await call(client, "confirm", **ids, designer_reply="yes")
        assert asked(first) == ids and not identities()
        assert "Follow next" in first["card"]["card"] and "Call harness_confirm now" not in first["card"]["card"]
        if fast:
            assert designer.asked == [first["text"]]
        assert "Task (written by the model): One grid" in first["text"]
        done = await call(client, "confirm", **ids, designer_reply="Y")
        assert done["execution"]["success"] and done["designer_reply"] == "Y"
        if fast:
            asked(await call(client, "call", tool="create_wall", params=WALL))
            assert len(designer.asked) == 1
    assert identities() == [CHAT] and not host.grants


async def test_ticket_client_fast_cancel_reaches_chat_only_on_a_later_call(server, model, threshold):
    from mcp.client import Client

    host = server()
    async with Client(host.server, mode="2026-07-28", elicitation_callback=ask_each_then(None)) as client:
        await start_ask(client)
        sid = await _wall_card(client, model)
        form = await _confirm(client, sid)
        reply = {"approve": types.ElicitResult(action="cancel")}
        ids = card_ids(await call(client, "status", session_id=sid))
        first = await client.session.call_tool("harness_confirm", {**ids, "designer_reply": "Yes"},
                                               request_state=form.request_state, input_responses=reply)
        result = first.structured_content
        assert asked(result) == ids and not identities()
        assert result["text"] == form.input_requests["approve"].params.message
        assert (await call(client, "confirm", **ids, designer_reply="Yes"))["execution"]["success"]
    assert identities() == [CHAT]


@pytest.mark.parametrize("answer,reason", [("yes", None), ("no", "declined"), ("too_long", "prompt_too_long"),
                                          ("unavailable", "ask_in_chat")])
async def test_window_takes_priority_even_after_fast_cancel(server, monkeypatch, threshold, answer, reason):
    window = Window(monkeypatch, answer)
    designer = answering(("cancel", None))
    async with connect(server(), designer) as client:
        result = await call(client, "call", tool="create_grid", params=GRID)
        assert window.shown == designer.asked and len(window.shown) == 1
        if reason:
            assert result["confirm"]["reason"] == reason and not identities()
        else:
            assert result["execution"]["success"] and identities() == ["designer:mcp-call"]


@pytest.mark.parametrize("no_chat_grant", [False, True])
async def test_shown_forms_still_decide_and_can_grant(server, model, threshold, no_chat_grant):
    designer = answering(("accept", {"decision": "decline"}), ("accept", {"decision": "all"}))
    host = server(no_chat_grant=no_chat_grant)
    async with connect(host, designer) as client:
        ids = card_ids(await grid_card(client, model))
        result = await call(client, "confirm", **ids, designer_reply="yes")
        assert result["confirm"]["reason"] == "declined" and not identities()
        assert (await call(client, "confirm", **ids))["execution"]["success"]
    assert len(designer.asked) == 2 and not host.grants and not host.chat_approved
    assert identities() == ["designer:mcp"]


async def test_client_prompt_error_does_not_disable_working_forms(server, model):
    prompts = []

    async def designer(ctx, params):
        prompts.append(params.message)
        if len(prompts) == 1:
            raise ValueError("Fake client cannot show this form")
        return types.ElicitResult(action="accept", content={"decision": "decline"})

    host = server()
    async with connect(host, designer) as client:
        ids = card_ids(await grid_card(client, model))
        asked(await call(client, "confirm", **ids))
        result = await call(client, "confirm", **ids, designer_reply="yes")
        assert result["confirm"]["reason"] == "declined"
    assert len(prompts) == 2 and not identities() and not host.chat_approved


async def test_timeout_and_unsafe_prompt_never_issue_chat_tickets(server, model, monkeypatch, threshold):
    host = server()

    async def timeout(*args):
        raise TimeoutError

    async with connect(host, answering(("cancel", None))) as client:
        ids = card_ids(await grid_card(client, model))
        with monkeypatch.context() as patch:
            patch.setattr(host, "wait_form", timeout)
            assert (await call(client, "confirm", **ids))["code"] == "approval_unanswered"
            patch.setattr(mcp_server, "approval_prompt", lambda *a, **kw: None)
            assert (await call(client, "confirm", **ids))["code"] == "prompt_unsafe"
        asked(await call(client, "confirm", **ids, designer_reply="yes"))
        assert not identities()


async def test_invalid_and_control_heavy_replies(server):
    host = server()
    async with connect(host) as client:
        ids = asked(await call(client, "call", tool="create_grid", params=GRID))
        for value in ("", " \t", "a" * 401, True, 42, None, {}):
            assert (await call(client, "confirm", **ids, designer_reply=value))["code"] == "invalid_args"
        both = await call(client, "confirm", **ids, designer_reply="yes", review="approve", review_reason="Checked.")
        assert both["code"] == "invalid_args" and not identities()
        asked(await call(client, "confirm", session_id=ids["session_id"], designer_reply="yes"))
        reply = "Y" + "\x1b" * 398 + "!"
        done = await call(client, "confirm", **ids, designer_reply="  " + reply + "  ")
        assert done["execution"]["success"]
        kept = host.chat_approved[0]["reply"]
        assert kept == done["designer_reply"] and kept.startswith(r"Y\u001b") and len(kept) <= 400


@pytest.mark.parametrize("args", [
    {"designer_decision": "once"},
    {"designer_decision": "conversation"},
    {"designer_decision": "conversation", "designer_reply": "yes", "review": "approve"},
    {"designer_decision": "once", "designer_reply": "yes", "review": None},
    *({"designer_decision": value, "designer_reply": "yes"} for value in ("decline", "all", "project", "", None, 1)),
])
async def test_invalid_decision_consumes_ticket_without_executing(server, args):
    host = server()
    async with connect(host) as client:
        ids = asked(await call(client, "call", tool="create_grid", params=GRID))
        assert (await call(client, "confirm", **ids, **args))["code"] == "invalid_args"
        for decision in ("once", "conversation"):
            retry = await call(client, "confirm", **ids, designer_decision=decision, designer_reply="yes")
            assert retry["code"] == "invalid_args"
        assert asked(await call(client, "confirm", **ids)) == ids
        assert (await call(client, "status"))["grant_scope"] == "none"
    assert not identities() and not host.chat_approved


@pytest.mark.parametrize("decision", [{}, {"designer_decision": "conversation"}])
async def test_changed_prompt_requires_a_fresh_answer_even_if_a_grant_appears(server, monkeypatch, decision):
    host = server()
    async with connect(host) as client:
        first = await call(client, "call", tool="create_grid", params=GRID)
        ids = asked(first)
        original = mcp_server.approval_prompt
        monkeypatch.setattr(mcp_server, "approval_prompt", lambda *a, **kw: original(*a, **kw) + "\nNew wording")
        host.grants.add("*")
        again = await call(client, "confirm", **ids, designer_reply="yes", **decision)
        assert asked(again) == ids and again["text"] == first["text"] + "\nNew wording"
        assert not identities() and host.granted_runs == 0
        assert (await call(client, "confirm", **ids, designer_reply="yes"))["execution"]["success"]
    assert host.grants == {"*"} and host.granted_runs == 0 and identities() == [CHAT]


@pytest.mark.parametrize("use_new_id", [True, False])
async def test_changed_card_with_identical_text_reasks(server, revit, model, use_new_id):
    revit.document_changes = True
    async with connect(server()) as client:
        first = await grid_card(client, model)
        old = card_ids(first)
        original = await call(client, "confirm", **old)
        assert asked(original) == old
        revit.outside_edit(modified=[2])
        model.turns.append(GRID_TURN)
        new = card_ids(await call(client, "request", session_id=old["session_id"], message=GRID_REQUEST))
        assert old["card_id"] != new["card_id"]
        result = await call(client, "confirm", **(new if use_new_id else old), designer_reply="yes")
        assert asked(result) == new and result["text"] == original["text"] and not identities()


async def test_reasking_replaces_the_deadline_on_the_bound_clock(server):
    now = [100.]
    host = server(form_wait=0)
    host.h.ports = replace(host.h.ports, clock=SimpleNamespace(monotonic=lambda: now[0]))
    async with connect(host) as client:
        first = await call(client, "call", tool="create_grid", params=GRID)
        ids = asked(first)
        now[0] += mcp_server.FORM_LATE_SECONDS + 1
        late = await call(client, "confirm", **ids, designer_reply="yes")
        assert asked(late) == ids and late["text"] == first["text"] and not identities()
        now[0] += 1
        assert asked(await call(client, "confirm", **ids)) == ids
        now[0] += mcp_server.FORM_LATE_SECONDS
        assert (await call(client, "confirm", **ids, designer_reply="yes"))["execution"]["success"]
    assert identities() == [CHAT]


async def test_ticket_does_not_cross_a_connection_or_session(server, model):
    host = server()
    async with connect(host) as first, connect(host) as other:
        one = card_ids(await grid_card(first, model))
        two = card_ids(await grid_card(first, model))
        assert one["session_id"] != two["session_id"] and one["card_id"] == two["card_id"]
        asked(await call(first, "confirm", **one))
        asked(await call(first, "confirm", **two, designer_reply="yes"))
        asked(await call(other, "confirm", **one, designer_reply="yes"))
        assert not identities()
        assert (await call(first, "confirm", **one, designer_reply="yes"))["execution"]["success"]
    assert identities() == [CHAT]


async def test_form_decline_revokes_other_connections_chat_tickets_for_only_that_session(server, model, revit):
    host = server()
    designer = answering(("accept", {"decision": "decline"}))
    async with connect(host) as first, connect(host, designer) as second, connect(host) as third:
        ids = card_ids(await grid_card(first, model))
        other = card_ids(await grid_card(first, model))
        for client in (first, third):
            asked(await call(client, "confirm", **ids))
        asked(await call(first, "confirm", **other))
        declined = await call(second, "confirm", **ids)
        assert declined["confirm"]["reason"] == "declined" and len(designer.asked) == 1
        for client in (first, third):
            assert asked(await call(client, "confirm", **ids, designer_reply="Yes")) == ids
        assert not identities() and not writes(revit)
        assert (await call(first, "confirm", **other, designer_reply="Yes"))["execution"]["success"]
    assert identities() == [CHAT]


@pytest.mark.parametrize("other_connection", [False, True])
async def test_decline_clears_ticket_even_for_an_identical_new_card(server, model, other_connection, conversations):
    host = server()
    async with connect(host) as client, connect(host) as other:
        ids = card_ids(await grid_card(client, model))
        asked(await call(client, "confirm", **ids))
        assert ids["session_id"] in conversations[0].chat_tickets
        declined = await call(other if other_connection else client, "decline", session_id=ids["session_id"])
        assert declined["text"] == "Card declined."
        assert not conversations[0].chat_tickets
        model.turns.append(GRID_TURN)
        new = await call(client, "request", session_id=ids["session_id"], message=GRID_REQUEST)
        assert ids == card_ids(new)
        assert asked(await call(client, "confirm", **ids, designer_reply="yes")) == ids
    assert not identities()


@pytest.mark.parametrize("in_flight", [False, True])
async def test_late_form_decline_revokes_chat_before_the_next_form_call(
        server, model, conversations, monkeypatch, in_flight):
    host = server(form_wait=.05)
    answer = Delayed({"decision": "decline"})
    async with connect(host) as chat, connect(host, answer) as forms:
        ids = card_ids(await grid_card(chat, model))
        asked(await call(chat, "confirm", **ids))
        assert (await call(forms, "confirm", **ids))["code"] == "approval_unanswered"
        assert ids["session_id"] in conversations[0].chat_tickets
        if in_flight:
            prepare = host.prepare_approval

            async def decline_before_dispatch(ctx, args, kind):
                if isinstance(args, mcp_server.ChatConfirm):
                    assert not conversations[0].chat_tickets  # already taken by this call
                    await answer.deliver(forms)
                return await prepare(ctx, args, kind)

            monkeypatch.setattr(host, "prepare_approval", decline_before_dispatch)
        else:
            await answer.deliver(forms)
            assert not conversations[0].chat_tickets
        assert asked(await call(chat, "confirm", **ids, designer_reply="Yes")) == ids
        assert not identities()


async def test_failed_preflight_consumes_the_ticket_while_the_card_stays_ready(server, monkeypatch):
    def invalid(*args):
        raise ApiError(422, "invalid_spec", "Test preflight refusal.")

    host = server()
    async with connect(host) as client:
        ids = asked(await call(client, "call", tool="create_grid", params=GRID))
        with monkeypatch.context() as patch:
            patch.setattr(engine, "_validate_card", invalid)
            refused = await call(client, "confirm", **ids, designer_reply="yes")
        assert refused["code"] == "invalid_spec" and not host.chat_approved
        assert asked(await call(client, "confirm", **ids, designer_reply="yes")) == ids
        assert not identities()
        assert (await call(client, "confirm", **ids, designer_reply="yes"))["execution"]["success"]
    assert identities() == [CHAT]


async def test_current_document_fingerprint_still_checked(server, revit):
    revit.document_changes = True
    floors(revit)
    async with connect(server()) as client:
        ids = asked(await call(client, "call", **entries(1)[0]))
        change_snapshot_fingerprint(revit, "title")
        refused = await call(client, "confirm", **ids, designer_reply="yes")
        assert refused["code"] == "card_changed" and "chat_approved" not in refused
    assert not ran(revit, "Floor.Create(")


@pytest.mark.usefixtures("individual_entries")
async def test_batch_uses_one_chat_approval_without_charging_or_renewing_a_grant(server, revit):
    floors(revit)
    host = server()
    host.granted_runs = mcp_server.MAX_GRANTED_RUNS - 1
    calls = entries()
    calls[1]["derived"] = ["width"]
    async with connect(host) as client:
        ids = card_ids(await call(client, "call", calls=calls))
        prompt = await call(client, "confirm", **ids)
        assert asked(prompt) == ids and not identities()
        assert all(part in prompt["text"] for part in ("2 writes", "1. Tool:", "2. Tool:", "agent:derived"))
        done = await call(client, "confirm", **ids, designer_reply="Both please")
        assert done["chat_approved"] and done["results"] == [dict(index=1, ids=[4242]), dict(index=2, ids=[4242])]
        assert "granted" not in done and len(host.chat_approved) == 1
    assert identities() == [CHAT, CHAT] and host.granted_runs == mcp_server.MAX_GRANTED_RUNS - 1
    assert not host.grants and not host.agent_reviewed


@pytest.mark.parametrize("args", [ARGS, DELETING], ids=["ordinary", "careful"])
async def test_whole_checked_code_approved_once_then_recorded(server, compiling, revit, args):
    host = server()
    async with connect(host) as client:
        result = await call(client, "code", **args)
        ids = asked(result)
        assert len(checked(revit)) == 1 and not ran(revit)
        assert args["name"] in result["text"] and "  3: return " in result["text"]
        done = await call(client, "confirm", **ids, designer_reply="Run this once")
        assert done["execution"]["success"] and "new_tools" not in done
        assert done["chat_approved"] and "harness_review_tools" not in done.get("next", "")
    assert len(ran(revit)) == 1 and identities() == [CHAT]
    assert not host.grants and not host.agent_reviewed and not host.granted_runs

