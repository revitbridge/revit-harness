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
from tests.fake_model import tool_turn
from tests.test_grants_and_review import accepting, identities, seed, stored
from tests.test_mcp_server import LEVEL_FORM, _form_then_card, anyio_backend, ask_each_then, connect, server
from tests.test_project_grants import LEVEL, MODE, URI, designer
from tests.test_write_batch import card_ids, entries, floors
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


@pytest.mark.parametrize("change", ["same", "new hash", "new row", "unknown key", "extra property"])
async def test_keep_at_146_seconds_uses_only_the_displayed_set(server, monkeypatch, change):
    """Mutations: cancel at 120s, match names alone, trust a partial answer or re-prompt on a hit."""
    host = server()
    seed(host, "tool_a", "tool_b")
    answer = Delayed({"keep": ["t1"] if change != "unknown key" else ["t1", "typo"]})
    if change == "extra property":
        answer.content["discard"] = ["t2"]
    loop = asyncio.get_running_loop()
    clock = loop.time
    offset = 0
    monkeypatch.setattr(loop, "time", lambda: clock() + offset)
    async with designer(host, ask_each_then(answer)) as client:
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
        elif change in ("unknown key", "extra property"):
            assert result["still_pending"] == ["tool_a", "tool_b"] and len(answer.prompts) == 1
            assert not result["kept"] and not result["discarded"] and stored(host) == {"tool_a", "tool_b"}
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
    async with designer(host, ask_each_then(answer)) as client:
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


@pytest.mark.parametrize("gone", ["dismissed", "expired", "evicted", "different card", "question pending"])
async def test_late_once_cannot_capture_an_identical_call_after_its_card_is_gone(server, model, monkeypatch,
                                                                                 conversations, gone):
    """Mutations: retain a dismissed slot, resume by invocation alone, or confirm the replacement card."""
    host = server(form_wait=.05)
    answer = Delayed({"decision": "once"})
    async with connect(host, answer) as client:
        held = await call(client, "call", **LEVEL)
        assert held["code"] == "approval_unanswered"
        sid = held["session_id"]
        await answer.deliver(client)
        if gone == "dismissed":
            assert (await call(client, "decline", session_id=sid))["text"] == "Card declined."
            assert (mcp_server.APPROVAL_KEY, sid) not in conversations[0].forms
        elif gone == "expired":
            host.h.find_session(sid).last_active = 0
        elif gone == "evicted":
            monkeypatch.setattr("revit_harness.session.MAX_SESSIONS", 1)
            await host.service.thread_start()
        elif gone == "different card":
            model.script("planner", tool_turn(("run", {**LEVEL, "task": "Replacement level"})))
            replacement = await call(client, "request", session_id=sid, message="Prepare the replacement level.")
            assert replacement["card"]["card_id"] != held["card"]["card_id"]
        else:
            model.script("planner", tool_turn(LEVEL_FORM))
            async with connect(host) as other:
                assert (await call(other, "request", session_id=sid, message="Which level?"))["state"] == "form"
        host.form_wait = 3
        answer.content = {"decision": "decline"}
        fresh = await call(client, "call", **LEVEL)
        assert fresh["session_id"] != sid and fresh["state"] == "card"
        assert fresh["confirm"]["reason"] == "declined" and len(answer.prompts) == 2 and not identities()
        if gone == "different card":
            assert (await call(client, "status", session_id=sid))["card"]["card_id"] == replacement["card"]["card_id"]


