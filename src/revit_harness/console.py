"""Terminal rendering and the line-oriented session driver."""
import asyncio
import json
import logging
import os
import queue
import re
import signal
import sys
import threading
import time
import traceback
from contextlib import aclosing, contextmanager
from pathlib import Path

from revit_bridge.capabilities.scalars import BOOLEAN_TYPES, NUMERIC_TYPES

from revit_harness.cards import card_json, checked_lines, escape_controls, stored_spec
from revit_harness.config_file import ConfigError
from revit_harness.driver import raise_for_status
from revit_harness.context import file_image
from revit_harness.errors import ApiError
from revit_harness.events import Event, to_json
from revit_harness.service import Approvals, Service


_TERMINAL_CONTROLS = {code: json.dumps(chr(code))[1:-1] for code in (*range(32), *range(127, 160))}
_TERMINAL_CONTROLS.update({ord("\n"): "\n", ord("\t"): "    "})


EXIT_FLUSH_SECONDS = 1.0  # how long a server waits at exit for its queued diagnostics
DIAGNOSTIC_QUEUE = 1000  # diagnostics a server holds for a client that reads stderr slowly


def terminal_text(text):
    return text.translate(_TERMINAL_CONTROLS)


def _write_diagnostic(fd, text):
    data = memoryview((text + "\n").encode("utf-8", errors="backslashreplace"))
    while data:
        size = os.write(fd, data)
        if not size:
            raise OSError("Incomplete diagnostic write")
        data = data[size:]


def _question_field(text):
    return escape_controls(text.replace("\t", " "))


def _counts(data):
    return "  ".join(f"{k}={data[k] if data[k] is not None else '?'}"
                     for k in ("calls", "input", "output", "cache_read", "cache_write", "ms") if k in data)


def console_card(data):
    fields = stored_spec(data["spec"]).card_fields()
    if data["card"] != "\n".join(fields):
        raise ApiError(422, "invalid_spec", "The displayed card does not match its fields.")
    report = data.get("reconcile") or {}
    fields.append("Reconcile: " + ("ready" if report.get("ready") else "not ready"))
    for item in [*data["errors"], *report.get("conflicts", []), *report.get("questions", []),
                 *report.get("interpretations_required", [])]:
        fields.append("  " + card_json(item))
    return checked_lines(fields)


def _call_number(raw):
    if not re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", raw):
        raise ValueError(f"Expected a plain ASCII decimal, got {raw!r}.")
    return float(raw) if "." in raw else int(raw)


def _unique_params(pairs):
    params = {}
    for name, value in pairs:
        if name in params:
            raise ValueError(f"Duplicate parameter {name!r}.")
        params[name] = value
    return params


