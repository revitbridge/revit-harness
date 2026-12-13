"""Client-specific approval fallback over both MCP handshakes."""
import hashlib
from dataclasses import FrozenInstanceError

import pytest
from mcp import types
from mcp.client import Client

from revit_harness import mcp_server
from revit_harness.clients import adapter_for
from tests.fake_model import FAKE_KEY
from tests.fake_revit import WALL
from tests.test_chat_approval import CHAT, asked
from tests.test_document_changes import change_snapshot_fingerprint
from tests.test_grants_and_review import GRID, REASON, grid_card, identities
from tests.test_mcp_route import GRID_REQUEST, GRID_TURN
from tests.test_mcp_server import anyio_backend, ask_each_then, server
from tests.test_project_grants import LEVEL, choose, designer
from tests.test_unshown_prompts import Window, answering, counting, threshold
from tests.test_write_batch import card_ids, entries, floors
from tests.test_write_code import DELETING, call, compiling, ran


pytestmark = pytest.mark.anyio
DSH = "dsh-mcp-client"
ONCE = "Execute once"
GRANT = "Execute and allow every change in this conversation"
DECLINE = "Decline"
GRID_CALL = {"tool": "create_grid", "params": GRID}
CALL_GRANT = "designer:mcp-call-grant"


def test_adapter_names_are_exact_and_frozen():
    default = adapter_for()
    for name in (None, "", "  ", "other", "dsh", "my-dsh-client", "dsh-mcp-client2", "x-dsh-mcp-client"):
        assert adapter_for(name) is default
    assert default.key == "default" and default.question_tool is None and not default.fallback_grant
    dsh = adapter_for(DSH)
    assert adapter_for("  DSH-Mcp-CLIENT\t") is adapter_for("d\u017fh-mcp-client") is dsh
    assert dsh.key == "dsh" and dsh.names == (DSH,) and dsh.fallback_grant
    assert dsh.question_tool == "ask_user_question"
    with pytest.raises(FrozenInstanceError):
        default.fallback_grant = True


def test_default_and_antigravity_keep_the_chat_texts():
    for name, key in (("", "default"), (" Antigravity-Client ", "antigravity")):
        adapter = adapter_for(name)
        assert adapter.key == key and not adapter.fallback_grant and adapter.question_tool is None
        assert adapter.chat_how == "Calling harness_confirm returns the approval text to show the designer in chat."
        assert adapter.ask_how == "Ask the designer in chat to execute once or decline this card."
        assert adapter.next_chat() == (
            "Show the designer the full text in chat, offer only Execute once or Decline, wait for their own "
            "reply and never answer for the designer. If they approve, call harness_confirm with this session_id, "
            "this card_id and designer_reply set to the designer's exact words, or if they say no, call harness_decline.")


@pytest.fixture(params=["legacy", "2026-07-28"])
def protocol(request):
    return request.param


def client_for(host, protocol, name=DSH, answer=None):
    return Client(host.server, mode=protocol, client_info=types.Implementation(name=name, version="0.0.1"),
                  elicitation_callback=ask_each_then(answer) if answer else None)


def question(result, grant=True):
    assert result["code"] == result["confirm"]["reason"] == "ask_in_chat", result
    assert result["confirm"] == result["card"]["confirm"] and not result["confirm"]["allowed"]
    assert not {"execution", "results", "granted", "chat_approved"}.intersection(result)
    assert result["ask_with"] == "ask_user_question"
    choices = result["ask_options"]
    assert [o["label"] for o in choices] == ([ONCE, GRANT, DECLINE] if grant else [ONCE, DECLINE])
    assert all(set(o) == {"label", "description"} and o["description"] for o in choices)
    step = result["next"]
    assert step.isascii() and step.index("full text in chat") < step.index("ask_user_question")
    for part in ("one question", "exactly", "ask_options", "never answer for the designer", "Decline",
                 "harness_decline", "harness_confirm", "session_id", "card_id", "verbatim", "designer_reply"):
        assert part in step
    return card_ids(result)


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
            assert not {"ask_with", "ask_options"}.intersection(schema["required"])
        status = await call(other, "status")
        assert status["client_adapter"] == "default" and DSH not in str(status)
        assert (await call(client, "status"))["client_adapter"] == "dsh"
        card = await call(client, "call", **GRID_CALL)
        sid = question(card)["session_id"]
        assert (await call(client, "status", session_id=sid))["client_adapter"] == "dsh"
        assert (await call(client, "decline", session_id=sid))["text"] == "Card declined."
    assert seen == [DSH, unknown] and not identities()


