"""Legacy elicitation over a real MCP connection to the private TCP fake."""
import asyncio

import pytest
from mcp import types

from revit_harness import mcp_server
from tests.test_grants_and_review import accepting, identities, seed, stored
from tests.test_mcp_server import _form_then_card, anyio_backend, connect, server
from tests.test_project_grants import LEVEL, MODE, URI, designer
from tests.test_write_batch import card_ids, entries, floors
from tests.test_write_code import call


pytestmark = pytest.mark.anyio


class Delayed:
    def __init__(self, content):
        self.content = content
        self.shown = asyncio.Event()
        self.release = asyncio.Event()
        self.prompts = []

    async def __call__(self, ctx, params):
        self.prompts.append(params)
        self.shown.set()
        await self.release.wait()
        return types.ElicitResult(action="accept", content=self.content)


@pytest.mark.parametrize("change", ["same", "new hash", "new row", "unknown key"])
async def test_keep_at_146_seconds_uses_only_the_displayed_set(server, monkeypatch, change):
    """Mutations: cancel at 120s, match names alone, trust a partial answer or re-prompt on a hit."""
    host = server()
    seed(host, "tool_a", "tool_b")
    answer = Delayed({"keep": ["t1"] if change != "unknown key" else ["t1", "typo"]})
    loop = asyncio.get_running_loop()
    clock = loop.time
    offset = 0
    monkeypatch.setattr(loop, "time", lambda: clock() + offset)
    async with designer(host, answer) as client:
        first = asyncio.create_task(call(client, "review_tools"))
        await answer.shown.wait()
        offset = 120
        assert (await first)["next"] == mcp_server.FORM_OPEN
        offset = 146
        answer.release.set()
        if change == "new hash":
            revit = host.h.ports.revit
            revit.store.solidify(name="tool_a", code="return 2;", description="Changed tool.")
            revit.new_tools.add(name="tool_a", description="Changed tool.", task="t", code="return 2;")
        elif change == "new row":
            seed(host, "tool_c")
        if change.startswith("new"):
            # Only the fresh form may be applied. Leave every displayed pack installed.
            original = host.elicit

            async def fresh(*args):
                answer.content = {"keep": list(args[-1]["properties"]["keep"]["default"])}
                return await original(*args)

            monkeypatch.setattr(host, "elicit", fresh)
        result = await call(client, "review_tools")
        if change == "same":
            assert result["kept"] == ["tool_a"] and result["discarded"] == ["tool_b"]
            assert stored(host) == {"tool_a"} and len(answer.prompts) == 1
        elif change == "unknown key":
            assert result["still_pending"] == ["tool_a", "tool_b"] and len(answer.prompts) == 1
            assert not host.h.ports.revit.new_tools.kept()
        else:
            assert set(result["kept"]) == stored(host) and not result["discarded"]
            assert len(answer.prompts) == 2 and "tool_b" in result["kept"]


async def test_retries_wait_on_one_listener_until_its_original_late_deadline(server, monkeypatch):
    """Mutations: open a duplicate, extend the late deadline on retries, or never release the listener."""
    host = server(form_wait=.02)
    seed(host, "tool_a")
    answer = Delayed({"keep": ["t1"]})
    stopped = asyncio.Event()
    elicit = host.elicit

    async def observe_cancel(*args):
        try:
            return await elicit(*args)
        except asyncio.CancelledError:
            stopped.set()
            raise

    monkeypatch.setattr(host, "elicit", observe_cancel)
    loop = asyncio.get_running_loop()
    clock = loop.time
    offset = 0
    monkeypatch.setattr(loop, "time", lambda: clock() + offset)
    async with designer(host, answer) as client:
        assert (await call(client, "review_tools"))["next"] == mcp_server.FORM_OPEN
        offset = 1790
        assert (await call(client, "review_tools"))["next"] == mcp_server.FORM_OPEN
        assert len(answer.prompts) == 1
        offset = 1801
        await asyncio.wait_for(stopped.wait(), 3)
        host.form_wait = 3
        answer.release.set()
        assert (await call(client, "review_tools"))["kept"] == ["tool_a"]
        assert len(answer.prompts) == 2