class Output:
    def __init__(self, args, redactor):
        self.json = args.json
        self.debug = args.debug
        self.redactor = redactor
        self.in_text = False
        self.held_tokens = []
        self.queued = None  # diagnostics waiting for the writer thread (see background)
        self._closed = False

    def background(self, size=DIAGNOSTIC_QUEUE):
        """Write diagnostics from a daemon thread. A server whose client stopped reading stderr
        would otherwise block in the write, inside the event loop. When the queue is full the
        diagnostic is dropped: the turn matters more than its log line."""
        if self.queued is None:
            try:
                fd = os.dup(2)
            except OSError:
                self._closed = True
                return self
            self.queued = queue.Queue(maxsize=size)
            threading.Thread(target=self._drain, args=(fd,), name="revit-harness-diagnostics", daemon=True).start()
        return self

    def flush(self, seconds=EXIT_FLUSH_SECONDS):
        """Wait until the queued diagnostics are written, at most ``seconds``: a startup error must
        reach the owner, and a reader that stopped reading must not hold the exit."""
        if self.queued is None or self._closed:
            return
        deadline = time.monotonic() + seconds
        while self.queued.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.01)
        self._closed = True
        if self.queued.unfinished_tasks:
            while True:
                try:
                    self.queued.get_nowait()
                except queue.Empty:
                    break
                self.queued.task_done()
        try:
            self.queued.put_nowait(None)
        except queue.Full:
            pass  # a producer already in diagnostic woke the closing writer

    def _drain(self, fd):
        try:
            while True:
                text = self.queued.get()
                try:
                    if self._closed or text is None:
                        return
                    _write_diagnostic(fd, text)
                except Exception:
                    pass  # a reader that went away, or a closed stream
                finally:
                    self.queued.task_done()
        finally:
            os.close(fd)

    def line(self, text, *, dim=False, reset=False):
        self.end_text()
        text = terminal_text(self.redactor.clean(text))
        if sys.stdout.isatty():
            if reset:
                text = "\033[0m" + text
            elif dim and "NO_COLOR" not in os.environ:
                text = f"\033[2m{text}\033[0m"
        print(text, flush=True)

    def token(self, token):
        self.held_tokens.append(token)
        self.flush_tokens(final=False)
        self.in_text = True

    def flush_tokens(self, *, final):
        deltas = self.redactor.flush_tokens(self.held_tokens, final=final)
        if self.json:
            for delta in deltas:
                print(to_json(Event("token", delta)), flush=True)
        elif deltas:
            sys.stdout.write(terminal_text("".join(deltas)))
            sys.stdout.flush()

    def end_text(self):
        if self.in_text:
            self.flush_tokens(final=True)
            if not self.json:
                print(flush=True)
            self.in_text = False

    def state(self, state, **data):
        if self.json:
            self.event(Event("cli", {"state": state, **data}))

    def diagnostic(self, message):
        if self._closed:
            return
        try:
            text = terminal_text(self.redactor.clean(message))
            if self.queued is not None:
                self.queued.put_nowait(text)
            else:
                print(text, file=sys.stderr, flush=True)
        except (OSError, ValueError, queue.Full):
            pass  # a reader that went away or stopped reading must not fail the turn that only wanted to log

    @contextmanager
    def logs(self, *extra_names):
        """Route library warnings, including exception diagnostics, through the same redactor."""
        output = self

        class Handler(logging.Handler):
            def emit(self, record):
                try:  # a record that cannot be formatted must never raise into the code that logged it
                    output.diagnostic(self.format(record) if output.debug else record.getMessage())
                except Exception:
                    pass

        handler = Handler()
        loggers = [logging.getLogger(name) for name in ("revit_harness", "revit_bridge", *extra_names)]
        previous = [(logger.handlers, logger.propagate) for logger in loggers]
        try:
            for logger in loggers:
                logger.handlers, logger.propagate = [handler], False
            yield
        finally:
            for logger, (handlers, propagate) in zip(loggers, previous):
                logger.handlers, logger.propagate = handlers, propagate
            handler.close()

    def failure(self, exc):
        self.end_text()
        message = str(exc)
        unreachable = isinstance(exc, ApiError) and exc.payload["error"] == "revit_unreachable"
        if unreachable:
            endpoint = exc.payload.get("endpoint")
            where = f" at {endpoint}" if endpoint else ""
            message = f"Revit add-in unreachable{where}. {message}"
        if self.debug:
            message += "\n" + "".join(traceback.format_exception(exc)).rstrip()
        self.diagnostic(message)
        if isinstance(exc, ApiError):
            return 5 if unreachable else 2
        return 2 if isinstance(exc, (ConfigError, OSError, ValueError)) else 4

    def event(self, event):
        name, data = event.name, event.data
        if name == "token":
            self.token(data)
        elif self.json:
            self.end_text()
            print(to_json(Event(name, self.redactor.clean(data))), flush=True)
            if name == "error":
                self.diagnostic(data["detail"])
        elif name == "stage":
            self.line(f"[{data['role']}  {data['model']}] {data['status']}", dim=True)
        elif name == "tool" and data["status"] != "running":
            self.line(f"  tool {data['name']}  {data.get('ms', 0)} ms  {data['status']}", dim=True)
        elif name == "usage":
            self.line(f"  usage {data['role']}  {data['model']}  {_counts(data)}", dim=True)
        elif name == "spec":
            self.line(console_card(data), reset=True)
        elif name == "questions":
            for i, q in enumerate(data["questions"], 1):
                self.line(f"{i}. {_question_field(q['text'])} [{_question_field(q['id'])}]")
                for j, opt in enumerate(q["options"], 1):
                    self.line(f"   {j}) {_question_field(opt['label'])}")
                if q.get("multiple"):
                    self.line("   Separate multiple choices with commas.")
                if q.get("allow_other"):
                    self.line("   Or type another answer.")
        elif name == "execution":
            self.line("Execution: " + json.dumps(data, ensure_ascii=False))
        elif name == "error":
            self.end_text()
            self.diagnostic(data["detail"])
        elif name == "done":
            self.end_text()