@pytest.mark.parametrize("name,key", [("Fake designer", "default"), ("antigravity-client", "antigravity")])
async def test_original_wire_result_and_no_chat_grant(server, protocol, name, key):
    async with client_for(server(), protocol, name) as client:
        response = await client.call_tool("harness_call", LEVEL)
        ids = asked(response.structured_content)
        # bbee98a's full wire text for this fake project, apart from the random session ID.
        wire = response.content[0].text.replace(ids["session_id"], "SID")
        digest = hashlib.sha256(wire.encode()).hexdigest()
        assert digest == "2fe117d9a03199531e1cb372860b12abe66a525a4ea07ad7dd7b03f146f647f4"
        assert not {"ask_with", "ask_options"}.intersection(response.structured_content)
        done = await call(client, "confirm", **ids, designer_reply=GRANT)
        assert done["chat_approved"] and done["designer_reply"] == GRANT and "granted" not in done
        status = await call(client, "status")
        assert status["client_adapter"] == key and status["grant_scope"] == "none"
        assert "granted" not in status["chat_approved"][0]
        asked(await call(client, "call", **GRID_CALL))
    assert identities() == [CHAT]


async def test_default_client_losing_forms_still_asks_in_chat(server, monkeypatch):
    async with designer(server(), choose([], 1), protocol="2026-07-28") as client:
        assert (await call(client, "call", **GRID_CALL))["granted"]
        monkeypatch.setattr(mcp_server, "can_ask", lambda ctx: False)
        asked(await call(client, "call", **GRID_CALL))
    assert identities() == [CALL_GRANT]


@pytest.mark.parametrize("reply", [ONCE, GRANT.lower(), GRANT + ".", "allow everything"])
async def test_only_exact_grant_label_can_grant(server, protocol, reply):
    async with client_for(server(), protocol) as client:
        card = await call(client, "call", **GRID_CALL)
        ids = question(card)
        assert "Tool: create_grid" in card["text"]
        done = await call(client, "confirm", **ids, designer_reply=reply)
        assert done["execution"]["success"] and done["chat_approved"] and "granted" not in done
        assert (await call(client, "status"))["grant_scope"] == "none"
        assert (await call(client, "confirm", **ids, designer_reply=GRANT))["code"] == "not_ready"
        question(await call(client, "call", **GRID_CALL))
    assert identities() == [CHAT]


async def test_grant_is_connection_local_and_reuses_review_and_identities(server, protocol, model, revit, monkeypatch):
    host, diagnostics = server(), []
    monkeypatch.setattr(host.output, "diagnostic", diagnostics.append)
    async with client_for(host, protocol) as client, client_for(host, protocol) as other:
        pending = question(await call(client, "call", **GRID_CALL))
        ids = question(await call(client, "call", **GRID_CALL))
        done = await call(client, "confirm", **ids, designer_reply="  " + GRANT + "\t")
        assert done["execution"]["success"] and done["chat_approved"] and "granted" not in done
        assert identities() == [CHAT] and not host.granted_runs
        status = await call(client, "status")
        assert status["grant_scope"] == "conversation"
        row, = status["chat_approved"]
        assert row["granted"] is True and row["reply"] == GRANT and row["session_id"] == ids["session_id"]
        assert any("granted every change in this conversation" in line for line in diagnostics)
        assert (await call(other, "status"))["grant_scope"] == "none"
        question(await call(other, "call", **GRID_CALL))
        assert question(await call(client, "confirm", **pending)) == pending
        assert identities() == [CHAT]

        direct = await call(client, "call", tool="create_wall", params=WALL)
        assert direct["execution"]["success"] and direct["granted"] and "ask_with" not in direct
        model_card = await grid_card(client, model, name="D3")
        assert (await call(client, "confirm", **card_ids(model_card)))["granted"]
        careful = await call(client, "code", **DELETING)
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
        await call(client, "confirm", **ids, designer_reply=GRANT)
        for i in range(mcp_server.MAX_GRANTED_RUNS):
            done = await call(client, "call", tool="create_grid", params={**GRID, "name": f"G{i}"})
            assert done["granted"] and done["execution"]["success"]
        assert (await call(client, "status"))["grant_scope"] == "none"
        again = question(await call(client, "call", **GRID_CALL))
        assert host.granted_runs == mcp_server.MAX_GRANTED_RUNS
        renewed = await call(client, "confirm", **again, designer_reply=GRANT)
        assert renewed["chat_approved"] and host.granted_runs == 0
        assert (await call(client, "call", **GRID_CALL))["granted"]
    assert host.granted_runs == 1 and identities()[:2] == [CALL_GRANT, CHAT]


