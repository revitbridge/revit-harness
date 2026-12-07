"""Drive one fresh engine session per task and score the observed events."""
import asyncio
import math
import time
from contextlib import aclosing
from dataclasses import dataclass

from revit_harness.driver import message_language, raise_for_status
from revit_harness.service import Approvals, Service
from revit_harness.errors import ApiError
from .metrics import (
    accepted, evaluate, merge_tools, models_by_role, role_usage, run_totals, sum_usage, summarize,
)

DEFAULT_EXECUTION = {
    "success": True,
    "error": None,
    "result": {"Status": "Success", "benchmark_fixture": True, "modified_model": False},
    "warnings": ["Synthetic benchmark feedback. No model operation was performed."],
}
ERROR_TEXT = 500                 # characters of a failed request's reason kept in the result
INTERRUPTED_BEFORE_EXECUTION = "interrupted before execution"


def validate_event(event: dict) -> None:
    kind = event["type"]
    if kind in ("stage", "usage", "tool"):
        if event.get("role") != "planner":
            raise ValueError(f"Invalid role in {kind} event")
    if kind == "usage":
        for field in ("input", "output", "cache_read", "cache_write", "ms"):
            value = event.get(field)
            if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0):
                raise ValueError(f"Invalid {field} in usage event")
    if kind == "tool":
        if not isinstance(event.get("id"), str) or not event["id"]:
            raise ValueError("Invalid tool event id")
        if event.get("status") not in ("running", "ok", "error", "skipped"):
            raise ValueError("Invalid tool event status")
    if kind == "spec" and accepted(event):
        value = event["spec"]
        if not isinstance(value.get("action"), dict) or not isinstance(value.get("parameters", []), list):
            raise ValueError("Invalid accepted spec")


def skip_reason(task: dict, skip_requires=(), include_placeholder_ids: bool = False) -> str | None:
    needed = [name for name in task.get("requires", []) if name in skip_requires]
    if needed:
        return "requires " + ", ".join(needed) + " (--skip-requires)"
    if task.get("placeholder_ids") and not include_placeholder_ids:
        return "placeholder ids: fill in real ids from the test model (--include-placeholder-ids runs it)"
    return None


def skipped_result(task: dict, reason: str) -> dict:
    return {"id": task["id"], "kind": task["kind"], "requires": task.get("requires", []), "skipped": reason,
            "correct": None, "error": None}


@dataclass(frozen=True)
class RunOptions:
    fixture: dict
    timeout: float
    execute: bool = False
    unattended: bool = False
    skip_requires: tuple[str, ...] = ()
    include_placeholder_ids: bool = False
    keep_events: bool = False


class TaskTurn:
    """Keep partial events on error or timeout, including calls from the report turn."""

    def __init__(self, service, thread_id, options):
        self.service = service
        self.thread_id = thread_id
        self.options = options
        self.status = {}
        self.events = []
        self.proposals = []
        self.requests = self.turns = self.feedback_turns = 0
        self.refusal = None
        self.skipped = None

    async def drive(self, stream):
        start = len(self.events)
        self.requests += 1

        async with aclosing(stream):
            async for frame in stream:
                name, data = frame["event"], frame["data"]
                if name == "turn_completed":
                    self.status = data
                    raise_for_status(data)
                    continue
                if name == "token":
                    row = {"type": "text", "text": data}
                elif name == "done":
                    row = {"type": "done"}
                elif name in ("stage", "usage", "tool", "spec", "execution", "error"):
                    row = {**data, "type": name}
                else:
                    continue
                validate_event(row)
                self.events.append({**row, "request": self.requests})
                issue = str(row.get("error", "")).partition(":")[0]
                read = (row.get("read") or {}).get("result") or {}
                if "revit_unreachable" in (issue, read.get("error")):
                    raise ApiError(503, "revit_unreachable")
                if name == "error":
                    raise ValueError(row.get("detail") or "Engine reported an error")
        current = self.events[start:]
        self.refusal = self.status.get("refusal")
        if not current and self.refusal:
            return []
        if not current or current[-1]["type"] != "done":
            raise ValueError("Engine turn ended before done")
        return [row for row in current if accepted(row)]

    async def run(self, task, stop):
        service, sid = self.service, self.thread_id
        replies = iter(task.get("answers", []))
        stream = service.turn_start(sid, task["message"])
        for _ in range(task.get("expect", {}).get("max_turns", 3)):
            self.turns += 1
            cards = await self.drive(stream)
            self.proposals.extend(cards)
            if cards and self.options.execute and self.status["card"]["confirm"].get("reason") == "lean_needs_person":
                self.refusal = "lean_needs_person"
                return
            if cards:
                if self.options.execute or self.options.unattended:
                    return
                self.feedback_turns += 1
                await self.drive(service.fixture_report(sid, task.get("execution", self.options.fixture)))
                return
            form = self.status.get("form")
            if form:
                batch = [next(replies, None) for q in form["questions"]]
                if None in batch:
                    break
                stream = service.turn_answer(sid, batch)
            else:
                message = next(replies, None)
                if message is None:
                    break
                stream = service.turn_start(sid, message)
            if self.options.execute and stop.is_set():
                return INTERRUPTED_BEFORE_EXECUTION

    def result(self, task, elapsed_ms, failure):
        events = self.events
        usage = [e for e in events if e["type"] == "usage"]
        tools = merge_tools([e for e in events if e["type"] == "tool"])
        text = "".join(e["text"] for e in events if e["type"] == "text")
        if "expect_text" in task:
            specs = [e for e in events if e["type"] == "spec"]
            names = {e["spec"]["action"].get("tool") for e in specs}
            readers = {name for name in names if self.service.read_only_pack(name)}
            verdict = evaluate(task, specs, tools, self.status.get("text", ""), self.turns, read_only_packs=readers)
        else:
            verdict = evaluate(task, self.proposals, tools, text, self.turns)
        if failure:
            verdict["correct"] = False
        if self.skipped:
            verdict["correct"] = None
        result = {"id": task["id"], "kind": task["kind"], "requires": task.get("requires", []),
                  **verdict, "skipped": self.skipped, "error": failure, "session_id": self.thread_id,
                  "turns": self.turns, "feedback_turns": self.feedback_turns, "requests": self.requests,
                  "usage": sum_usage(usage), "tool_calls": len(tools), "by_role": role_usage(usage, tools),
                  "models": models_by_role(events), "elapsed_ms": elapsed_ms,
                  "text": text, "events": events, "tools": tools}
        if self.refusal:
            result["auto_refusal"] = self.refusal
        if self.options.execute:
            receipts = [e for e in events if e["type"] == "execution"]
            result["execution"] = {k: v for k, v in receipts[-1].items()
                                   if k not in ("request", "type")} if receipts else None
        return result


