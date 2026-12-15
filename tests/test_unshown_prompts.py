"""A client that answers a card's approval form without showing it: a cancel, or a decline sooner than
anyone could read the card. That reply is not the designer's decision. The harness asks in its own
window when the owner switched it on, and otherwise says plainly what happened."""
import asyncio
from types import SimpleNamespace

import pytest
from mcp import types
from revit_bridge.evidence.ledger import Ledger

from revit_harness import cards, mcp_server, window
from tests.test_command_line import writes
from tests.test_grants_and_review import grid_card
from tests.test_mcp_server import start_ask, _confirm, _wall_card, anyio_backend, ask_each_then, call, connect, server
from tests.test_write_code import ARGS, MARK, call as call_code, compiling, ran

REAL_THRESHOLD = mcp_server.UNSHOWN_SECONDS  # read before the suite-wide fixture sets it to 0
ONCE = ("accept", {"decision": "once"})


@pytest.fixture
def threshold(monkeypatch):
    monkeypatch.setattr(mcp_server, "UNSHOWN_SECONDS", REAL_THRESHOLD)


@pytest.fixture(autouse=True)
def counting(revit, compiling):
    """Each count check sees the elements of its category written so far, so one test can write several."""
    original = revit.handler

    def handler(request):
        body = request.get("params", {}).get("code", "")
        if "GetElementCount" in body and "Enum.Parse(typeof(BuiltInCategory)" in body:
            made = "Grid.Create(" if '"OST_Grids"' in body else "Wall.Create(document"
            done = [r for r in revit.requests if made in r.get("params", {}).get("code", "")]
            return revit.code_result(request["id"], 1 + len(done))
        return original(request)

    revit.handler = handler


class Window:
    """The harness window, patched: it records the text it was given and returns scripted answers."""

    def __init__(self, monkeypatch, *answers, enabled=True):
        self.shown, self.answers, self.enabled = [], list(answers), enabled
        monkeypatch.setattr(mcp_server.window, "available", lambda: self.enabled)
        monkeypatch.setattr(mcp_server.window, "scrollable", lambda: True)
        monkeypatch.setattr(mcp_server.window, "ask_yes_no", self.ask)

    def ask(self, text, title):
        if not self.answers:
            pytest.fail("Unexpected window")
        self.shown.append(text)
        return self.answers.pop(0)


def answering(*replies, delay=0.0):
    """A client that answers each card prompt itself with the next reply, after ``delay`` seconds."""
    async def answer(ctx, params):
        answer.asked.append(params.message)
        await asyncio.sleep(delay)
        action, content = replies[len(answer.asked) - 1]
        return types.ElicitResult(action=action, content=content)

    answer.asked = []
    return answer


def test_the_threshold_is_two_seconds():
    """Mutation: change how fast a reply must come to count as one the client gave unseen."""
    assert REAL_THRESHOLD == 2


@pytest.mark.anyio
@pytest.mark.parametrize("reply", [("cancel", None), ("decline", None), ("decline", {"decision": "all"})],
                         ids=["cancel", "fast-decline", "fast-decline-choosing-a-grant"])
@pytest.mark.parametrize("answer", ["yes", "no"])
async def test_a_reply_the_client_gave_unseen_is_asked_in_the_window(
        server, model, revit, monkeypatch, threshold, reply, answer):
    """Mutations: take a cancel or a decline faster than anyone reads for the designer's decline, skip
    the window, let the client's reply approve or grant, or count the window's Cancel as anything but
    the designer's decline."""
    shown = Window(monkeypatch, answer)
    designer = answering(reply)
    host = server("ask")
    async with connect(host, designer) as session:
        sid = await _wall_card(session, model)
        done = await call(session, "confirm", session_id=sid)
    assert designer.asked and shown.shown == designer.asked  # the whole prompt, once in each
    assert not host.grants and host.granted_runs == 0
    if answer == "yes":
        row, = Ledger().recent()
        assert done["execution"]["success"] and row["confirmed_by"] == "designer:mcp" and len(writes(revit)) == 1
    else:
        assert done["confirm"]["reason"] == "declined" and done["text"] == "Confirmation refused (declined)."
        assert "execution" not in done and not writes(revit) and not Ledger().recent()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["decline", "cancel"])
