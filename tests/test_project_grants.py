"""Project identity and approval scope over an in-memory MCP connection."""
import asyncio
import json
import socket
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path, PureWindowsPath

import pytest
from mcp import types
from mcp.client import Client
from mcp.server import Server

from revit_harness import cli, mcp_server
from revit_harness.project_grants import ProjectGrants, project_from_roots
from tests.fake_model import FAKE_KEY, text_turn
from tests.test_grants_and_review import REASON, grid_card, identities
from tests.test_mcp_server import TIMEOUT_NEXT, anyio_backend, server, start_ask
from tests.test_write_code import ARGS, DELETING, LEVEL_DELETED, call, compiling, level_counts


pytestmark = pytest.mark.anyio
URI = "file:///example/parent/Studio"
LEVEL = {"tool": "create_level", "params": {"name": "L9", "elevation": 9000.0}}
MODE = mcp_server.MODE_KEY


@asynccontextmanager
async def designer(host, answer=None, *, uris=(), protocol="legacy", name="Fake designer", settle=True):
    async def roots(ctx):
        return types.ListRootsResult(roots=[types.Root(uri=uri) for uri in uris])
    async with Client(host.server, mode=protocol, list_roots_callback=roots if uris else None,
                      client_info=types.Implementation(name=name, version="1"), elicitation_callback=answer) as client:
        if settle and host.chat_approval:
            await start_ask(client)
        yield client


def choose(forms, choice):
    async def answer(ctx, params):
        fields = params.requested_schema["properties"]
        forms.append(fields)
        if MODE in fields:
            if isinstance(choice, int):
                return types.ElicitResult(action="accept", content={MODE: fields[MODE]["enum"][choice]})
            return types.ElicitResult(action=choice)
        return types.ElicitResult(action="accept", content={"decision": "once"})
    return answer


@pytest.mark.parametrize("scope", ["none", "tool", "conversation", "project"])
@pytest.mark.parametrize("derived", [False, True], ids=["stated", "derived"])
@pytest.mark.parametrize("careful", [False, True], ids=["ordinary", "careful"])
async def test_derived_write_never_weakens_the_stated_decision(server, scope, derived, careful):
    """M1: substitute agent review for a designer prompt, skip review, or charge the wrong identity."""
    host, prompts = server(no_chat_approval=True), []
    args = {"tool": "load_family", "params": {"path": "C:/example/Chair.rfa"}} if careful else LEVEL
    name = "path" if careful else "elevation"
    if scope == "tool":
        host.grants.add(args["tool"])
    choose_scope = choose([], {"none": 0, "tool": 0, "conversation": 1, "project": 2}[scope])

    async def answer(ctx, params):
        if "decision" in params.requested_schema["properties"]:
            prompts.append(params.message)
        return await choose_scope(ctx, params)

    async with designer(host, answer, uris=[URI]) as client:
        result = await call(client, "call", **args, **({"derived": [name]} if derived else {}))
        if prompts:
            decision = "designer"
            prompt, = prompts
            line = next(line for line in prompt.splitlines() if line.strip().startswith(name + " ="))
            assert ("agent:derived" in line) == derived
            assert identities() == ["designer:mcp-call"]
        elif result.get("granted"):
            decision = "runs"
            assert identities() == [{"conversation": "designer:mcp-call-grant",
                                     "project": "designer:mcp-call-project-grant"}[scope]]
        else:
            decision = "review"
            assert result["confirm"]["reason"] == "agent_review_required" and not identities()
            assert ("values worked out by the agent" in result["review"]["why"]) == derived
            ids = {"session_id": result["session_id"], "card_id": result["card"]["card_id"]}
            assert (await call(client, "confirm", **ids, review="approve"))["confirm"]["reason"] == "agent_review_required"
            assert not identities()
            result = await call(client, "confirm", **ids, review="approve", review_reason=REASON)
            assert result["agent_reviewed"] and identities() == ["agent:mcp-review"]
        assert "execution" in result
    stated, marked = (("designer", "designer") if scope in ("none", "tool") else
                      ("review", "review") if careful else ("runs", "review"))
    assert decision == (marked if derived else stated)
    strength = ["runs", "review", "designer"]
    assert strength.index(decision) >= strength.index(stated)


async def test_unanswered_mode_releases_conversation_before_any_model_call(server, model):
    """Mutations: hold the lock forever, mark asked on timeout, or plan under a default mode."""
    host = server(no_chat_approval=True, form_wait=.08)
    attempts = []
    release = asyncio.Event()

    async def answer(ctx, params):
        attempts.append(params)
        if len(attempts) == 1:
            await release.wait()
        return types.ElicitResult(action="decline")

    async with designer(host, answer) as client:
        held = await asyncio.wait_for(call(client, "request", message="Hello"), 3)
        assert held["state"] == "error" and held["code"] == "approval_mode_unanswered"
        assert held["next"] == mcp_server.FORM_OPEN
        assert not model.requests
        model.script("planner", text_turn("Ready."))
        release.set()
        done = await asyncio.wait_for(call(client, "request", message="Hello"), 3)
        assert done["state"] == "answered" and len(attempts) == 1 and len(model.requests) == 1


