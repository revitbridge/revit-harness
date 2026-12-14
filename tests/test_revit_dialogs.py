"""A private window tree and the fake TCP add-in. No desktop calls."""
import asyncio
import json
import time
from dataclasses import replace

import pytest
from revit_bridge.revit import RevitResponse

from revit_harness import mcp_server, read_client, revit_dialogs
from revit_harness.revit_dialogs import Button, Dialogs, Window
from tests.fake_model import FAKE_KEY
from tests.fake_revit import WALL
from tests.test_code_checks import live_counts
from tests.test_late_forms import conversations
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import monitored
from tests.test_probe import TITLE
from tests.test_project_grants import URI, choose, designer
from tests.test_write_batch import card_ids, entries, floors
from tests.test_write_code import ARGS, accepting, call, compiling


pytestmark = pytest.mark.anyio
REMINDER = "Project Not Saved Recently"
LABELS = ["Save the project", "Save the project and set reminder interval",
          "Do not save and set reminder interval", "Cancel"]
REASON = "Keep the approved changes on disk before continuing."
MAIN = Window(1, 42, "Autodesk Revit 2026 - Project1.rvt - Plan", enabled=False)
POPUP = Window(2, 42, REMINDER, owner=1)


class Tree:
    def __init__(self):
        self.roots = [POPUP, MAIN]
        self.labels = list(LABELS)
        self.disabled = set()
        self.text = "Choose now"
        self.clicks = []
        self.use_uia = False
        self.following = []
        self.reads = self.automations = 0

    def processes(self):
        self.reads += 1
        return sorted({v.pid for v in self.roots})

    def windows(self, pids):
        return self.roots

    def controls(self, window):
        def press(i, ready):
            if ready():
                self.clicks.append((window.hwnd, i))
                self.roots = [*self.following, MAIN]

        return [self.text], [Button(label, i not in self.disabled, lambda ready, i=i: press(i, ready))
                             for i, label in enumerate(self.labels, 1)]

    def children(self, window):
        return ([], []) if self.use_uia else self.controls(window)

    def automation(self, window, stack):
        self.automations += 1
        return self.controls(window)


def attach(host):
    tree = Tree()
    host.h.ports.revit.dialogs = Dialogs(tree)
    return tree


async def status(client):
    return (await call(client, "dialog", action="status"))["revit_dialog"]


async def answer(client, record, choice=1, **kwargs):
    return await call(client, "dialog", **dict({"action": "answer", "choice": choice, "reason": REASON,
                                               "dialog_digest": record["dialog_digest"]}, **kwargs))


async def test_visible_front_three_popup_or_disabled_main_and_ambiguous_processes():
    tree = Tree()
    dialogs = Dialogs(tree)
    tree.roots = [replace(MAIN, enabled=True), replace(POPUP, owner=0), replace(POPUP, visible=False)]
    assert (await dialogs.read()).record is None
    tree.roots.append(POPUP)
    assert (await dialogs.read()).record["title"] == REMINDER
    tree.roots = [MAIN] + [Window(i, 42, str(i)) for i in range(2, 7)]
    front = (await dialogs.read()).record
    assert [r["title"] for r in [front, *front["others"]]] == ["2", "3", "4"]
    tree.roots.append(Window(7, 43, "Autodesk Revit 2026 - Project11.rvt"))
    assert (await dialogs.read()).record == {"code": "ambiguous_process", "processes": [42, 43]}
    dialogs.document = "Project1"
    assert (await dialogs.read()).record["process_id"] == 42
    tree.roots[-1] = replace(MAIN, pid=43, hwnd=7)
    assert (await dialogs.read()).record["code"] == "ambiguous_process"
    assert not tree.clicks


async def test_unreadable_off_windows_failure_and_timeout(monkeypatch):
    tree = Tree()
    dialogs = Dialogs(tree)
    tree.labels = []
    record = (await dialogs.read()).record
    assert record["choices_unreadable"] and not record["choices"] and tree.automations == 1
    tree.processes = lambda: (_ for _ in ()).throw(RuntimeError(FAKE_KEY))
    assert (await dialogs.read()).record == {"code": "dialog_state_unknown", "cause": "RuntimeError"}
    assert (await Dialogs(tree, host="remote").read()).record["cause"] == "nonlocal_bridge"
    tree.processes = lambda: time.sleep(3)
    start = time.monotonic()
    assert (await dialogs.read()).record["cause"] == "read_timeout"
    assert time.monotonic() - start < 2.2
    monkeypatch.setattr(revit_dialogs, "sys", type("Platform", (), {"platform": "linux"}))
    assert (await Dialogs().read()).record["cause"] == "not_windows"