@pytest.mark.parametrize("gone", ["dismissed", "expired", "different card"])
async def test_retry_replans_after_the_previous_question_is_gone(server, model, conversations, gone):
    """Mutations: retain the question slot on dismissal, or return its old session after the question is gone."""
    host = server(form_wait=.05)
    answer = Delayed({"level_name": "2. L2"})
    message = {"message": "Build one wall"}
    model.script("planner", tool_turn(LEVEL_FORM))
    async with connect(host, answer) as client:
        held = await call(client, "request", **message)
        assert held["next"] == mcp_server.FORM_OPEN
        sid = held["session_id"]
        await answer.deliver(client)
        if gone == "expired":
            host.h.find_session(sid).last_active = 0
        else:
            model.script("planner", tool_turn(("run", {**LEVEL, "task": "One level"})))
            assert (await call(client, "answer", session_id=sid, answers=["1"]))["state"] == "card"
            if gone == "dismissed":
                assert (await call(client, "decline", session_id=sid))["text"] == "Card declined."
                assert (mcp_server.FORM_KEY, sid) not in conversations[0].forms
        model.script("planner", tool_turn(LEVEL_FORM))
        answer.content = {}
        host.form_wait = 3
        fresh = await call(client, "request", **message)
        assert fresh["state"] == "form" and fresh["session_id"] != sid
        assert fresh["form"]["ask_id"] != held["form"]["ask_id"] and len(answer.prompts) == 2


@pytest.mark.parametrize("decision, prompts", [("once", 2), ("decline", 1)])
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
    host = server(form_wait=.05)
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
    host = server(form_wait=.05)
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


async def test_reads_tools_and_status_pass_a_held_mode_form_while_writes_still_wait(server, compiling):
    """A read must neither queue behind setup nor let a later grant bypass the held form."""
    from tests.test_probe import TITLE

    host = server(form_wait=.05)
    answer = Delayed({MODE: mcp_server.ASK_EACH})
    async with designer(host, answer, uris=[URI]) as client:
        read = {"tool": "query_levels", "params": {}}
        start = await call(client, "call", **read)
        assert start["execution"]["success"] and start["mode_pending"] and "still open" in start["next"]
        assert (await call(client, "call", **LEVEL))["next"] == mcp_server.FORM_OPEN
        host.grants.add("*")
        host.form_wait = 10
        for tool, args, key in (("call", read, "execution"), ("tools", {"limit": 1}, "tools"),
                                ("status", {}, "revit_reachable"), ("code", TITLE, "rolled_back")):
            result = await asyncio.wait_for(call(client, tool, **args), 3)
            assert result[key] and result["mode_pending"] and result["mode_ticket"] == start["mode_ticket"]
            assert "mode_notice" not in result
        host.form_wait = .05
        assert (await call(client, "call", **LEVEL))["next"] == mcp_server.FORM_OPEN
        assert len(answer.prompts) == 1 and identities() == [None, "host:read-only", "host:read-only"]


async def test_status_timeout_returns_content_and_collects_the_late_mode_once(server):
    host = server(form_wait=.05)
    answer = Delayed({MODE: mcp_server.ALLOW_CONVERSATION})
    async with designer(host, answer, uris=[URI]) as client:
        status = await asyncio.wait_for(call(client, "status"), 3)
        assert status["revit_reachable"] and status["next"] == mcp_server.FORM_OPEN
        assert status["mode_pending"] is True and "mode_notice" not in status and status["grant_scope"] == "none"
        host.form_wait = 10
        again = await asyncio.wait_for(call(client, "status"), 3)
        assert again["mode_ticket"] == status["mode_ticket"] and again["mode_pending"]
        await answer.deliver(client)
        settled = await call(client, "status")
        assert "mode_pending" not in settled and "mode_notice" not in settled
        assert settled["grant_scope"] == "conversation" and len(answer.prompts) == 1


@pytest.mark.parametrize("opt_out", [False, True])
async def test_single_read_rechecks_eligibility_after_preflight(server, monkeypatch, opt_out):
    """Mutation: let a pack classified as a direct read turn into a write."""
    host = server(no_chat_approval=opt_out, form_wait=.05)
    # Simulate a pack which passed preflight before the installed definition changed.
    monkeypatch.setattr(host.service, "read_only_pack", lambda tool, params: True)
    answer = Delayed({})
    async with designer(host, answer) as client:
        refused = await call(client, "call", **LEVEL)
        assert refused["code"] == "invalid_args" and "no longer a direct built-in read" in refused["text"]
        assert len(answer.prompts) == int(not opt_out) and not identities()