async def test_open_mode_ticket_expires_without_planning(server, model):
    """Mutations: retain the unanswered ticket forever, renew it on polling, or accept its late answer."""
    host = server(no_chat_approval=True, form_wait=.15)
    async with designer(host, choose([], 0), protocol="2026-07-28") as client:
        async def request(message, **kwargs):
            return await client.session.call_tool("harness_request", {"message": message},
                                                  allow_input_required=True, **kwargs)
        first = await request("One")
        pending = (await request("Two")).structured_content
        assert pending["code"] == "approval_mode_pending"
        assert pending["next"] == "Tell the designer to answer the approval form in the client, then retry."
        await asyncio.sleep(.17)
        fresh = await request("Two")
        assert MODE in fresh.input_requests and fresh.request_state != first.request_state
        empty = await request("Two", request_state=fresh.request_state)
        assert empty.structured_content["code"] == "approval_mode_unanswered" and not model.requests
        assert empty.structured_content["next"] == TIMEOUT_NEXT
        late = await request("One", request_state=first.request_state, input_responses={
            MODE: types.ElicitResult(action="accept", content={MODE: mcp_server.ALLOW_CONVERSATION})})
        assert late.structured_content["code"] == "invalid_approval_reply" and not model.requests


async def test_late_project_choice_returns_timeout_without_opening_another_form(server, model):
    """Mutations: accept an expired project choice, or silently ask it again before returning."""
    host = server(no_chat_approval=True, form_wait=.15)
    model.script("planner", text_turn("Ready."))
    async with designer(host, choose([], 2), uris=[URI], protocol="2026-07-28") as client:
        async def request(**retry):
            return await client.session.call_tool("harness_request", {"message": "Hello"},
                                                  allow_input_required=True, **retry)

        roots = await request()
        first = await request(request_state=roots.request_state, input_responses={
            mcp_server.ROOTS_KEY: types.ListRootsResult(roots=[types.Root(uri=URI)])})
        choices = first.input_requests[MODE].params.requested_schema["properties"][MODE]["enum"]
        project = types.ElicitResult(action="accept", content={MODE: choices[2]})
        await asyncio.sleep(host.form_wait + .02)
        late = await request(request_state=first.request_state, input_responses={MODE: project})
        assert late.structured_content["code"] == "approval_mode_unanswered"
        assert late.structured_content["next"] == TIMEOUT_NEXT
        roots = await request()
        fresh = await request(request_state=roots.request_state, input_responses={
            mcp_server.ROOTS_KEY: types.ListRootsResult(roots=[types.Root(uri=URI)])})
        assert fresh.input_requests[MODE].params.requested_schema["properties"][MODE]["enum"] == choices
    assert not ProjectGrants().file.read() and not model.requests


async def test_issued_mode_choice_is_recorded_after_a_conversation_grant_appears(server, model):
    """P13: skip the designer's project choice on a valid mode ticket because another form granted all."""
    host = server(no_chat_approval=True)
    async with designer(host, choose([], 2), uris=[URI], protocol="2026-07-28") as client:
        async def request(**retry):
            return await client.session.call_tool("harness_request", {"message": "Hello"},
                                                  allow_input_required=True, **retry)

        roots = await request()
        mode = await request(request_state=roots.request_state, input_responses={
            mcp_server.ROOTS_KEY: types.ListRootsResult(roots=[types.Root(uri=URI)])})
        project = mode.input_requests[MODE].params.requested_schema["properties"][MODE]["enum"][2]
        host.grants.add("*")
        other = await client.call_tool("harness_request", {"message": "Another request"})
        assert other.structured_content["code"] == "approval_mode_pending" and not model.requests
        model.script("planner", text_turn("Ready."))
        result = await request(request_state=mode.request_state, input_responses={
            MODE: types.ElicitResult(action="accept", content={MODE: project})})
        assert result.structured_content["state"] == "answered"
        assert project_from_roots([URI], str).digest in host.project_grants.entries()


async def test_client_with_a_slash_cannot_invalidate_other_project_grants(server):
    """Mutation: store X/1.0 verbatim, causing the row check to disable every grant."""
    store = ProjectGrants()
    sibling_uri = URI + "-other"
    sibling = project_from_roots([sibling_uri], str)
    store.allow(sibling, "First client")
    async with designer(server(no_chat_approval=True), choose([], 2), uris=[URI], name="X/1.0") as client:
        assert (await call(client, "call", **LEVEL))["granted"]
    rows = store.entries()
    project = project_from_roots([URI], str)
    assert set(rows) == {sibling.digest, project.digest} and "/" not in rows[project.digest]["client"]
    async with designer(server(no_chat_approval=True), choose([], 0), uris=[sibling_uri]) as client:
        assert (await call(client, "status"))["grant_scope"] == "project"


async def test_only_owner_can_disable_form_deadline(server, monkeypatch):
    """Mutations: change the default, treat zero as an immediate deadline, or expose a tool argument."""
    assert server(no_chat_approval=True).form_wait == mcp_server.FORM_WAIT_SECONDS == 120
    captured = []
    async def serve(options):
        captured.append(options.form_wait)
        return 0
    monkeypatch.setattr(mcp_server, "serve", serve)
    assert await asyncio.to_thread(cli.main, ["mcp", "--form-wait", ".25"]) == 0 and captured == [.25]
    for bad in ("-1", "nan", "inf"):
        assert cli.main(["mcp", "--form-wait", bad]) == 2
    host = server(no_chat_approval=True, form_wait=0)
    async with designer(host, choose([], 0), protocol="2026-07-28") as client:
        for tool in (await client.list_tools()).tools:
            assert "form_wait" not in tool.input_schema["properties"]
        ticket = await client.session.call_tool("harness_request", {"message": "Hi"}, allow_input_required=True)
        assert host.issued[ticket.request_state].expires is None


