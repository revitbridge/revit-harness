"""Out-of-process Revit dialog inspection. One verified action per request, without bridge calls."""
from __future__ import annotations

import asyncio
import ctypes as c
import hashlib
import json
import sys
import threading
import time
import uuid
from contextlib import ExitStack
from collections.abc import Callable
from ctypes import wintypes as w
from dataclasses import dataclass

from revit_harness.trace import Redactor


READ_SECONDS = 1.95  # Leave room to deliver the result within two seconds.
CLOSE_SECONDS = 5.
_workers = threading.BoundedSemaphore(4)  # A hung provider must not exhaust the executor.

# Match a specific Revit caption AND a complete first line. Never infer from
# position, a substring, the message body or generic Win32 control IDs.
KNOWN = {
    "project not saved recently": {
        "save": "saves",
        "save the project": "saves",
        "save and set the reminder interval": "saves",
        "save the project and set reminder interval": "saves",
        "save the project and set reminder intervals": "saves",
        "do not save and set the interval": "dismiss",
        "do not save and set reminder interval": "dismiss",
        "do not save and set reminder intervals": "dismiss",
        "cancel": "dismiss",
    },
    "最近没有保存项目": {
        "保存项目": "saves",
        "保存项目并设置提醒间隔": "saves",
        "不保存文件且设置提醒间隔": "dismiss",
        "取消": "dismiss",
    },
}
CANCEL = {"cancel", "close", "取消", "关闭"}
ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _caption(text):
    return text.strip().rstrip(" \t.,:;!?\u2026\u3002\uff0c\uff1a\uff1b\uff01\uff1f").casefold()


def known_dialog(title):
    return _caption(title) in KNOWN


def save_prompt(record):
    """Treat even an unclassified Save As window as a save prompt for Esc."""
    return (known_dialog(record["title"]) or any(c["class"] == "saves" for c in record["choices"])
            or any(word in text.casefold() for text in (record["title"], record["text"],
                                                        *(c["text"] for c in record["choices"]))
                   for word in ("save", "保存", "另存")))


def _classify(table, button):
    if button.window_close:
        return "cancel"
    # Only the named reminders have descriptive lines and punctuation variants.
    if table and (label := _caption(button.text.strip().splitlines()[0])) in table:
        return table[label]
    return "cancel" if button.text.translate(ASCII_LOWER) in CANCEL else "unknown"


@dataclass(frozen=True)
class Window:
    hwnd: int
    pid: int
    title: str
    owner: int = 0
    enabled: bool = True
    visible: bool = True


@dataclass(frozen=True)
class Button:
    text: str
    enabled: bool
    invoke: Callable  # Private, usable only on the worker that found it.
    window_close: bool = False


@dataclass
class Scan:
    processes: tuple = ()
    record: dict | None = None
    visible: tuple = ()
    target: tuple | None = None  # PID, HWND and unabridged identity, never caller-supplied
    selected: int | None = None
    invoked_at: float | None = None

    @property
    def attempted(self):
        return self.invoked_at is not None

    @property
    def opened(self):
        return self.target is not None

    def choice(self, index):
        if self.opened and type(index) is int and 1 <= index <= len(self.record["choices"]):
            return self.record["choices"][index - 1]


def unknown(cause, processes=()):
    return Scan(processes, {"code": "dialog_state_unknown", "cause": cause})


def _hash(value):
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


def _main(windows):
    roots = [v for v in windows if not v.owner]
    named = [v for v in roots if v.title.casefold().startswith(("autodesk revit", "revit "))]
    if len(named) == 1:
        return named[0]
    if len(roots) == 1:
        return roots[0]
    disabled = [v for v in roots if not v.enabled]
    if len(disabled) == 1:
        return disabled[0]


def _matches(title, document):
    # Match complete caption components, never a partial filename.
    parts = title.casefold().split(" - ")
    return any(part.strip(" *") in (document.casefold(), document.casefold() + ".rvt") for part in parts)


def _describe(port, window, stack, clean):
    labels, buttons = port.children(window)
    if not buttons or any(not b.text.strip() for b in buttons):
        try:
            texts, buttons = port.automation(window, stack)
            labels = texts or labels
        except Exception:
            buttons = []
    if len(buttons) > 64 or any(not b.text.strip() for b in buttons):
        buttons = []
    title = clean(window.title)[:300]
    table = KNOWN.get(_caption(window.title), {})
    reader = getattr(port, "close_control", None)
    if reader and len(buttons) < 64 and any(_classify(table, b) in ("cancel", "dismiss") for b in buttons):
        if close := reader(window):
            buttons = [*buttons, close]
    choices = [{"index": i, "text": clean(b.text)[:300], "enabled": window.enabled and b.enabled,
                "class": _classify(table, b)} for i, b in enumerate(buttons, 1)]
    text = clean("\n".join(labels))[:1000]
    record = {"process_id": window.pid, "title": title, "text": text,
              "choices": choices, "dialog_digest": _hash([title, text, choices])}
    if not choices:
        record["choices_unreadable"] = True
    return record, buttons