async def test_selection_target_read_opens_the_mode_form_before_refusal(server):
    """Mutation: drop the selection-target clause and route an implicit geometry read past mode setup."""
    host = server(form_wait=.05)
    answer = Delayed({})
    tool = "get_element_geometry"
    assert host.service.read_only_pack(tool, {"element_id": 42})
    async with designer(host, answer) as client:
        held = await call(client, "call", tool=tool, params={})
        prompt, = answer.prompts
        assert MODE in prompt.requested_schema["properties"]
        assert held["code"] == "approval_mode_unanswered" and not identities()


async def test_revoke_while_retry_is_waiting_requires_a_new_mode_form(server, monkeypatch):
    """Mutation: compare grant state only before the resumed wait and then apply a stale conversation grant."""
    host = server(form_wait=.05)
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
    host = server(form_wait=3)
    answer = Delayed({})
    async with designer(host, answer, uris=[URI]) as client:
        waiting = asyncio.create_task(call(client, "call", **LEVEL))
        await asyncio.wait_for(answer.shown.wait(), 3)
        await client.session.send_roots_list_changed()
        refused = await asyncio.wait_for(waiting, 3)
        assert refused["code"] == "invalid_approval_reply" and refused["status"] == 409
        assert refused["next"] == "The form changed or expired. Retry the original call." and not identities()


async def test_concurrent_reviews_in_one_connection_take_turns(server, monkeypatch):
    """Mutation: remove review_lock and let both calls review the same displayed set concurrently."""
    host = server()
    entered = asyncio.Event()
    second = asyncio.Event()
    release = asyncio.Event()
    order = []
    dispatch = host.dispatch
    review_tools = host.review_tools

    async def track(ctx, args, kind):
        if entered.is_set():
            second.set()
        return await dispatch(ctx, args, kind)

    async def review(ctx, args):
        order.append("start")
        entered.set()
        await release.wait()
        result = await review_tools(ctx, args)
        order.append("end")
        return result

    monkeypatch.setattr(host, "dispatch", track)
    monkeypatch.setattr(host, "review_tools", review)
    async with connect(host) as client:
        first = asyncio.create_task(call(client, "review_tools"))
        await asyncio.wait_for(entered.wait(), 3)
        later = asyncio.create_task(call(client, "review_tools"))
        await asyncio.wait_for(second.wait(), 3)
        release.set()
        await asyncio.gather(first, later)
    assert order == ["start", "end", "start", "end"]


async def test_form_limit_preserves_a_received_answer_until_its_session_is_done(server, monkeypatch):
    """Mutations: evict a received live decision to make space, or retain the answer after dismissal elsewhere."""
    host = server(form_wait=.05)
    monkeypatch.setattr(mcp_server, "MAX_OPEN_PROMPTS", 1)
    answer = Delayed({"decision": "once"})
    async with connect(host, answer) as client, connect(host) as other:
        held = await call(client, "call", **LEVEL)
        await answer.deliver(client)
        args = {**LEVEL, "task": "Another level"}
        assert (await call(client, "call", **args))["code"] == "form_limit"
        assert len(answer.prompts) == 1 and not identities()
        assert (await call(other, "decline", session_id=held["session_id"]))["text"] == "Card declined."
        host.form_wait = 3
        answer.content = {"decision": "decline"}
        assert (await call(client, "call", **args))["confirm"]["reason"] == "declined"
        assert len(answer.prompts) == 2 and not identities()


def test_trusting_a_different_name_cannot_consume_the_pending_row(local):
    """Mutation: drop the pending row name check and process the displayed tool as an unselected discard."""
    registry = local.new_tools
    local.store.solidify(name="tool_a", code="return 1;", description="First")
    row = registry.add(name="tool_a", description="First", task="Task", code="return 1;")
    with pytest.raises(ValueError, match="Review row changed"):
        registry.trust(local.store, "tool_b", pending=row)
    assert registry.pending() == [row] and not registry.kept() and local.store.load("tool_a")
