"""Drive one fresh engine session per task and score the observed events."""
import asyncio
import json
import math
import time
from contextlib import aclosing
from dataclasses import dataclass

from revit_harness.driver import message_language, raise_for_status
from revit_harness.service import Approvals, Service
from revit_harness.errors import ApiError
from .metrics import (
    ROLE_FIELDS, accepted, evaluate, merge_tools, models_by_role, role_usage, run_totals, sum_usage, summarize, total,
)

DEFAULT_EXECUTION = {
    "success": True,
    "error": None,
    "result": {"Status": "Success", "benchmark_fixture": True, "modified_model": False},
    "warnings": ["Synthetic benchmark feedback. No model operation was performed."],
}
ERROR_TEXT = 500                 # characters of a failed request's reason kept in the result
INTERRUPTED_BEFORE_EXECUTION = "interrupted before execution"
# Reports per task in the default mode: the first, and one per time the host's supervisor
# sends the task back (the host does that at most twice).
MAX_FEEDBACK_TURNS = 3
# How a run fed execution results back (``feedback_policy`` in the results; ``compare`` flags two
# runs that differ). Results written before it was recorded reported once per task.
FEEDBACK_FOLLOWS = f"follows send-backs (at most {MAX_FEEDBACK_TURNS} reports per task)"
FEEDBACK_ONCE = "one report per task"


def validate_event(event: dict) -> None:
    kind = event["type"]
    if kind in ("stage", "usage", "tool"):
        if event.get("role") not in ("analyst", "planner", "supervisor", "reviewer", "scout", "looker"):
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
    seams = set(task.get("requires", []))
    if task.get("mentions") or "mentions" in seams:
        return "mentions are not supported by this package yet"
    for field, names, reason in (
        ("sketch", {"sketch", "sketches"}, "sketches"),
        ("workflow", {"workflow", "workflows", "saved-workflow", "saved-workflows"}, "saved workflows"),
        ("current_selection", {"current-selection", "selection-answer"}, "designer selection attachments"),
        ("selection_answer", {"selection-attachment"}, "designer selection attachments"),
    ):
        if task.get(field) or seams & names:
            return f"{reason} are not supported by this package yet"
    return None


def skipped_result(task: dict, reason: str) -> dict:
    return {"id": task["id"], "kind": task["kind"], "requires": task.get("requires", []), "skipped": reason,
            "correct": None, "error": None}


def waits_for_confirmation(events: list[dict]) -> bool:
    """The host's structural sign that a turn stopped at a proposal ready for the designer's
    confirmation: its tool events show no ``propose_spec`` call, and its last ``reconcile`` call
    ended ``ok`` with a result (the event's ``preview``, read only when it is the whole result)
    whose ``ready`` is true. The reply's wording is never read."""
    tools = merge_tools([event for event in events if event.get("type") == "tool" and "id" in event])
    if any(tool.get("name") == "propose_spec" for tool in tools):
        return False
    reconciles = [tool for tool in tools if tool.get("name") == "reconcile"]
    if not reconciles or reconciles[-1].get("status") != "ok":
        return False
    last = reconciles[-1]
    preview, size = last.get("preview"), last.get("size")
    if not isinstance(preview, str) or (isinstance(size, int) and size > len(preview)):
        return False                     # cut: the whole result is not there to read
    try:
        result = json.loads(preview)
    except ValueError:
        return False
    return isinstance(result, dict) and result.get("ready") is True


def turn_modes(events: list[dict]) -> list[str]:
    """The chat modes the host said its turns ran in (each turn's first ``stage`` event), each once."""
    return list(dict.fromkeys(event["mode"] for event in events
                              if event.get("type") == "stage" and isinstance(event.get("mode"), str)))


def host_roles(row: dict) -> dict | None:
    """The host's ``by_role`` parts (one per role and model) summed per role, unknown
    staying unknown; None when the host does not report ``by_role``."""
    parts = row.get("by_role")
    if not isinstance(parts, list):
        return None
    grouped: dict[str, list[dict]] = {}
    for part in parts:
        if isinstance(part, dict) and isinstance(part.get("role"), str):
            grouped.setdefault(part["role"], []).append(part)
    return {role: {field: total([part.get(field) for part in items]) for field in ROLE_FIELDS}
            for role, items in grouped.items()}


def cross_check(run: dict, runs_by_label: dict | None, unavailable: str | None) -> dict:
    """The repeat's totals from the ``usage`` events against the host's line for its label,
    and per role against its ``by_role`` when the host gives one. Unknown equals only
    unknown. The bench's own numbers never come from here."""
    if runs_by_label is None:
        return {"available": False, "reason": unavailable}
    row = runs_by_label.get(run["label"])
    if row is None:
        return {"available": True, "host": None, "host_by_role": None, "match": run["totals"]["calls"] is None,
                "mismatches": [] if run["totals"]["calls"] is None else ["label missing on the host"]}
    host = {field: row.get(field) for field in ROLE_FIELDS}
    mismatches = [field for field in ROLE_FIELDS if host[field] != run["totals"][field]]
    by_role = host_roles(row)
    if by_role is not None:
        for role in dict.fromkeys([*run["by_role"], *by_role]):
            ours, theirs = run["by_role"].get(role), by_role.get(role)
            if ours is None or theirs is None:
                mismatches.append(f"{role} (only on the {'host' if ours is None else 'bench'})")
                continue
            mismatches += [f"{role}.{field}" for field in ROLE_FIELDS if ours[field] != theirs[field]]
    return {"available": True, "host": host, "host_by_role": by_role, "match": not mismatches,
            "mismatches": mismatches}


