"""A private window tree and the fake TCP add-in. No desktop calls."""
import asyncio
import json
import threading
import time
from dataclasses import replace

import pytest
from mcp import types
from revit_bridge.revit import RevitResponse

from revit_harness import mcp_server, read_client, revit_dialogs
from revit_harness.revit_dialogs import Button, Dialogs, Win32, Window
from tests.fake_model import FAKE_KEY
from tests.fake_revit import WALL
from tests.test_autonomy import AUTO, POLICY, unattended
from tests.test_clients import GRID_CALL
from tests.test_code_checks import live_counts
from tests.test_late_forms import conversations
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, monitored, reply
from tests.test_probe import TITLE
from tests.test_project_grants import URI, choose, designer
from tests.test_write_batch import card_ids, entries, floors
from tests.test_write_code import ARGS, accepting, call, compiling


pytestmark = pytest.mark.anyio
REMINDER = "Project Not Saved Recently"
LABELS = ["Save the project", "Save the project and set reminder interval",
          "Do not save and set reminder interval", "Cancel"]
ZH_TITLE = "最近没有保存项目"
ZH_LABELS = ["保存项目", "保存项目并设置提醒间隔", "不保存文件且设置提醒间隔", "取消"]
CANCELLATIONS = ["CANCEL", "cLoSe", "取消", "关闭"]
UNKNOWN = ["OK", "Yes", "No", "确定", "是", "否", "Retry", "Ignore", "Cancel all", "Close and save", "X"]
REASON = "Keep the approved changes on disk before continuing."
MAIN = Window(1, 42, "Autodesk Revit 2026 - Project1.rvt - Plan", enabled=False)
POPUP = Window(2, 42, REMINDER, owner=1)


