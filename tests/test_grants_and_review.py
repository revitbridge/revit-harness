"""Standing grants, the calling agent's review of careful cards, and the designer's review of new tools."""
import asyncio
import json
import shutil
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from mcp import types
from revit_bridge.capabilities import ToolStore
from revit_bridge.evidence.ledger import Ledger

from revit_harness import cli, mcp_server, new_tools
from revit_harness.build import build_identity
from revit_harness.cards import Selection, AssistantSelection
from revit_harness.errors import ApiError
from tests.fake_model import FAKE_KEY, tool_turn
from tests.test_mcp_server import start_ask, approval_options, TIMEOUT_NEXT, anyio_backend, ask_each_then, call, connect, server

pytestmark = pytest.mark.anyio
GRID = {"name": "D2", "start_x": 2, "start_y": 0, "end_x": 5000, "end_y": 3000}
REASON = "The designer asked for exactly this grid in this request."
STAR = mcp_server.ALL_TOOLS


def accepting(prompts, answer=None):
    async def accept(ctx, params):
        prompts.append(params)
        return types.ElicitResult(action="accept", content=answer or {"decision": "once"})
    return accept


async def grid_card(client, model, message="Grid D2 from 2,0 to 5000,3000", **changes):
    model.turns.clear()
    model.script("planner", tool_turn(("run", {"tool": "create_grid", "params": {**GRID, **changes}, "task": "One grid"})))
    card = await call(client, "request", message=message)
    assert card["state"] == "card", card
    return card


def identities():
    # A rollback-only size check has no approval and spends no write token.
    rows = Ledger().recent()
    assert all(r["confirmed_by"] is None for r in rows if r.get("action") == "rows_dry_run")
    return [r["confirmed_by"] for r in rows if r.get("action") != "rows_dry_run"]


# -- what a grant may cover ------------------------------------------------------------------------

def test_only_defaults_and_the_designers_own_selection_are_traceable():
    """Mutations: vouch for a value because it occurs in the request text, for a selection the
    assistant set, for a structured call, or for a default without its evidence."""
    def card(*bindings, selection=None):
        return NS(parameters=[NS(source=source, evidence=evidence) for source, evidence in bindings],
                  selection=selection)

    own = Selection(document_id="d", element_ids=[1])
    assistant = AssistantSelection(document_id="d", element_ids=[1], set_by={"tool": "select_elements", "count": 1})
    picked = ("tool", "tool:current_selection")
    assert mcp_server.traceable(card(("default", "default:create_wall")))
    assert mcp_server.traceable(card(("default", "default:x"), picked, selection=own))
    assert mcp_server.traceable(card()) and mcp_server.traceable(card(selection=own))
    assert not mcp_server.traceable(card(("default", "default:x")), structured=True)
    assert not mcp_server.traceable(card(picked, selection=assistant))
    assert not mcp_server.traceable(card(selection=assistant))
    assert not mcp_server.traceable(card(picked))  # no selection on the card to vouch for
    for source, evidence in (("designer", "literal:3000"), ("designer", "call:height=3000"), ("default", "literal:1"),
                             ("preference", "preference:model_choice"), ("tool", "result:read_1#items.0.name"),
                             ("answer", "q_height"), ("tool", "")):
        assert not mcp_server.traceable(card(("default", "default:x"), (source, evidence))), (source, evidence)


@pytest.mark.parametrize("message,changes", [("Grid D2 from 2,0 to 5000,3000", {"end_x": 3000, "end_y": 5000})])
async def test_values_found_in_the_request_text_do_not_make_a_card_grantable(message, changes, server, model):
    """Mutations: treat Source.designer as traceable again, or let the per-tool grant skip the
    traceable check when it is used."""
    prompts = []
    host = server("ask")
    host.grants = {"create_grid"}
    async with connect(host, accepting(prompts, {"decision": "once"})) as client:
        card = await grid_card(client, model, message, **changes)
        sources = {p["name"]: p["source"] for p in card["card"]["spec"]["parameters"]}
        assert sources["start_x"] == sources["end_x"] == "designer"  # the display hint still says so
        done = await call(client, "confirm", session_id=card["session_id"])
        assert done["execution"]["success"] and len(prompts) == 1 and "granted" not in done
        assert approval_options(prompts[0]) == {"decline", "once", "all"}
    assert identities() == ["designer:mcp"] and host.grants == {"create_grid"}


async def test_granted_runs_are_recorded_apart_from_prompted_ones(server, model):
    """Mutations: record a granted run as designer:mcp, a granted structured call as a prompted
    one, let the per-tool grant cover a structured call, or treat a review on an ordinary card as
    an agent review."""
    prompts = []
    host = server("ask")
    level = {"tool": "create_level", "params": {"name": "L9", "elevation": 9000.0}}
    async with connect(host, accepting(prompts)) as client:
        host.grants = {"create_level"}
        asked = await call(client, "call", **level)
        assert asked["execution"]["success"] and len(prompts) == 1 and "granted" not in asked
        assert "tool" not in approval_options(prompts[0])
        host.grants = {STAR}
        called = await call(client, "call", **level)
        # The fake returns one element id for every write, so a later receipt may fail validation;
        # what matters is that the write is sent without a prompt and how it is recorded.
        assert "execution" in called and called["granted"] is True and "agent_reviewed" not in called
        card = await grid_card(client, model)
        done = await call(client, "confirm", session_id=card["session_id"], card_id=card["card"]["card_id"],
                          review="approve", review_reason=REASON)
        assert "execution" in done and done["granted"] is True and "agent_reviewed" not in done
        assert len(prompts) == 1 and host.granted_runs == 2 and not host.agent_reviewed
        assert "agent_reviewed" not in await call(client, "status")
    assert identities() == ["designer:mcp-grant", "designer:mcp-call-grant", "designer:mcp-call"]