async def test_initialize_and_list_roots_probe():
    uri = "file:///example/projects/Studio"
    seen = {}

    async def roots(ctx):
        return types.ListRootsResult(roots=[types.Root(uri=uri)])

    async def inspect(ctx, params):
        init = ctx.session.client_params
        seen["client"] = init.client_info.name
        seen["capability"] = init.capabilities.roots is not None
        seen["uris"] = [str(root.uri) for root in (await ctx.session.list_roots()).roots]
        return types.ListToolsResult(tools=[])

    async with Client(Server("probe", on_list_tools=inspect), mode="legacy", list_roots_callback=roots,
                      client_info=types.Implementation(name="probe-designer", version="1")) as client:
        await client.list_tools()
    assert seen == {"client": "probe-designer", "capability": True, "uris": [uri]}


@pytest.mark.parametrize("choice,scope", [(0, "none"), (1, "conversation"), (2, "project"),
                                          ("decline", "none"), ("cancel", "none")])
async def test_opt_out_first_request_asks_once_before_planning(server, model, choice, scope):
    """Mutations: plan before choosing, default to a grant, or hide the full project path."""
    host, forms = server(no_chat_approval=True), []
    pick = choose(forms, choice)

    async def answer(ctx, params):
        if MODE in params.requested_schema["properties"]:
            assert not model.requests
        return await pick(ctx, params)

    async with designer(host, answer, uris=[URI]) as client:
        assert (await call(client, "status"))["project_label"] == "Studio" and not forms
        card = await grid_card(client, model)
        status = await call(client, "status")
        assert (status["grant_scope"], status["project_label"]) == (scope, "Studio")
        assert not {"mode_notice", "mode_pending", "mode_ticket"} & status.keys()
        assert [list(f) for f in forms] == [[MODE]]
        assert "mode_notice" not in await call(client, "tools")
        sid = card["session_id"]
        assert (await call(client, "status", session_id=sid))["grant_scope"] == scope
        done = await call(client, "confirm", session_id=sid)
        assert "execution" in done
        called = await call(client, "call", **LEVEL)
        assert "execution" in called
        assert [list(f) for f in forms if MODE in f] == [[MODE]]
        assert forms[0][MODE]["enum"] == ["Ask each time", "Allow everything in this conversation",
                                          "Allow everything in this project (/example/parent/Studio, remembered)"]
        assert forms[0][MODE]["default"] == "Ask each time"
        assert len(forms) == (3 if scope == "none" else 1)
    suffix = {"project": "-project-grant", "conversation": "-grant", "none": ""}[scope]
    assert identities() == ["designer:mcp-call" + suffix, "designer:mcp" + suffix]
    assert bool(ProjectGrants().entries()) == (scope == "project")


@pytest.mark.parametrize("protocol", ["legacy", "2026-07-28"])
async def test_project_grant_restart_isolation_and_live_revocation(server, capsys, protocol):
    """Mutations: hide a folder in the form, store its path, or omit the client or expiry from the listing."""
    forms = []
    first = server(no_chat_approval=True)
    uris = [URI + "-" + FAKE_KEY, "file:///other/private/Annex"]
    async with designer(first, choose(forms, 2), uris=uris, protocol=protocol, name="Client " + FAKE_KEY) as client:
        assert (await call(client, "call", **LEVEL))["granted"]
    store = ProjectGrants()
    raw = store.file.path.read_text(encoding="utf-8")
    assert all(word not in raw for word in (FAKE_KEY, "file:", "private", "example", "parent", "other", "/"))
    rows = json.loads(raw)
    digest, = rows
    assert len(digest) == 64
    row = rows[digest]
    assert row["label"] == "Studio-[redacted], Annex" and row["client"] == "Client [redacted]"
    option = forms[0][MODE]["enum"][2]
    assert "/example/parent/Studio-[redacted]" in option and "/other/private/Annex" in option
    assert cli.main(["grants"]) == 0
    listing = capsys.readouterr().out
    expiry = datetime.fromisoformat(row["created"]) + timedelta(days=30)
    assert all(word in listing for word in (row["label"], row["created"], row["client"], expiry.isoformat(), digest[:12]))
    async with designer(server(no_chat_approval=True), choose(forms, 0), uris=[uris[0]], protocol=protocol) as client:
        assert "granted" not in await call(client, "call", **LEVEL)
    forms.clear()
    restarted = server()
    async with designer(restarted, choose(forms, 0), uris=list(reversed(uris)), protocol=protocol) as client:
        assert (await call(client, "status"))["grant_scope"] == "project"
        assert (await call(client, "call", **LEVEL))["granted"] and not forms
        assert cli.main(["grants", "--revoke", digest[:9]]) == 0
        assert (await call(client, "status"))["grant_scope"] == "none"
        assert "granted" not in await call(client, "call", **LEVEL)
        assert len(forms) == 1 and "decision" in forms[0]
    assert not store.entries()