async def test_a_decline_after_the_threshold_is_the_designers(server, model, revit, monkeypatch, action):
    """Mutations: send a decline or a closed form that took a person's time to the window, or stop
    asking that client (one Escape would then end approvals for the whole connection)."""
    monkeypatch.setattr(mcp_server, "UNSHOWN_SECONDS", 0.2)
    shown = Window(monkeypatch)
    designer = answering((action, None), (action, None), delay=0.4)
    async with connect(server("ask"), designer) as session:
        sid = await _wall_card(session, model)
        for _ in range(2):
            refused = await call(session, "confirm", session_id=sid)
            assert refused["confirm"]["reason"] == "declined" and refused["text"] == "Confirmation refused (declined)."
    assert len(designer.asked) == 2 and not shown.shown and not writes(revit) and not Ledger().recent()


@pytest.mark.anyio
@pytest.mark.parametrize("decision,executed", [("once", True), ("decline", False)])
async def test_an_accept_is_handled_as_before_however_fast(
        server, model, revit, monkeypatch, threshold, decision, executed):
    """Mutations: send a fast accept to the window, stop asking a client that accepted at once, or
    count a fast accepted decline as anything but the designer's decline."""
    shown = Window(monkeypatch)
    designer = answering(("accept", {"decision": decision}), ONCE)
    async with connect(server("ask"), designer) as session:
        sid = await _wall_card(session, model)
        first = await call(session, "confirm", session_id=sid)
        assert ("execution" in first) is executed
        if not executed:
            assert first["confirm"]["reason"] == "declined"
        later = await _wall_card(session, model)
        assert (await call(session, "confirm", session_id=later))["execution"]["success"]
    assert len(designer.asked) == 2 and not shown.shown
    assert len(writes(revit)) == (2 if executed else 1)


@pytest.mark.anyio
@pytest.mark.parametrize("reply", [("cancel", None), ("decline", None)], ids=["cancel", "fast-decline"])
async def test_without_the_window_the_result_says_the_client_did_not_show_the_form(
        server, model, revit, monkeypatch, threshold, reply):
    """Mutations: report "declined", drop or decline the card, leave out the owner's switch, ask the
    client again on that connection, or refuse the card once the window can ask."""
    shown = Window(monkeypatch, "yes", enabled=False)
    designer = answering(reply)
    async with connect(server("ask", no_chat_approval=True), designer) as session:
        sid = await _wall_card(session, model)
        refused = await call(session, "confirm", session_id=sid)
        assert refused["state"] == "card" and refused["code"] == "client_did_not_show"
        assert refused["confirm"]["allowed"] is False and refused["confirm"]["reason"] == "client_did_not_show"
        text = refused["text"]
        assert "answered the approval form itself without showing it to the designer" in text
        assert "Nothing was written" in text and "REVIT_HARNESS_WINDOW=1" in text and "harness_confirm" in text
        assert "without --no-chat-approval" in text and "declined" not in text
        assert "call harness_confirm again" in refused["next"] and "session_id" in refused["next"]
        assert refused["confirm"]["detail"] == text and not writes(revit) and not Ledger().recent()
        status = await call(session, "status", session_id=sid)
        assert status["card"]["confirm"]["allowed"] is True  # still pending and confirmable
        again = await call(session, "confirm", session_id=sid)
        assert again["code"] == "client_did_not_show" and len(designer.asked) == 1  # the client is not asked again
        shown.enabled = True  # the owner switched the window on
        done = await call(session, "confirm", session_id=sid)
    assert done["execution"]["success"] and len(shown.shown) == 1 and len(designer.asked) == 1
    row, = Ledger().recent()
    assert row["confirmed_by"] == "designer:mcp" and len(writes(revit)) == 1


@pytest.mark.anyio
async def test_the_next_card_on_that_connection_goes_straight_to_the_window(
        server, model, revit, monkeypatch, threshold):
    """Mutations: ask the client again after it answered a form unseen, or carry that over to another
    connection."""
    shown = Window(monkeypatch, "yes", "yes")
    designer = answering(("decline", None), ONCE)
    host = server("ask")
    async with connect(host, designer) as session:
        first = await _wall_card(session, model)
        assert (await call(session, "confirm", session_id=first))["execution"]["success"]
        second = await _wall_card(session, model)
        assert (await call(session, "confirm", session_id=second))["execution"]["success"]
        assert len(designer.asked) == 1 and len(shown.shown) == 2
    async with connect(host, designer) as other:
        third = await _wall_card(other, model)
        assert (await call(other, "confirm", session_id=third))["execution"]["success"]
    assert len(designer.asked) == 2 and len(shown.shown) == 2 and len(writes(revit)) == 3


