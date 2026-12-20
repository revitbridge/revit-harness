"""Legacy elicitation over a real MCP connection to the private TCP fake."""
import asyncio
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
from mcp import types

from revit_harness import cli, mcp_server
from revit_harness.project_grants import ProjectGrants, project_from_roots
from tests.test_grants_and_review import accepting, identities, seed, stored
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_project_grants import LEVEL, MODE, URI, designer
from tests.test_write_batch import card_ids
from tests.test_write_code import call, compiling


pytestmark = pytest.mark.anyio


@pytest.fixture
def conversations(monkeypatch):
    opened = []
    conversation = mcp_server.ApprovalConversation

    def track():
        state = conversation()
        opened.append(state)
        return state

    monkeypatch.setattr(mcp_server, "ApprovalConversation", track)
    return opened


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

    async def deliver(self, client):
        self.release.set()
        await call(client, "tools", limit=1)


@pytest.mark.parametrize("changed", ["unchanged", "store read-only"])
async def test_late_mode_requires_the_original_project_and_no_other_choice(server, monkeypatch, changed):
    """Mutations: forget a late mode, replace a newer choice, or grant on different roots."""
    host = server(no_chat_approval=True, form_wait=.05)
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


@pytest.mark.parametrize("decision,prompts", [("decline", 1)])
async def test_exclusions_changed_after_late_once_or_decline(server, decision, prompts):
    """Mutations: accept once with a stale option schema, or re-prompt on a late decline."""
    host = server(form_wait=.05)
    answer = Delayed({"decision": decision})
    async with connect(host, answer) as client:
        held = await call(client, "call", **LEVEL)
        await answer.deliver(client)
        host.excluded = {LEVEL["tool"]}
        answer.content = {"decision": "decline"}
        host.form_wait = 3
        result = await call(client, "call", **LEVEL)
        assert result["session_id"] == held["session_id"] and result["confirm"]["reason"] == "declined"
        assert len(answer.prompts) == prompts and not identities()


async def test_expiry_discards_an_already_received_review_answer(server, monkeypatch, conversations):
    """Mutation: cancel the late deadline on receipt and apply an expired discard on the next call."""
    host = server(form_wait=.05)
    seed(host, "tool_a")
    answer = Delayed({"keep": []})
    loop = asyncio.get_running_loop()
    clock = loop.time
    offset = 0
    monkeypatch.setattr(loop, "time", lambda: clock() + offset)
    async with connect(host, answer) as client:
        assert (await call(client, "review_tools"))["next"] == mcp_server.FORM_OPEN
        await answer.deliver(client)
        slot = (mcp_server.REVIEW_KEY, None)
        assert conversations[0].forms[slot].task.done()
        offset = 1801
        await call(client, "tools", limit=1)
        assert slot not in conversations[0].forms
        host.form_wait = 3
        answer.content = {"keep": ["t1"]}
        assert (await call(client, "review_tools"))["kept"] == ["tool_a"]
        assert len(answer.prompts) == 2 and stored(host) == {"tool_a"}


@asynccontextmanager
async def held_project_choice(host):
    answer = Delayed({})
    modes = []

    async def choose(ctx, params):
        fields = params.requested_schema["properties"]
        if MODE in fields:
            modes.append(fields)
            if len(modes) == 1:
                answer.content = {MODE: fields[MODE]["enum"][2]}
                return await answer(ctx, params)
        return types.ElicitResult(action="decline")

    async with designer(host, choose, uris=[URI]) as client:
        assert (await call(client, "call", **LEVEL))["code"] == "approval_mode_unanswered"
        yield client, answer, modes


@pytest.mark.parametrize("change", ["revoke all", "revoke during save", "grant then revoke", "re-grant",
                                    "prune expired", "other project"])
async def test_late_project_choice_depends_on_its_projects_grant_history(server, monkeypatch, change):
    """Mutations: recreate a revoked grant, check outside the writer lock, or match the wrong project history."""
    host = server(no_chat_approval=True, form_wait=.05)
    store = ProjectGrants()
    project = project_from_roots([URI], str)
    other = project_from_roots([URI + "-other"], str)
    if change == "prune expired":
        created = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()
        store.allow(project, "Fake designer")
        store.file.write({project.digest: {"created": created, "label": project.label, "client": "Fake designer"}})
    async with held_project_choice(host) as (client, answer, modes):
        await answer.deliver(client)
        if change == "revoke all":
            assert cli.main(["grants", "--revoke", "all"]) == 0
        elif change == "revoke during save":
            allow = host.project_grants.allow

            def race(*args, **kwargs):
                store.revoke("all")
                return allow(*args, **kwargs)

            monkeypatch.setattr(host.project_grants, "allow", race)
        elif change == "grant then revoke":
            store.allow(project, "Owner")
            assert store.revoke(project.digest) == 1
        elif change == "re-grant":
            store.allow(project, "Owner")
        else:
            store.allow(other, "Owner")
        host.form_wait = 3
        result = await call(client, "call", **LEVEL)
        if change == "other project":
            assert len(modes) == 1 and result["granted"] and store.entries()[project.digest]["client"] == "Fake designer"
        elif change == "re-grant":
            assert len(modes) == 2 and store.entries()[project.digest]["client"] == "Owner"
        else:
            assert len(modes) == 2 and result["confirm"]["reason"] == "declined"
            assert project.digest not in store.entries() and not identities()