@pytest.mark.parametrize("mode", ["never", "client", "auto"])
async def test_other_modes_skip_setup(server, model, mode):
    forms = []
    async with designer(server(mode), choose(forms, 2), uris=[URI]) as client:
        model.script("planner", text_turn("Ready."))
        assert (await call(client, "request", message="Hello"))["state"] == "answered"
        assert (await call(client, "status"))["grant_scope"] == "none"
    assert not forms and not ProjectGrants().entries()


async def test_conversation_without_roots_and_a_new_connection(server):
    host, forms = server(no_chat_approval=True), []
    async with designer(host, choose(forms, 1)) as client:
        assert (await call(client, "call", **LEVEL))["granted"]
        assert forms[0][MODE]["enum"] == ["Ask each time", "Allow everything in this conversation"]
        assert (await call(client, "status"))["project_label"] is None
    async with designer(host, choose(forms, 0)) as client:
        assert "granted" not in await call(client, "call", **LEVEL)
    assert len(forms) == 3 and not ProjectGrants().entries()


async def test_concurrent_first_calls_share_one_designer_choice(server, model):
    opened, release = asyncio.Event(), asyncio.Event()
    forms = []
    pick = choose(forms, 1)

    async def answer(ctx, params):
        opened.set()
        await release.wait()
        return await pick(ctx, params)

    model.script("planner", text_turn("Ready."))
    async with designer(server(no_chat_approval=True), answer) as client:
        first = asyncio.create_task(call(client, "request", message="Hello"))
        await asyncio.wait_for(opened.wait(), 5)
        second = asyncio.create_task(call(client, "call", **LEVEL))
        status = await call(client, "status")
        assert status["grant_scope"] == "none" and not model.requests and not identities()
        release.set()
        result, change = await asyncio.gather(first, second)
    assert result["state"] == "answered" and change["granted"] and len(forms) == 1


async def test_modern_mode_ticket_is_one_use_for_exactly_one_call(server, model):
    async def never(ctx, params):
        raise AssertionError("The test drives the input_required exchange.")

    host = server(no_chat_approval=True)
    async with designer(host, never, protocol="2026-07-28") as client:
        async def request(message, ticket=None):
            responses = {MODE: types.ElicitResult(action="accept", content={MODE: mcp_server.ALLOW_CONVERSATION})}
            return await client.session.call_tool("harness_request", {"message": message}, allow_input_required=True,
                                                  request_state=ticket, input_responses=responses if ticket else None)

        first = await request("First")
        assert MODE in first.input_requests
        assert (await request("Second")).structured_content["code"] == "approval_mode_pending"
        bad = await request("First", "unissued")
        assert bad.structured_content["code"] == "invalid_approval_reply"
        crossed = await request("Second", first.request_state)
        assert crossed.structured_content["code"] == "invalid_approval_reply" and not model.requests
        second = await request("First")
        model.script("planner", text_turn("Ready."))
        assert (await request("First", second.request_state)).structured_content["state"] == "answered"
        replay = await request("First", second.request_state)
        assert replay.structured_content["code"] == "invalid_approval_reply" and len(model.requests) == 1
        assert (await call(client, "status"))["grant_scope"] == "conversation"


@pytest.mark.parametrize("protocol", ["legacy", "2026-07-28"])
async def test_client_root_change_invalidates_project_authority(server, protocol):
    uris, forms = [URI], []
    async with designer(server(no_chat_approval=True), choose(forms, 2), uris=uris, protocol=protocol) as client:
        assert (await call(client, "call", **LEVEL))["granted"]
        uris[0] = "file:///different/Studio"
        if protocol == "legacy":
            await client.session.send_roots_list_changed()
        assert (await call(client, "status"))["grant_scope"] == "none"
        assert "granted" not in await call(client, "call", **LEVEL)
        assert len(forms) == 2 and "decision" in forms[1]