class Dialogs:
    """A port supplies processes, top-level windows, native children and optional UIA controls."""

    def __init__(self, port=None, *, host="127.0.0.1"):
        self.port = port
        self.host = host
        self.document = None

    def _scan(self, secrets, stack, controls, *, escape=False):
        if self.host.casefold() not in ("127.0.0.1", "localhost", "::1"):
            return unknown("nonlocal_bridge")
        if self.port is None and sys.platform != "win32":
            return unknown("not_windows")
        port = self.port or Win32()
        pids = tuple(port.processes())
        if not pids:
            return unknown("no_revit_process")
        try:
            windows = [v for v in port.windows(pids) if v.visible and v.pid in pids]
            mains = {pid: _main([v for v in windows if v.pid == pid]) for pid in pids}
            if len(pids) > 1:
                matches = [m for m in mains.values() if m and self.document and _matches(m.title, self.document)]
                if len(matches) != 1 or not all(mains.values()):
                    return Scan(pids, {"code": "ambiguous_process", "processes": list(pids)})
                main = matches[0]
            else:
                main = mains[pids[0]]
            if not main:
                return unknown("main_window_unidentified", pids)
            windows = [v for v in windows if v.pid == main.pid and v.hwnd != main.hwnd]
            scan = Scan(pids, selected=main.pid, visible=tuple((v.pid, v.hwnd) for v in windows))
            if main.enabled:
                return scan
            popup = port.popup(main)
            window = next((v for v in windows if v.hwnd == popup and v.enabled), None)
            if not window:
                return unknown("popup_unidentified", pids)
            if any(v.owner == main.hwnd and v.enabled and v.hwnd != popup for v in windows):
                return unknown("ambiguous_popup", pids)
            scan.record, buttons = _describe(port, window, stack, Redactor(*secrets).clean_text)
            scan.target = (window.pid, window.hwnd, _hash([main.hwnd, window.title, scan.record["text"],
                                                         [(b.text, b.window_close) for b in buttons]]))

            def current_popup():
                return port.popup(main) == window.hwnd

            if escape:
                def invoke(dispatch):
                    handle = None

                    def activate():
                        nonlocal handle
                        if not port.activate(main):
                            return False
                        handle = port.foreground()
                        return (handle in (main.hwnd, window.hwnd) and port.pid(handle) == main.pid
                                and current_popup() and port.foreground() == handle)

                    dispatch(lambda: port.escape(handle), activate)

                controls.append((Button("Esc", True, invoke), current_popup))
            else:
                controls.extend((button, current_popup) for button in buttons)
            return scan
        except Exception as exc:
            return unknown(type(exc).__name__, pids)

    async def read(self, secrets=(), *, timeout=None):
        return await self._worker(secrets, timeout=timeout)

    async def _worker(self, secrets, *, timeout=None, expected=None, index=None, guard=None, on_sent=None):
        # A provider can ignore Windows timeouts. Keep all COM objects in this
        # bounded daemon worker, even on cancellation or interpreter shutdown.
        deadline = time.monotonic() + min(READ_SECONDS, timeout if timeout is not None else READ_SECONDS)
        loop = asyncio.get_running_loop()
        done = loop.create_future()
        expired = threading.Event()
        dispatch_lock = threading.Lock()
        invoked_at = None

        def deliver(result):
            if not done.done():
                done.set_result(result)

        def work():
            try:
                with ExitStack() as stack:
                    buttons = []
                    escape = index == "escape"
                    result = self._scan(secrets, stack, buttons, escape=escape)
                    if (expected and result.target == expected.target and result.opened
                            and result.record["dialog_digest"] == expected.record["dialog_digest"]
                            and (escape or result.choice(index) and result.choice(index)["enabled"])):
                        button, current_popup = buttons[0 if escape else index - 1]

                        def dispatch(press, final_check=None):
                            nonlocal invoked_at
                            # Only the owning event loop may inspect live card and grant state.
                            checked = threading.Event()
                            allowed = False

                            def authorize():
                                nonlocal allowed
                                try:
                                    if not expired.is_set() and time.monotonic() < deadline and guard():
                                        allowed = True
                                finally:
                                    checked.set()

                            loop.call_soon_threadsafe(authorize)
                            if not checked.wait(max(0., deadline - time.monotonic())) or not allowed:
                                return
                            # Authorization alone is not an attempt. Mark dispatch here, on the
                            # worker, so a provider that hangs inside Invoke still counts once.
                            if not current_popup() or final_check and not final_check():
                                return
                            with dispatch_lock:
                                now = time.monotonic()
                                if expired.is_set() or now >= deadline or invoked_at is not None:
                                    return
                                invoked_at = now
                            if on_sent:
                                loop.call_soon_threadsafe(on_sent)
                            press()

                        button.invoke(dispatch)
            except Exception as exc:
                result = unknown(type(exc).__name__)
            finally:
                _workers.release()
            if not expired.is_set():
                try:
                    loop.call_soon_threadsafe(deliver, result)
                except RuntimeError:  # The event loop has closed.
                    pass

        if not _workers.acquire(False):
            return unknown("reader_busy")
        try:
            threading.Thread(target=work, name="revit-dialog", daemon=True).start()
        except Exception as exc:
            _workers.release()
            return unknown(type(exc).__name__)
        try:
            async with asyncio.timeout_at(loop.time() + max(0., deadline - time.monotonic())):
                result = await done
        except TimeoutError:
            result = unknown("read_timeout")
        finally:
            with dispatch_lock:
                expired.set()
                attempted_at = invoked_at
        result.invoked_at = attempted_at
        return result

    async def press(self, expected, index, secrets, guard, on_sent=None):
        """Re-find, validate and invoke once. Only absence of the original window verifies closure."""
        result = await self._worker(secrets, expected=expected, index=index, guard=guard, on_sent=on_sent)
        if not result.attempted:
            return result, False
        invoked_at = result.invoked_at
        if index == "escape":
            result = await self.read(secrets)
            result.invoked_at = invoked_at
            closed = (result.selected == expected.selected and result.record is None
                      and expected.target[:2] not in result.visible)
            return result, closed
        deadline = invoked_at + CLOSE_SECONDS
        while True:
            result = await self.read(secrets, timeout=deadline - time.monotonic())
            result.invoked_at = invoked_at
            if result.selected != expected.selected or time.monotonic() > deadline:
                return result, False
            if expected.target[:2] not in result.visible:
                return result, True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return result, False
            await asyncio.sleep(min(.1, remaining))


