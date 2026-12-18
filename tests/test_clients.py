"""Client-specific approval fallback over both MCP handshakes."""
import argparse
from dataclasses import FrozenInstanceError

import pytest

from revit_harness import cli, mcp_server
from revit_harness.clients import adapter_for
from tests.fake_model import FAKE_KEY
from tests.fake_revit import WALL
from tests.test_chat_approval import CHAT, asked
from tests.test_document_changes import change_snapshot_fingerprint
from tests.test_grants_and_review import GRID, REASON, grid_card, identities
from tests.test_mcp_route import GRID_REQUEST, GRID_TURN
from tests.test_mcp_server import anyio_backend, server
from tests.test_project_grants import URI, designer
from tests.test_unshown_prompts import Window, answering, counting, threshold
from tests.test_write_batch import card_ids, entries, floors
from tests.test_write_code import DELETING, LEVEL_DELETED, call, compiling, ran


pytestmark = pytest.mark.anyio
DSH = "dsh-mcp-client"
CLIENTS = [("default", "default"), ("unlisted-client", "default"), (DSH, "dsh"), ("antigravity-client", "antigravity")]
ONCE = "Execute once"
GRANT = "Execute and allow every change in this conversation"
DECLINE = "Decline"
GRID_CALL = {"tool": "create_grid", "params": GRID}
CALL_GRANT = "designer:mcp-call-grant"
CONVERSATION = {"designer_decision": "conversation", "designer_reply": "同意本次对话中的所有更改"}


def test_adapter_names_are_exact_and_frozen():
    default = adapter_for()
    for name in (None, "", "  ", "other", "dsh", "my-dsh-client", "dsh-mcp-client2", "x-dsh-mcp-client"):
        assert adapter_for(name) is default
    assert default.key == "default" and default.question_tool is None
    dsh = adapter_for(DSH)
    assert adapter_for("  DSH-Mcp-CLIENT\t") is adapter_for("d\u017fh-mcp-client") is dsh
    assert dsh.key == "dsh" and dsh.names == (DSH,)
    assert dsh.question_tool == "ask_user_question"
    with pytest.raises(FrozenInstanceError):
        default.question_tool = "ask"


def test_default_and_antigravity_give_generic_instructions():
    for name, key in (("", "default"), (" Antigravity-Client ", "antigravity")):
        adapter = adapter_for(name)
        assert adapter.key == key and adapter.question_tool is None
        assert adapter.chat_how == "Calling harness_confirm returns the approval text to show the designer in chat."
        assert "ask_options" in adapter.ask_how
        assert adapter.next_chat() == adapter_for().next_chat()


@pytest.fixture(params=["legacy", "2026-07-28"])
def protocol(request):
    return request.param


def client_for(host, protocol, name=DSH, answer=None):
    return designer(host, answer, protocol=protocol, name=name)


def question(result, grant=True, name=DSH):
    ids = asked(result)
    assert "chat_approved" not in result
    choices = result["ask_options"]
    expected = [("once", ONCE), ("decline", DECLINE)]
    if grant:
        expected.insert(1, ("conversation", GRANT))
        assert str(mcp_server.MAX_GRANTED_RUNS) in choices[1]["description"]
    assert [(o["decision"], o["label"]) for o in choices] == expected
    assert all(set(o) == {"decision", "label", "description"} and o["description"] for o in choices)
    step = result["next"]
    assert step.isascii() and "translate" in step
    if name == DSH:
        assert result["ask_with"] == "ask_user_question"
        assert step.index("full text in chat") < step.index("ask_user_question")
    else:
        assert "ask_with" not in result and "ask_user_question" not in step
    return ids


async def test_adapter_is_resolved_once_per_connection(server, protocol, monkeypatch):
    seen = []

    def resolve(name):
        seen.append(name)
        return adapter_for(name)

    monkeypatch.setattr(mcp_server, "adapter_for", resolve)
    host = server()
    unknown = "x-" + DSH + "\n" + FAKE_KEY
    async with client_for(host, protocol) as client, client_for(host, protocol, unknown) as other:
        schemas = {t.name: t.output_schema for t in (await client.list_tools()).tools}
        assert schemas["harness_status"]["properties"]["client_adapter"] == {"type": "string"}
        for name in ("harness_call", "harness_code", "harness_confirm"):
            schema = schemas[name]
            assert {"ask_with", "ask_options"} <= schema["properties"].keys()
            assert all(not {"ask_with", "ask_options"}.intersection(branch["required"]) for branch in schema["oneOf"])
        status = await call(other, "status")
        assert status["client_adapter"] == "default" and DSH not in str(status)
        assert (await call(client, "status"))["client_adapter"] == "dsh"
        card = await call(client, "call", **GRID_CALL)
        sid = question(card)["session_id"]
        assert (await call(client, "status", session_id=sid))["client_adapter"] == "dsh"
        assert (await call(client, "decline", session_id=sid))["text"] == "Card declined."
    assert seen == [DSH, unknown] and not identities()


