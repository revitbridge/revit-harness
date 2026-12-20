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
from tests.test_mcp_server import _wall_card, anyio_backend, call, connect, server
from tests.test_write_code import compiling

REAL_THRESHOLD = mcp_server.UNSHOWN_SECONDS  # read before the suite-wide fixture sets it to 0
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


@pytest.mark.anyio
async def test_a_decline_after_the_threshold_is_the_designers(server, model, revit, monkeypatch):
    """Mutations: send a decline or a closed form that took a person's time to the window, or stop
    asking that client (one Escape would then end approvals for the whole connection)."""
    action = "cancel"
    monkeypatch.setattr(mcp_server, "UNSHOWN_SECONDS", 0.2)
    shown = Window(monkeypatch)
    designer = answering((action, None), (action, None), delay=0.4)
    async with connect(server("ask"), designer) as session:
        sid = await _wall_card(session, model)
        for _ in range(2):
            refused = await call(session, "confirm", session_id=sid)
            assert refused["confirm"]["reason"] == "declined" and refused["text"] == "Confirmation refused (declined)."
    assert len(designer.asked) == 2 and not shown.shown and not writes(revit) and not Ledger().recent()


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


def test_no_key_and_no_close_approves_in_the_window():
    """Mutations: let Enter, Space or Esc approve, let closing the window or the timeout approve, or
    accept a click on Execute after the window answered."""
    route = "Cancel"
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