async def test_a_careful_tool_under_the_wide_grant_waits_for_the_agents_review(server, model, monkeypatch):
    """Mutations: ignore the careful list where the grant is used, let the wide grant cover an
    excluded tool, show the designer a prompt instead, or run on a review without its reason."""
    route = "delegate"
    monkeypatch.setenv("AUTO_RUN_EXCLUDE", "create_grid")
    prompts = []
    host = server("ask", route=route)
    host.grants = {STAR}
    async with connect(host, accepting(prompts)) as client:
        card = await grid_card(client, model)
        sid, card_id = card["session_id"], card["card"]["card_id"]
        held = await call(client, "confirm", session_id=sid)
        assert held["state"] == "card" and held["confirm"]["reason"] == "agent_review_required"
        assert held["confirm"]["how"] == mcp_server.AGENT_REVIEW_HOW and "execution" not in held
        assert held["review"]["tool"] == "create_grid" and held["review"]["why"] == "deletes"
        assert held["review"]["params"]["name"] == '"D2"' and held["review"]["task"] == "One grid"
        again = await call(client, "confirm", session_id=sid, card_id=card_id, review="approve")
        assert again["confirm"]["reason"] == "agent_review_required"
        bad = await call(client, "confirm", session_id=sid, card_id=card_id, review="approve", review_reason="ok")
        assert bad["code"] == "invalid_args" and "20 to 500" in bad["text"]
        assert (await call(client, "confirm", session_id=sid, review="approve", review_reason=REASON)
                )["confirm"]["reason"] == "agent_review_required"  # the card id is part of a review
        assert (await call(client, "confirm", session_id=sid, card_id="x" * 64, review="approve", review_reason=REASON)
                )["confirm"]["reason"] == "card_changed"
        assert not Ledger().recent() and not prompts and host.granted_runs == 0
        done = await call(client, "confirm", session_id=sid, card_id=card_id, review="approve",
                          reason="  " + REASON + "\n", on_generalizing="proceed")
        assert done["ignored"] == ["on_generalizing"]
        assert done["execution"]["success"] and done["agent_reviewed"] is True and not prompts
        listed, = (await call(client, "status"))["agent_reviewed"]
        assert (listed["tool"], listed["why"], listed["reason"], listed["session_id"]) == ("create_grid", "deletes", REASON, sid)
        # A structured call of the same tool takes the same path.
        direct = {"tool": "create_grid", "params": {**GRID, "name": "D3"}}
        waiting = await call(client, "call", **direct)
        assert waiting["confirm"]["reason"] == "agent_review_required" and waiting["review"]["why"] == "deletes"
        assert "harness_confirm" in waiting["confirm"]["how"] and "execution" not in waiting
        ids = {"session_id": waiting["session_id"], "card_id": waiting["card"]["card_id"]}
        assert {key: waiting["review"][key] for key in ids} == ids
        refused = await call(client, "call", **direct, review="approve", review_reason=REASON)
        assert refused["code"] == "invalid_arguments" and len(Ledger().recent()) == 1  # no review outside confirm
        assert (await call(client, "confirm", **ids, review="approve", review_reason=REASON))["agent_reviewed"] is True
    assert identities() == ["agent:mcp-review", "agent:mcp-review"] and host.grants == {STAR} and not prompts


async def test_without_the_wide_grant_a_careful_tool_is_asked_as_before(server, model, monkeypatch):
    """Mutations: let review approve without the grant, let review create a grant, or offer the
    wide grant on a deletion's prompt and take it."""
    monkeypatch.setenv("AUTO_RUN_EXCLUDE", "create_grid")
    prompts = []
    host = server("ask")
    host.grants = {"create_grid"}  # a per-tool grant never covers an excluded tool
    async with connect(host, accepting(prompts, {"decision": "once"})) as client:
        card = await grid_card(client, model)
        done = await call(client, "confirm", session_id=card["session_id"], card_id=card["card"]["card_id"],
                          review="approve", review_reason=REASON)
        assert done["execution"]["success"] and "agent_reviewed" not in done and "granted" not in done
    assert len(prompts) == 1 and approval_options(prompts[0]) == {"decline", "once"}
    assert identities() == ["designer:mcp"] and host.grants == {"create_grid"} and not host.agent_reviewed


async def test_which_cards_are_careful(server):
    """Mutations: drop a name from the list, compare names case-sensitively, or treat a tool that
    whose origin cannot be read as an ordinary one. A kept user tool with clean code is ordinary."""
    host = server("ask")
    host.h.ports.revit.store.solidify(name="my_saved_tool", code="return 1;", description="Saved.")
    host.h.ports.revit.new_tools.trust(host.h.ports.revit.store, "my_saved_tool")
    card = NS()
    for tool in ("delete_elements", "Delete_Selected", "delete_elements_by_category"):
        assert host.careful(card, tool) == "deletes"
    for tool in ("set_parameter", "CHANGE_TYPE", "change_type_by_name"):
        assert host.careful(card, tool) == "changes many elements' parameters or types"
    for tool in ("load_family", "link_cad", "link_revit_model"):
        assert host.careful(card, tool) == "loads or links a file"
    assert host.careful(card, "no_such_tool") == "tool not built in" and host.careful(card, "my_saved_tool") is None
    assert host.careful(card, "create_wall") is None and host.careful(card, "move_elements") is None