@pytest.mark.parametrize("name,key", CLIENTS)
async def test_grant_label_alone_only_approves_once(server, protocol, name, key):
    async with client_for(server(), protocol, name) as client:
        ids = question(await call(client, "call", **GRID_CALL), name=name)
        done = await call(client, "confirm", **ids, designer_reply=GRANT)
        assert done["execution"]["success"] and done["chat_approved"] and done["designer_reply"] == GRANT
        status = await call(client, "status")
        assert status["client_adapter"] == key and status["grant_scope"] == "none"
        row, = status["chat_approved"]
        assert row["decision"] == "once" and "granted" not in row
        assert (await call(client, "confirm", **ids, **CONVERSATION))["code"] == "invalid_args"
        question(await call(client, "call", **GRID_CALL), name=name)
    assert identities() == [CHAT]


async def test_default_client_losing_forms_still_asks_in_chat(server, monkeypatch):
    from tests.test_grants_and_review import accepting

    async with designer(server(), accepting([], {"decision": "all"}), protocol="2026-07-28") as client:
        assert (await call(client, "call", **GRID_CALL))["execution"]["success"]
        assert (await call(client, "call", **GRID_CALL))["granted"]
        monkeypatch.setattr(mcp_server, "can_ask", lambda ctx: False)
        asked(await call(client, "call", **GRID_CALL))
    assert identities() == [CALL_GRANT, "designer:mcp-call"]


@pytest.mark.parametrize("name,key", CLIENTS)
@pytest.mark.parametrize("reply", [CONVERSATION["designer_reply"], "Yes, go ahead"])
async def test_offered_decision_grants_on_any_client(server, protocol, name, key, reply):
    host = server()
    async with designer(host, uris=[URI], name=name, protocol=protocol) as client:
        status = await call(client, "status")
        assert status["client_adapter"] == key and status["chat_grant"] is True
        assert status["project_label"] and status["grant_scope"] == "none"
        card = await call(client, "call", **GRID_CALL)
        ids = question(card, name=name)
        assert "Tool: create_grid" in card["text"]
        done = await call(client, "confirm", **ids, designer_reply=reply, designer_decision="conversation")
        assert done["execution"]["success"] and done["chat_approved"] and "granted" not in done
        status = await call(client, "status")
        row, = status["chat_approved"]
        assert row["decision"] == "conversation" and row["reply"] == reply and "granted" not in row
        assert status["grant_scope"] == "conversation" and not host.project_grants.entries()
        assert (await call(client, "confirm", **ids, **CONVERSATION))["code"] == "invalid_args"
        direct = await call(client, "call", tool="create_wall", params=WALL)
        assert direct["granted"] and direct["execution"]["success"] and "ask_options" not in direct
        for held in (await call(client, "code", **DELETING, expect=LEVEL_DELETED),
                     await call(client, "call", **GRID_CALL, derived=["start_x"])):
            assert held["confirm"]["reason"] == "agent_review_required" and "execution" not in held
    assert identities() == [CALL_GRANT, CHAT] and not host.project_grants.entries()


