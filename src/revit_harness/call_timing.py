"""Exclusive wall times for one MCP structured call, shared with its service worker."""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from inspect import iscoroutinefunction


PHASES = ("connect", "discover", "state", "snapshot", "prepare", "gate", "dispatch",
          "validate", "usage", "ledger", "response_build", "approval")
ENTRY_PHASES = ("prepare", "gate", "dispatch", "validate")
_active = ContextVar("call_timing", default=None)
_parent = ContextVar("timing_parent", default=(None, None))
_entry = ContextVar("timing_entry", default=None)
activity = ContextVar("call_activity", default=None)


@dataclass(eq=False)
class Activity:
    """One invocation, shared with its service producer even when tracing is disabled."""
    tool: str
    started: float
    session_id: str | None = None
    stage: str = "queued"
    progress: object = None
    wrote: bool = False  # reached the write stage (task book 31 M5)
    journal_read: str = ""  # done or failed: the one journal read about elements written earlier
    first_write: tuple | None = None  # (document, journal position right before the call's first write)
    sent: bool = False  # a write's confirmation token was consumed: it may have reached Revit (task book 32 P2)

    def row(self, now):
        row = dict(tool=self.tool, stage=self.stage, elapsed_ms=max(0, int((now - self.started) * 1000)))
        if self.session_id:
            row["session_id"] = self.session_id
        return row


def mark_sent():
    if call := activity.get():
        call.sent = True


def set_stage(stage):
    if call := activity.get():
        call.stage = stage
        call.wrote = call.wrote or stage == "write"
        if call.progress:
            call.progress.move(stage)


@dataclass
class CallPhases:
    totals: dict = field(default_factory=lambda: dict.fromkeys(PHASES, 0.))
    entries: dict = field(default_factory=dict)
    role: str | None = None

    def row(self):
        def ms(times):
            return {name: round(seconds * 1000, 3) for name, seconds in times.items()}
        return {"event": "harness_call", "ms": ms(self.totals), **({"role": self.role} if self.role else {}),
                "entries": [{"index": i, **ms(times)} for i, times in sorted(self.entries.items())]}


def model_used(role):
    if active := _active.get():
        active[0].role = role


@contextmanager
def call_times(clock):
    # On Windows the default port's performance counter resolves sub-millisecond file/RPC phases.
    now = getattr(clock, "perf_counter", clock.monotonic)
    report = CallPhases()
    token = _active.set((report, now))
    start = now()
    try:
        yield report
    finally:
        report.totals["total"] = now() - start
        _active.reset(token)


def phase(name):
    active = _active.get()
    return _measure(*active, name) if active is not None else nullcontext()


@contextmanager
def _measure(report, now, name):
    parent, parent_row = _parent.get()
    row = _entry.get()
    token = _parent.set((name, row))
    start = now()
    try:
        yield
    finally:
        elapsed = now() - start
        report.totals[name] += elapsed
        if row is not None and name in row:
            row[name] += elapsed
        if parent:
            report.totals[parent] -= elapsed
            if parent_row is not None and parent in parent_row:
                parent_row[parent] -= elapsed
        _parent.reset(token)


@contextmanager
def entry_timing(index):
    active = _active.get()
    if active is None:
        yield
        return
    report, _ = active
    row = report.entries.setdefault(index, dict.fromkeys(ENTRY_PHASES, 0.))
    token = _entry.set(row)
    try:
        with phase("prepare"):
            yield
    finally:
        _entry.reset(token)


def timed(name):
    def decorate(fn):
        if iscoroutinefunction(fn):
            @wraps(fn)
            async def measured(*args, **kwargs):
                with phase(name):
                    return await fn(*args, **kwargs)
        else:
            @wraps(fn)
            def measured(*args, **kwargs):
                with phase(name):
                    return fn(*args, **kwargs)
        return measured
    return decorate


class ExecutionTiming:
    """The bridge consumes the gate immediately before its one execution RPC.

    Other RPCs during run_pack are validation and precondition probes.
    """
    current = ContextVar("execution_timing", default=None)

    def __init__(self, gate, on_consume=None, *, writing=False):
        self.gate = gate
        self.on_consume = on_consume
        self.writing = writing
        self.dispatching = False

    @timed("gate")
    def consume(self, *args, **kwargs):
        result = self.gate.consume(*args, **kwargs)
        self.dispatching = True
        if self.on_consume:
            self.on_consume()
        return result

    @timed("gate")
    def verify(self, *args, **kwargs):
        return self.gate.verify(*args, **kwargs)

    @timed("gate")
    def peek(self, *args, **kwargs):
        return self.gate.peek(*args, **kwargs)

    @classmethod
    @contextmanager
    def for_gate(cls, gate, on_consume=None, *, writing=False):
        if not writing and _active.get() is None and on_consume is None:
            yield gate
            return
        observed = cls(gate, on_consume, writing=writing)
        token = cls.current.set(observed)
        try:
            yield observed
        finally:
            cls.current.reset(token)

    @classmethod
    @contextmanager
    def rpc(cls):
        observed = cls.current.get()
        if observed is None:
            yield
            return
        name = "dispatch" if observed.dispatching else "validate"
        observed.dispatching = False
        with phase(name):
            yield
        if observed.writing and name == "dispatch":
            set_stage("verify")