@pytest.mark.parametrize("changed", ["unchanged", "store read-only", "mode chosen", "roots changed", "silent switch"])
async def test_late_mode_requires_the_original_project_and_no_other_choice(server, monkeypatch, changed):
    """Mutations: forget a late mode, replace a newer choice, or grant on different roots."""
    host = server(form_wait=.05)
    state = None
    elicit = host.elicit
    answer = Delayed({MODE: mcp_server.ALLOW_CONVERSATION})

    async def tracked(ctx, message, schema):
        nonlocal state
        state = ctx.lifespan_context
        return await elicit(ctx, message, schema)

    async def choose(ctx, params):
        if MODE in params.requested_schema["properties"] and not answer.prompts:
            return await answer(ctx, params)
        return types.ElicitResult(action="decline")

    monkeypatch.setattr(host, "elicit", tracked)
    uris = [URI]
    async with designer(host, choose, uris=uris) as client:
        assert (await call(client, "call", **LEVEL))["code"] == "approval_mode_unanswered"
        host.form_wait = 3
        if changed == "mode chosen":
            state.asked = True  # Ask each time won while the old form was on screen.
        elif changed == "roots changed":
            await client.session.send_roots_list_changed()
        elif changed == "silent switch":
            uris[:] = [URI + "/another"]
        elif changed == "store read-only":
            monkeypatch.setattr(host.project_grants, "writable", lambda: False)
        answer.release.set()
        result = await call(client, "call", **LEVEL)
        assert state.allow_all == (changed in ("unchanged", "store read-only"))
        assert bool(result.get("granted")) == state.allow_all
        assert len(identities()) == int(state.allow_all)


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("decision", ["once", "decline"])
async def test_only_a_foreground_retry_of_the_same_card_can_use_a_late_decision(server, revit, batch, decision):
    """Mutations: execute in the listener, substitute a new grant for decline, or prompt the same card twice."""
    host = server(form_wait=.05)
    answer = Delayed({"decision": decision})
    args = LEVEL
    if batch:
        floors(revit)
        args = {"calls": entries(2)}
    async with connect(host, answer) as client:
        held = await call(client, "call", **args)
        if batch:
            ids = card_ids(held)
            held = await call(client, "confirm", **ids)
        assert held["code"] == "approval_unanswered" and held["next"] == mcp_server.FORM_OPEN
        host.form_wait = 3
        answer.release.set()
        # A full foreground round trip gives the earlier form's answer time to reach the server.
        await call(client, "tools", limit=1)
        assert not identities()
        host.grants.add("*")
        if batch:
            result = await call(client, "confirm", **ids)
        else:
            reordered = {**args, "params": dict(reversed(args["params"].items()))}
            result = await call(client, "call", **reordered)
        assert result["session_id"] == held["session_id"] and len(answer.prompts) == 1
        if decision == "decline":
            assert result["confirm"]["reason"] == "declined" and not identities()
        else:
            assert identities() == ["designer:mcp-call"] * (2 if batch else 1)


async def test_changed_prompt_and_distinct_card_each_require_another_designer_decision(server, monkeypatch):
    """Mutations: reuse an approval by tool, card id alone, or original argument digest alone."""
    host = server(form_wait=.05)
    answer = Delayed({"decision": "once"})
    async with connect(host, answer) as client:
        held = await call(client, "call", **LEVEL)
        assert held["code"] == "approval_unanswered"
        host.form_wait = 3
        answer.release.set()
        await call(client, "tools", limit=1)
        answer.content = {"decision": "decline"}
        other = await call(client, "call", **{**LEVEL, "task": "Another level"})
        assert other["confirm"]["reason"] == "declined" and len(answer.prompts) == 2
        original = mcp_server.approval_prompt
        monkeypatch.setattr(mcp_server, "approval_prompt", lambda *a, **kw: original(*a, **kw) + " (updated)")
        host.grants.add("*")
        changed = await call(client, "confirm", **card_ids(held))
        assert changed["confirm"]["reason"] == "declined" and len(answer.prompts) == 3
        assert not identities()


async def test_late_decline_records_the_original_card_after_a_separate_confirmation(server, monkeypatch):
    """Mutations: silently drop a late decline, dismiss a replacement card or rewrite a completed receipt."""
    host = server(form_wait=.05)
    answer = Delayed({"decision": "decline"})
    recorded = []
    monkeypatch.setattr(host.output, "diagnostic", recorded.append)
    async with connect(host, answer) as first, connect(host, accepting([])) as second:
        held = await call(first, "call", **LEVEL)
        ids = card_ids(held)
        host.form_wait = 3
        assert (await call(second, "confirm", **ids))["execution"]["success"]
        answer.release.set()
        await call(first, "tools", limit=1)
        assert f"Late decline for card {ids['card_id']}." in recorded
        assert identities() == ["designer:mcp-call"]


async def test_repeated_request_resumes_the_open_question_without_replanning(server, model):
    """Mutation: plan the original message again or present the same clarification twice."""
    _form_then_card(model)
    answer = Delayed({"level_name": "2. L2"})
    async with connect(server(form_wait=.05), answer) as client:
        result = await call(client, "request", message="Build one wall")
        assert result["next"] == mcp_server.FORM_OPEN
        answer.release.set()
        done = await call(client, "request", message="Build one wall")
        assert done["session_id"] == result["session_id"] and done["state"] == "card"
        assert len(answer.prompts) == 1 and len(model.requests) == 2


async def test_connection_shutdown_cancels_and_joins_its_open_listener(server, monkeypatch):
    """Mutation: leave an orphaned elicitation task after the server connection exits."""
    host = server(form_wait=.02)
    seed(host, "tool_a")
    tasks = []

    async def blocked(*args):
        tasks.append(asyncio.current_task())
        await asyncio.Future()

    monkeypatch.setattr(host, "elicit", blocked)
    async with connect(host, Delayed({})) as client:
        assert (await call(client, "review_tools"))["next"] == mcp_server.FORM_OPEN
        assert len(tasks) == 1 and not tasks[0].done()
    assert tasks[0].cancelled()