class _Process(c.Structure):
    _fields_ = [("size", w.DWORD), ("usage", w.DWORD), ("pid", w.DWORD), ("heap", c.c_size_t),
                ("module", w.DWORD), ("threads", w.DWORD), ("parent", w.DWORD), ("priority", w.LONG),
                ("flags", w.DWORD), ("exe", w.WCHAR * 260)]


def _function(dll, name, result, *args):
    fn = getattr(dll, name)
    fn.restype, fn.argtypes = result, args
    return fn


class Win32:
    """Toolhelp and user32. EnumWindows and EnumChildWindows preserve front-to-back order."""

    def __init__(self):
        self.kernel = c.WinDLL("kernel32", use_last_error=True)
        u = self.user = c.WinDLL("user32", use_last_error=True)
        self.callback = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
        self.top = _function(u, "EnumWindows", w.BOOL, self.callback, w.LPARAM)
        self.children_of = _function(u, "EnumChildWindows", w.BOOL, w.HWND, self.callback, w.LPARAM)
        self.visible = _function(u, "IsWindowVisible", w.BOOL, w.HWND)
        self.enabled = _function(u, "IsWindowEnabled", w.BOOL, w.HWND)
        self.owner = _function(u, "GetWindow", w.HWND, w.HWND, w.UINT)
        self.set_foreground = _function(u, "SetForegroundWindow", w.BOOL, w.HWND)
        self.foreground = _function(u, "GetForegroundWindow", w.HWND)
        self.post = _function(u, "PostMessageW", w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        self.active_popup = _function(u, "GetLastActivePopup", w.HWND, w.HWND)
        self.thread = _function(u, "GetWindowThreadProcessId", w.DWORD, w.HWND, c.POINTER(w.DWORD))
        self.caption = _function(u, "GetWindowTextW", c.c_int, w.HWND, w.LPWSTR, c.c_int)
        self.kind = _function(u, "GetClassNameW", c.c_int, w.HWND, w.LPWSTR, c.c_int)
        self.style = _function(u, "GetWindowLongW", w.LONG, w.HWND, c.c_int)
        self.system_menu = _function(u, "GetSystemMenu", w.HMENU, w.HWND, w.BOOL)
        self.menu_state = _function(u, "GetMenuState", w.UINT, w.HMENU, w.UINT, w.UINT)
        self.child = _function(u, "IsChild", w.BOOL, w.HWND, w.HWND)
        self.send = _function(u, "SendMessageTimeoutW", c.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM,
                              w.UINT, w.UINT, c.POINTER(c.c_size_t))

    def activate(self, main):
        return self.pid(main.hwnd) == main.pid and self.set_foreground(main.hwnd)

    def escape(self, hwnd):
        # Target the verified window directly. Global keyboard input could land in a different application.
        if self.post(hwnd, 0x0100, 0x1B, 0x00010001):  # WM_KEYDOWN, VK_ESCAPE
            self.post(hwnd, 0x0101, 0x1B, 0xC0010001)   # WM_KEYUP

    def processes(self):
        k = self.kernel
        snapshot = _function(k, "CreateToolhelp32Snapshot", w.HANDLE, w.DWORD, w.DWORD)(2, 0)
        if snapshot == w.HANDLE(-1).value:
            raise c.WinError(c.get_last_error())
        try:
            entry = _Process(size=c.sizeof(_Process))
            first, more = [_function(k, name, w.BOOL, w.HANDLE, c.POINTER(_Process))
                           for name in ("Process32FirstW", "Process32NextW")]
            ok = first(snapshot, c.byref(entry))
            while ok:
                if entry.exe.casefold() == "revit.exe":
                    yield entry.pid
                ok = more(snapshot, c.byref(entry))
            if c.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                raise c.WinError(c.get_last_error())
        finally:
            _function(k, "CloseHandle", w.BOOL, w.HANDLE)(snapshot)

    def pid(self, hwnd):
        pid = w.DWORD()
        self.thread(hwnd, c.byref(pid))
        return pid.value

    def _handles(self, parent=None):
        handles = []

        @self.callback
        def add(hwnd, _):
            handles.append(hwnd)
            return True

        if parent:
            self.children_of(parent, add, 0)
        elif not self.top(add, 0):
            raise c.WinError(c.get_last_error())
        return handles

    def windows(self, processes):
        for hwnd in self._handles():
            if (pid := self.pid(hwnd)) in processes and self.visible(hwnd):
                title = c.create_unicode_buffer(4096)
                self.caption(hwnd, title, len(title))
                yield Window(hwnd, pid, title.value, self.owner(hwnd, 4) or 0, bool(self.enabled(hwnd)))

    def popup(self, main):
        hwnd = self.owner(main.hwnd, 6)  # GW_ENABLEDPOPUP
        if (hwnd and hwnd != main.hwnd and hwnd == self.active_popup(main.hwnd)
                and not self.enabled(main.hwnd) and self.visible(hwnd) and self.enabled(hwnd)):
            # Recheck at dispatch too, including owned windows from a different process.
            if any(other != hwnd and self.owner(other, 4) == main.hwnd and self.visible(other)
                   and self.enabled(other) for other in self._handles()):
                return None
            return hwnd

    def _text(self, hwnd):
        # GetWindowText cannot read another process's control text. WM_GETTEXT
        # is marshalled by user32. Abort on a hung recipient.
        buf = c.create_unicode_buffer(4096)
        if self.send(hwnd, 0x000D, len(buf), c.addressof(buf), 0x0002, 120, None):
            return buf.value
        return ""

    def children(self, window):
        labels, buttons = [], []
        for hwnd in self._handles(window.hwnd):
            if not self.visible(hwnd) or self.pid(hwnd) != window.pid:
                continue
            name = c.create_unicode_buffer(256)
            self.kind(hwnd, name, len(name))
            if name.value.casefold() == "static":
                labels.append(self._text(hwnd))
            elif name.value.casefold() == "button" and self.style(hwnd, -16) & 15 in (0, 1, 14, 15):
                text = self._text(hwnd)

                def click(dispatch, handle=hwnd, label=text):
                    if (self.child(window.hwnd, handle) and self.pid(handle) == window.pid
                            and self.visible(handle) and self.enabled(handle) and self.enabled(window.hwnd)
                            and self._text(handle) == label):
                        dispatch(lambda: self.send(handle, 0x00F5, 0, 0, 0x0002, 500, None))  # BM_CLICK

                buttons.append(Button(text, bool(self.enabled(hwnd)), click))
        return labels, buttons

    def close_control(self, window):
        # Only the window's own enabled SC_CLOSE command. Never infer it from a glyph or position.
        hwnd = window.hwnd

        def available():
            if (self.pid(hwnd) == window.pid and self.visible(hwnd) and self.enabled(hwnd)
                    and self.style(hwnd, -16) & 0x80000):  # WS_SYSMENU
                menu = self.system_menu(hwnd, False)
                return menu and not self.menu_state(menu, 0xF060, 0) & 3  # disabled, grayed or absent

        def invoke(dispatch):
            if available():
                dispatch(lambda: self.send(hwnd, 0x0112, 0xF060, 0, 0x0002, 500, None))  # WM_SYSCOMMAND

        if available():
            return Button("Close", True, invoke, window_close=True)

    def automation(self, window, stack):
        return _Automation(stack).children(window)


def _guid(value):
    return c.create_string_buffer(uuid.UUID(value).bytes_le)


class _Automation:
    """Minimal UIAutomationClient.h bindings. Vtable indices include IUnknown.

    Keep references in the same MTA until traversal and any one Invoke finish.
    Use the control view and skip title bars (including the non-client Close).
    """
    BUTTON, TEXT, TITLE_BAR = 50000, 50020, 50037
    INVOKE_PATTERN = 10000

    def __init__(self, stack):
        self.stack = stack
        ole = c.OleDLL("ole32")
        ole.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
        stack.callback(_function(ole, "CoUninitialize", None))
        self.free = _function(c.WinDLL("oleaut32"), "SysFreeString", None, c.c_void_p)
        self.length = _function(c.WinDLL("oleaut32"), "SysStringLen", w.UINT, c.c_void_p)
        obj = c.c_void_p()
        ole.CoCreateInstance(_guid("ff48dba4-60ef-4201-aa87-54103eef594e"), None, 1,
                             _guid("30cbe57d-d9d0-452a-ab13-7ac5ac4825ee"), c.byref(obj))
        self.uia = self.keep(obj)
        self.walker = self.pointer(self.uia, 14)  # ControlViewWalker
        self.remaining = 256

    @staticmethod
    def call(obj, slot, *args):
        if not obj:
            raise ValueError("Missing COM interface")
        table = c.cast(obj, c.POINTER(c.POINTER(c.c_void_p))).contents
        fn = c.WINFUNCTYPE(c.c_long, c.c_void_p, *(type(a) for a in args))(table[slot])
        result = fn(obj, *args)
        if result < 0:
            raise OSError(result)

    def keep(self, obj):
        if obj:
            self.stack.callback(self.call, obj, 2)  # Release
        return obj

    def pointer(self, obj, slot, *args):
        value = c.c_void_p()
        self.call(obj, slot, *args, c.pointer(value))
        return self.keep(value)

    def number(self, element, slot):
        value = c.c_int()
        self.call(element, slot, c.pointer(value))
        return value.value

    def name(self, element):
        value = c.c_void_p()
        self.call(element, 23, c.pointer(value))  # CurrentName (BSTR)
        if not value:
            return ""
        try:
            return c.wstring_at(value, min(4096, self.length(value)))
        finally:
            self.free(value)

    def walk(self, parent, pid, depth=0):
        node = self.pointer(self.walker, 4, parent)  # GetFirstChildElement
        while node:
            self.remaining -= 1
            if self.remaining < 0 or depth > 24:
                raise ValueError("UIA tree limit")
            kind = self.number(node, 21)  # CurrentControlType
            if kind != self.TITLE_BAR and self.number(node, 20) == pid:
                if kind in (self.BUTTON, self.TEXT):
                    if not self.number(node, 38):  # CurrentIsOffscreen
                        yield kind, node
                else:
                    yield from self.walk(node, pid, depth + 1)
            node = self.pointer(self.walker, 6, node)  # GetNextSiblingElement

    def children(self, window):
        root = self.pointer(self.uia, 6, w.HWND(window.hwnd))  # ElementFromHandle
        labels, buttons = [], []
        for kind, element in self.walk(root, window.pid):
            text = self.name(element)
            if kind == self.TEXT:
                labels.append(text)
                continue

            def invoke(dispatch, node=element, label=text):
                iid = _guid("fb377fbe-8ea6-46d5-9c73-6499642d3059")
                pattern = self.pointer(node, 14, c.c_int(self.INVOKE_PATTERN), c.cast(iid, c.c_void_p))
                if (pattern and self.number(node, 28) and not self.number(node, 38)
                        and self.name(node) == label):
                    dispatch(lambda: self.call(pattern, 3))  # IUIAutomationInvokePattern::Invoke

            buttons.append(Button(text, bool(self.number(element, 28)), invoke))
        return labels, buttons