async def test_the_run_limit_asks_the_designer_and_a_renewal_resets_it(server, model, monkeypatch):
    """Mutations: keep no run limit for reviewed cards, or keep the old count when the designer
    renews the grant."""
    monkeypatch.setenv("AUTO_RUN_EXCLUDE", "create_wall")
    prompts = []
    host = server("ask")
    host.grants, host.granted_runs = {STAR}, mcp_server.MAX_GRANTED_RUNS
    async with connect(host, accepting(prompts, {"decision": "all"})) as client:
        card = await grid_card(client, model)
        done = await call(client, "confirm", session_id=card["session_id"])
        assert done["execution"]["success"] and len(prompts) == 1 and "granted" not in done
        assert "all" in approval_options(prompts[0]) and host.granted_runs == 0
        card = await grid_card(client, model, name="D3")
        assert (await call(client, "confirm", session_id=card["session_id"]))["granted"] is True
    assert len(prompts) == 1 and host.granted_runs == 1 and identities() == ["designer:mcp-grant", "designer:mcp"]


async def test_a_card_whose_prompt_cannot_be_shown_is_refused_under_a_grant(server, model, monkeypatch):
    """Mutation: check the grant before the prompt text, so an unsafe card runs unseen."""
    host = server("ask")
    host.grants = {STAR, "create_grid"}
    monkeypatch.setattr(mcp_server, "approval_prompt", lambda *args, **kwargs: None)
    async with connect(host, accepting([])) as client:
        card = await grid_card(client, model)
        refused = await call(client, "confirm", session_id=card["session_id"])
        assert refused["confirm"]["reason"] == "prompt_unsafe" and "execution" not in refused
    assert not Ledger().recent() and host.granted_runs == 0


async def test_an_unreadable_exclusion_list_means_no_grant(server):
    """Mutation: let an unexpected error from the exclusion list break the prompt or leave grants on."""
    host = server("ask")
    said = []
    host.output = NS(diagnostic=said.append)

    def broken():
        raise RuntimeError("store offline " + FAKE_KEY)

    host.service = NS(excluded_tools=broken)
    assert not host.grantable(None, "create_wall") and not host.grantable(None, None)
    assert len(said) == 1 and "RuntimeError" in said[0] and FAKE_KEY not in said[0]


async def test_a_form_that_closed_meanwhile_returns_the_session_status(server):
    """Mutation: raise no_open_form to the client when the designer's pick arrives after the form closed."""
    host = server("ask")

    async def gone(sid, answers, ask_id=None):
        raise ApiError(422, "no_open_form", "There is no open question form in this session.")
        yield

    async def status(sid):
        return {"session_id": sid, "state": "answered"}

    host.service = NS(turn_answer=gone, thread_status=status)
    assert await host.answer_form(None, "s1", ["1"], "ask-1") == {"session_id": "s1", "state": "answered"}
    with pytest.raises(ApiError):
        await host.answer_form(None, "s1", ["1"], None)


# -- the designer reviews new tools ----------------------------------------------------------------

def seed(host, *names, description="Does {name}."):
    revit = host.h.ports.revit
    for name in names:
        text = description.format(name=name)
        revit.store.solidify(name=name, code="return 1;", description=text)
        revit.new_tools.add(name=name, description=text, task="Task of " + name, code="return 1;")


async def test_unanswered_card_refunds_a_reservation_and_can_be_confirmed(server, model, monkeypatch):
    """Mutations: open a fallback window, spend a reservation, drop the card or give stale retry guidance."""
    host = server(form_wait=.08)
    elicit = host.elicit
    prompts = []
    release = asyncio.Event()

    async def reserving(ctx, message, schema):
        if "decision" in schema["properties"] and not prompts:
            host.granted_runs += 1
            host.asking.get()["spent"] = True
        return await elicit(ctx, message, schema)

    async def answer(ctx, params):
        prompts.append(params)
        if len(prompts) == 1:
            await release.wait()
        return types.ElicitResult(action="accept", content={"decision": "once"})

    monkeypatch.setattr(host, "elicit", reserving)
    async with connect(host, answer) as client:
        card = await grid_card(client, model)
        sid = card["session_id"]
        held = await asyncio.wait_for(call(client, "confirm", session_id=sid), 3)
        assert held["confirm"]["reason"] == held["code"] == "approval_unanswered"
        assert held["state"] == "card" and held["card"]["card_id"] == card["card"]["card_id"]
        assert held["next"] == mcp_server.FORM_OPEN
        assert not identities() and host.granted_runs == 0
        release.set()
        assert (await call(client, "confirm", session_id=sid))["execution"]["success"]
        assert len(prompts) == 1


async def test_unanswered_review_keeps_even_relayed_choices_pending(server):
    """Mutations: apply relayed choices after timeout or tell the agent to open a second form."""
    host = server(form_wait=.08)
    seed(host, "tool_a", "tool_b")
    async def unanswered(ctx, params):
        await asyncio.Future()
    async with connect(host, unanswered) as client:
        result = await asyncio.wait_for(call(client, "review_tools", keep=["tool_a"], discard=["tool_b"]), 3)
        assert result["still_pending"] == ["tool_a", "tool_b"] and result["kept"] == result["discarded"] == []
        assert result["next"] == mcp_server.FORM_OPEN
        assert len(await host.pending_tools()) == 2