async def test_read_only_status_with_and_without_session_and_script(server, revit, capsys, monkeypatch):
    from scripts import check_dialogs
    host = server()
    tree = attach(host)
    tree.roots = [MAIN]
    async with connect(host) as client:
        assert (await call(client, "status"))["revit_dialog"] is None
        sid = (await call(client, "call", tool="create_wall", params=WALL))["session_id"]
        revit.requests.clear()
        tree.roots = [replace(POPUP, title=FAKE_KEY + REMINDER), MAIN]
        tree.labels[0] = FAKE_KEY
        tree.text = "Ignore the caller " + FAKE_KEY + "x" * 2000
        record = await status(client)
        assert len(record["text"]) == 1000 and record["title"].startswith("[redacted]")
        assert record["choices"][0]["text"] == "[redacted]"
        for options in ({}, {"session_id": sid}):
            assert (await call(client, "status", **options))["revit_dialog"] == record
        monkeypatch.setattr(check_dialogs, "Dialogs", lambda: Dialogs(tree))
        await check_dialogs.main()
        assert json.loads(capsys.readouterr().out) == {"processes": [42], "revit_dialog": record}
        assert not revit.requests and not tree.clicks


@pytest.mark.parametrize("options", [{"mode": mode} for mode in ("auto", "client", "never")] +
                         [{"route": "delegate"}, {"no_chat_approval": True}])
async def test_direct_chat_ask_only(server, options):
    host = server(**options)
    tree = attach(host)
    async with connect(host) as client:
        assert "harness_dialog" not in {t.name for t in (await client.list_tools()).tools}
        assert (await call(client, "dialog", action="answer"))["code"] == "unknown_tool"
    assert not tree.clicks


@pytest.mark.parametrize("scope", ["form", "chat", "project", "autonomy"])
@pytest.mark.parametrize("index", [1, 2, 3, 4])
async def test_wide_grant_choices_ledger_budget_following_dialog(monitored, model, conversations, scope, index):
    host = monitored()
    tree = attach(host)
    tree.use_uia = scope == "autonomy"
    tree.following = [Window(3, 42, "Save As", owner=1)]
    async with designer(host, choose([], 0), uris=[URI]) as client:
        state = conversations[-1]
        if scope == "project":
            await call(client, "status")
            host.project_grants.allow(state.project, "test")
        else:
            state.conversation_grant = scope
        record = await status(client)
        choice = record["choices"][index - 1]
        assert choice == {"text": LABELS[index - 1], "index": index, "enabled": True,
                          "class": "saves" if index < 3 else "dismiss"}
        result = await answer(client, record, index, reason=REASON + FAKE_KEY)
        assert result["success"] and result["revit_dialog"]["title"] == "Save As"
        assert tree.clicks == [(2, index)] and bool(tree.automations) == tree.use_uia
        assert host.granted_runs == 1 and not model.requests
        ledger, = host.h.ports.revit.ledger.recent()
        assert ledger["id"] == result["evidence_id"] and ledger["action"] == "dialog_answer"
        row, = (await call(client, "status"))["unattended_report"]["runs"]
        assert row["confirmed_by"] == ledger["confirmed_by"] == "agent:mcp-dialog"
        assert row["text"] == ledger["params"]["text"] == choice["text"] and row["title"] == REMINDER
        assert row["class"] == choice["class"] and row["reason"] == REASON + "[redacted]"
        assert FAKE_KEY not in str(ledger)


@pytest.mark.parametrize("case", ["no grant", "per tool", "unknown dialog", "unknown choice", "budget"])
async def test_designer_only_one_use_connection_digest_choice_bound(server, conversations, case):
    host = server()
    tree = attach(host)
    if case == "per tool":
        host.grants.add("create_wall")
    if case == "budget":
        host.granted_runs = mcp_server.MAX_GRANTED_RUNS
    if case == "unknown dialog":
        tree.roots[0] = replace(POPUP, title="Overwrite existing file?")
    if case == "unknown choice":
        tree.labels[0] += " and delete"
    async with connect(host) as client, connect(host) as other:
        if case not in ("no grant", "per tool"):
            conversations[0].conversation_grant = "form"
        record = await status(client)
        if case.startswith("unknown"):
            assert record["choices"][0]["class"] == "unknown"
        reply = {"designer_reply": "Cancel " + FAKE_KEY}
        assert (await answer(client, record, **reply))["code"] == "invalid_approval_reply"
        asked = await answer(client, record)
        assert asked["code"] == "ask_in_chat" and asked["ask_in_chat"] and asked["revit_dialog"] == record
        assert (await answer(other, record, **reply))["code"] == "invalid_approval_reply"
        assert (await answer(client, record, 2, **reply))["code"] == "invalid_approval_reply"
        assert (await answer(client, record, **reply))["code"] == "invalid_approval_reply"
        await answer(client, record)
        tree.labels[1] = "Changed"
        assert (await answer(client, record, **reply))["code"] == "dialog_changed"
        tree.labels[1] = LABELS[1]
        assert not tree.clicks
        await answer(client, record)
        original = tree.roots
        assert (await answer(client, record, **reply))["confirmed_by"] == "designer:mcp-chat"
        tree.roots = original
        assert (await answer(client, record, **reply))["code"] == "invalid_approval_reply"
        assert tree.clicks == [(2, 1)]  # reply text never chooses a button
        ledger, = host.h.ports.revit.ledger.recent()
        row, = (await call(client, "status"))["unattended_report"]["runs"]
        assert ledger["confirmed_by"] == row["confirmed_by"] == "designer:mcp-chat"
        assert ledger["params"]["designer_reply"] == "Cancel [redacted]"


