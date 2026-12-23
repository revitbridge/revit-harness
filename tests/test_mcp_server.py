"""Exercise the stdio tools through a real MCP session and the stdio entry point."""
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from mcp import ClientSession, types
from mcp.shared.memory import create_client_server_memory_streams
from revit_bridge.evidence.ledger import Ledger
from revit_harness import mcp_server, reply_budgets
from revit_harness.console import Output
from revit_harness.mcp_server import MCPHost
from revit_harness.trace import Redactor
from tests.fake_model import FAKE_KEY, tool_turn
from tests.fake_revit import WALL
from tests.test_command_line import writes


pytestmark = pytest.mark.anyio
TIMEOUT_NEXT = ("The designer did not answer in time. Tell the designer, "
                "then send the same call again to show the form again.")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def server(tmp_path, monkeypatch, revit):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_API_KEY", FAKE_KEY)
    monkeypatch.setenv("LLM_MODEL", "scripted")
    monkeypatch.setenv("LLM_BASE_URL", "https://fake.example/v1")
    for var in ("AUTO_RUN_EXCLUDE", "AUTO_RUN_MAX_STEPS"):
        monkeypatch.delenv(var, raising=False)
    hosts = []

    def make(mode="ask", **overrides):
        fields = dict(command="mcp", confirm=mode, auto_budget=None, models=None, harness=None, profile=None, lang=None,
                      allow_http=False, host=None, port=None, trace=None, trace_requests=None, label=None,
                      json=False, debug=False)
        options = SimpleNamespace(**(fields | overrides))
        host = MCPHost(options, Output(options, Redactor()))
        # Older tests explicitly seed "*" to simulate a form grant on each fake connection.
        # Production stores only per-tool grants in host.grants.
        client_adapter = host.client_adapter

        def with_seeded_grant(ctx):
            state = ctx.lifespan_context
            if "*" in host.grants and state.mode.name != "unattended" and not state.allow_all:
                state.conversation_grant = "form"
                state.seeded_grant = True
            elif "*" not in host.grants and getattr(state, "seeded_grant", False):
                state.conversation_grant = None
                state.seeded_grant = False
            return client_adapter(ctx)

        host.client_adapter = with_seeded_grant
        hosts.append(host)
        return host

    yield make
    for host in hosts:
        await host.h.ports.revit.disconnect()


def ask_each_then(elicit):
    """Choose per-card approval for tests exercising the subsequent card and choice forms."""
    async def answer(ctx, params):
        if mcp_server.MODE_KEY in params.requested_schema["properties"]:
            return types.ElicitResult(action="accept", content={mcp_server.MODE_KEY: mcp_server.ASK_EACH})
        return await elicit(ctx, params)
    return answer


async def start_ask(client):
    """Act as the calling client for tests of work after the mode exchange."""
    first = await call(client, "status")
    assert first["mode_pending"] and first["mode_notice"]
    answer = await call(client, "mode", mode="ask", mode_ticket=first["mode_ticket"])
    assert answer["mode"] == "ask" and answer["mode_by"] == "client"


async def open_repairs(client):
    """Every open repair through the lookups of harness_state, each page within its budget."""
    groups, rows = [], []

    async def pages(name, **group):
        offset = 0
        while offset is not None:
            reply = await client.call_tool("harness_state", {"repairs": dict(group, offset=offset)})
            assert len(reply.content[0].text) <= reply_budgets.REPAIRS_PAGE + 100, reply.content[0].text
            page = reply.structured_content["repairs"]
            yield page, page[name]
            offset = page.get("next_offset")

    async for _, found in pages("groups"):
        groups.extend(found)
    for group in groups:
        heads, items = [], []
        async for page, found in pages("rows", group=group["group"]):
            heads.append(page)
            items += [dict(item, tool=page["tool"], check=page["check"], error=heads[0]["error"]) for item in found]
        assert not any("error" in page for page in heads[1:])
        assert (group["count"], group["example"]["id"]) == (len(items), items[0]["id"])
        rows.extend(items)
    return rows