async def test_one_unknown_keep_key_invalidates_the_entire_selection(server):
    """K1: keep the recognized key or discard an unchecked tool on a malformed form answer."""
    host = server()
    seed(host, "tool_a", "tool_b")
    before = await host.pending_tools()
    async with connect(host, accepting([], {"keep": ["t1", "t9"]})) as client:
        result = await call(client, "review_tools")
    assert result["kept"] == result["discarded"] == []
    assert result["still_pending"] == ["tool_a", "tool_b"] and await host.pending_tools() == before
    assert stored(host) == {"tool_a", "tool_b"} and not host.h.ports.revit.new_tools.kept()


async def test_expired_review_ticket_cannot_keep_or_discard(server):
    """Mutation: accept an expired review ticket when the pending rows still match the form."""
    from mcp.client import Client

    host = server(form_wait=.15)
    seed(host, "tool_a", "tool_b")
    rows = await host.pending_tools()
    async with Client(host.server, mode="2026-07-28", elicitation_callback=accepting([])) as client:
        await start_ask(client)
        async def review(**retry):
            return await client.session.call_tool("harness_review_tools", {}, allow_input_required=True, **retry)

        await call(client, "status")
        first = await review()
        key = mcp_server.REVIEW_KEY
        assert key in first.input_requests
        await asyncio.sleep(host.form_wait + .02)
        fresh = await review(request_state=first.request_state, input_responses={
            key: types.ElicitResult(action="accept", content={"keep": ["t1"]})})
        assert fresh.structured_content["next"] == TIMEOUT_NEXT
        assert fresh.structured_content["still_pending"] == ["tool_a", "tool_b"]
        assert key in (await review()).input_requests  # only an explicit new call opens a new form
    assert await host.pending_tools() == rows and stored(host) == {"tool_a", "tool_b"}
    assert not host.h.ports.revit.new_tools.kept()


@pytest.mark.parametrize("resave", [False], ids=["removed"])
async def test_keep_requires_the_pending_row_shown_to_the_designer(server, resave):
    """Mutation: trust a matching template digest after its pending row was removed or replaced."""
    host = server()
    seed(host, "tool_a")
    registry = host.h.ports.revit.new_tools

    async def keep(ctx, params):
        if resave:
            registry.add(name="tool_a", description="Revised description", task="New task", code="return 1;")
        else:
            registry.remove(["tool_a"])
        return types.ElicitResult(action="accept", content={"keep": ["t1"]})

    async with connect(host, keep) as client:
        result = await call(client, "review_tools")
    assert not result["kept"] and "changed" in result["not_kept"]["tool_a"].lower()
    assert not registry.kept()
    assert [row["task"] for row in registry.pending()] == (["New task"] if resave else [])


async def test_keep_checks_the_digest_of_what_ran_and_leaves_changed_tool_pending(server):
    """Mutation: trust the replacement template on disk or remove its pending row on a failed keep."""
    host = server()
    seed(host, "tool_a", "tool_b")
    revit = host.h.ports.revit
    revit.store.solidify(name="tool_a", code="return 2;", description="Changed after execution.")
    async with connect(host, accepting([], {"keep": ["t1", "t2"]})) as client:
        result = await call(client, "review_tools")
    assert result["kept"] == ["tool_b"] and result["still_pending"] == ["tool_a"]
    assert "changed" in result["not_kept"]["tool_a"].lower()
    assert [row["name"] for row in revit.new_tools.pending()] == ["tool_a"]
    assert revit.new_tools.kept() == {"tool_b": new_tools.code_digest("return 1;")}


async def test_only_the_owner_command_or_a_form_can_trust_a_template(server, capsys):
    """Mutations: trust a dropped-in pack, ignore edits, or report that a missing trust entry was removed."""
    host = server("ask")
    revit = host.h.ports.revit
    name = "OwnerPack"
    revit.store.solidify(name=name, code="return 1;", description="An owner pack.")
    def row():
        return host.tools(mcp_server.Tools(query=name, limit=1))["tools"][0]
    assert row()["careful"] and "kept" not in row()
    assert cli.main(["tools", "--trust", name]) == 0
    assert row()["kept"] and not row()["careful"]
    assert cli.main(["tools", "--list"]) == 0
    assert name.casefold() + "  " + new_tools.code_digest("return 1;") in capsys.readouterr().out
    revit.store.solidify(name=name, code="return 2;", description="Edited.")
    assert row()["careful_reason"] == "tool template changed since keep" and "kept" not in row()
    assert cli.main(["tools", "--trust", name]) == 0
    assert row()["kept"]
    assert cli.main(["tools", "--untrust", name.upper()]) == 0
    assert row()["careful"] and "kept" not in row()
    assert cli.main(["tools", "--untrust", name]) == 0
    assert "No trust to remove" in capsys.readouterr().out
    async with connect(host) as client:
        for tool in (await client.list_tools()).tools:
            assert not {"trust", "untrust", "kept", "designer_form"} & tool.input_schema["properties"].keys()