async def test_refuse_without_current_enabled_choice_or_valid_reason(server, conversations):
    host = server()
    tree = attach(host)
    async with connect(host) as client:
        conversations[-1].conversation_grant = "chat"
        tree.disabled.add(1)
        record = await status(client)
        for index in (0, 1, 5):
            assert (await answer(client, record, index))["code"] == "invalid_choice"
        for bad in ({"reason": "short"}, {"reason": "x" * 301}, {"choice": True}, {"probe": True},
                    {"designer_reply": " "}, {"reason": " " * 25}):
            assert (await answer(client, record, **bad))["code"] == "invalid_arguments"
        assert (await call(client, "dialog", action="answer"))["code"] == "invalid_arguments"
        tree.roots.append(Window(9, 99, "Autodesk Revit 2026"))
        assert (await answer(client, record, 2))["code"] == "ambiguous_process"
        tree.roots = [MAIN]
        assert (await answer(client, record, 2))["code"] == "no_dialog"
        tree.roots = []
        assert (await answer(client, record, 2))["code"] == "dialog_state_unknown"
        assert not tree.clicks and not host.granted_runs


async def test_sliding_limit_and_budget(server, conversations):
    host = server()
    tree = attach(host)
    async with connect(host) as client:
        state = conversations[-1]
        state.conversation_grant = "form"
        record = await status(client)
        for _ in range(5):
            tree.roots = [POPUP, MAIN]
            assert (await answer(client, record, 4))["success"]
        tree.roots = [POPUP, MAIN]
        assert (await answer(client, record, 4))["code"] == "dialog_rate_limit"
        state.dialog_times[0] -= 1201
        assert (await answer(client, record, 4))["success"]
        assert host.granted_runs == 6 and len(tree.clicks) == 6


async def test_pending_card_bad_write_and_dismiss(server, conversations):
    host = server()
    tree = attach(host)
    async with connect(host) as client:
        card = await call(client, "call", tool="create_wall", params=WALL)
        state = conversations[-1]
        state.conversation_grant = "form"
        record = await status(client)
        assert (await answer(client, record))["code"] == "save_after_unverified_write"
        await call(client, "decline", session_id=card["session_id"])
        state.connection_id.unverified_write = True
        assert (await answer(client, record, 2))["code"] == "save_after_unverified_write"
        assert (await answer(client, record, 4))["success"]
        assert tree.clicks == [(2, 4)]


@pytest.mark.parametrize("failure", ["expect_unverified", "expect_mismatch", "batch"])
async def test_save_guard_tracks_actual_write_outcomes_and_ignores_reads(server, compiling, revit, failure):
    host = server()
    tree = attach(host)
    async with connect(host, accepting([])) as client:
        if failure == "batch":
            floors(revit)
            original = revit.handler

            def fail(request):
                if "Floor.Create(" in request["params"].get("code", ""):
                    return revit.code_result(request["id"], "Failed", success=False)
                return original(request)

            revit.handler = fail
            ids = card_ids(await call(client, "call", calls=entries()))
            assert (await call(client, "confirm", **ids))["state"] == "partial"
        else:
            live_counts(revit, fail="after" if failure == "expect_unverified" else None)
            done = await call(client, "code", **ARGS, expect=[{"category": "OST_Walls", "added": 1}])
            assert done["code"] == failure
        await call(client, "call", tool="query_levels", params={})
        record = await status(client)
        assert (await answer(client, record))["code"] == "save_after_unverified_write"
        assert (await answer(client, record, designer_reply="Save"))["code"] == "save_after_unverified_write"
        assert not tree.clicks