@pytest.mark.anyio
async def test_a_long_code_card_is_shown_whole_in_the_window(server, revit, monkeypatch, threshold):
    """Mutations: cut a code card longer than the message box, or refuse it as prompt_too_long, when the
    scrollable window holds the whole prompt."""
    body = [f"var v{i:03} = {i}; // " + "pad " * 11 for i in range(cards.CODE_CARD_LINES - 2)]
    code = "\n".join(["// " + MARK, *body, "return 1;"])
    shown = Window(monkeypatch, "yes")
    designer = answering(("cancel", None))
    async with connect(server("ask"), designer) as session:
        done = await call_code(session, "code", **{**ARGS, "code": code, "parameters": [], "name": "many_lines"})
    text, = shown.shown
    assert text == designer.asked[0] and window.MAX_TEXT < len(text) <= window.PROMPT_CHARS
    assert all(line in text for line in code.splitlines())
    assert done["execution"]["success"] and len(ran(revit)) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("enabled", [False, True])
async def test_a_2026_client_reply_given_unseen_goes_to_the_window(
        server, model, revit, monkeypatch, threshold, enabled):
    """Mutations: count an instant ticket decline as the designer's, issue the client another ticket on
    that connection, or approve without the window."""
    from mcp.client import Client

    shown = Window(monkeypatch, "yes", enabled=enabled)

    async def never(ctx, params):
        raise AssertionError("driven by hand")

    async with Client(server("ask").server, mode="2026-07-28", elicitation_callback=ask_each_then(never)) as client:
        await start_ask(client)
        sid = await _wall_card(client, model)
        asked = await _confirm(client, sid)
        result = (await _confirm(client, sid, asked.request_state, ("decline", None))).structured_content
        if enabled:
            assert result["execution"]["success"] and len(shown.shown) == 1 and len(writes(revit)) == 1
            return
        assert result["code"] == "ask_in_chat" and not writes(revit)
        again = await _confirm(client, sid)
        assert not isinstance(again, types.InputRequiredResult)
        assert again.structured_content["code"] == "ask_in_chat" and not shown.shown


@pytest.mark.anyio
@pytest.mark.parametrize("enabled", [False, True])
async def test_delegate_holds_a_form_the_client_did_not_show_for_that_connection(
        server, model, revit, monkeypatch, threshold, enabled):
    """Mutations: tell the delegate caller the designer declined, ask the client again on that
    connection, or report a block when the window can ask."""
    shown = Window(monkeypatch, "yes", enabled=enabled)
    designer = answering(("cancel", None))
    async with connect(server(route="delegate"), designer) as session:
        sid = (await grid_card(session, model))["session_id"]
        result = await call(session, "confirm", session_id=sid)
        if enabled:
            assert result["execution"]["success"] and len(shown.shown) == 1
            return
        why = mcp_server.BLOCK_REASONS["client_did_not_show"]
        assert result["confirm"]["reason"] == "client_did_not_show" and result["stop_code"] == "needs_person"
        assert why in result["next"] and "the designer declined" not in result["next"]
        status = await call(session, "status", session_id=sid)
        assert status["card"]["confirm"]["reason"] == "client_did_not_show" and why in status["next"]
        again = await call(session, "confirm", session_id=sid)
        assert again["confirm"]["reason"] == "client_did_not_show"
    assert len(designer.asked) == 1 and not shown.shown and not ran(revit, "Grid.Create(")


# -- the window itself, built on a stand-in for tkinter: no test opens a real window -------------------

def fake_tk():
    made = []

    class Widget:
        def __init__(self, master=None, **options):
            self.master, self.options, self.bindings = master, options, {}
            self.text, self.focused = None, False
            made.append(self)

        def pack(self, **options):
            pass

        def configure(self, **options):
            self.options.update(options)

        def bind(self, sequence, callback):
            self.bindings[sequence] = callback

        def insert(self, index, text):
            self.text = text

        def yview(self, *args):
            pass

        def set(self, *args):
            pass

        def focus_set(self):
            self.focused = True

    class Root(Widget):
        timer = lifted = destroyed = None

        def title(self, text):
            self.options["title"] = text

        def geometry(self, size):
            pass

        def minsize(self, *size):
            pass

        def attributes(self, name, value):
            self.options[name] = value

        def protocol(self, name, callback):
            self.bindings[name] = callback

        def after(self, ms, callback):
            self.timer = (ms, callback)
            return "after#1"

        def after_cancel(self, ident):
            self.timer = None

        def lift(self):
            self.lifted = True

        def destroy(self):
            self.destroyed = True

    return SimpleNamespace(Tk=Root, Frame=Widget, Label=Widget, Scrollbar=Widget, Text=Widget, Button=Widget,
                           made=made)