async def status_entries(client, section, **options):
    """Follow the advertised offsets and compare both MCP representations on each page."""
    rows = []
    while True:
        reply = await client.call_tool("harness_status", dict(section=section, offset=len(rows), **options))
        text, page = reply.content[0].text, reply.structured_content
        assert not reply.is_error and len(text) <= 16000 and FAKE_KEY not in text, text[:500]
        assert json.loads(text) == page and page["section"] == section
        rows.extend(page["entries"])
        if page["next_offset"] is None:
            assert len(rows) == page["total"]
            return rows
        assert page["entries"] and page["next_offset"] == len(rows) < page["total"]


async def status_histories(client):
    """Reassemble each retained history in the original chronological order."""
    histories = {}
    for row in reversed(await status_entries(client, "history", limit=100)):
        histories.setdefault(row.pop("history_kind"), []).append(row)
    return histories


@asynccontextmanager
async def connect(host, elicit=None, *, settle=True):
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        server_task = asyncio.create_task(host.server.run(*server_streams, host.server.create_initialization_options()))
        try:
            callback = ask_each_then(elicit) if elicit else None
            async with ClientSession(*client_streams, elicitation_callback=callback, read_timeout_seconds=10) as client:
                client.test_host = host
                await client.initialize()
                if settle and host.chat_approval:
                    await start_ask(client)
                yield client
        finally:
            await client_streams[1].aclose()
            await asyncio.wait_for(server_task, 10)


def approval_options(prompt):
    properties = prompt.requested_schema["properties"]
    assert list(properties) == ["decision"] and properties["decision"]["default"] == "decline"
    return {option["const"] for option in properties["decision"]["oneOf"]}


async def call(client, name, *, progress=None, **arguments):
    response = await client.call_tool("harness_" + name, arguments, progress_callback=progress)
    assert FAKE_KEY not in response.model_dump_json()
    result = response.structured_content
    text = response.content[0].text
    assert len(text.splitlines()) == 1
    assert isinstance(result, dict) and json.loads(text) == result
    assert response.is_error == (result.get("state") == "error")
    return result


def test_prompt_preserves_escaped_text_after_redaction():
    """Mutation: cut the escape for the quote after redacting the full key."""
    prefix = "a" * 189 + "[redacted]"
    tail = '"tail'
    redacted = prefix + tail
    expected = json.dumps(redacted)
    for key in (FAKE_KEY, "a-different-fake-credential"):
        assert mcp_server._prompt_field("a" * 189 + key + tail, Redactor(key)) == expected
    assert mcp_server._prompt_field('"' * 101, Redactor()) == json.dumps('"' * 101)


def test_long_object_preserves_all_json_values_after_redaction():
    """Mutation: drop the last item or emit the original key."""
    value = {FAKE_KEY: ['"' * 100, None]}
    redacted = json.dumps({"[redacted]": value[FAKE_KEY]})
    shown = mcp_server._prompt_field(value, Redactor(FAKE_KEY))
    assert shown == redacted


YES = {"accept-yes": ("accept", {"decision": "once"})}
NOT_YES = {"decline": ("decline", None), "cancel": ("cancel", None), "no-content": ("accept", None),
           "text-true": ("accept", {"decision": "true"}), "one": ("accept", {"decision": 1}),
           "decline-choice": ("accept", {"decision": "decline"}), "unoffered-tool-grant": ("accept", {"decision": "tool"}),
           "decline-with-yes": ("decline", {"decision": "once"})}


async def _wall_card(client, model):
    model.script("planner", tool_turn(("run", {"tool": "create_wall", "params": WALL, "task": "One wall"})))
    return (await client.call_tool("harness_request", {"message": "Build one wall."})).structured_content["session_id"]


async def _confirm(client, sid, state=None, reply=None):
    responses = {mcp_server.APPROVAL_KEY: types.ElicitResult(action=reply[0], content=reply[1])} if reply else None
    return await client.session.call_tool("harness_confirm", {"session_id": sid}, allow_input_required=True,
                                          request_state=state, input_responses=responses)