async def test_corrupt_review_files_and_mixed_case_pending_name_fail_closed(server):
    """Mutations: treat a damaged list as clearance, accept a partial kept file, or compare pending
    names case-sensitively."""
    host = server("ask")
    revit = host.h.ports.revit
    name = "MixedCase"
    seed(host, name)
    registry = revit.new_tools
    registry.trust(revit.store, name)
    rows = registry.pending()
    registry.file.write({"tools": [{**rows[0], "name": name.swapcase()}]})
    def status():
        return host.tools(mcp_server.Tools(query=name, limit=1))["tools"][0]
    assert status()["pending_review"] and status()["kept"] and host.careful(None, name) == "pending review"
    registry.file.path.write_text("{", encoding="ascii")
    assert host.careful(None, name) == status()["careful_reason"] == "pending review list unreadable"
    registry.file.write({"tools": []})
    assert not status()["careful"]
    for bad in ("{", json.dumps({**registry.kept(), "other": "bad digest"})):
        registry.kept_file.path.write_text(bad, encoding="ascii")
        assert status()["careful"] and "kept" not in status()
        assert host.careful(None, name) == "kept tool record unreadable"
    registry.kept_file.path.unlink()
    registry.kept_file.path.mkdir()
    assert status()["careful_reason"] == "kept tool record unreadable"


async def test_kept_template_still_uses_the_careful_names_and_three_guards(server):
    """Mutations: ignore a careful name, skip the lingering guard, or widen it to ordinary Revit writes."""
    host = server("ask")
    revit = host.h.ports.revit
    for name, code, why in (
        ("load_family", "return 1;", "loads or links a file"),
        ("dispatch_later", "Task.Run(work); return 1;", "code that keeps running after this run"),
        ("owner_work", "document.LoadFamily(path); document.Import(path, opts, view, out id); "
                       "RevitLinkType.Create(document, path, options); foreach (var e in items) "
                       "{ e.ChangeTypeId(id); e.LookupParameter(label).Set(3); } return 1;", None),
    ):
        revit.store.solidify(name=name, code=code, description="Owner tool.")
        revit.new_tools.trust(revit.store, name)
        assert host.careful(None, name) == why


async def test_unkept_pack_cannot_use_an_existing_per_tool_grant(server, model):
    """Mutation: gate only the wide grant and let an old per-tool grant run an unkept replacement."""
    host = server("ask")
    host.h.ports.revit.store.solidify(name="owner_pack", code="return 1;", description="Owner pack.")
    host.grants = {"owner_pack"}
    prompts = []
    async with connect(host, accepting(prompts)) as client:
        model.script("planner", tool_turn(("run", {"tool": "owner_pack", "params": {}, "task": "Run owner pack"})))
        card = await call(client, "request", message="Run owner pack")
        done = await call(client, "confirm", session_id=card["session_id"])
        assert done["execution"]["success"] and "granted" not in done
    assert len(prompts) == 1 and approval_options(prompts[0]) == {"decline", "once", "all"}


async def test_failed_atomic_replace_preserves_other_kept_records(server, monkeypatch):
    """Mutation: write a keep directly over the live document or lose earlier approvals on error."""
    revit = server("ask").h.ports.revit
    for name in ("first", "second"):
        revit.store.solidify(name=name, code="return 1;", description=name)
    registry = revit.new_tools
    registry.trust(revit.store, "first")
    before = registry.kept_file.path.read_bytes()
    def failed_replace(source, destination):
        raise OSError("replacement failed")
    monkeypatch.setattr(registry.kept_file, "_replace", failed_replace)
    with pytest.raises(OSError, match="replacement failed"):
        registry.trust(revit.store, "second")
    assert registry.kept_file.path.read_bytes() == before


def stored(host):
    store = host.h.ports.revit.store
    return {tool.name for tool in store.list_tools() if host.h.ports.revit.pack_origin(tool.name)[0] == "user"}


async def test_the_designer_keeps_and_discards_new_tools_in_a_form(server, revit):
    """Mutations: ask twice, fail to discard an unselected tool, keep a
    discarded tool in the store or in the record, let the agent pass keep or discard past the
    form, or change something when the form is declined."""
    host = server("ask")
    seed(host, "tool_a", "tool_b", "tool_c")
    asked, replies = [], [types.ElicitResult(action="decline"), types.ElicitResult(action="cancel"),
                          types.ElicitResult(action="accept", content={"keep": ["t1", "t3"]})]

    async def answer(ctx, params):
        asked.append(params)
        return replies.pop(0)

    before = len(revit.requests)
    async with connect(host, answer) as client:
        for _ in range(2):
            unchanged = await call(client, "review_tools")
            assert unchanged["still_pending"] == ["tool_a", "tool_b", "tool_c"] and not unchanged["kept"]
            assert [row["name"] for row in unchanged["tools_to_review"]] == ["tool_a", "tool_b", "tool_c"]
        assert stored(host) == {"tool_a", "tool_b", "tool_c"}
        # The form is shown whatever the agent passed, and the designer's ticks decide.
        done = await call(client, "review_tools", discard=["tool_a"], keep=["tool_b"])
        assert (done["kept"], done["discarded"], done["still_pending"]) == (["tool_a", "tool_c"], ["tool_b"], [])
        assert "The designer chose in the form" in done["text"] and "not_deleted" not in done
        assert stored(host) == {"tool_a", "tool_c"}
        assert host.h.ports.revit.new_tools.kept() == dict.fromkeys(["tool_a", "tool_c"], new_tools.code_digest("return 1;"))
        assert "tools_to_review" not in await call(client, "status")
        gone = await call(client, "call", tool="tool_b", params={})
        assert gone["state"] == "error" and "tool_b" in gone["text"]
    form = asked[0].requested_schema
    assert list(form["properties"]) == form["required"] == ["keep"]
    field = form["properties"]["keep"]
    assert field["title"] == "Keep these tools" and field["type"] == "array"
    assert field["default"] == ["t1", "t2", "t3"]
    assert field["items"]["anyOf"] == [{"const": key, "title": f"{name} - Does {name}."}
                                       for key, name in zip(field["default"], ("tool_a", "tool_b", "tool_c"))]
    assert "3 new tool(s)" in asked[0].message and len(asked) == 3
    assert not [r for r in revit.requests[before:] if r.get("method") == "send_code_to_revit" and "return 1;" in str(r)]