async def test_project_store_cannot_write_inside_a_checkout(server, tmp_path, monkeypatch):
    """Mutations: read a grant inside a checkout or offer the project choice there."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").touch()
    monkeypatch.setenv("REVIT_BRIDGE_DATA_DIR", str(checkout / "user-data"))
    forms = []
    store = ProjectGrants()
    store.file.path.parent.mkdir(parents=True)
    project = project_from_roots([URI], str)
    rows = {project.digest: {"client": "Test", "label": project.label, "created": datetime.now(timezone.utc).isoformat()}}
    store.file.write(rows)
    async with designer(server(no_chat_approval=True), choose(forms, 0), uris=[URI]) as client:
        assert (await call(client, "status"))["grant_scope"] == "none"
        done = await call(client, "call", **LEVEL)
        assert "execution" in done and "granted" not in done and len(forms) == 2
        assert forms[0][MODE]["enum"] == [mcp_server.ASK_EACH, mcp_server.ALLOW_CONVERSATION]
    assert store.file.read() == rows


async def test_no_forms_no_project_authority(server):
    async with designer(server(no_chat_approval=True), choose([], 2), uris=[URI]) as client:
        assert (await call(client, "call", **LEVEL))["granted"]
    async with designer(server(), uris=[URI]) as client:
        assert (await call(client, "status"))["grant_scope"] == "none"
        result = await call(client, "call", **LEVEL)
        assert result["confirm"]["reason"] == "ask_in_chat"
        assert "granted" not in result and "execution" not in result


async def test_careful_code_budget_and_tool_arguments(server, monkeypatch, level_counts):
    """Mutation: accept caller-supplied grant scope or run careful code past the owner's grant cap."""
    monkeypatch.setattr(mcp_server, "MAX_GRANTED_RUNS", 2)
    host, forms = server(no_chat_approval=True), []
    async with designer(host, choose(forms, 2), uris=[URI]) as client:
        for tool in (await client.list_tools()).tools:
            schema = tool.input_schema
            assert schema["additionalProperties"] is False
            assert not {MODE, "scope", "grant_scope", "revoke"} & schema["properties"].keys()
        for name, args in [("request", {"message": "Hi"}), ("code", ARGS), ("call", LEVEL)]:
            refused = await call(client, name, grant_scope="project", **args)
            assert refused["code"] == "invalid_arguments"
        assert not forms and not ProjectGrants().entries()
        assert (await call(client, "code", **DELETING))["code"] == "expect_required"
        careful = await call(client, "code", **DELETING, expect=LEVEL_DELETED)
        assert len(forms) == 1 and MODE in forms[0]
        assert careful["confirm"]["reason"] == "agent_review_required" and not identities()
        done = await call(client, "confirm", session_id=careful["session_id"], card_id=careful["card"]["card_id"],
                          review="approve", review_reason=REASON)
        assert done["agent_reviewed"] and (await call(client, "call", **LEVEL))["granted"]
        assert (await call(client, "status"))["grant_scope"] == "none"
        assert "granted" not in await call(client, "call", **LEVEL)
        assert len(forms) == 2 and "decision" in forms[1]
    assert identities() == ["designer:mcp-call", "designer:mcp-call-project-grant", "agent:mcp-review"]


@pytest.mark.parametrize("damage", ["broken JSON", "malformed row", "unreadable"])
async def test_corrupt_store_never_grants(server, damage):
    forms = []
    async with designer(server(no_chat_approval=True), choose(forms, 2), uris=[URI]) as client:
        assert (await call(client, "call", **LEVEL))["granted"]
    store = ProjectGrants()
    if damage == "unreadable":
        store.file.path.unlink()
        store.file.path.mkdir()
    else:
        rows = store.entries()
        if damage == "malformed row":
            rows["bad"] = {}
        store.file.path.write_text(json.dumps(rows) if damage == "malformed row" else "{", encoding="utf-8")
    forms.clear()
    async with designer(server(no_chat_approval=True), choose(forms, 0), uris=[URI]) as client:
        assert "granted" not in await call(client, "call", **LEVEL)
    assert MODE in forms[0] and len(forms) == 2


def test_normalized_complete_roots_and_ambiguous_prefix(revit, capsys):
    def project(*uris):
        return project_from_roots(uris, str)
    studio = project("file:///C:/sample/Studio%20A/")
    assert studio.label == "Studio A"
    assert studio.digest == project("file://localhost/c:/Sample/./studio%20a").digest
    assert project(URI, URI) == project(URI)
    assert project(URI, "https://sample.example/path") is None
    assert project("file:///sample/foo?query") is None
    assert project("file://files/one/Studio").digest != project("file://files/two/Studio").digest
    assert project("file:///sample/A").digest != project("file:///sample/a").digest
    store = ProjectGrants()
    for last in "12":
        store.allow(replace(studio, digest="a" * 63 + last), "Test")
    assert cli.main(["grants"]) == 0
    assert capsys.readouterr().out.splitlines()[0].split()[0] == "a" * 63 + "1"
    assert cli.main(["grants", "--revoke", "aa"]) == 2 and len(store.entries()) == 2
    assert cli.main(["grants", "--revoke", "all"]) == 0 and not store.entries()


@pytest.mark.parametrize("uri", ["file:///C:/", "file:///C:/Users", "file:///", "file:///home",
                                 "file://server/share/", "file:////server/share", "file://server/c$", "file:///work/bad%01name",
                                 "file:///work/a%2Fb", "file:///work/a%5cb", "file://not@host/share/studio",
                                 "file://::1/c$/sample/studio"])
def test_one_unsafe_root_prevents_project_identity(uri):
    """Mutations: allow a share in the authority or path, a shallow root, controls, encoded separators or a bad authority."""
    assert project_from_roots([URI, uri], str) is None


def test_windows_home_comparison_ignores_drive_and_folder_case(monkeypatch):
    """Mutation: compare Windows home case-sensitively after normalizing the URI."""
    monkeypatch.setattr(Path, "home", lambda: PureWindowsPath("C:/Users/Designer"))
    assert project_from_roots(["file:///c:/users/designer/"], str) is None
    assert project_from_roots(["file:///c:/users/designer/Studio"], str).label == "Studio"


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "127.0.0.2", "[::1]", "127.1", "0177.1",
                                 "0x7f000001", "2130706433", "[::ffff:127.0.0.1]", "dEsIgN-PC."])
