"""Experiment settings are immutable per MCP host and scoped to its requests."""
import asyncio
import os
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timezone

from revit_harness.call_timing import activity
from revit_harness.errors import ApiError


VALID = ("no-context", "no-row-checks", "no-tables", "one-row")
_active = ContextVar("ablation", default=frozenset())
_events = ContextVar("ablation_events", default=None)


def read():
    value = os.environ.get("REVIT_HARNESS_ABLATION", "")
    names = frozenset(part.casefold() for part in "".join(value.split()).split(",") if part)
    if names.difference(VALID):
        raise ValueError("Unknown REVIT_HARNESS_ABLATION name. Valid names are " + ", ".join(VALID))
    return names


def active():
    return _active.get()


def on(name):
    return name in _active.get()


@asynccontextmanager
async def request(host, tool):
    """Tasks and to_thread inherit the switches. Flush content-free events off the event loop."""
    token = _active.set(host.ablation)
    events = [] if host.ablation and host.trace.path else None
    log = _events.set(events)
    try:
        yield
    finally:
        _events.reset(log)
        _active.reset(token)
        if events:
            await asyncio.to_thread(host.trace.record_ablation, [dict(row, tool=tool) for row in events])


def _note(kind, name, step):
    """The time of the event and, when this call has them, its call ID and session ID."""
    if (events := _events.get()) is None:
        return
    row = dict(kind=kind, step=step, ablation=name, time=datetime.now(timezone.utc).isoformat())
    if call := activity.get():
        if ident := getattr(call.progress, "id", None):
            row["call"] = ident
        if call.session_id:
            row["session_id"] = call.session_id
    events.append(row)


def skipped(name, step):
    if not on(name):
        return False
    _note("skip", name, step)
    return True


def refused(name, step):
    _note("refusal", name, step)


def refuse(name, message):
    refused(name, "table_call")
    raise ApiError(422, "invalid_args", message)


def check_size(size):
    if size != 1 and on("one-row"):
        refuse("one-row", "This session accepts one row per call.")