async def test_grant_is_connection_local_and_reuses_review_and_identities(server, protocol, model, revit, monkeypatch):
    host, diagnostics = server(), []
    monkeypatch.setattr(host.output, "diagnostic", diagnostics.append)
    async with client_for(host, protocol) as client, client_for(host, protocol) as other:
        pending = question(await call(client, "call", **GRID_CALL))
        ids = question(await call(client, "call", **GRID_CALL))
        done = await call(client, "confirm", **ids, designer_reply="  " + GRANT + "\t", designer_decision="conversation")
        assert done["execution"]["success"] and done["chat_approved"] and "granted" not in done
        assert identities() == [CHAT] and not host.granted_runs
        status = await call(client, "status")
        assert status["grant_scope"] == "conversation"
        row, = status["chat_approved"]
        assert row["decision"] == "conversation" and row["reply"] == GRANT and row["session_id"] == ids["session_id"]
        assert "Granted every change for this conversation on the designer's choice relayed in chat." in diagnostics
        assert (await call(other, "status"))["grant_scope"] == "none"
        question(await call(other, "call", **GRID_CALL))
        assert question(await call(client, "confirm", **pending)) == pending
        assert identities() == [CHAT]

        direct = await call(client, "call", tool="create_wall", params=WALL)
        assert direct["execution"]["success"] and direct["granted"] and "ask_with" not in direct
        model_card = await grid_card(client, model, name="D3")
        assert (await call(client, "confirm", **card_ids(model_card)))["granted"]
        careful = await call(client, "code", **DELETING, expect=LEVEL_DELETED)
        derived = await call(client, "call", **GRID_CALL, derived=["start_x"])
        for held in (careful, derived):
            assert held["confirm"]["reason"] == "agent_review_required"
            assert "execution" not in held and "ask_options" not in held
        assert not ran(revit) and host.granted_runs == 2
        assert identities() == ["designer:mcp-grant", CALL_GRANT, CHAT]
        reviewed = await call(client, "confirm", **card_ids(derived), review="approve", review_reason=REASON)
        assert reviewed["agent_reviewed"] and identities()[0] == "agent:mcp-review"
    assert host.granted_runs == 3 and not host.project_grants.entries()


async def test_limit_and_renewal(server, protocol):
    host = server()
    async with client_for(host, protocol) as client:
        ids = question(await call(client, "call", **GRID_CALL))
        await call(client, "confirm", **ids, **CONVERSATION)
        for i in range(mcp_server.MAX_GRANTED_RUNS):
            done = await call(client, "call", tool="create_grid", params={**GRID, "name": f"G{i}"})
            assert done["granted"] and done["execution"]["success"]
        assert (await call(client, "status"))["grant_scope"] == "none"
        again = question(await call(client, "call", **GRID_CALL))
        assert host.granted_runs == mcp_server.MAX_GRANTED_RUNS
        renewed = await call(client, "confirm", **again, **CONVERSATION)
        assert renewed["chat_approved"] and host.granted_runs == 0
        assert (await call(client, "call", **GRID_CALL))["granted"]
    assert host.granted_runs == 1 and identities()[:2] == [CALL_GRANT, CHAT]


@pytest.mark.parametrize("name,key", CLIENTS)
@pytest.mark.parametrize("kind", ["careful", "derived", "excluded", "unreadable", "disabled"])
async def test_unavailable_grant_never_turns_into_once(server, protocol, kind, name, key):
    parser = argparse.ArgumentParser()
    cli._driving_options(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["mcp", "--no-chat-grant"] if kind == "disabled" else ["mcp"])
    host = server(**vars(args))
    async with client_for(host, protocol, name) as client:
        if kind == "careful":
            card = await call(client, "code", **DELETING)
        else:
            if kind == "unreadable":
                host.excluded = False
            elif kind == "excluded":
                host.excluded = {"create_grid"}
            card = await call(client, "call", **GRID_CALL, derived=["start_x"] if kind == "derived" else [])
        if kind in ("careful", "derived"):
            ids = question(card, name=name)
            done = await call(client, "confirm", **ids, **CONVERSATION)
            assert done["chat_approved"] and identities() == [CHAT] and not host.granted_runs
            held = await call(client, "call", **GRID_CALL, derived=["start_x"])
            assert held["code"] == "agent_review_required" and held["monitor"] == "unavailable"
            assert identities() == [CHAT]
            return
        ids = question(card, grant=False, name=name)
        refused = await call(client, "confirm", **ids, **CONVERSATION)
        assert question(refused, grant=False, name=name) == ids and refused["text"] == card["text"]
        assert "grant is not available for this card" in refused["next"]
        assert "ask again with the listed options" in refused["next"].lower()
        status = await call(client, "status", session_id=ids["session_id"])
        assert card_ids(status) == ids and status["grant_scope"] == "none"
        assert status["chat_approval"] and status["chat_grant"] is (kind != "disabled")
        assert status["client_adapter"] == key
        assert not identities() and not host.chat_approved
        done = await call(client, "confirm", **ids, designer_reply=ONCE, designer_decision="once")
        assert done["chat_approved"] and (await call(client, "status"))["grant_scope"] == "none"
    assert identities() == [CHAT] and host.chat_approved[0]["decision"] == "once"


@pytest.mark.parametrize("offered", [False, True])
async def test_grant_requires_both_original_offer_and_current_eligibility(server, offered):
    host = server()
    async with client_for(host, "2026-07-28") as client:
        host.excluded = set() if offered else {"create_grid"}
        ids = question(await call(client, "call", **GRID_CALL), grant=offered)
        host.excluded = {"create_grid"} if offered else set()
        refused = await call(client, "confirm", **ids, **CONVERSATION)
        assert question(refused, grant=not offered) == ids
        assert (await call(client, "status"))["grant_scope"] == "none"
    assert not identities() and not host.chat_approved