def test_loopback_drive_share_uses_local_depth_home_and_identity(monkeypatch, host):
    """F3: allow home via a numeric alias or local hostname, resolve DNS, or give its child a second digest."""
    monkeypatch.setattr(Path, "home", lambda: PureWindowsPath("C:/Users/Designer"))
    monkeypatch.setattr(socket, "gethostname", lambda: "Design-PC")
    monkeypatch.setattr(socket, "getfqdn", lambda: "design-pc.example")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args: pytest.fail("Unexpected network lookup"))
    base = f"file://{host}/c$"
    for suffix in ("", "/Users", "/users/designer/", "/../Users/Designer"):
        assert project_from_roots([base + suffix], str) is None
    assert project_from_roots([f"file://{host}/./c$/Users/Designer"], str) is None
    project = project_from_roots([base + "/Users/Designer/Studio"], str)
    assert project == project_from_roots(["file:///c:/Users/Designer/Studio"], str)
    assert project.digest != project_from_roots(["file://files/c$/Users/Designer/Studio"], str).digest


def test_own_fqdn_uses_local_home_and_project_digest_without_resolving_uri_hosts(monkeypatch):
    """Mutation: omit the local FQDN or resolve a hostname supplied in the URI."""
    monkeypatch.setattr(Path, "home", lambda: PureWindowsPath("C:/Users/Designer"))
    monkeypatch.setattr(socket, "gethostname", lambda: "workstation")
    lookups = []

    def fqdn():
        lookups.append(True)
        return "workstation.studio.example."

    monkeypatch.setattr(socket, "getfqdn", fqdn)
    for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr"):
        monkeypatch.setattr(socket, name, lambda *args: pytest.fail("Unexpected address lookup"))
    base = "file://WORKSTATION.Studio.Example/c$/Users/Designer"
    assert project_from_roots(["file://127.1/c$/Users/Designer/Studio"], str)
    assert not lookups
    assert project_from_roots([base + "/Studio", base + "/Library"], str)
    assert len(lookups) == 1
    assert project_from_roots([base], str) is None
    project = project_from_roots([base + "/Studio"], str)
    assert project.digest == project_from_roots(["file:///C:/Users/Designer/Studio"], str).digest
    assert project.digest != project_from_roots(["file://remote.studio.example/c$/Users/Designer/Studio"], str).digest


@pytest.mark.parametrize("mount", ["/mnt/data", "/Volumes/Studio%20Disk", "/media/designer/backup"])
def test_whole_volume_mount_is_too_shallow_but_its_project_is_eligible(mount):
    """Mutations: accept a volume mount as a project or reject project folders below it."""
    uri = "file://" + mount
    assert project_from_roots([URI, uri + "/./"], str) is None
    assert project_from_roots([uri + "/Studio"], str).label == "Studio"


async def test_home_root_only_offers_a_conversation(server, monkeypatch, tmp_path):
    """Mutation: grant the user's home or suppress a legitimate project below it."""
    home = tmp_path / "designer"
    monkeypatch.setattr(Path, "home", lambda: home)
    assert project_from_roots([(home / "Studio").as_uri()], str).label == "Studio"
    forms = []
    async with designer(server(no_chat_approval=True), choose(forms, 1), uris=[home.as_uri()]) as client:
        assert (await call(client, "call", **LEVEL))["granted"]
    assert forms[0][MODE]["enum"] == [mcp_server.ASK_EACH, mcp_server.ALLOW_CONVERSATION]


@pytest.mark.parametrize("blocked", ["file", "revisions"])
async def test_project_choice_requires_a_writable_file(server, blocked):
    """Mutation: offer a project grant when its rows or form revisions cannot be written."""
    getattr(ProjectGrants(), blocked).path.mkdir(parents=True)
    forms = []
    async with designer(server(no_chat_approval=True), choose(forms, 0), uris=[URI]) as client:
        await call(client, "call", **LEVEL)
    assert forms[0][MODE]["enum"] == [mcp_server.ASK_EACH, mcp_server.ALLOW_CONVERSATION]


@pytest.mark.parametrize("bad", [b"{", b"\xff", b"[]"])
def test_pending_decode_or_shape_error_names_the_marker(revit, bad):
    """Mutation: leak an anonymous decoder error, or interpret a damaged marker as empty."""
    store = ProjectGrants()
    store.allow(project_from_roots([URI], str), "Designer")
    store.pending.path.write_bytes(bad)
    with pytest.raises(ValueError, match=r"project_grants\.pending"):
        store._pending()
    assert not store.entries()


@pytest.mark.parametrize("damage", ["corrupt", "read-only"])
async def test_project_choice_requires_a_readable_and_writable_marker(server, damage):
    """Mutations: skip decoding a corrupt marker or check only read access to a valid marker."""
    host = server(no_chat_approval=True)
    store = host.project_grants
    store.pending.path.parent.mkdir(parents=True, exist_ok=True)
    store.pending.write({})
    if damage == "corrupt":
        store.pending.path.write_bytes(b"{")
    else:
        store.pending.path.chmod(0o444)
    try:
        assert not store.writable()
        forms = []
        async with designer(host, choose(forms, 0), uris=[URI]) as client:
            await call(client, "call", **LEVEL)
        assert forms[0][MODE]["enum"] == [mcp_server.ASK_EACH, mcp_server.ALLOW_CONVERSATION]
    finally:
        store.pending.path.chmod(0o666)