@pytest.mark.parametrize("history", ["read-only", "deleted"])
async def test_late_project_answer_requires_a_fresh_form_after_loss_of_revisions(server, history):
    """Mutations: block revoke on read-only revisions, or match a missing or stale revision to the first-run state."""
    host = server(no_chat_approval=True, form_wait=.05)
    store = ProjectGrants()
    project = project_from_roots([URI], str)
    if history == "read-only":
        store.allow(project_from_roots([URI + "-other"], str), "Owner")
    else:
        assert not store.file.path.exists() and not store.revisions.path.exists()
        assert store.state(project) == (None, None, None)
    async with held_project_choice(host) as (client, answer, modes):
        if history == "read-only":
            path = store.revisions.path
            mode = path.stat().st_mode
            path.chmod(0o444)
            try:
                cmd = [sys.executable, "-I", "-m", "revit_harness.cli", "grants", "--revoke", "all"]
                result = await asyncio.to_thread(subprocess.run, cmd, capture_output=True, text=True, timeout=10)
                assert result.returncode == 2 and "were revoked" in result.stderr
                assert "project_grant_revisions.json could not be updated" in result.stderr
                assert store.file.read() == {} and store.state(project) is None
            finally:
                path.chmod(mode)
            assert store.state(project) is None
        else:
            owner = """\
import sys
from revit_harness.project_grants import ProjectGrants, project_from_roots

project = project_from_roots([sys.argv[1]], str)
store = ProjectGrants()
store.allow(project, "Owner")
assert store.revoke(project.digest) == 1
"""
            await asyncio.to_thread(subprocess.run, [sys.executable, "-I", "-c", owner, URI], check=True, timeout=10)
            store.revisions.path.unlink()
            assert store.file.path.exists() and store.state(project) is None
        await answer.deliver(client)
        host.form_wait = 3
        result = await call(client, "call", **LEVEL)
        assert len(modes) == 2 and result["confirm"]["reason"] == "declined"
        assert not store.entries() and not identities()


async def test_revoke_while_retry_is_waiting_requires_a_new_mode_form(server, monkeypatch):
    """Mutation: compare grant state only before the resumed wait and then apply a stale conversation grant."""
    host = server(no_chat_approval=True, form_wait=.05)
    answer = Delayed({MODE: mcp_server.ALLOW_CONVERSATION})
    collecting = asyncio.Event()
    wait_form = host.wait_form
    modes = []

    async def wait(ctx, slot, *args):
        if slot in ctx.lifespan_context.forms:
            collecting.set()
        return await wait_form(ctx, slot, *args)

    async def choose(ctx, params):
        if MODE in params.requested_schema["properties"]:
            modes.append(params)
            if len(modes) == 1:
                return await answer(ctx, params)
        return types.ElicitResult(action="decline")

    monkeypatch.setattr(host, "wait_form", wait)
    async with designer(host, choose, uris=[URI]) as client:
        assert (await call(client, "call", **LEVEL))["next"] == mcp_server.FORM_OPEN
        host.form_wait = 3
        retry = asyncio.create_task(call(client, "call", **LEVEL))
        await asyncio.wait_for(collecting.wait(), 3)
        ProjectGrants().revoke("all")
        answer.release.set()
        assert (await retry)["confirm"]["reason"] == "declined"
        assert len(modes) == 2 and not identities()


async def test_a_late_review_rechecks_rows_under_the_writer_lock(server, monkeypatch):
    """Mutations: lose the late_answer flag, skip ReviewChanged, or apply the old keep to a changed set."""
    host = server(form_wait=.05)
    seed(host, "tool_a", "tool_b")
    answer = Delayed({"keep": ["t1"]})
    registry = host.h.ports.revit.new_tools
    review_selection = registry.review_selection

    def race(*args, **kwargs):
        monkeypatch.setattr(registry, "review_selection", review_selection)
        seed(host, "tool_c")
        return review_selection(*args, **kwargs)

    async with connect(host, answer) as client:
        assert (await call(client, "review_tools"))["next"] == mcp_server.FORM_OPEN
        await answer.deliver(client)
        answer.content = {"keep": ["t1", "t2", "t3"]}
        monkeypatch.setattr(registry, "review_selection", race)
        host.form_wait = 3
        result = await call(client, "review_tools")
        assert result["kept"] == ["tool_a", "tool_b", "tool_c"] and len(answer.prompts) == 2
        assert stored(host) == set(result["kept"]) and not result["discarded"]


async def test_waiting_on_a_replaced_mode_slot_returns_409(server):
    """Mutation: return the removed slot's answer or cancellation to the call still waiting on it."""
    host = server(no_chat_approval=True, form_wait=3)
    answer = Delayed({})
    async with designer(host, answer, uris=[URI]) as client:
        waiting = asyncio.create_task(call(client, "call", **LEVEL))
        await asyncio.wait_for(answer.shown.wait(), 3)
        await client.session.send_roots_list_changed()
        refused = await asyncio.wait_for(waiting, 3)
        assert refused["code"] == "invalid_approval_reply" and refused["status"] == 409
        assert refused["next"] == "The form changed or expired. Retry the original call." and not identities()
