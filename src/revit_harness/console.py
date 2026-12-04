"""Terminal rendering and the line-oriented session driver."""
import asyncio
import json
import logging
import os
import re
import signal
import sys
import threading
import traceback
from contextlib import aclosing, contextmanager

from revit_harness import auto
from revit_harness.config_file import ConfigError
from revit_harness.engine import MAX_MESSAGE_CHARS, answers_for
from revit_harness.errors import ApiError
from revit_harness.events import Event, to_json
from revit_harness.llm import clean_surrogates


def _counts(data):
    return "  ".join(f"{k}={data[k] if data[k] is not None else '?'}"
                     for k in ("calls", "input", "output", "cache_read", "cache_write", "ms") if k in data)


class Output:
    def __init__(self, args, redactor):
        self.json = args.json
        self.debug = args.debug
        self.redactor = redactor
        self.in_text = False
        self.held_tokens = []

    def line(self, text, *, dim=False):
        self.end_text()
        text = self.redactor.clean(text)
        if dim and sys.stdout.isatty() and "NO_COLOR" not in os.environ:
            text = f"\033[2m{text}\033[0m"
        print(text, flush=True)

    def token(self, token):
        self.held_tokens.append(token)
        self.flush_tokens(final=False)
        self.in_text = True

    def flush_tokens(self, *, final):
        if not self.held_tokens:
            return
        text = "".join(self.held_tokens)
        safe = self.redactor.clean_text(text, final=final)
        if safe is None:
            return
        if self.json:
            deltas = self.held_tokens if clean_surrogates(text) == safe else [safe]
            for delta in deltas:
                print(to_json(Event("token", delta)), flush=True)
        else:
            sys.stdout.write(safe)
            sys.stdout.flush()
        self.held_tokens.clear()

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
        print(self.redactor.clean(message), file=sys.stderr, flush=True)

    @contextmanager
    def logs(self):
        """Route library warnings, including exception diagnostics, through the same redactor."""
        output = self

        class Handler(logging.Handler):
            def emit(self, record):
                output.diagnostic(self.format(record) if output.debug else record.getMessage())

        handler = Handler()
        loggers = [logging.getLogger(name) for name in ("revit_harness", "revit_bridge")]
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
            self.line(data["card"])
            report = data.get("reconcile") or {}
            self.line("Reconcile: " + ("ready" if report.get("ready") else "not ready"))
            for item in [*data["errors"], *report.get("conflicts", []), *report.get("questions", []),
                         *report.get("interpretations_required", [])]:
                self.line("  " + json.dumps(item, ensure_ascii=False))
            if data.get("reconcile_error"):
                self.line("  " + json.dumps(data["reconcile_error"], ensure_ascii=False))
        elif name == "questions":
            for i, q in enumerate(data["questions"], 1):
                self.line(f"{i}. {q['text']}")
                for j, opt in enumerate(q["options"], 1):
                    self.line(f"   {j}) {opt['label']}")
                if q.get("multiple"):
                    self.line("   Separate multiple choices with commas.")
                if q.get("allow_other"):
                    self.line("   Or type another answer.")
        elif name == "ask_selection":
            self.line(data["selection"]["prompt"])
        elif name == "plan":
            for i, step in enumerate(data["steps"], 1):
                self.line(f"{i}. {step['title']} [{step['status']}]")
        elif name == "review":
            self.line(f"Review ({data['verdict']}): {data['note']}")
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
    def __init__(self, harness, args, output, reader, policy=None):
        self.h = harness
        self.s = harness.session()
        self.args = args
        self.out = output
        self.reader = reader
        if policy is None and getattr(args, "confirm", None) == "yes":
            policy = auto.Policy.from_env(store=harness.ports.revit.store)
        self.policy = policy
        self.profile = harness.profile
        self.card_event = None
        self.last_message = None
        self.outcome = "answered"

    def read_line(self, prompt=""):
        with _sigint(signal.default_int_handler):
            if prompt and self.reader.isatty():
                print(prompt, file=sys.stderr, end="", flush=True)
            line = self.reader.readline()
            if not line:
                raise EOFError
            return line.rstrip("\r\n")

    async def turn(self, stream, *, message_turn=False, stop_after_plan_report=False):
        stages = []
        code = 0
        refusal = None
        proposed = False
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        interrupted = False

        def cancel(signum, frame):
            nonlocal interrupted
            interrupted = True
            loop.call_soon_threadsafe(task.cancel)

        async def displayed():
            nonlocal code, proposed
            async for event in stream:
                data = event.data
                if event.name == "stage":
                    if data["status"] == "start":
                        stages.append(data)
                    else:
                        stages.pop()
                if event.name == "spec":
                    self.card_event = data
                    proposed = True
                    if (data.get("reconcile_error") or {}).get("error") == "revit_unreachable":
                        code = 5
                if event.name == "error":
                    code = code or 4
                if event.name == "execution" and data.get("error") == "revit_unreachable":
                    code = 5
                if event.name == "tool" and data["status"] == "error":
                    try:
                        result = json.loads(data.get("preview", ""))
                    except ValueError:
                        result = {}
                    if isinstance(result, dict) and result.get("error") == "revit_unreachable":
                        code = 5
                self.out.event(event)
                yield event
                if stop_after_plan_report and event.name == "token":
                    # The supervisor has committed its verdict. Close before the next planner segment.
                    break

        try:
            with _sigint(cancel):
                async with aclosing(stream), aclosing(displayed()) as events:
                    if message_turn and self.policy is not None:
                        refusal = await auto.decide(self.h, self.s, events, self.last_message, self.policy)
                    else:
                        async for _ in events:
                            pass
        except (KeyboardInterrupt, asyncio.CancelledError) as exc:
            if isinstance(exc, asyncio.CancelledError):
                if not interrupted:
                    raise
                task.uncancel()
            for stage in reversed(stages):
                self.out.event(Event("stage", {"role": stage["role"], "model": stage["model"], "status": "end"}))
            # A provider requires a tool response for every ID in the preceding
            # assistant message. A cancelled tool can have an unknown outcome.
            replied = set()
            for message in reversed(self.s.history):
                if message["role"] == "tool":
                    replied.add(message["tool_call_id"])
                    continue
                for call in message.get("tool_calls", []):
                    if call["id"] not in replied:
                        self.s.add({"role": "tool", "tool_call_id": call["id"],
                                    "content": '{"error":"turn_interrupted"}'})
                break
            self.out.diagnostic("Turn cancelled.")
            self.out.state("cancelled")
            self.outcome = "cancelled"
            return 130
        finally:
            self.out.end_text()
        form = self.h.pending_form(self.s)
        pending = self.h.pending(self.s)
        if code == 5:
            self.out.diagnostic("Revit add-in became unreachable during the turn.")
        if form:
            self.out.state("form", form=form)
        if pending:
            self.out.state("card", **self.card_event)
        if code:
            self.outcome = "error"
        elif refusal and self.card_event is not None:
            self.out.state("confirmation", decision="refused", confirmed_by=None, reason=refusal)
            self.out.diagnostic(f"Unattended confirmation refused ({refusal}).")
            self.outcome = "refused"
            return 6
        elif form or pending:
            self.outcome = "form" if form else "card"
        else:
            self.outcome = "not_ready" if message_turn and proposed else "answered"
        return code

    async def message(self, text, answers=None):
        if answers is None:
            self.last_message = text
        language = self.args.lang or ("zh" if re.search(r"[\u3400-\u9fff]", text) else "en")
        stream = self.h.message(self.s, text, answers=answers, language=language,
                                profile=self.profile, run_label=self.args.label)
        return await self.turn(stream, message_turn=True)

    async def answer(self, replies):
        form = self.h.pending_form(self.s)
        answers = answers_for(form, replies)
        # Send the visible labels, even when the user typed option numbers.
        text = "\n".join(f"{i}. {q['text']} " + ", ".join(item["label"] for item in answers["items"]
                         if item["id"] == q["id"]) for i, q in enumerate(form["questions"], 1))
        return await self.message(text[:MAX_MESSAGE_CHARS], answers)

    async def confirm(self, yes, *, unattended=False):
        plan = self.s.plan
        resume_report = yes and plan and plan.confirmed and plan.receipt is not None
        if not (self.h.pending(self.s) or resume_report):
            raise ApiError(422, "invalid_spec", "There is no ready card.")
        who = "designer:cli-yes" if unattended else "designer:cli"
        self.out.state("confirmation", decision="confirm" if yes else "decline", confirmed_by=who if yes else None)
        if not yes:
            await self.h.decline(self.s)
            self.card_event = None
            self.outcome = "declined"
            return 0
        stream = self.h.confirm(self.s, confirmed_by=who, run_label=self.args.label, profile=self.profile)
        return await self.turn(stream, stop_after_plan_report=bool(unattended and self.s.plan and self.s.plan.current))

    async def answer_forms(self, code):
        while not code and (form := self.h.pending_form(self.s)):
            if not self.reader.isatty() or form.get("selection"):
                return 3
            try:
                replies = [self.read_line(f"Answer {i + 1}> ") for i in range(len(form["questions"]))]
            except EOFError:
                return 3
            code = await self.answer(replies)
        return code

    async def run(self):
        text = "".join(iter(self.reader.readline, "")) if self.args.message == "-" else self.args.message
        code = await self.answer_forms(await self.message(text))
        if code or not self.card_event:
            return code
        if self.args.confirm == "yes":
            plan = self.s.plan if self.s.plan and self.s.plan.current else None
            code = await self.confirm(True, unattended=True)
            if plan and len(plan.steps) > 1 and not code:
                note = "Only the first card was confirmed. Use chat for a multi-step session."
                self.out.state("plan", plan=plan.event(), note=note)
                if not self.args.json:
                    self.out.line(note)
                self.outcome = "plan"
                return 0
            return await self.answer_forms(code)
        pending = self.h.pending(self.s)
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
            if not isinstance(cmd, dict) or len(cmd) != 1:
                raise ConfigError("Expected one command field.")
            [(name, value)] = cmd.items()
            if ((name in ("profile", "message") and isinstance(value, str))
                    or (name == "confirm" and type(value) is bool) or (name == "quit" and value is True)
                    or (name == "answers" and isinstance(value, list) and all(isinstance(v, str) for v in value))):
                return name, value
            raise ConfigError("Invalid JSON command or value.")
        cmd = line.strip()
        if cmd in ("/quit", "/usage", "/plan", "/card"):
            return cmd[1:], None
        if cmd == "/profile" or cmd.startswith("/profile "):
            return "profile", cmd[8:].strip()
        if cmd in ("/yes", "/no"):
            return "confirm", cmd != "/no"
        form = self.h.pending_form(self.s)
        if form and form.get("questions"):
            replies.append(line)
            if len(replies) < len(form["questions"]):
                return "next", None
            return "answers", list(replies)
        if cmd == "y" and self.h.pending(self.s):
            return "confirm", True
        return "message", line

    async def chat(self):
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
                elif cmd == "message":
                    replies.clear()
                    code = await self.message(value)
                elif cmd == "confirm":
                    code = await self.confirm(value)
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
            try:
                self.profile = self.h.registry.profile(value)
            except KeyError:
                raise ConfigError("Unknown harness profile.") from None
            self.out.state("profile", profile=self.profile.name)
            if not self.args.json:
                self.out.line("Profile: " + self.profile.name)
        elif cmd == "card":
            if self.h.pending(self.s):
                self.out.event(Event("spec", self.card_event))
            else:
                self.out.line("No ready card.")
        elif cmd == "plan":
            if self.s.plan:
                self.out.event(Event("plan", self.s.plan.event()))
            else:
                self.out.line("No plan.")
        elif cmd == "usage":
            totals = self.h.ports.call_log.totals()
            for row in totals:
                self.out.line(f"{row['role']}  {row['model']}  {_counts(row)}")
            if not totals:
                self.out.line("No model calls.")
