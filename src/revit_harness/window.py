"""The harness's own approval window on the designer's desktop.

A last resort the owner switches on with REVIT_HARNESS_WINDOW=1, for an MCP
client that cannot show an approval prompt or answers it without showing it.
Approval belongs in the client the designer is talking to; this window appears
outside it. It belongs to this process, so the program that asked for the
change cannot answer it through the protocol. Windows only; elsewhere it is
unavailable.

The window shows the whole approval prompt, up to the prompt cap, in a
scrollable read-only text box with two buttons: execute this once, or cancel.
Where Tk cannot build it, a message box asks instead, for prompts up to
MAX_TEXT with its question.
"""
from __future__ import annotations

import importlib.util
import os
import sys
import threading

from revit_harness.cards import PROMPT_CHARS

TIMEOUT_SECONDS = 120
IDOK, TIMED_OUT = 1, 32000
# MB_OKCANCEL | MB_ICONQUESTION | MB_DEFBUTTON2 (Cancel is the default) | MB_TOPMOST.
# OK and Cancel have no letter shortcut, so Enter, Space and Esc all mean Cancel and a
# person typing elsewhere cannot approve by accident (Yes/No answers to the Y key).
# No MB_SETFOREGROUND: the window must not take the keyboard from what the person is doing.
MB_OKCANCEL, MB_ICONQUESTION, MB_DEFBUTTON2, MB_TOPMOST = 0x1, 0x20, 0x100, 0x40000
FLAGS = MB_OKCANCEL | MB_ICONQUESTION | MB_DEFBUTTON2 | MB_TOPMOST
MAX_TEXT = 6000  # the message box: the prompt and BOX_QUESTION together
BOX_QUESTION = "\n\nClick OK to execute this in Revit.  /  点击 \"确定\" 在 Revit 中执行。"
EXECUTE, CANCEL = "Execute once / 执行一次", "Cancel / 取消"
QUESTION = ("Execute this change in Revit once? Cancel, Esc or closing the window runs nothing.\n"
            "点击 \"执行一次\" 在 Revit 中执行此更改。点击 \"取消\", 按 Esc 或关闭窗口则不执行。")
# Keys that could mean "go ahead". In the window they cancel; on the execute button they do nothing.
ENTER_KEYS = ("<Return>", "<KP_Enter>")
_one_window = threading.Lock()  # Tk keeps some state per process: show one window at a time


def available() -> bool:
    """True when this process can show a window to a signed-in person."""
    if sys.platform != "win32" or os.environ.get("REVIT_HARNESS_WINDOW") != "1":
        return False
    try:
        import ctypes

        session = ctypes.c_uint(0)
        ok = ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session))
        return bool(ok) and session.value != 0 and bool(ctypes.windll.user32.GetDesktopWindow())
    except Exception:  # noqa: BLE001 - no window means the caller reports that nobody could be asked
        return False


def scrollable() -> bool:
    """True when this Python has Tk for the scrollable window."""
    return importlib.util.find_spec("tkinter") is not None


def capacity() -> int:
    """The longest approval prompt the window can show whole on this machine."""
    return PROMPT_CHARS if scrollable() else MAX_TEXT - len(BOX_QUESTION)


def ask_yes_no(text: str, title: str, timeout: int = TIMEOUT_SECONDS) -> str:
    """Show the whole approval prompt and block until the person answers. Call it off the event loop.

    Returns 'yes' (execute once), 'no' (Cancel, Esc, Enter or closing the window), 'timeout', or,
    when nothing was shown, 'too_long' or 'unavailable'."""
    if len(text) > PROMPT_CHARS:
        return "too_long"  # never ask a person to approve text they cannot see whole
    if not available():
        return "unavailable"
    if scrollable() and (answer := _scroll_window(text, title, timeout)) is not None:
        return answer
    text += BOX_QUESTION
    if len(text) > MAX_TEXT:
        return "too_long"
    return _message_box(text, title, timeout)


def _message_box(text, title, timeout):
    import ctypes

    box = ctypes.windll.user32.MessageBoxTimeoutW
    box.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_ushort, ctypes.c_uint]
    box.restype = ctypes.c_int
    answer = box(None, text, title, FLAGS, 0, int(timeout * 1000))
    return "yes" if answer == IDOK else "timeout" if answer == TIMED_OUT else "no"


def _scroll_window(text, title, timeout):
    """The answer from the scrollable window, or None when it could not be built (nothing was shown).

    Every Tk object is created, destroyed and released in this thread, and no exception that
    holds one leaves it: Tk must not be freed by another thread."""
    with _one_window:
        try:
            import tkinter

            dialog = Dialog(tkinter, text, title, timeout)
        except Exception:  # noqa: BLE001 - no Tk window on this machine: the caller uses the message box
            return None
        try:
            dialog.root.mainloop()
        except Exception:  # noqa: BLE001 - the window failed after it was shown: nothing runs
            pass
        try:
            dialog.close()
        except Exception:  # noqa: BLE001 - already gone; the answer stands
            pass
        answer = dialog.answer or "no"
        del dialog
        return answer


class Dialog:
    """The scrollable approval window, built on the given tkinter module.

    Only a click on the execute button approves. Cancel is the default button; Enter, Esc and
    closing the window cancel; Space and Enter on the execute button do nothing, and Tab never
    reaches it. The window stays in front of other windows but does not take the keyboard."""

    def __init__(self, tk, text, title, timeout):
        self.answer = None
        self.timer = None
        root = self.root = tk.Tk()
        try:
            root.title(title)
            root.geometry("900x640")
            root.minsize(480, 320)
            root.attributes("-topmost", True)
            root.protocol("WM_DELETE_WINDOW", self.cancel)
            for key in (*ENTER_KEYS, "<Escape>"):
                root.bind(key, self.cancel)
            buttons = tk.Frame(root)
            buttons.pack(side="bottom", fill="x", padx=8, pady=8)
            tk.Label(root, text=QUESTION, justify="left", anchor="w").pack(side="bottom", fill="x", padx=8)
            body = tk.Frame(root)
            body.pack(side="top", fill="both", expand=True, padx=8, pady=(8, 0))
            scroll = tk.Scrollbar(body, orient="vertical")
            shown = tk.Text(body, wrap="word", font="TkFixedFont", yscrollcommand=scroll.set)
            scroll.configure(command=shown.yview)
            scroll.pack(side="right", fill="y")
            shown.pack(side="left", fill="both", expand=True)
            shown.insert("1.0", text)
            shown.configure(state="disabled")
            cancel = tk.Button(buttons, text=CANCEL, width=18, default="active", command=self.cancel)
            execute = tk.Button(buttons, text=EXECUTE, width=18, default="normal", takefocus=0,
                                command=self.execute)
            for key in (*ENTER_KEYS, "<space>"):
                execute.bind(key, self.ignore)
            cancel.pack(side="right")
            execute.pack(side="right", padx=(0, 8))
            cancel.focus_set()
            self.timer = root.after(int(timeout * 1000), self.timed_out)
            root.lift()
        except BaseException:
            root.destroy()
            raise

    @staticmethod
    def ignore(event=None):
        return "break"  # stop here: no other binding sees the key

    def execute(self):
        self.finish("yes")

    def cancel(self, event=None):
        self.finish("no")
        return "break"

    def timed_out(self):
        self.timer = None
        self.finish("timeout")

    def finish(self, answer):
        if self.answer is None:
            self.answer = answer
            self.close()

    def close(self):
        root, self.root = self.root, None
        if root is None:
            return
        if self.timer is not None:
            root.after_cancel(self.timer)
            self.timer = None
        root.destroy()