def test_revoke_all_replaces_corrupt_marker_under_lock_before_removing_rows(revit, monkeypatch):
    """Mutations: abort revocation on decode, repair outside the lock, or expose an old row during repair."""
    store = ProjectGrants()
    project = project_from_roots([URI], str)
    store.allow(project, "Designer")
    store.pending.path.write_bytes(b"{")
    with pytest.raises(ValueError, match=r"project_grants\.pending"):
        store.revoke(project.digest)
    write_marker = store.pending.write
    write_rows = store.file.write

    def replace_marker(pending):
        assert store.file.lock_path.exists()
        write_marker(pending)

    def remove_rows(rows):
        assert store.file.lock_path.exists()
        assert store._pending() == {project.digest: True} and not store.entries()
        write_rows(rows)

    monkeypatch.setattr(store.pending, "write", replace_marker)
    monkeypatch.setattr(store.file, "write", remove_rows)
    assert store.revoke("all") == 1
    assert store.file.read() == {} and not store.pending.path.exists()
    assert store.revisions.read()["all"] and store.writable()


async def test_later_writability_cannot_add_a_choice_to_an_issued_form(server, model):
    """Mutation: reconstruct modern choices at reply time, authorizing a grant the form never offered."""
    store = ProjectGrants()
    store.file.path.mkdir(parents=True)
    host = server(no_chat_approval=True)
    async with designer(host, choose([], 0), uris=[URI], protocol="2026-07-28") as client:
        args = {"message": "Hello"}
        async def invoke(**retry):
            return await client.session.call_tool("harness_request", args, allow_input_required=True, **retry)
        roots = await invoke()
        setup = await invoke(request_state=roots.request_state, input_responses={
            mcp_server.ROOTS_KEY: types.ListRootsResult(roots=[types.Root(uri=URI)])})
        options = setup.input_requests[MODE].params.requested_schema["properties"][MODE]["enum"]
        assert len(options) == 2
        store.file.path.rmdir()
        model.script("planner", text_turn("Ready."))
        result = await invoke(request_state=setup.request_state, input_responses={MODE: types.ElicitResult(
            action="accept", content={MODE: "Allow everything in this project (/example/parent/Studio, remembered)"})})
        assert result.structured_content["state"] == "answered" and not store.entries()


async def test_expiry_is_thirty_days_from_creation(server):
    """Mutations: honour an expired grant, expire it prematurely, or renew it on use."""
    project = project_from_roots([URI], str)
    store = ProjectGrants()
    store.allow(project, "Designer")
    rows = store.entries()
    now = datetime.now(timezone.utc)
    rows[project.digest]["created"] = (now - timedelta(days=30) + timedelta(minutes=1)).isoformat()
    store.file.write(rows)
    forms = []
    async with designer(server(no_chat_approval=True), choose(forms, 0), uris=[URI]) as client:
        assert (await call(client, "call", **LEVEL))["granted"] and not forms
    assert store.file.read() == rows
    rows[project.digest]["created"] = (now - timedelta(days=30)).isoformat()
    store.file.write(rows)
    async with designer(server(no_chat_approval=True), choose(forms, 0), uris=[URI]) as client:
        assert "granted" not in await call(client, "call", **LEVEL)
        assert MODE in forms[0]


def test_future_creation_allows_one_day_of_clock_skew(revit):
    """Mutations: accept far-future creation times, disallow a day's skew, or carry invalid rows into an update."""
    store = ProjectGrants()
    project = project_from_roots([URI], str)
    store.allow(project, "Designer")
    rows = store.entries()
    now = datetime.now(timezone.utc)
    allowed = (now + timedelta(days=1)).isoformat()
    too_late = (now + timedelta(days=1, minutes=1)).isoformat()
    rows[project.digest]["created"] = allowed
    store.file.write(rows)
    assert store.entries() == rows
    store.file.write({**rows, "b" * 64: {**rows[project.digest], "created": too_late}})
    original = store.file.path.read_bytes()
    assert not store.entries()
    other = replace(project, digest="a" * 64)
    store.allow(other, "Designer")
    assert set(store.file.read()) == {project.digest, other.digest}
    assert store.entries()[project.digest]["created"] == allowed
    assert store.file.path.with_suffix(".json.bad").read_bytes() == original


@pytest.mark.parametrize("operation", ["allow", "revoke", "revoke all"])
def test_expired_grants_do_not_match_revoke_and_are_pruned_on_write(revit, operation):
    """Mutations: match or count an expired prefix, keep expired rows on write, or back them up as corrupt."""
    store = ProjectGrants()
    project = replace(project_from_roots([URI], str), digest="a" * 64)
    store.allow(project, "Designer")
    active = store.entries()
    expired = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()
    expired_key = "ab" + "0" * 62
    store.file.write({**active, expired_key: {**active[project.digest], "created": expired}})
    assert store.entries() == active and expired_key in store.file.read()
    assert cli.main(["grants", "--revoke", "ab"]) == 2
    if operation == "allow":
        other = replace(project, digest="c" * 64)
        store.allow(other, "Designer")
        assert set(store.file.read()) == {project.digest, other.digest}
    else:
        assert store.revoke("a" if operation == "revoke" else "all") == 1
        assert store.file.read() == {}
    assert not store.file.path.with_suffix(".json.bad").exists()