async def run_task(service, profile, language, task, options, stop):
    thread = await service.thread_start(profile, message_language(task["message"], language))
    turn = TaskTurn(service, thread["thread_id"], options)
    start = time.perf_counter()
    failure = None
    try:
        async with asyncio.timeout(options.timeout):
            failure = await turn.run(task, stop)
    except TimeoutError:
        failure = f"Task timed out after {options.timeout:g} seconds"
    except ApiError as exc:
        if exc.payload.get("error") == "revit_unreachable":
            turn.skipped = "revit_unreachable"
            stop.set()
        else:
            failure = f"{type(exc).__name__}: {exc}"[:ERROR_TEXT]
    except KeyboardInterrupt:
        # An embedding can interrupt the producer directly instead of delivering SIGINT.
        stop.set()
        failure = INTERRUPTED_BEFORE_EXECUTION if options.execute and not turn.feedback_turns else "Task interrupted"
    except Exception as exc:
        failure = f"{type(exc).__name__}: {exc}"[:ERROR_TEXT]
    return turn.result(task, round((time.perf_counter() - start) * 1000, 3), failure)


def saved_task(result, keep_events, redactor):
    # A provider can split a credential across text deltas. Preserve their order
    # while withholding those fragments if independent redaction would leak it.
    row = dict(result)
    events = row.pop("events", [])
    row.pop("tools", None)
    if keep_events and events:
        cleaned = redactor.clean(events)
        assembled = "".join(e["text"] for e in cleaned if e["type"] == "text")
        if assembled != redactor.clean(row["text"]):
            for event in cleaned:
                if event["type"] == "text":
                    event["text"] = "[redacted]"
        row["events"] = cleaned
    return redactor.clean(row)


async def run_profile(harness, trace, profile, prefix, tasks, repeat, options, *, stop, finished_task):
    runs = []
    for index in range(1, repeat + 1):
        if stop.is_set():
            break
        label = f"{prefix}-{index}"
        service = Service(harness, Approvals.bench(options.execute, options.unattended), run_label=label)
        measured, results = [], []
        for task in tasks:
            if stop.is_set():
                break
            reason = skip_reason(task, options.skip_requires, options.include_placeholder_ids)
            row = (skipped_result(task, reason) if reason else
                   await run_task(service, profile, harness.language, task, options, stop))
            failed = trace.failed_rounds(row.get("session_id"))
            row["failed_calls"] = len(failed)
            if not row["skipped"]:
                usage = [e for e in row["events"] if e["type"] == "usage"]
                measured.append({"events": usage, "tools": [{"role": t.get("role")} for t in row["tools"]]})
            saved = saved_task(row, options.keep_events, trace.redactor)
            results.append(saved)
            finished_task(profile, label, saved)
        totals, by_role = run_totals(measured)
        run = {"label": label, "tasks": results, "totals": totals, "by_role": by_role}
        runs.append(run)
    return {"profile": profile, "run": "auto" if options.unattended else "confirm",
            "runs": runs, "summary": summarize(runs)}