@contextmanager
def _sigint(handler):
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.signal(signal.SIGINT, handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


class Console:
    def __init__(self, harness, args, output, reader):
        self.args = args
        self.out = output
        self.reader = reader
        self.attachments = self.read_context() if args.command in ("run", "chat") else []
        approvals = Approvals.cli(getattr(args, "confirm", None), reader.isatty())
        self.service = Service(harness, approvals, run_label=args.label,
                               on_decision=self.show_decision)
        self.usage = harness.ports.call_log.totals
        self.unattended = approvals.mode == "unattended"
        self.thread_id = None
        self.status = {}
        self.card_event = None
        self.outcome = "answered"

    def read_context(self):
        args = self.args
        items = []
        if args.context_json is not None:
            if args.context_json == "-":
                if getattr(args, "message", None) == "-":
                    raise ConfigError("Choose stdin for either the message or the context.")
                raw = self.reader.readline() if args.command == "chat" else "".join(iter(self.reader.readline, ""))
            else:
                raw = Path(args.context_json).read_text(encoding="utf-8-sig")
            items = json.loads(raw)
            if not isinstance(items, list):
                raise ConfigError("--context-json needs a list of raw items.")
        if args.elements is not None:
            try:
                ids = [int(part) for part in args.elements.split(",")]
            except ValueError:
                raise ConfigError("--elements needs comma-separated integer IDs.") from None
            items.append({"type": "elements", "ids": ids})
        if len(args.image) > 4:
            raise ConfigError("At most four images per turn.")
        items.extend(file_image(path) for path in args.image)
        return items

    def show_decision(self, decision, who):
        self.out.state("confirmation", decision=decision, confirmed_by=who)

    def read_line(self, prompt=""):
        with _sigint(signal.default_int_handler):
            if prompt and self.reader.isatty():
                print(prompt, file=sys.stderr, end="", flush=True)
            line = self.reader.readline()
            if not line:
                raise EOFError
            return line.rstrip("\r\n")

    async def turn(self, stream, *, message_turn=False):
        code = 0
        proposed = False
        call_card_shown = False
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        interrupted = False

        def cancel(signum, frame):
            nonlocal interrupted
            interrupted = True
            def interrupt():
                if not self.thread_id or not self.service.cancel_turn(self.thread_id):
                    task.cancel()
            loop.call_soon_threadsafe(interrupt)

        def display(event):
            nonlocal code, proposed, call_card_shown
            data = event.data
            if event.name == "spec":
                self.card_event = data
                proposed = True
            if event.name == "error":
                code = code or (5 if data.get("error") == "revit_unreachable" else 4)
            if event.name == "execution":
                if data.get("error") == "revit_unreachable":
                    code = 5
            if event.name == "tool" and data["status"] == "error":
                try:
                    result = json.loads(data.get("preview", ""))
                except ValueError:
                    result = {}
                if isinstance(result, dict) and result.get("error") == "revit_unreachable":
                    code = 5
            self.out.event(event)
            if event.name == "done" and self.args.command == "call" and proposed and not call_card_shown:
                self.out.state("card", **self.card_event)
                call_card_shown = True

        try:
            with _sigint(cancel):
                async with aclosing(stream):
                    async for frame in stream:
                        self.thread_id = frame["thread_id"]
                        if frame["event"] == "turn_completed":
                            self.status = frame["data"]
                            if self.status.get("code") == "turn_interrupted":
                                raise KeyboardInterrupt
                        else:
                            display(Event(frame["event"], frame["data"]))
        except (KeyboardInterrupt, asyncio.CancelledError) as exc:
            if isinstance(exc, asyncio.CancelledError):
                if not interrupted:
                    raise
                task.uncancel()
            self.out.diagnostic("Turn cancelled.")
            self.out.state("cancelled")
            self.outcome = "cancelled"
            return 130
        finally:
            self.out.end_text()
        raise_for_status(self.status)
        if self.status.get("code") == "execution_failed":
            code = 4
        form = self.status.get("form")
        pending = self.service.has_pending_card(self.thread_id)
        if code == 5:
            self.out.diagnostic("Revit add-in became unreachable during the turn.")
        if form:
            self.out.state("form", form=form)
        if pending and self.card_event and not call_card_shown and (message_turn or proposed):
            self.out.state("card", **self.card_event)
        if code:
            self.outcome = "error"
        elif refusal := self.status.get("refusal"):
            self.refuse_confirmation(refusal, "Unattended confirmation refused" if self.unattended else "Confirmation refused")
            return 6
        elif proposed and pending and message_turn and self.args.command == "chat" and self.unattended:
            return await self.confirm(True)
        elif form or pending:
            self.outcome = "form" if form else "card"
        else:
            self.outcome = "not_ready" if message_turn and proposed else "answered"
        return code

    async def message(self, text, items=()):
        attachments, self.attachments = self.attachments, []
        return await self.turn(self.service.turn_start(self.thread_id, text, context=[*attachments, *items]),
                               message_turn=True)

    async def answer(self, replies):
        return await self.turn(self.service.turn_answer(self.thread_id, replies), message_turn=True)

    def refuse_confirmation(self, reason, message):
        self.out.state("confirmation", decision="refused", confirmed_by=None, reason=reason)
        self.out.diagnostic(f"{message} ({reason}).")
        self.outcome = "refused"

    async def confirm(self, yes):
        decision = "approve" if yes else "decline"
        code = await self.turn(self.service.approval_respond(self.thread_id, decision))
        if not yes and not code:
            self.card_event = None
            self.outcome = "declined"
        return code

    async def answer_forms(self, code):
        while not code and (form := self.status.get("form")):
            if not self.reader.isatty():
                return 3
            try:
                replies = [self.read_line(f"Answer {i + 1}> ") for i in range(len(form["questions"]))]
            except EOFError:
                return 3
            code = await self.answer(replies)
        return code

    async def call_params(self):
        args = self.args
        params = {}
        if args.params_json is not None:
            raw = ("".join(iter(self.reader.readline, "")) if args.params_json == "-" else
                   Path(args.params_json).read_text(encoding="utf-8-sig"))
            params = json.loads(raw, object_pairs_hook=_unique_params, parse_float=_call_number, parse_constant=_call_number)
            if not isinstance(params, dict):
                raise ValueError("--params-json requires a JSON object")
        if args.param:
            kinds = await self.service.parameter_types(args.tool)
            for arg in args.param:
                name, sep, raw = arg.partition("=")
                if not sep or not name or name in params:
                    raise ValueError("Supply each parameter once as name=value.")
                kind, value = kinds.get(name), raw
                if kind in NUMERIC_TYPES:
                    value = _call_number(raw)
                    if kind in ("int", "integer") and isinstance(value, float):
                        raise ValueError(f"{name} expects {kind}, got {raw!r}.")
                elif kind in BOOLEAN_TYPES and raw.lower() in ("true", "false"):
                    value = raw.lower() == "true"
                params[name] = value
        return params

    async def call(self):
        args = self.args
        try:
            return await self.turn(self.service.call(args.tool, await self.call_params(), args.task, args.dry_run))
        except (ApiError, OSError, ValueError) as exc:
            error = exc.payload["error"] if isinstance(exc, ApiError) else "invalid_args"
            self.outcome = "refused" if error == "selection_target" else "error"
            self.out.event(Event("error", {"detail": str(exc), "error": error}))
            codes = {"invalid_choice": 3, "invalid_spec": 4, "revit_unreachable": 5, "selection_target": 6}
            return codes.get(error, 4 if self.card_event else 2)

    async def run(self):
        self.thread_id = (await self.service.thread_start())["thread_id"]
        text = "".join(iter(self.reader.readline, "")) if self.args.message == "-" else self.args.message
        code = await self.answer_forms(await self.message(text))
        if code or not self.card_event:
            return code
        if self.args.confirm == "yes":
            return await self.confirm(True)
        pending = self.service.has_pending_card(self.thread_id)
        if pending and self.args.confirm == "ask" and self.reader.isatty():
            try:
                yes = self.read_line("Run this? [y/N] ").strip().casefold() in ("yes", "y")
            except EOFError:
                yes = False
            return await self.answer_forms(await self.confirm(yes))
        if pending:
            self.out.state("confirmation", decision="never", confirmed_by=None)
        return 0

    def command(self, line, replies):
        if self.args.json:
            try:
                cmd = json.loads(line)
            except ValueError:
                raise ConfigError("Expected one JSON command per line.") from None
            if (isinstance(cmd, dict) and cmd.keys() == {"message", "context"}
                    and isinstance(cmd["message"], str) and isinstance(cmd["context"], list)):
                return "attached_message", cmd
            if not isinstance(cmd, dict) or len(cmd) != 1:
                raise ConfigError("Expected one command field.")
            [(name, value)] = cmd.items()
            if ((name in ("profile", "message") and isinstance(value, str))
                    or (name == "confirm" and type(value) is bool) or (name == "quit" and value is True)
                    or (name == "answers" and isinstance(value, list) and all(isinstance(v, str) for v in value))):
                return name, value
            raise ConfigError("Invalid JSON command or value.")
        cmd = line.strip()
        if cmd in ("/quit", "/usage", "/card"):
            return cmd[1:], None
        if cmd == "/profile" or cmd.startswith("/profile "):
            return "profile", cmd[8:].strip()
        if cmd in ("/yes", "/no"):
            return "confirm", cmd != "/no"
        form = self.status.get("form")
        if form and form.get("questions"):
            replies.append(line)
            if len(replies) < len(form["questions"]):
                return "next", None
            return "answers", list(replies)
        if cmd == "y" and self.service.has_pending_card(self.thread_id):
            return "confirm", True
        return "message", line

    async def chat(self):
        self.thread_id = (await self.service.thread_start())["thread_id"]
        replies = []
        while True:
            self.out.state("ready")
            try:
                line = self.read_line("" if self.args.json else "harness> ")
            except (EOFError, KeyboardInterrupt):
                return 0
            try:
                cmd, value = self.command(line, replies)
                if cmd == "quit":
                    return 0
                if cmd == "next":
                    continue
                if cmd == "answers":
                    replies.clear()
                    code = await self.answer(value)
                elif cmd == "attached_message":
                    replies.clear()
                    code = await self.message(value["message"], value["context"])
                elif cmd == "message":
                    replies.clear()
                    code = await self.message(value)
                elif cmd == "confirm":
                    code = await self.confirm(value)
                    if code == 6 and not self.unattended:
                        continue
                else:
                    self.show(cmd, value)
                    continue
                if code not in (0, 4, 130):
                    return code
            except (ApiError, ConfigError) as exc:
                code = self.out.failure(exc)
                self.out.state("invalid", detail=str(exc), exit_code=code)
                if code == 5:
                    return code

    def show(self, cmd, value):
        if cmd == "profile":
            self.service.configure_thread(self.thread_id, value, self.args.lang)
            self.out.state("profile", profile=value)
            if not self.args.json:
                self.out.line("Profile: " + value)
        elif cmd == "card":
            if self.service.has_pending_card(self.thread_id):
                self.out.event(Event("spec", self.card_event))
            else:
                self.out.line("No ready card.")
        elif cmd == "usage":
            totals = self.usage(self.thread_id)
            for row in totals:
                self.out.line(f"{row['role']}  {row['model']}  {_counts(row)}")
            if not totals:
                self.out.line("No model calls.")