async def test_grant_needs_a_prior_ticket_on_this_connection_and_unchanged_card(server, protocol, revit, model):
    host = server()
    revit.document_changes = True
    async with client_for(host, protocol) as client, client_for(host, protocol) as other:
        old = card_ids(await grid_card(client, model))
        assert (await call(client, "confirm", **old, **CONVERSATION))["code"] == "invalid_args"
        original = await call(client, "confirm", **old)
        assert question(original) == old
        assert (await call(other, "confirm", **old, **CONVERSATION))["code"] == "invalid_args"
        revit.outside_edit(modified=[2])
        model.turns.append(GRID_TURN)
        new = card_ids(await call(client, "request", session_id=old["session_id"], message=GRID_REQUEST))
        assert old["card_id"] != new["card_id"]
        again = await call(client, "confirm", **new, **CONVERSATION)
        assert question(again) == new and again["text"] == original["text"]
        for connection in (client, other):
            assert (await call(connection, "status"))["grant_scope"] == "none"
    assert not identities() and not host.chat_approved


async def test_preflight_refusal_cannot_grant(server, revit):
    host = server()
    revit.document_changes = True
    floors(revit)
    async with client_for(host, "2026-07-28") as client:
        ids = question(await call(client, "call", **entries(1)[0]))
        change_snapshot_fingerprint(revit, "title")
        refused = await call(client, "confirm", **ids, **CONVERSATION)
        assert refused["code"] == "card_changed" and not host.chat_approved
        assert (await call(client, "status"))["grant_scope"] == "none"
    assert not ran(revit, "Floor.Create(")


@pytest.mark.parametrize("derived", [False, True])
@pytest.mark.usefixtures("individual_entries")
async def test_batch_uses_the_same_all_option_and_budget(server, revit, derived):
    host = server()
    floors(revit)
    calls = entries()
    if derived:
        calls[1]["derived"] = ["width"]
    async with client_for(host, "2026-07-28") as client:
        ids = card_ids(await call(client, "call", calls=calls))
        assert question(await call(client, "confirm", **ids)) == ids
        result = await call(client, "confirm", **ids, **CONVERSATION)
        assert result["chat_approved"] and host.granted_runs == 0 and identities() == [CHAT, CHAT]
        later = await call(client, "call", calls=calls)
        other = card_ids(later)
        if derived:
            assert later["code"] == "agent_review_required" and not host.granted_runs
            reviewed = await call(client, "confirm", **other, review="approve", review_reason=REASON)
            assert reviewed["agent_reviewed"] and host.granted_runs == 2
            assert identities() == ["agent:mcp-review", "agent:mcp-review", CHAT, CHAT]
            return
        assert (await call(client, "confirm", **other))["granted"] and host.granted_runs == 2
    assert identities() == [CALL_GRANT, CALL_GRANT, CHAT, CHAT]


async def test_unseen_form_reaches_question_tool(server, protocol, threshold):
    designer = answering(("cancel", None))
    async with client_for(server(), protocol, answer=designer) as client:
        card = await call(client, "call", **GRID_CALL)
        assert designer.asked == [card["text"]]
        assert (await call(client, "confirm", **question(card), **CONVERSATION))["chat_approved"]
        assert (await call(client, "call", **GRID_CALL))["granted"]
    assert len(designer.asked) == 1 and identities() == [CALL_GRANT, CHAT]


async def test_dsh_respects_shown_forms_window_and_opt_out(server, monkeypatch):
    designer = answering(("accept", {"decision": "once"}))
    async with client_for(server(), "legacy", answer=designer) as client:
        done = await call(client, "call", **GRID_CALL)
        assert len(designer.asked) == 1 and done["execution"]["success"] and "ask_options" not in done
    async with client_for(server(no_chat_approval=True), "2026-07-28") as client:
        refused = await call(client, "call", **GRID_CALL)
        assert refused["confirm"]["reason"] == "client_cannot_ask" and "ask_with" not in refused
    window = Window(monkeypatch, "no")
    async with client_for(server(), "2026-07-28") as client:
        refused = await call(client, "call", **GRID_CALL)
        assert window.shown and refused["confirm"]["reason"] == "declined" and "ask_options" not in refused
    assert identities() == ["designer:mcp-call"]