async def test_review_labels_are_cleaned_and_a_long_list_is_split(server):
    """Mutations: send a description to the form as it is, use the tool name as the property key,
    or put every tool in one form."""
    host = server("ask")
    host.redactor.add(FAKE_KEY)
    seed(host, "tool_00", description="Key " + FAKE_KEY + " \x1b[2J\u202e " + "long " * 80)
    seed(host, *(f"tool_{n:02}" for n in range(1, 22)))
    asked = []
    async with connect(host, accepting(asked, {})) as client:
        left = await call(client, "review_tools")
        assert len(left["still_pending"]) == 22 and not left["kept"] and not left["discarded"]
    form, message = asked[0].requested_schema["properties"], asked[0].message
    assert form["keep"]["default"] == [f"t{n}" for n in range(1, mcp_server.MAX_REVIEW_TOOLS + 1)]
    title = form["keep"]["items"]["anyOf"][0]["title"]
    assert title.startswith("tool_00 - Key [redacted] ") and len(title) <= 200
    assert FAKE_KEY not in title and "\x1b" not in title and "\u202e" not in title
    assert "20 new tool(s)" in message and "2 more remain" in message


async def relay(client, **choices):
    listed = await call(client, "review_tools")
    return await call(client, "review_tools", review_ticket=listed["review_ticket"],
                      designer_reply="My choices", **choices)


async def test_a_client_without_prompts_relays_the_designers_choice(server):
    """Mutations: accept a name that is not awaiting review, apply half of a bad request, or
    drop a tool that was named in neither list."""
    host = server("ask")
    async with connect(host) as client:
        assert (await call(client, "review_tools"))["text"] == "There are no new tools to review."
        seed(host, "tool_a", "tool_b", "tool_c")
        listed = await call(client, "review_tools")
        assert listed["tools_to_review"] == [dict(name=n, description=f"Does {n}.", task="Task of " + n,
                                                 build=build_identity()["label"]) for n in ("tool_a", "tool_b", "tool_c")]
        assert "keep and discard" in listed["text"] and listed["still_pending"] == ["tool_a", "tool_b", "tool_c"]
        unknown = await relay(client, keep=["tool_a"], discard=["create_wall", "tool_zz"])
        assert unknown["code"] == "unknown_tools" and "create_wall, tool_zz" in unknown["text"]
        both = await relay(client, keep=["tool_a"], discard=["tool_a"])
        assert both["code"] == "invalid_arguments" and stored(host) == {"tool_a", "tool_b", "tool_c"}
        done = await relay(client, keep=["tool_a"], discard=["tool_b", "tool_b"])
        assert (done["kept"], done["discarded"], done["still_pending"]) == (["tool_a"], ["tool_b"], ["tool_c"])
    assert stored(host) == {"tool_a", "tool_c"} and host.h.ports.revit.store.load("create_wall") is not None
    assert [row["name"] for row in host.h.ports.revit.new_tools.pending()] == ["tool_c"]


async def test_a_2026_client_consumes_one_form_and_rejects_stale_tickets(server):
    """Mutations: apply an answer without a ticket this server issued, apply one given for another
    list of tools, skip a keep ticket under a later grant, or take a ticket twice."""
    from mcp.client import Client

    async def never(ctx, params):
        raise AssertionError("driven by hand")

    def answer(**content):
        return {mcp_server.REVIEW_KEY: types.ElicitResult(action="accept", content=content)}

    host = server("ask")
    seed(host, "tool_a", "tool_b")
    async with Client(host.server, mode="2026-07-28", elicitation_callback=never) as client:
        await start_ask(client)
        async def review(state=None, responses=None):
            return await client.session.call_tool("harness_review_tools", {}, allow_input_required=True,
                                                  request_state=state, input_responses=responses)

        first = await review()
        assert isinstance(first, types.InputRequiredResult)
        form = first.input_requests[mcp_server.REVIEW_KEY].params.requested_schema["properties"]
        assert list(form) == ["keep"] and form["keep"]["default"] == ["t1", "t2"]
        forged = await review("0" * 22, answer(keep=[]))
        assert forged.structured_content["code"] == "invalid_approval_reply" and stored(host) == {"tool_a", "tool_b"}
        seed(host, "tool_c")  # the list changed after the first form was issued
        stale = await review(first.request_state, answer(keep=[]))
        assert stale.structured_content["code"] == "invalid_approval_reply" and stored(host) == {"tool_a", "tool_b", "tool_c"}
        fresh = await review()
        host.grants.add("*")
        done = (await review(fresh.request_state, answer(keep=["t2", "t3"]))).structured_content
        assert (done["kept"], done["discarded"], done["still_pending"]) == (["tool_b", "tool_c"], ["tool_a"], [])
        seed(host, "tool_c")
        again = await review(fresh.request_state, answer(keep=[]))
        assert again.structured_content["code"] == "invalid_approval_reply" and stored(host) == {"tool_b", "tool_c"}
        declined = await review((await review()).request_state, {mcp_server.REVIEW_KEY: types.ElicitResult(action="decline")})
        assert declined.structured_content["still_pending"] == ["tool_c"] and stored(host) == {"tool_b", "tool_c"}