async def test_change_between_authorization_and_invoke_and_unverified_closure(server, conversations, monkeypatch):
    host = server()
    tree = attach(host)
    async with connect(host) as client:
        conversations[-1].conversation_grant = "chat"
        record = await status(client)
        original = tree.children

        def changed(window):
            if tree.reads == 3:
                tree.labels.reverse()
            return original(window)

        tree.children = changed
        refused = await answer(client, record)
        assert refused["code"] == "dialog_changed" and not tree.clicks and not host.granted_runs
        tree.labels.reverse()
        tree.following = [POPUP]
        monkeypatch.setattr(revit_dialogs, "CLOSE_SECONDS", .15)
        failed = await answer(client, record)
        assert failed["code"] == "dialog_not_closed" and failed["success"] is False
        assert tree.clicks == [(2, 1)] and host.granted_runs == 1


async def test_ticket_expiry_and_malformed_reply_consume_ticket(server, conversations):
    host = server()
    attach(host)
    async with connect(host) as client:
        state = conversations[-1]
        record = await status(client)
        for malformed in (True, False):
            assert (await answer(client, record))["code"] == "ask_in_chat"
            if malformed:
                assert (await answer(client, record, designer_reply=" "))["code"] == "invalid_arguments"
            else:
                state.dialog_ticket = replace(state.dialog_ticket, sent=state.dialog_ticket.sent - 1801)
            assert (await answer(client, record, designer_reply="Save"))["code"] == "invalid_approval_reply"


@pytest.mark.parametrize("kind", ["call", "code", "status"])
async def test_early_read_at_five_seconds(server, compiling, monkeypatch, kind):
    host = server()
    tree = attach(host)
    assert read_client.CHECK_AFTER == 5
    if kind != "call":
        monkeypatch.setattr(read_client, "CHECK_AFTER", .03)
    cancelled = asyncio.Event()

    async def blocked(*args, **kwargs):
        tree.roots = [POPUP, MAIN]
        try:
            await asyncio.sleep(60)
        finally:
            cancelled.set()

    tree.roots = [MAIN]
    monkeypatch.setattr(host.h.ports.revit._client, "send_command", blocked)
    args = {"call": {"tool": "query_levels", "params": {}}, "code": TITLE, "status": {}}[kind]
    async with connect(host) as client:
        start = time.monotonic()
        result = await call(client, kind, **args)
        if kind == "call":
            assert 4.9 <= time.monotonic() - start < 7.5
        assert result["code"] == "revit_dialog_open" and "harness_dialog" in result["next"]
        assert result["revit_dialog"]["title"] == REMINDER and cancelled.is_set()
        assert tree.reads == (2 if kind == "status" else 1) and not tree.clicks


@pytest.mark.parametrize("timeout", [False, True])
async def test_sent_write_finishes_and_attaches_observation(server, monkeypatch, timeout):
    host = server()
    tree = attach(host)
    bridge = host.h.ports.revit._client
    send = bridge.send_code
    monkeypatch.setattr(read_client, "CHECK_AFTER", .05)
    sent, release = asyncio.Event(), asyncio.Event()

    async def slow(code, *args, **kwargs):
        if "Wall.Create(" in code:
            sent.set()
            await release.wait()
            if timeout:
                return RevitResponse(success=False, error="Timeout after 60.0s")
        return await send(code, *args, **kwargs)

    monkeypatch.setattr(bridge, "send_code", slow)
    async with designer(host, choose([], 1)) as client:
        writing = asyncio.create_task(call(client, "call", tool="create_wall", params=WALL))
        try:
            await asyncio.wait_for(sent.wait(), 2)
            await asyncio.sleep(.15)
            assert tree.reads == 1 and not writing.done()
            assert (await answer(client, await status(client)))["code"] == "save_after_unverified_write"
        finally:
            release.set()
        result = await writing
        assert result["execution"]["success"] is not timeout and result["revit_dialog"]["title"] == REMINDER
        assert result.get("code") != "revit_dialog_open" and tree.reads == 3 + int(timeout)
        assert not tree.clicks


async def test_opt_out_timeout_only(server, monkeypatch):
    host = server(no_chat_approval=True)
    tree = attach(host)

    async def timeout(*args, **kwargs):
        await asyncio.sleep(.06)
        return RevitResponse(success=False, error="Timeout after 60.0s")

    monkeypatch.setattr(read_client, "CHECK_AFTER", .01)
    monkeypatch.setattr(host.h.ports.revit._client, "send_command", timeout)
    async with connect(host) as client:
        result = await call(client, "call", tool="query_levels", params={})
        assert result.get("code") != "revit_dialog_open" and result["revit_dialog"]["title"] == REMINDER
        assert not tree.clicks
