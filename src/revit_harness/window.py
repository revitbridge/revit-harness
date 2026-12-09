"""The harness's own yes/no window on the designer's desktop.

A last resort the owner switches on with REVIT_HARNESS_WINDOW=1, for an MCP
client that cannot show an approval prompt. Approval belongs in the client the
designer is talking to; this window appears outside it. It belongs to this
process, so the program that asked for the change cannot answer it through
the protocol. Windows only; elsewhere it is unavailable.
"""
from __future__ import annotations

import os
import sys

TIMEOUT_SECONDS = 120
IDOK, TIMED_OUT = 1, 32000
# MB_OKCANCEL | MB_ICONQUESTION | MB_DEFBUTTON2 (Cancel is the default) | MB_TOPMOST.
# OK and Cancel have no letter shortcut, so Enter, Space and Esc all mean Cancel and a
# person typing elsewhere cannot approve by accident (Yes/No answers to the Y key).
# No MB_SETFOREGROUND: the window must not take the keyboard from what the person is doing.
MB_OKCANCEL, MB_ICONQUESTION, MB_DEFBUTTON2, MB_TOPMOST = 0x1, 0x20, 0x100, 0x40000
FLAGS = MB_OKCANCEL | MB_ICONQUESTION | MB_DEFBUTTON2 | MB_TOPMOST
MAX_TEXT = 6000


def available() -> bool:
    """True when this process can show a window to a signed-in person."""
    if sys.platform != "win32" or os.environ.get("REVIT_HARNESS_WINDOW") != "1":
        return False
    try:
        import ctypes

        session = ctypes.c_uint(0)
        ok = ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session))
        return bool(ok) and session.value != 0 and bool(ctypes.windll.user32.GetDesktopWindow())
    except Exception:  # noqa: BLE001 - no window means the caller reports client_cannot_ask
        return False


def ask_yes_no(text: str, title: str, timeout: int = TIMEOUT_SECONDS) -> str:
    """Block until the person answers. Returns 'yes' (OK clicked), 'no' or 'timeout'. Call it off the event loop."""
    import ctypes

    if len(text) > MAX_TEXT:
        return "no"  # never ask a person to approve text they cannot see whole
    box = ctypes.windll.user32.MessageBoxTimeoutW
    box.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_ushort, ctypes.c_uint]
    box.restype = ctypes.c_int
    answer = box(None, text, title, FLAGS, 0, int(timeout * 1000))
    return "yes" if answer == IDOK else "timeout" if answer == TIMED_OUT else "no"