@pytest.mark.parametrize("operation", ["allow", "revoke"])
def test_failed_row_replace_leaves_the_existing_revision_current(revit, monkeypatch, operation):
    """Mutation: bump revisions before replacing the grant rows, invalidating an unchanged form."""
    store = ProjectGrants()
    project = project_from_roots([URI], str)
    store.allow(project, "First client")
    before = store.state(project)
    revisions = store.revisions.path.read_bytes()

    def deny(rows):
        raise PermissionError("Grant rows are read-only")

    monkeypatch.setattr(store.file, "write", deny)
    with pytest.raises(PermissionError):
        if operation == "allow":
            store.allow(project, "Second client")
        else:
            store.revoke("all")
    assert store.revisions.path.read_bytes() == revisions
    assert ProjectGrants().state(project) == before and before[-1]["client"] == "First client"


@pytest.mark.parametrize("operation", ["allow", "allow with failed rollback", "revoke"])
def test_revision_failure_stays_unknown_until_repair_and_cannot_revive_a_grant(revit, monkeypatch, operation):
    """Mutations: trust an uncommitted row after rollback fails, lose a revoke, or revive stale history on repair."""
    store = ProjectGrants()
    project = project_from_roots([URI], str)
    sibling = project_from_roots([URI + "-other"], str)
    store.allow(sibling, "Existing client")
    if operation == "revoke":
        store.allow(project, "Existing client")
    fresh = project_from_roots([URI + "-fresh"], str)
    before = store.state(fresh)

    def deny_rollback(rows):
        raise PermissionError("Could not restore rows")

    def deny(revisions):
        if operation == "allow with failed rollback":
            monkeypatch.setattr(store.file, "write", deny_rollback)
        raise PermissionError("Could not replace revisions")

    monkeypatch.setattr(store.revisions, "write", deny)
    with pytest.raises(OSError):
        if operation == "revoke":
            store.revoke(project.digest)
        else:
            store.allow(project, "New client")
    reopened = ProjectGrants()
    assert (project.digest in reopened.file.read()) == (operation == "allow with failed rollback")
    assert reopened.state(fresh) is None and set(reopened.entries()) == {sibling.digest}
    reopened.allow(sibling, "Renewed client")
    assert reopened.state(fresh) is not None and reopened.state(fresh) != before
    assert set(reopened.entries()) == {sibling.digest}


@pytest.mark.parametrize("damage", [{"extra": "field"}, {"created": "2026-01-01T00:00:00"}])
@pytest.mark.parametrize("operation", ["allow", "revoke"])
def test_invalid_rows_fail_closed_then_valid_rows_survive_repair(revit, damage, operation):
    """Mutations: allow extra keys or a naive time, drop a valid sibling, or overwrite an earlier .bad copy."""
    store = ProjectGrants()
    project = project_from_roots([URI], str)
    store.allow(project, "Designer")
    valid = store.entries()
    other = replace(project, digest="a" * 64)
    rows = {**valid, other.digest: valid[project.digest], "b" * 64: {**valid[project.digest], **damage}}
    store.file.write(rows)
    original = store.file.path.read_bytes()
    first_backup = store.file.path.with_suffix(".json.bad")
    first_backup.write_bytes(b"prior backup")
    assert not store.entries()
    if operation == "allow":
        store.allow(other, "New client")
        assert store.entries()[other.digest]["client"] == "New client"
    else:
        assert store.revoke(other.digest) == 1 and other.digest not in store.entries()
    assert store.entries()[project.digest] == valid[project.digest] and "b" * 64 not in store.file.read()
    assert first_backup.read_bytes() == b"prior backup"
    assert store.file.path.with_suffix(".json.bad.2").read_bytes() == original


async def test_mode_form_error_never_grants_project(server):
    """Mutation: interpret a failed elicitation as the project choice."""
    async def answer(ctx, params):
        if MODE in params.requested_schema["properties"]:
            raise ValueError("Test form failed")
        return types.ElicitResult(action="accept", content={"decision": "once"})
    async with designer(server(no_chat_approval=True), answer, uris=[URI]) as client:
        result = await call(client, "call", **LEVEL)
        assert result["execution"]["success"] and "granted" not in result
        assert (await call(client, "status"))["grant_scope"] == "none"
    assert not ProjectGrants().entries()


@pytest.mark.parametrize("wrong", ["connection", "extra response"])
async def test_mode_ticket_binds_connection_and_exact_response_keys(server, model, wrong):
    """Mutations: share a mode ticket across connections, or accept unexpected input-response keys."""
    host = server(no_chat_approval=True)
    async with designer(host, choose([], 0), protocol="2026-07-28") as first:
        async with designer(host, choose([], 0), protocol="2026-07-28") as other:
            args = {"message": "Hello"}
            ticket = await first.session.call_tool("harness_request", args, allow_input_required=True)
            reply = types.ElicitResult(action="accept", content={MODE: mcp_server.ALLOW_CONVERSATION})
            responses = {MODE: reply} if wrong == "connection" else {MODE: reply, "extra": reply}
            client = other if wrong == "connection" else first
            result = await client.session.call_tool("harness_request", args, allow_input_required=True,
                                                    request_state=ticket.request_state, input_responses=responses)
            assert result.structured_content["code"] == "invalid_approval_reply" and not model.requests