async def test_one_sdk_elicitation_can_discard_every_displayed_tool(server):
    """Mutations: send a second form, emit an invalid array schema, or treat an empty selection as cancellation."""
    protocol = "2026-07-28"
    from mcp.client import Client
    from mcp.server.elicitation import _validate_rendered_properties

    host = server()
    seed(host, "tool_a", "tool_b")
    prompts = []

    async def discard_all(ctx, params):
        prompts.append(params)
        _validate_rendered_properties(params.requested_schema)
        return types.ElicitResult(action="accept", content={"keep": []})

    async with Client(host.server, mode=protocol, elicitation_callback=ask_each_then(discard_all)) as client:
        await start_ask(client)
        result = (await client.call_tool("harness_review_tools", {})).structured_content
    assert len(prompts) == 1
    assert result["discarded"] == ["tool_a", "tool_b"] and not stored(host) and not host.h.ports.revit.new_tools.kept()


# -- review fixes: what discard may delete, and a form the client fails to show -------------------

async def test_discard_deletes_only_the_tool_that_was_saved(server, tmp_path):
    """Mutations: delete whatever pack has the pending name, skip the code digest, skip the origin
    check (a built-in would be removed), use ToolStore.delete next to a built-in and leave a
    .disabled marker that hides it, or keep the discarded copy's failure count against the built-in.
    The built-in directory is a copy, so a wrong deletion cannot touch the installed package."""
    host = server("ask")
    revit = host.h.ports.revit
    installed = Path(revit.store.builtin_dir)
    shutil.copytree(installed, tmp_path / "builtin")
    store = revit.store = ToolStore(user_dir=revit.store.user_dir, builtin_dir=tmp_path / "builtin")
    before = sorted(path.name for path in installed.iterdir())
    seed(host, "tool_a", "tool_b")
    store.delete("tool_a")  # replaced by hand since it was saved
    store.solidify(name="tool_a", code="return 2;", description="Written by hand.")
    builtin = store.load("create_wall")
    level = store.load("create_level").code_template
    # A pending name a built-in has, recorded with the built-in's own code: only the origin protects it.
    revit.new_tools.add(name="create_wall", description="Walls.", task="t", code=builtin.code_template)
    # A saved user copy that sits next to a built-in of the same name, with failures of its own.
    store.solidify(name="create_level", code="return 5;", description="Shadows the built-in.")
    revit.new_tools.add(name="create_level", description="Shadows the built-in.", task="t", code="return 5;")
    store.record_usage("create_level", success=False)
    assert store.load("create_level").code_template == "return 5;"
    assert store.usage.get("create_level")["failure_count"] == 1
    async with connect(host) as client:
        done = await relay(client, discard=["tool_a", "tool_b", "create_wall", "create_level"])
    assert done["discarded"] == ["tool_b", "create_level"] and done["still_pending"] == [] and done["kept"] == []
    assert done["not_deleted"] == {"tool_a": new_tools.NOT_DELETED, "create_wall": new_tools.NOT_DELETED}
    assert "tool_a: changed since it was saved; not deleted" in done["text"]
    assert store.load("tool_a").code_template == "return 2;" and store.load("tool_b") is None
    assert store.load("create_wall").code_template == builtin.code_template
    assert store.load("create_level").code_template == level  # the built-in is back, not hidden
    assert store.usage.get("create_level")["failure_count"] == 0
    assert not list(Path(store.user_dir).glob("*.disabled")) and revit.new_tools.pending() == []
    assert all(Path(store.builtin_dir, name + ".yaml").exists() for name in ("create_wall", "create_level"))
    assert sorted(path.name for path in installed.iterdir()) == before


def test_discard_checks_the_origin_before_the_digest(tmp_path):
    """Mutation: drop the origin check: a built-in whose code matches the row would be unlinked.
    Uses a scratch store, so a wrong deletion cannot touch the installed packs."""
    builtin = ToolStore(user_dir=tmp_path / "seed", builtin_dir=tmp_path / "unused")
    builtin.solidify(name="shipped_tool", code="return 9;", description="Ships with the wheel.")
    store = ToolStore(user_dir=tmp_path / "user", builtin_dir=tmp_path / "seed")
    row = {"name": "shipped_tool", "code_sha256": new_tools.code_digest("return 9;")}
    assert store.load("shipped_tool").code_template == "return 9;"
    assert new_tools.discard(store, row) == new_tools.NOT_DELETED
    assert store.load("shipped_tool") is not None and not list((tmp_path / "user").glob("*.disabled"))
    store.solidify(name="mine", code="return 3;", description="Mine.")
    assert new_tools.discard(store, {"name": "mine", "code_sha256": "0" * 64}) == new_tools.NOT_DELETED
    assert new_tools.discard(store, {"name": "mine"}) == new_tools.NOT_DELETED and store.load("mine") is not None
    assert new_tools.discard(store, {"name": "mine", "code_sha256": new_tools.code_digest("return 3;")}) is None
    assert store.load("mine") is None
    assert new_tools.discard(store, {"name": "gone", "code_sha256": "0" * 64}) == new_tools.NOT_DELETED