async def test_confirm_rechecks_both_limits_on_single_card_before_wide_grant(server, model, revit, monkeypatch):
    """Mutation: cap only proposals or batches, or check the returned card after a granted write."""
    host = server()
    host.grants.add("*")
    prompts = []

    async def approve(ctx, params):
        prompts.append(params)
        return types.ElicitResult(action="accept", content={"decision": "once"})

    async with connect(host, approve) as client:
        sid = await _wall_card(client, model)
        monkeypatch.setattr(mcp_server, "approval_prompt", lambda *args, **kwargs: "p" * 30001)
        expected, limit = 30001, 30000
        refusal = await call(client, "confirm", session_id=sid)
        assert refusal["code"] == "invalid_args" and f"{expected} characters" in refusal["text"]
        assert str(limit) in refusal["text"] and "split it across calls" in refusal["text"]
        assert "card" not in refusal and not prompts and not writes(revit) and not Ledger().recent()


async def test_same_card_with_changed_prompt_text_reasks_after_decline(server, model, revit, monkeypatch):
    """Accept a decline by card ID alone after the wording presented to the designer changed."""
    from mcp.client import Client

    host = server()
    render = mcp_server.approval_prompt
    async with Client(host.server, mode="2026-07-28", elicitation_callback=ask_each_then(None)) as client:
        await start_ask(client)
        sid = await _wall_card(client, model)
        ticket = await _confirm(client, sid)
        monkeypatch.setattr(mcp_server, "approval_prompt", lambda *a, **kw: render(*a, **kw) + "\nRevised wording")
        fresh = await _confirm(client, sid, ticket.request_state, NOT_YES["decline"])
        assert isinstance(fresh, types.InputRequiredResult) and fresh.request_state != ticket.request_state
        assert fresh.input_requests[mcp_server.APPROVAL_KEY].params.message.endswith("Revised wording")
        assert not host.grants and not writes(revit) and not Ledger().recent()


async def test_stale_once_on_a_newly_careful_card_prompts_before_agent_review(server):
    """P23: route a stale once to agent review under a grant acquired while the form was open."""
    from mcp.client import Client

    host = server("ask")
    port = host.h.ports.revit
    name = "kept_mark"
    port.store.solidify(name=name, code="return 42;", description="Kept test pack")
    port.new_tools.trust(port.store, name)
    options = []

    async def answer(ctx, params):
        options.append(approval_options(params))
        if len(options) == 1:
            port.new_tools.untrust(name)
            host.grants.add("*")
            host.service.grant_budget.renew()
        return types.ElicitResult(action="accept", content={"decision": "once"})

    async with Client(host.server, mode="2026-07-28", elicitation_callback=ask_each_then(answer)) as client:
        await start_ask(client)
        done = await call(client, "call", tool=name, params={})
    assert options == [{"decline", "once", "all"}] * 2  # the review policy changed even with the same choices
    assert done["execution"]["success"] and host.granted_runs == 0
    row, = Ledger().recent()
    assert row["confirmed_by"] == "designer:mcp-call"


LEVEL_FORM = ("ask", {"questions": [{"id": "level_name", "text": "Which level?",
                                     "options": [{"value": name} for name in ("L1", "L2")]}]})


def _form_then_card(model, ask=LEVEL_FORM):
    model.script("planner", tool_turn(ask), tool_turn(("run", {"tool": "create_wall", "params": WALL, "task": "One wall"})))


async def test_late_question_form_pick_leaves_the_question_open(server, model):
    """Mutation: use a valid pick from an expired question ticket to continue planning."""
    from mcp.client import Client

    host = server(form_wait=.15)
    _form_then_card(model)
    args = {"message": "Build one wall."}
    async with Client(host.server, mode="2026-07-28", elicitation_callback=ask_each_then(None)) as client:
        await start_ask(client)
        async def request(**retry):
            return await client.session.call_tool("harness_request", args, allow_input_required=True, **retry)

        ticket = await request()
        field = ticket.input_requests[mcp_server.FORM_KEY].params.requested_schema["properties"]["level_name"]
        pick = types.ElicitResult(action="accept", content={"level_name": field["enum"][1]})
        await asyncio.sleep(host.form_wait + .02)
        late = await request(request_state=ticket.request_state, input_responses={mcp_server.FORM_KEY: pick})
        result = late.structured_content
        assert result["state"] == "form" and result["form"]["questions"][0]["id"] == "level_name"
        assert result["next"] == TIMEOUT_NEXT and len(model.requests) == 1


TOP_FORM = ("ask", {"questions": [{"id": "level_name", "text": "Which TOP level?",
                                   "options": [{"value": name} for name in ("L1", "L2")]}]})