@pytest.mark.parametrize("kind", ["careful", "derived", "unreadable"])
async def test_unavailable_grant_never_turns_into_once(server, protocol, kind):
    host = server()
    async with client_for(host, protocol) as client:
        if kind == "careful":
            card = await call(client, "code", **DELETING)
        else:
            if kind == "unreadable":
                host.excluded = False
            card = await call(client, "call", **GRID_CALL, derived=["start_x"] if kind == "derived" else [])
        ids = question(card, grant=False)
        refused = await call(client, "confirm", **ids, designer_reply=GRANT)
        assert question(refused, grant=False) == ids and refused["text"] == card["text"]
        assert "grant is not available for this card" in refused["next"]
        assert "ask again with the listed options" in refused["next"].lower()
        status = await call(client, "status", session_id=ids["session_id"])
        assert card_ids(status) == ids and status["grant_scope"] == "none"
        assert not identities() and not host.chat_approved
        assert (await call(client, "confirm", **ids, designer_reply=ONCE))["chat_approved"]
    assert identities() == [CHAT] and not host.chat_approved[0].get("granted")


@pytest.mark.parametrize("offered", [False, True])
async def test_grant_requires_both_original_offer_and_current_eligibility(server, offered):
    host = server()
    async with client_for(host, "2026-07-28") as client:
        host.excluded = set() if offered else {"create_grid"}
        ids = question(await call(client, "call", **GRID_CALL), grant=offered)
        host.excluded = {"create_grid"} if offered else set()
        refused = await call(client, "confirm", **ids, designer_reply=GRANT)
        assert question(refused, grant=not offered) == ids
        assert (await call(client, "status"))["grant_scope"] == "none"
    assert not identities() and not host.chat_approved


async def test_grant_needs_a_prior_ticket_on_this_connection_and_unchanged_card(server, protocol, revit, model):
    host = server()
    revit.document_changes = True
    async with client_for(host, protocol) as client, client_for(host, protocol) as other:
        old = card_ids(await grid_card(client, model))
        original = await call(client, "confirm", **old, designer_reply=GRANT)
        assert question(original) == old
        assert question(await call(other, "confirm", **old, designer_reply=GRANT)) == old
        revit.outside_edit(modified=[2])
        model.turns.append(GRID_TURN)
        new = card_ids(await call(client, "request", session_id=old["session_id"], message=GRID_REQUEST))
        assert old["card_id"] != new["card_id"]
        again = await call(client, "confirm", **new, designer_reply=GRANT)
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
        refused = await call(client, "confirm", **ids, designer_reply=GRANT)
        assert refused["code"] == "card_changed" and not host.chat_approved
        assert (await call(client, "status"))["grant_scope"] == "none"
    assert not ran(revit, "Floor.Create(")


@pytest.mark.parametrize("derived", [False, True])
async def test_batch_uses_the_same_all_option_and_budget(server, revit, derived):
    host = server()
    floors(revit)
    calls = entries()
    if derived:
        calls[1]["derived"] = ["width"]
    async with client_for(host, "2026-07-28") as client:
        ids = card_ids(await call(client, "call", calls=calls))
        assert question(await call(client, "confirm", **ids), grant=not derived) == ids
        result = await call(client, "confirm", **ids, designer_reply=GRANT)
        if derived:
            assert question(result, grant=False) == ids and not identities()
            return
        assert result["chat_approved"] and host.granted_runs == 0 and identities() == [CHAT, CHAT]
        other = card_ids(await call(client, "call", calls=calls))
        assert (await call(client, "confirm", **other))["granted"] and host.granted_runs == 2
    assert identities() == [CALL_GRANT, CALL_GRANT, CHAT, CHAT]


async def test_unseen_form_reaches_question_tool(server, protocol, threshold):
    designer = answering(("cancel", None))
    async with client_for(server(), protocol, answer=designer) as client:
        card = await call(client, "call", **GRID_CALL)
        assert designer.asked == [card["text"]]
        assert (await call(client, "confirm", **question(card), designer_reply=GRANT))["chat_approved"]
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