@dataclass(frozen=True)
class RunOptions:
    fixture: dict
    timeout: float
    execute: bool = False
    unattended: bool = False
    skip_requires: tuple[str, ...] = ()
    include_placeholder_ids: bool = False
    keep_events: bool = False
    confirm_once: bool = False


class TaskTurn:
    """Keep partial events on error or timeout, including calls from the report turn."""

    def __init__(self, service, thread_id, options):
        self.service = service
        self.thread_id = thread_id
        self.options = options
        self.status = {}
        self.events = []
        self.proposals = []
        self.requests = self.turns = self.feedback_turns = self.confirm_turns = 0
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
                # bench/sse.py kept these event types and flattened their payloads.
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
                reconcile_error = row.get("reconcile_error") or {}
                if "revit_unreachable" in (issue, read.get("error"), reconcile_error.get("error")):
                    raise ApiError(503, "revit_unreachable")
                if name == "error":
                    raise ValueError(row.get("detail") or "Engine reported an error")
                if name == "tool" and row.get("status") == "error":
                    issue = str(row.get("error", ""))
                    if issue.startswith("unknown_workflow"):
                        self.skipped = "saved workflows are not supported by this package yet"
                    elif issue.startswith("designer_action_required"):
                        self.skipped = "opening a view requires designer interaction"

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
            start = len(self.events)
            cards = await self.drive(stream)
            if (not cards and self.options.confirm_once and not self.confirm_turns and task["kind"] in ("tool", "ask")
                    and not self.status.get("form") and waits_for_confirmation(self.events[start:])):
                if self.options.execute and stop.is_set():
                    return INTERRUPTED_BEFORE_EXECUTION
                self.confirm_turns += 1
                cards = await self.drive(service.turn_start(sid, "yes"))
                if not cards:
                    break
            self.proposals.extend(cards)
            if cards and self.options.execute and self.status["card"]["confirm"].get("reason") == "lean_needs_person":
                self.refusal = "lean_needs_person"
                return
            form = self.status.get("form")
            if form and form.get("selection"):
                self.skipped = "designer selection attachments are not supported by this package yet"
            if self.skipped:
                break
            # Only ready cards can receive an execution or a fixture report.
            # A card with unconfirmed interpretations can still take the next scripted answer.
            while cards and not cards[-1]["errors"]:
                if not self.options.execute and self.feedback_turns >= MAX_FEEDBACK_TURNS:
                    return
                if self.options.unattended and self.refusal:
                    return
                if self.options.execute:
                    if self.status["card"]["confirm"].get("reason") == "designer_action_required":
                        self.skipped = "UI-only packs require designer interaction"
                        return
                    if stop.is_set():
                        return INTERRUPTED_BEFORE_EXECUTION
                    stream = service.approval_respond(sid, "approve")
                else:
                    stream = service.fixture_report(sid, task.get("execution", self.options.fixture))
                self.feedback_turns += 1
                cards = await self.drive(stream)
                if self.options.execute and not self.options.unattended:
                    return  # The host bench explicitly confirms once, even on a send-back.
                self.proposals.extend(cards)
                if not cards or self.skipped:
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
                  "turns": self.turns, "confirm_turns": self.confirm_turns, "feedback_turns": self.feedback_turns, "requests": self.requests,
                  "usage": sum_usage(usage), "tool_calls": len(tools), "by_role": role_usage(usage, tools),
                  "models": models_by_role(events), "modes": turn_modes(events), "elapsed_ms": elapsed_ms,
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
        checked_usage = []
        skipped_sessions = set()
        for task in tasks:
            if stop.is_set():
                break
            reason = skip_reason(task, options.skip_requires, options.include_placeholder_ids)
            row = (skipped_result(task, reason) if reason else
                   await run_task(service, profile, harness.language, task, options, stop))
            # Keep only accounting events until the cross-check. Long model replies
            # and tool previews can be released as soon as the task is finished.
            failed = trace.failed_rounds(row.get("session_id"))
            row["failed_calls"] = len(failed)
            if not row["skipped"]:
                usage = [e for e in row["events"] if e["type"] == "usage"]
                measured.append({"events": usage, "tools": [{"role": t.get("role")} for t in row["tools"]]})
                # An accepted call can emit usage before failing. Keep its measured
                # cost, but compare only successful calls on both sides.
                checked_usage.extend(e for e in usage if (e["request"], e["round"]) not in failed)
            elif "session_id" in row:
                skipped_sessions.add(row["session_id"])
            saved = saved_task(row, options.keep_events, trace.redactor)
            results.append(saved)
            finished_task(profile, label, saved)
        totals, by_role = run_totals(measured)
        run = {"label": label, "tasks": results, "totals": totals, "by_role": by_role}
        parts = trace.totals(run_label=label, exclude_sessions=skipped_sessions)
        logged = {label: {**{f: total([p[f] for p in parts]) for f in ROLE_FIELDS}, "by_role": parts}} if parts else {}
        checked = {"label": label, "totals": sum_usage(checked_usage), "by_role": role_usage(checked_usage, [])}
        run["trace_usage"] = cross_check(checked, logged, None)
        run["trace_usage"]["failed_calls"] = sum(t["failed_calls"] for t in results if not t["skipped"])
        run["trace_usage"]["by_model"] = parts
        runs.append(run)
    modes = dict.fromkeys(m for run in runs for task in run["tasks"] for m in task.get("modes", []))
    return {"profile": profile, "chat_mode": profile, "chat": {"modes_seen": list(modes)},
            "feedback_policy": FEEDBACK_ONCE if options.execute else FEEDBACK_FOLLOWS,
            "confirm_policy": "once" if options.confirm_once else "never",
            "run": "auto" if harness.options.unattended else "confirm", "runs": runs, "summary": summarize(runs)}