async def test_a_review_form_the_client_fails_to_show_never_discards_by_relay(server):
    """Mutations: delete a tool on the agent's word when a client that shows forms failed to show
    this one, drop the relayed keep, leave the result silent about the discards, or apply
    anything although the designer declined the form."""
    host = server("ask")
    seed(host, "tool_a", "tool_b", "tool_c")
    replies = []

    async def answer(ctx, params):
        return replies.pop(0)

    broken = types.ErrorData(code=-32603, message="the form renderer crashed")
    everything = {"tool_a", "tool_b", "tool_c"}
    async with connect(host, answer) as client:
        replies.append(broken)
        plain = await call(client, "review_tools")
        assert "could not show the review form" in plain["text"] and "keep and discard" in plain["text"]
        assert plain["still_pending"] == ["tool_a", "tool_b", "tool_c"] and stored(host) == everything
        replies.append(types.ElicitResult(action="decline"))
        declined = await call(client, "review_tools", keep=["tool_a"], discard=["tool_b"])
        assert "did not choose" in declined["text"] and declined["still_pending"] == ["tool_a", "tool_b", "tool_c"]
        assert stored(host) == everything
        replies.append(broken)
        only = await call(client, "review_tools", discard=["tool_b"])
        assert only["discarded"] == [] and only["still_pending"] == ["tool_a", "tool_b", "tool_c"]
        assert "discards were not applied and stay pending" in only["text"] and stored(host) == everything
        replies.append(broken)
        done = await call(client, "review_tools", keep=["tool_a"], discard=["tool_b"])
        assert (done["kept"], done["discarded"], done["still_pending"]) == (["tool_a"], [], ["tool_b", "tool_c"])
        assert "could not show the review form" in done["text"] and "relayed keep was applied" in done["text"]
        assert "discards were not applied and stay pending" in done["text"] and "not_deleted" not in done
    assert stored(host) == everything and not replies
    assert [row["name"] for row in host.h.ports.revit.new_tools.pending()] == ["tool_b", "tool_c"]


@pytest.mark.anyio
async def test_after_a_form_error_tools_to_review_is_what_is_left(server):
    """Mutation: list a tool as awaiting review after the relayed keep took it out, or drop one
    that is still pending."""
    host = server("ask")
    seed(host, "tool_a", "tool_b", "tool_c")

    async def broken(ctx, params):
        raise RuntimeError("the form cannot be shown")

    async with connect(host, broken) as client:
        done = await call(client, "review_tools", keep=["tool_a"], discard=["tool_b"])
        assert done["kept"] == ["tool_a"] and done["discarded"] == [] and "could not show the review form" in done["text"]
        assert host.careful(None, "tool_a") == "tool not built in" and not host.h.ports.revit.new_tools.kept()
        left = [row["name"] for row in done["tools_to_review"]]
        assert left == done["still_pending"] == ["tool_b", "tool_c"] and stored(host) == {"tool_a", "tool_b", "tool_c"}
        assert [row["name"] for row in (await call(client, "status"))["tools_to_review"]] == left
        only = await call(client, "review_tools", discard=["tool_b"])
        assert [row["name"] for row in only["tools_to_review"]] == only["still_pending"] == ["tool_b", "tool_c"]


@pytest.mark.anyio
async def test_harness_tools_marks_excluded_tools_and_tools_awaiting_review(server, monkeypatch):
    """Mutations: leave an owner-excluded tool or a tool awaiting review unmarked, mark every tool,
    or say an excluded tool "deletes" when the owner's list is the reason."""
    monkeypatch.setenv("AUTO_RUN_EXCLUDE", "create_wall")
    host = server("ask")
    seed(host, "tool_new")
    async with connect(host) as client:
        schema = {tool.name: tool for tool in (await client.list_tools()).tools}["harness_tools"].output_schema
        row_schema, helper, guide, source = schema["properties"]["tools"]["items"]["oneOf"]
        assert source["properties"]["kind"] == {"const": "source"}
        assert not {"excluded", "pending_review"} & set(source["properties"])
        assert guide["properties"]["kind"] == {"const": "guide"}
        assert not {"excluded", "pending_review"} & set(guide["properties"])
        assert helper["properties"]["kind"] == {"const": "helper"}
        assert not {"excluded", "pending_review"} & set(helper["properties"])
        assert {"excluded", "pending_review"} <= set(row_schema["properties"])
        assert not {"excluded", "pending_review"} & set(row_schema["required"])
        rows = {row["name"]: row for row in (await call(client, "tools", limit=50))["tools"]}
        wall = (await call(client, "tools", query="create_wall", limit=1))["tools"][0]
        assert wall["excluded"] is True and wall["careful"] is True
        assert wall["careful_reason"] == mcp_server.EXCLUDED_WHY and "deletes" not in wall["careful_reason"]
        new = (await call(client, "tools", query="tool_new", limit=1))["tools"][0]
        assert new["pending_review"] is True and new["careful_reason"] == "pending review" and "excluded" not in new
        plain = rows["create_level"]
        assert "excluded" not in plain and "pending_review" not in plain and plain["careful"] is False
        assert sum(1 for row in rows.values() if row.get("pending_review")) <= 1
        await relay(client, keep=["tool_new"])
        kept = (await call(client, "tools", query="tool_new", limit=1))["tools"][0]
        assert "pending_review" not in kept and "kept" not in kept and kept["careful"] is True