class Tree:
    def __init__(self):
        self.roots = [POPUP, MAIN]
        self.popup_handle = POPUP.hwnd
        self.labels = list(LABELS)
        self.disabled = set()
        self.text = "Choose now"
        self.clicks = []
        self.activated = []
        self.keys = []
        self.front = POPUP.hwnd
        self.on_close = lambda: None
        self.use_uia = False
        self.following = []
        self.reads = self.automations = 0

    def processes(self):
        self.reads += 1
        return sorted({v.pid for v in self.roots})

    def windows(self, pids):
        return self.roots

    def popup(self, main):
        assert not main.enabled
        return self.popup_handle

    def activate(self, main):
        self.activated.append(main.hwnd)
        return True

    def foreground(self):
        return self.front

    def pid(self, hwnd):
        return next(v.pid for v in self.roots if v.hwnd == hwnd)

    def escape(self, hwnd):
        self.keys.append((hwnd, "escape"))
        self.close()

    def close(self):
        self.roots = [*self.following, replace(MAIN, enabled=not self.following)]
        if self.following:
            self.popup_handle = self.following[0].hwnd
        self.on_close()

    def controls(self, window):
        def press(i):
            self.clicks.append((window.hwnd, i))
            self.close()

        return [self.text], [Button(label, i not in self.disabled, lambda dispatch, i=i: dispatch(lambda: press(i)))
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


async def start_autonomy(client, model, policy=POLICY):
    mode = await unattended(client, policy)
    model.turns.append(reply(**APPROVE))
    card = await call(client, "call", **GRID_CALL)
    done = await call(client, "confirm", **card_ids(card), **AUTO)
    assert done["autonomous"] and done["execution"]["success"]
    return mode


@pytest.mark.parametrize("use_uia", [False, True])
async def test_reminder_first_line_exact_labels_and_window_close(use_uia):
    tree = Tree()
    tree.use_uia = use_uia
    tree.roots[0] = replace(POPUP, title="  " + ZH_TITLE + "\u3002 ")
    tree.labels = ["  " + label + "\uff1a  \r\nMore details" for label in ZH_LABELS]
    tree.labels += ["Close", "Save", ZH_LABELS[0] + " extra"]
    dialogs = Dialogs(tree)
    choices = (await dialogs.read()).record["choices"]
    assert [c["class"] for c in choices] == ["saves", "saves", "dismiss", "dismiss", "cancel", "unknown", "unknown"]
    assert [c["text"] for c in choices] == tree.labels
    tree.roots[0] = replace(POPUP, title=REMINDER + "...")
    tree.labels = ["  " + label + "!\nDescription" for label in LABELS]
    assert [c["class"] for c in (await dialogs.read()).record["choices"]] == ["saves"] * 2 + ["dismiss"] * 2
    tree.roots[0] = replace(POPUP, title="Extra " + ZH_TITLE)
    tree.labels = [label + "\nContinue?" for label in CANCELLATIONS] + UNKNOWN + ZH_LABELS[:3]
    tree.labels += ["Clo\u017fe", "Cancel!", " Close", "Cancel\r", "Close\u2028Save"]
    tree.close_control = lambda window: Button("X", True, lambda ready: None, window_close=True)
    choices = (await dialogs.read()).record["choices"]
    assert [c["class"] for c in choices] == ["unknown"] * len(tree.labels)
    tree.labels = CANCELLATIONS
    assert [c["class"] for c in (await dialogs.read()).record["choices"]] == ["cancel"] * 5
    tree.roots[0] = POPUP
    tree.labels = LABELS[2:3]
    assert [c["class"] for c in (await dialogs.read()).record["choices"]] == ["dismiss", "cancel"]


@pytest.mark.parametrize("scope", [None, "chat", "project", "autonomy"])
async def test_cancel_unknown_dialog_warns_and_records_without_guessing(monitored, model, conversations, scope):
    host = monitored()
    prompts = []
    handler = None if scope == "autonomy" else accepting(prompts, {"decision": "decline"})
    async with designer(host, handler, uris=[URI]) as client:
        state = conversations[-1]
        if scope == "autonomy":
            await start_autonomy(client, model)
        elif scope == "project":
            await call(client, "status")
            host.project_grants.allow(state.project, "test")
        else:
            state.conversation_grant = scope
        tree = attach(host)
        tree.roots[0] = replace(POPUP, title="Resolve conflicts")
        tree.text = "A duplicate type was found."
        tree.labels = ["OK", "确定", "Cancel", "Close"]
        tree.disabled.add(4)
        record = await status(client)
        for index in (1, 2):
            response = await answer(client, record, index)
            if scope == "autonomy":
                assert response["code"] == response["stop_code"] == "dialog_needs_person"
                assert "ask_in_chat" not in str(response)
                assert response["permitted_choices"] == [record["choices"][2]]
                assert "Cancel" in response["next"] and "Close" not in response["next"]
                assert "Do not wait or poll" in response["next"] and state.dialog_ticket is None
            else:
                assert response["code"] == "declined" and "ask_in_chat" not in response
                schema = prompts[-1].requested_schema
                assert schema["required"] == list(schema["properties"]) == ["decision"]
                assert [o["const"] for o in schema["properties"]["decision"]["oneOf"]] == ["decline", "1", "2", "3"]
                assert state.dialog_ticket is None
            assert not tree.clicks
        result = await answer(client, record, 3)
        if not scope:
            assert result["code"] == "declined" and not tree.clicks
            return
        assert result["success"] and not result["save_chosen"] and result["unverified_writes"] == 0
        assert all(s in result["text"] for s in ("not recognised", record["title"], tree.text, "abandoned"))
        assert "Check" in result["next"] and "state" in result["next"] and tree.clicks == [(2, 3)]
        ledger = host.h.ports.revit.ledger.recent()[0]
        row = (await call(client, "status"))["unattended_report"]["runs"][-1]
        assert row["class"] == ledger["params"]["class"] == "cancel"
        assert row["dialog_text"] == tree.text and not row["save_chosen"] and row["unverified_writes"] == 0


@pytest.mark.parametrize("case", ["ambiguous", "unreadable", "limit", "budget", "unknown", "unverified", "pending"])
async def test_autonomy_stops_without_a_person_even_on_limits(monitored, model, conversations, case):
    host = monitored()
    async with connect(host) as client:
        state = conversations[-1]
        if case == "pending":
            await call(client, "call", tool="create_wall", params=WALL)
        await start_autonomy(client, model)
        tree = attach(host)
        tree.roots[0] = replace(POPUP, title=ZH_TITLE)
        tree.labels = ZH_LABELS.copy()
        record = await status(client)
        if case == "ambiguous":
            tree.roots.append(replace(MAIN, pid=57, hwnd=8))
        if case == "unreadable":
            tree.labels = []
        if case == "limit":
            state.dialog_times.extend([host.h.ports.clock.monotonic()] * 5)
        if case == "budget":
            host.granted_runs = mcp_server.MAX_GRANTED_RUNS
        if case == "unknown":
            tree.labels = UNKNOWN
        if case == "unverified":
            state.connection_id.unverified("a_tool", "expect_mismatch")
        current = await call(client, "dialog", action="status")
        record = current["revit_dialog"] if case != "ambiguous" else record
        rejected = await answer(client, record)
        assert rejected["revit_dialog"] == current["revit_dialog"]
        assert rejected["code"] == "dialog_needs_person" and "ask_in_chat" not in rejected
        assert "stop the task" in rejected["next"] and "unfinished work" in rejected["next"]
        assert "Do not wait or poll" in rejected["next"] and not rejected["save_chosen"]
        assert not tree.clicks and state.dialog_ticket is None
        if case in ("unverified", "pending", "budget"):
            assert rejected["permitted_choices"] == record["choices"][2:]
            assert all(name in rejected["next"] for name in ZH_LABELS[2:])
            forged = await answer(client, record, designer_reply="Save")
            assert forged["code"] == "policy_connection" and "harness_dialog" in forged["next"] and not tree.clicks
            dismissed = await answer(client, record, 3)
            assert dismissed["success"] and not dismissed["save_chosen"]
            assert dismissed["unverified_writes"] == int(case == "unverified")
        else:
            if case in ("unreadable", "unknown"):
                assert "escape" in current["next"] and "escape" in rejected["next"]
            else:
                assert current["code"] == "dialog_needs_person"
            assert rejected["permitted_choices"] == []


async def test_only_the_system_popup_of_a_disabled_main_can_be_answered():
    tree = Tree()
    dialogs = Dialogs(tree)
    tree.roots = [replace(MAIN, enabled=True), replace(POPUP, owner=0), replace(POPUP, visible=False)]
    assert (await dialogs.read()).record is None
    tree.roots.append(POPUP)
    assert (await dialogs.read()).record is None
    tree.roots = [Window(3, 42, "Dynamo", owner=1, enabled=False), MAIN, Window(4, 42, "Palette"), POPUP]
    scan = await dialogs.read()
    assert scan.record["title"] == REMINDER and "others" not in scan.record
    tree.roots[0] = replace(tree.roots[0], enabled=True)
    for tree.popup_handle in (3, POPUP.hwnd):
        assert (await dialogs.read()).record["code"] == "dialog_state_unknown"
        after, closed = await dialogs.press(scan, 1, (), lambda: True)
        assert after.record["code"] == "dialog_state_unknown" and not after.attempted and not closed
    tree.roots[0] = replace(tree.roots[0], visible=False)
    assert (await dialogs.read()).target == scan.target
    tree.popup_handle = None
    assert (await dialogs.read()).record["code"] == "dialog_state_unknown"
    after, closed = await dialogs.press(scan, 1, (), lambda: True)
    assert not closed and not after.attempted and not tree.clicks
    tree.popup_handle = POPUP.hwnd
    tree.roots[1] = replace(MAIN, enabled=True)
    after, closed = await dialogs.press(scan, 1, (), lambda: True)
    assert not closed and not after.attempted and not tree.clicks
    tree.roots[1] = MAIN
    tree.roots.append(Window(7, 43, "Autodesk Revit 2026 - Project11.rvt"))
    assert (await dialogs.read()).record == {"code": "ambiguous_process", "processes": [42, 43]}
    dialogs.document = "Project1"
    assert (await dialogs.read()).record["process_id"] == 42
    tree.roots[-1] = replace(MAIN, pid=43, hwnd=7)
    assert (await dialogs.read()).record["code"] == "ambiguous_process"
    assert not tree.clicks


def test_popup_rechecks_other_owners_with_fake_handles():
    class Handles:
        def _handles(self):
            return [1, 2, 3]

        def owner(self, hwnd, relation):
            return 2 if relation == 6 else 1 if hwnd in (2, 3) else 0

        def active_popup(self, hwnd):
            return 2

        def enabled(self, hwnd):
            return hwnd != 1

        def visible(self, hwnd):
            return True

    handles = Handles()
    assert Win32.popup(handles, MAIN) is None
    handles.visible = lambda hwnd: hwnd != 3
    assert Win32.popup(handles, MAIN) == 2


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
    tree.roots = [replace(MAIN, enabled=True)]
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
    async with designer(host, None if scope == "autonomy" else choose([], 0), uris=[URI]) as client:
        state = conversations[-1]
        if scope == "autonomy":
            await start_autonomy(client, model)
        elif scope == "project":
            await call(client, "status")
            host.project_grants.allow(state.project, "test")
        else:
            state.conversation_grant = scope
        tree = attach(host)
        tree.use_uia = scope == "autonomy"
        tree.following = [Window(3, 42, "Save As", owner=1)]
        record = await status(client)
        choice = record["choices"][index - 1]
        assert choice == {"text": LABELS[index - 1], "index": index, "enabled": True,
                          "class": "saves" if index < 3 else "dismiss"}
        result = await answer(client, record, index, reason=REASON + FAKE_KEY)
        assert result["success"] and result["revit_dialog"]["title"] == "Save As"
        assert tree.clicks == [(2, index)] and bool(tree.automations) == tree.use_uia
        assert host.granted_runs == 1 and len(model.requests) == int(scope == "autonomy")
        ledger = host.h.ports.revit.ledger.recent()[0]
        assert ledger["id"] == result["evidence_id"] and ledger["action"] == "dialog_answer"
        row = (await call(client, "status"))["unattended_report"]["runs"][-1]
        assert row["confirmed_by"] == ledger["confirmed_by"] == "agent:mcp-dialog"
        assert row["text"] == ledger["params"]["text"] == choice["text"] and row["title"] == REMINDER
        assert row["class"] == choice["class"] and row["reason"] == REASON + "[redacted]"
        assert row["save_chosen"] is result["save_chosen"] is ledger["params"]["save_chosen"] is False
        assert all("saved" not in item for item in (row, result, ledger["params"]))
        assert row["unverified_writes"] == result["unverified_writes"] == 0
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


@pytest.mark.parametrize("policy", [POLICY, None])
async def test_personal_dialog_reply_requires_ask_and_cannot_repeat_policy(monitored, policy):
    host = monitored()
    async with connect(host) as client:
        mode = await unattended(client, policy)
        tree = attach(host)
        record = await status(client)
        denied = await answer(client, record, designer_reply="Save")
        if policy:
            assert denied["code"] == "policy_connection" and not tree.clicks and not host.h.ports.revit.ledger.recent()
            assert (await answer(client, record, designer_reply=POLICY + " Save"))["code"] == "policy_connection"
            return
        assert denied["code"] == "mode_required" and "harness_dialog" in denied["next"]
        assert denied["mode_ticket"] == mode["mode_ticket"] and not tree.clicks
        await call(client, "mode", mode="ask", mode_ticket=mode["mode_ticket"], designer_reply="Ask me")
        assert (await answer(client, record))["ask_in_chat"]
        assert (await answer(client, record, designer_reply="Save"))["confirmed_by"] == "designer:mcp-chat"
        assert tree.clicks == [(2, 1)]


@pytest.mark.parametrize("personal", [True, False])
async def test_dialog_dispatch_precedes_queued_mode_change(monitored, model, monkeypatch, personal):
    host = monitored()
    async with connect(host) as client:
        if personal:
            mode = await call(client, "mode", mode="ask", mode_ticket=(await call(client, "status"))["mode_ticket"],
                              designer_reply="Ask me")
        else:
            mode = await start_autonomy(client, model, None)
        tree = attach(host)
        record = await status(client)
        if personal:
            assert (await answer(client, record, 3))["ask_in_chat"]
        dialogs = host.h.ports.revit.dialogs
        press = dialogs.press
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(*args):
            entered.set()
            await release.wait()
            return await press(*args)

        monkeypatch.setattr(dialogs, "press", delayed)
        task = asyncio.create_task(answer(client, record, 3, **({"designer_reply": "Dismiss"} if personal else {})))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            choice = "unattended" if personal else "ask"
            changing = asyncio.create_task(call(client, "mode", mode=choice, mode_ticket=mode["mode_ticket"],
                                                designer_reply=choice))
            assert (await call(client, "status"))["mode"] == mode["mode"]
            assert not changing.done()
        finally:
            release.set()
        assert (await task)["success"] and tree.clicks == [(2, 3)]
        assert (await changing)["mode"] == choice
        assert len(host.h.ports.revit.ledger.recent()) == 1 + int(not personal)


async def test_digest_binds_bounded_text_and_rechecks_before_press(server, conversations):
    host = server()
    tree = attach(host)
    async with connect(host) as client:
        conversations[-1].conversation_grant = "chat"
        tree.text = "A" * 1000
        original = await status(client)
        tree.text += "B"
        assert (await status(client))["dialog_digest"] == original["dialog_digest"]
        tree.text = "Choose another project"
        assert (await answer(client, original))["code"] == "dialog_changed"
        assert not tree.clicks and not host.granted_runs


@pytest.mark.parametrize("choice", ["cancel", "dismiss", "unknown", "follow", "save"])
async def test_only_personal_save_without_followup_clears_history(server, conversations, choice):
    host = server()
    tree = attach(host)
    if choice == "cancel":
        tree.roots[0] = replace(POPUP, title="Unrecognised")
    if choice == "unknown":
        tree.labels[0] = "Continue"
    if choice == "follow":
        tree.following = [Window(3, 42, "Save As", owner=1)]
    index = {"cancel": 4, "dismiss": 3}.get(choice, 1)
    async with connect(host) as client:
        conversations[-1].connection_id.unverified("example", "execution_failed")
        record = await status(client)
        assert (await answer(client, record, index))["ask_in_chat"]
        done = await answer(client, record, index, designer_reply=tree.labels[index - 1])
        assert done["success"] and done["confirmed_by"] == "designer:mcp-chat"
        assert done["save_chosen"] is (choice == "save")
        assert done["unverified_writes"] == int(choice != "save")


@pytest.mark.parametrize("window_available", [True, False])
@pytest.mark.parametrize("capable", [True, False])
async def test_chat_only_when_unavailable_or_unseen_and_no_window(server, monkeypatch, capable, window_available):
    host = server()
    tree = attach(host)
    monkeypatch.setattr(mcp_server.window, "available", lambda: window_available)
    monkeypatch.setattr(mcp_server, "UNSHOWN_SECONDS", 2.)
    prompts = []

    async def unseen(ctx, params):
        prompts.append(params)
        return types.ElicitResult(action="cancel")

    async with connect(host, unseen if capable else None) as client:
        record = await status(client)
        denied = await answer(client, record)
        assert bool(prompts) == capable and not tree.clicks
        if window_available:
            assert "ask_in_chat" not in denied and denied["next"] == mcp_server.DIALOG_MANUAL
            assert (await answer(client, record, designer_reply="Save"))["code"] == "invalid_approval_reply"
        else:
            assert denied["code"] == "ask_in_chat"
            assert (await answer(client, record, designer_reply="Save"))["success"]


async def test_ticket_dialog_form_can_choose_a_different_button_once(server, conversations):
    host = server()
    tree = attach(host)
    async with designer(host, accepting([]), protocol="2026-07-28") as client:
        record = await status(client)
        state = conversations[-1]
        state.connection_id.unverified("example", "execution_failed")
        args = dict(action="answer", choice=1, dialog_digest=record["dialog_digest"], reason=REASON)

        async def request(ticket=None):
            replies = {mcp_server.DIALOG_KEY: types.ElicitResult(action="accept", content={"decision": "3"})}
            return await client.session.call_tool("harness_dialog", args, allow_input_required=True,
                                                  request_state=ticket, input_responses=replies if ticket else None)

        first = await request()
        assert isinstance(first, types.InputRequiredResult) and state.dialog_ticket is None
        assert not tree.clicks and not host.granted_runs
        state.connection_id.unverified("later", "execution_failed")
        assert (await request(first.request_state)).structured_content["code"] == "invalid_approval_reply"
        fresh = await request()
        result = (await request(fresh.request_state)).structured_content
        assert result["confirmed_by"] == "designer:mcp" and result["unverified_writes"] == 2
        assert tree.clicks == [(2, 3)] and not result["save_chosen"]
        tree.roots = [POPUP, MAIN]
        assert (await request(fresh.request_state)).structured_content["code"] == "invalid_approval_reply"
        assert len(tree.clicks) == 1 and not host.granted_runs


@pytest.mark.parametrize("cause", ["read_timeout", "reader_busy", "no_revit_process", "not_windows",
                                   "nonlocal_bridge", "dialog_busy"])
async def test_autonomy_unknown_state_is_retryable(monitored, model, conversations, cause):
    host = monitored()
    async with connect(host) as client:
        await start_autonomy(client, model)
        tree = attach(host)
        record = await status(client)
        if cause == "dialog_busy":
            first, second = await asyncio.gather(answer(client, record, 3), answer(client, record, 3))
            assert first["success"] and second["code"] == "dialog_needs_person"
            assert len(tree.clicks) == 1
            return
        async def unknown(*args):
            return revit_dialogs.unknown(cause)

        host.h.ports.revit.dialogs.read = unknown
        results = [await call(client, "dialog", action="status"), await answer(client, record)]
        for result in results:
            assert result["code"] == "dialog_state_unknown" and result["cause"] == cause
            if result is results[0]:
                assert "retry the call once, then continue or report" in result["next"].lower()
            else:
                assert "Stop and report" in result["next"]
            assert "stop_code" not in result and "ask_in_chat" not in result
        assert not tree.clicks


@pytest.mark.parametrize("source", ["status", "dialog", "answer"])
async def test_fresh_inspection_replaces_block_and_preserves_card_ticket(server, conversations, source):
    host = server()
    tree = attach(host)
    async with connect(host) as client:
        card = await call(client, "call", tool="create_wall", params=WALL)
        state = conversations[-1]
        cache = state.observations
        first = await status(client)
        cache.record, cache.observed = first, host.h.ports.clock.monotonic()
        ids = card_ids(card)
        ticket = state.chat_tickets[ids["session_id"]]
        blocked = await call(client, "confirm", **ids, designer_reply="Yes")
        assert blocked["code"] == "revit_dialog_open" and ticket is state.chat_tickets[ids["session_id"]]

        async def inspect():
            if source == "status":
                return (await call(client, "status"))["revit_dialog"]
            if source == "dialog":
                return await status(client)
            return (await answer(client, first))["revit_dialog"]

        tree.text = "Another request"
        second = await inspect()
        assert second != first and cache.record == second
        tree.roots = [replace(MAIN, enabled=True)]
        assert await inspect() is None and cache.record is None
        assert (await call(client, "confirm", **ids, designer_reply="Yes"))["chat_approved"]
        assert not tree.clicks


async def test_timed_out_provider_after_dispatch_still_reports_one_attempt():
    tree = Tree()
    dialogs = Dialogs(tree)
    expected = await dialogs.read()
    original = tree.children
    release, finished = threading.Event(), threading.Event()
    sent = []

    def blocking(window):
        labels, buttons = original(window)

        def invoke(dispatch):
            def press():
                tree.clicks.append(window.hwnd)
                release.wait(3)
                finished.set()
            dispatch(press)

        buttons[0] = replace(buttons[0], invoke=invoke)
        return labels, buttons

    tree.children = blocking
    try:
        result = await dialogs._worker((), timeout=.25, expected=expected, index=1, guard=lambda: True,
                                       on_sent=lambda: sent.append(1))
        assert result.record["cause"] == "read_timeout" and result.attempted
        assert tree.clicks == [2] and sent == [1] and not finished.is_set()
    finally:
        release.set()
    assert await asyncio.to_thread(finished.wait, 1)


async def test_expired_worker_authorization_does_not_charge_or_mark_write(server, conversations, monkeypatch):
    host = server()
    tree = attach(host)
    tree.roots[0] = replace(POPUP, title="Conflict")
    async with connect(host) as client:
        state = conversations[-1]
        state.conversation_grant = "chat"
        record = await status(client)
        state.observations.record, state.observations.observed = record, host.h.ports.clock.monotonic()
        wait = read_client.BridgeWait(lambda: ())
        state.observations.writing.add(wait)
        monkeypatch.setattr(revit_dialogs, "READ_SECONDS", .1)
        original = host.h.ports.revit.dialogs.press

        async def late(expected, index, secrets, guard, sent):
            def slow_guard():
                allowed = guard()
                time.sleep(.15)
                return allowed
            return await original(expected, index, secrets, slow_guard, sent)

        monkeypatch.setattr(host.h.ports.revit.dialogs, "press", late)
        assert not (await answer(client, record, 4)).get("success")
        assert not tree.clicks and not state.dialog_times and not host.granted_runs
        assert not wait.cancelled_dialog and state.observations.record == record
        assert not state.unattended and not host.h.ports.revit.ledger.recent()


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
        tree.roots = [replace(MAIN, enabled=True)]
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
        state.connection_id.unverified("create_wall", "execution_failed")
        assert (await answer(client, record, 2))["code"] == "save_after_unverified_write"
        assert (await answer(client, record, 4))["success"]
        assert tree.clicks == [(2, 4)]


@pytest.mark.parametrize("failure", ["expect_unverified", "expect_mismatch", "batch"])
async def test_save_guard_tracks_actual_write_outcomes_and_ignores_reads(server, compiling, revit, failure):
    host = server()
    tree = attach(host)
    prompts = []
    decisions = {"decision": "once"}
    async with connect(host, accepting(prompts, decisions)) as client:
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
        decisions["decision"] = "decline"
        blocked = await answer(client, record)
        assert blocked["code"] == "declined" and "ask_in_chat" not in blocked
        assert "Unverified writes: 1" in prompts[-1].message
        assert not blocked["save_chosen"] and blocked["unverified_writes"] == 1 and not tree.clicks
        history = (await call(client, "status"))["unverified_writes"]
        assert history == {"count": 1, "recent": blocked["unverified_details"]}
        assert (await answer(client, record, designer_reply="Save"))["code"] == "invalid_approval_reply"
        decisions["decision"] = "1"
        saved = await answer(client, record)
        assert saved["save_chosen"] and saved["unverified_writes"] == 0 and tree.clicks == [(2, 1)]
        assert saved["confirmed_by"] == "designer:mcp"
        assert (await call(client, "status"))["unverified_writes"] == {"count": 0, "recent": []}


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

    tree.roots = [replace(MAIN, enabled=True)]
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


@pytest.mark.parametrize("clear", ["answer", "expire"])
async def test_blocked_connection_cache_short_circuits_before_approval(server, conversations, monkeypatch, clear):
    host = server()
    tree = attach(host)
    bridge = host.h.ports.revit._client
    original = bridge.send_command
    calls = []
    read = {"tool": "query_levels", "params": {}}
    monkeypatch.setattr(read_client, "CHECK_AFTER", .04)
    assert read_client.DIALOG_CACHE_SECONDS == 10

    async def blocked(*args, **kwargs):
        calls.append(args)
        await asyncio.sleep(60)

    async with connect(host) as client, connect(host) as other:
        state = conversations[0]
        state.conversation_grant = "chat"
        monkeypatch.setattr(bridge, "send_command", blocked)
        first = await call(client, "call", **read)
        assert first["code"] == "revit_dialog_open" and len(calls) == tree.reads == 1
        monkeypatch.setattr(bridge, "send_command", original)
        for kind, args in [("call", read), ("code", TITLE), ("code", ARGS),
                           ("call", {"tool": "create_wall", "params": WALL}), ("call", {"calls": [read]})]:
            blocked_result = await call(client, kind, **args)
            assert blocked_result["code"] == first["code"] and blocked_result["revit_dialog"] == first["revit_dialog"]
        assert tree.reads == 1 and not host.granted_runs
        assert (await call(other, "call", **read))["execution"]["success"]
        assert (await call(client, "call", **read))["code"] == "revit_dialog_open"
        if clear == "answer":
            assert (await answer(client, first["revit_dialog"], 4))["success"]
        else:
            state.observations.observed -= 10
        assert (await call(client, "call", **read))["execution"]["success"]


@pytest.mark.parametrize("choice", [2, "escape"])
async def test_dialog_closes_before_running_write_can_finish(monitored, model, monkeypatch, choice):
    host = monitored(unattended_client=["Fake designer"])
    tree = attach(host)
    tree.roots[0] = replace(POPUP, title="Conflict")
    tree.labels = ["Retry", "Cancel"]
    bridge = host.h.ports.revit._client
    send = bridge.send_code
    sent, release = asyncio.Event(), asyncio.Event()

    async def slow(code, *args, **kwargs):
        if "Wall.Create(" in code:
            sent.set()
            await asyncio.wait_for(release.wait(), 4)
            return RevitResponse(success=False, error="The operation was cancelled")
        return await send(code, *args, **kwargs)

    monkeypatch.setattr(bridge, "send_code", slow)
    async with designer(host, choose([], 1)) as client:
        setup = await call(client, "status")
        assert setup.get("mode_by") == "owner:policy", setup
        model.turns.append(reply(**APPROVE))
        ids = card_ids(await call(client, "call", tool="create_wall", params=WALL))
        loop = asyncio.get_running_loop()
        tree.on_close = lambda: loop.call_soon_threadsafe(release.set)
        writing = asyncio.create_task(call(client, "confirm", **ids, **AUTO))
        try:
            await asyncio.wait_for(sent.wait(), 2)
            record = await status(client)
            done = await asyncio.wait_for(answer(client, record, choice,
                reason="Cancel this conflict without an answer or save."), 2)
            assert done["success"] and release.is_set()
        finally:
            release.set()
        failed = await writing
        assert failed["code"] == "execution_failed" and not failed["execution"]["success"]
        assert (tree.keys if choice == "escape" else tree.clicks) == [(2, choice)]
        writes = (await call(client, "status"))["unverified_writes"]
        assert writes["count"] == 1 and "cancelled" in writes["recent"][0]["error"]


async def test_confirmed_rollback_and_failed_before_sample_do_not_block_save(server, compiling, revit, monkeypatch):
    host = server()
    attach(host)
    bridge = host.h.ports.revit._client
    send = bridge.send_code

    async def refused(code, *args, **kwargs):
        if "Wall.Create(" in code:
            return RevitResponse(success=False, error="InvalidOperationException: REFUSED: Nothing changed.")
        return await send(code, *args, **kwargs)

    monkeypatch.setattr(bridge, "send_code", refused)
    async with connect(host, accepting([])) as client:
        rollback = await call(client, "call", tool="create_wall", params=WALL)
        assert rollback["execution"]["refused"]
        live_counts(revit, fail="before")
        refused_check = await call(client, "code", **ARGS, expect=[{"category": "OST_Walls", "added": 1}])
        assert refused_check["execution"]["error"] == "validator_before_failed"
        assert (await call(client, "status"))["unverified_writes"]["count"] == 0


async def test_save_history_survives_success_and_shows_last_five_only(server, compiling, revit, conversations):
    host = server()
    tree = attach(host)
    live_counts(revit)
    decisions = {"decision": "once"}
    async with connect(host, accepting([], decisions)) as client, connect(host) as other:
        failed = await call(client, "code", **ARGS, expect=[{"category": "OST_Walls", "added": 1}])
        assert failed["code"] == "expect_mismatch"
        passed = await call(client, "code", **ARGS, expect=[{"category": "OST_Walls", "unchanged": True}])
        assert passed["execution"]["success"] and not host.previous_failures
        state = conversations[0]
        state.conversation_grant = "chat"
        record = await status(client)
        decisions["decision"] = "decline"
        denied = await answer(client, record)
        assert denied["code"] == "declined" and denied["unverified_writes"] == 1
        row, = denied["unverified_details"]
        assert row["tool"] == ARGS["name"] and row["time"] and row["error"] == "expect_mismatch"
        for i in range(5):
            state.connection_id.unverified("tool_" + str(i), "execution_failed")
        # A chat reply cannot bypass this connection's form.
        assert (await answer(client, record, designer_reply="Save"))["code"] == "invalid_approval_reply"
        denied = await answer(client, record)
        history = (await call(client, "status", session_id=failed["session_id"]))["unverified_writes"]
        assert history["count"] == denied["unverified_writes"] == 6
        assert history["recent"] == denied["unverified_details"]
        assert [r["tool"] for r in history["recent"]] == ["tool_" + str(i) for i in range(5)]
        assert (await call(other, "status"))["unverified_writes"]["count"] == 0
        assert (await answer(client, record, 4))["unverified_writes"] == 6
        row = (await call(client, "status"))["unattended_report"]["runs"][-1]
        assert not row["save_chosen"] and row["unverified_writes"] == 6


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
            read = {"tool": "query_levels", "params": {}}
            assert (await call(client, "call", **read))["code"] == "revit_dialog_open"
            loop = asyncio.get_running_loop()
            tree.on_close = lambda: loop.call_soon_threadsafe(release.set)
            record = await status(client)
            assert (await asyncio.wait_for(answer(client, record), 2))["code"] == "save_after_unverified_write"
            assert not writing.done() and not tree.clicks
            assert (await asyncio.wait_for(answer(client, record, 4), 2))["success"] and release.is_set()
        finally:
            release.set()
        result = await writing
        assert result["execution"]["success"] is not timeout and result["revit_dialog"]["title"] == REMINDER
        assert result.get("code") != "revit_dialog_open" and tree.clicks == [(2, 4)]
        assert (await call(client, "status"))["unverified_writes"]["count"] == int(timeout)
        following = await call(client, "call", **read)
        assert following["execution"]["success"]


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

@pytest.mark.parametrize("policy", [POLICY, None])
@pytest.mark.parametrize("front", [MAIN.hwnd, POPUP.hwnd, 99])
async def test_escape_requires_scanned_target_and_foreground(monitored, conversations, policy, front):
    host = monitored()
    async with connect(host) as client:
        await unattended(client, policy)
        tree = attach(host)
        tree.front = front
        tree.labels = []
        state = conversations[-1]
        host.granted_runs = mcp_server.MAX_GRANTED_RUNS
        record = await status(client)
        result = await answer(client, record, "escape", reason="No answer or save is needed to dismiss this popup.")
        assert tree.activated == [MAIN.hwnd] and not tree.clicks
        if front == 99:
            assert not tree.keys and not state.dialog_times and result["state"] == "error"
        else:
            assert tree.keys == [(front, "escape")] and result["success"]
            assert result["confirmed_by"] == "agent:mcp-dialog" and len(state.dialog_times) == 1
            ledger, = host.h.ports.revit.ledger.recent()
            assert ledger["params"]["choice"] == "escape" and not result["save_chosen"]
        tree.roots = [POPUP, MAIN]
        assert (await answer(client, record, "escape"))["state"] == "error"
        assert tree.activated == [MAIN.hwnd]


@pytest.mark.parametrize("case", ["ask", "save", "other", "limit", "changed", "open", "following"])
async def test_escape_refusals_and_one_rescan(monitored, conversations, case):
    host = monitored()
    async with connect(host) as client, connect(host) as second:
        if case != "ask":
            await unattended(client)
            await unattended(second)
        tree = attach(host)
        state = conversations[0]
        record = await status(client)
        if case == "save":
            state.connection_id.unverified("grid", "unknown")
        if case == "limit":
            state.dialog_times.extend([host.h.ports.clock.monotonic()] * 5)
        if case == "changed":
            tree.roots[0] = replace(POPUP, hwnd=17)
            tree.popup_handle = tree.front = 17
        if case in ("open", "following"):
            tree.following = [POPUP if case == "open" else replace(POPUP, hwnd=17, title="Another")]
        result = await answer(second if case == "other" else client, record, "escape",
                              reason="No answer or save is needed for this notification.")
        assert result["state"] == "error" and not tree.clicks
        if case in ("open", "following"):
            assert result["code"] == "dialog_not_closed" and result["revit_dialog"]
            assert tree.keys == [(2, "escape")] and tree.reads == 4 and len(state.dialog_times) == 1
        else:
            assert not tree.activated and not tree.keys
            assert len(state.dialog_times) == (5 if case == "limit" else 0)


async def test_ask_mode_hides_escape_and_status_respects_unverified_saves(monitored, conversations):
    host = monitored()
    async with connect(host) as client:
        initial = await call(client, "status")
        ask = await call(client, "mode", mode="ask", mode_ticket=initial["mode_ticket"], designer_reply="Ask")
        dialog = next(t for t in (await client.list_tools()).tools if t.name == "harness_dialog")
        assert "escape" not in dialog.description and dialog.input_schema["properties"]["choice"]["type"] == "integer"
        await call(client, "mode", mode="unattended", mode_ticket=ask["mode_ticket"], designer_reply="Unattended")
        tree = attach(host)
        state = conversations[-1]
        state.connection_id.unverified("grid", "unknown")
        status_result = await call(client, "status")
        assert "escape" not in status_result["next"] and state.dialog_ticket is None
        assert "escape" not in (await call(client, "dialog", action="status"))["next"]
        assert not tree.keys and not tree.clicks


@pytest.mark.parametrize("fault", ["activation", "pid", "focus"])
async def test_escape_lost_foreground_never_dispatches(monitored, conversations, fault):
    host = monitored()
    async with connect(host) as client:
        await unattended(client)
        tree = attach(host)
        record = await status(client)
        if fault == "activation":
            tree.activate = lambda main: False
        elif fault == "pid":
            tree.pid = lambda hwnd: MAIN.pid + 1
        else:
            handles = iter([MAIN.hwnd, 99])
            tree.foreground = lambda: next(handles)
        result = await answer(client, record, "escape", reason="No save or answer applies to this reminder.")
        assert result["state"] == "error" and not tree.keys and not conversations[-1].dialog_times