def build(text="Task: one wall"):
    tk = fake_tk()
    dialog = window.Dialog(tk, text, "revit-harness - approve", 120)
    root = tk.made[0]
    root.made = tk.made
    shown, = [w for w in tk.made if "wrap" in w.options]
    buttons = {w.options.get("text"): w for w in tk.made if "command" in w.options and "text" in w.options}
    return dialog, root, shown, buttons[window.EXECUTE], buttons[window.CANCEL]


def test_the_window_shows_the_whole_prompt_read_only_with_cancel_as_the_default():
    """Mutations: show part of the prompt, leave it editable or proportional, drop the window behind
    others, make Execute the default, give it the focus or let Tab reach it."""
    text = "\n".join(f"  {i:4}: var v{i} = {i};" for i in range(1, 2000))[:window.PROMPT_CHARS]
    assert len(text) == window.PROMPT_CHARS
    dialog, root, shown, execute, cancel = build(text)
    assert shown.text == text and shown.options["state"] == "disabled" and shown.options["font"] == "TkFixedFont"
    scroll, = [w for w in root.made if w.options.get("command") == shown.yview]
    assert shown.options["yscrollcommand"] == scroll.set
    assert root.options["-topmost"] is True and root.lifted and root.timer[0] == 120_000
    assert cancel.options["default"] == "active" and cancel.focused
    assert execute.options["default"] == "normal" and execute.options["takefocus"] == 0 and not execute.focused
    assert dialog.answer is None and not root.destroyed


@pytest.mark.parametrize("route", ["<Return>", "<KP_Enter>", "<Escape>", "WM_DELETE_WINDOW", "Cancel", "timeout"])
def test_no_key_and_no_close_approves_in_the_window(route):
    """Mutations: let Enter, Space or Esc approve, let closing the window or the timeout approve, or
    accept a click on Execute after the window answered."""
    dialog, root, shown, execute, cancel = build()
    for key in ("<Return>", "<KP_Enter>", "<space>"):
        assert execute.bindings[key](None) == "break"  # on the execute button the key goes nowhere
    assert dialog.answer is None
    assert set(root.bindings) == {"<Return>", "<KP_Enter>", "<Escape>", "WM_DELETE_WINDOW"}
    if route == "Cancel":
        cancel.options["command"]()
    elif route == "timeout":
        root.timer[1]()
    elif route == "WM_DELETE_WINDOW":
        root.bindings[route]()
    else:
        root.bindings[route](None)
    assert dialog.answer == ("timeout" if route == "timeout" else "no") and root.destroyed
    execute.options["command"]()
    assert dialog.answer != "yes"


def test_only_a_click_on_execute_approves():
    """Mutation: bind Execute to anything but its button's click, or leave the timer running after it."""
    dialog, root, shown, execute, cancel = build()
    execute.options["command"]()
    assert dialog.answer == "yes" and root.destroyed and root.timer is None
    cancel.options["command"]()
    assert dialog.answer == "yes"


def test_without_tk_the_message_box_asks_only_for_what_it_can_show(monkeypatch):
    """Mutations: show a cut prompt in the message box, skip the box when Tk cannot build the window, or
    measure the window by the message box when Tk can show the whole prompt."""
    boxes, scrolled = [], []
    monkeypatch.setattr(window, "available", lambda: True)
    monkeypatch.setattr(window, "_scroll_window", lambda *_: None)  # Tk could not build the window
    monkeypatch.setattr(window, "_message_box", lambda text, title, timeout: boxes.append(text) or "yes")
    assert window.ask_yes_no("short", "t") == "yes" and boxes == ["short" + window.BOX_QUESTION]
    longer = "x" * (window.MAX_TEXT - len(window.BOX_QUESTION) + 1)
    assert window.ask_yes_no(longer, "t") == "too_long" and len(boxes) == 1
    monkeypatch.setattr(window, "scrollable", lambda: False)
    assert window.capacity() == window.MAX_TEXT - len(window.BOX_QUESTION)
    monkeypatch.setattr(window, "scrollable", lambda: True)
    assert window.capacity() == window.PROMPT_CHARS == cards.PROMPT_CHARS
    monkeypatch.setattr(window, "_scroll_window", lambda text, title, timeout: scrolled.append(text) or "no")
    assert window.ask_yes_no(longer, "t") == "no" and scrolled == [longer] and len(boxes) == 1


def test_a_window_that_cannot_be_built_hands_over_to_the_message_box(monkeypatch):
    """Mutation: let a Tk failure escape the window's thread, or count it as the person's answer."""
    def broken(*args):
        raise RuntimeError("no display")

    monkeypatch.setattr(window, "Dialog", broken)
    assert window._scroll_window("x", "t", 1) is None
