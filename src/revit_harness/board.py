"""Connection-local public progress. All mutations run on the MCP event loop."""
import asyncio
import json
from collections import defaultdict, deque
from dataclasses import dataclass, field
from itertools import count, islice
from statistics import median

from revit_harness.code_checks import change_counts
from revit_harness.errors import ApiError
from revit_harness.write_batch import execution_ok


MAX_OPEN = 8
HISTORY = 50
LIMIT = 3000


@dataclass
class Completion:
    event: asyncio.Event = field(default_factory=asyncio.Event)
    ok: bool = False


@dataclass
class Call:
    board: "Board"
    id: str
    tool: str
    started: float
    seq: int
    stage: str = "queued"
    after: tuple = ()
    completion: Completion = field(default_factory=Completion)
    dependencies: tuple = ()
    handoff: asyncio.Future | None = None
    accepted: bool = False
    prepare: bool = False

    def accept(self, **ids):
        if self.handoff is None or self.accepted:
            return
        self.board.check_capacity()
        self.accepted = True
        self.handoff.set_result(dict(accepted=True, id=self.id, **ids))

    async def check_dependencies(self):
        for done in self.dependencies:
            await done.event.wait()
            if not done.ok:
                raise ApiError(409, "dependency_failed", "A required call did not succeed. Nothing was sent.")
        self.dependencies = ()

    def move(self, stage, tool=None):
        if stage != self.stage:
            self.started = self.measure()
            self.stage = stage
        elif not tool or tool == self.tool:
            return
        if tool:
            self.tool = tool
        self.seq = self.board.changed()

    def measure(self):
        now = self.board.clock()
        self.board.samples[self.stage].append(max(0, now - self.started))
        return now

    def public(self, now):
        elapsed = max(0, now - self.started)
        row = dict(id=self.id, tool=self.tool, stage=self.stage, elapsed_s=int(elapsed), after=list(self.after))
        times = self.board.samples[self.stage]
        if len(times) >= 3:
            row["eta_s"] = max(0, round(median(times) - elapsed))
        return row


def summary(call, result):
    receipt = result.get("execution") or {}
    entries = result.get("results") or []
    ok = execution_ok(receipt) if receipt else bool(entries) and all(e.get("status") == "done" for e in entries)
    if call.prepare:
        ok = result.get("prepared") is True
    row = dict(id=call.id, tool=call.tool, ok=ok)
    if not ok:
        row["code"] = result.get("code") or "execution_failed"
    if evidence := receipt.get("evidence_id") or result.get("evidence_id"):
        row["evidence_id"] = evidence
    if verdict := result.get("monitor"):
        row["monitor"] = verdict
    elif result.get("monitor_reviewed"):
        row["monitor"] = "approve"
    elif result.get("code") == "monitor_rejected":
        row["monitor"] = "reject"
    row.update({k: v for k, v in change_counts(receipt.get("changes")).items() if v is not None})
    if entries:
        changes = [change_counts((e.get("execution") or {}).get("changes")) for e in entries]
        for key in changes[0]:
            if all(c[key] is not None for c in changes):
                row[key] = sum(c[key] for c in changes)
    return row


class Board:
    def __init__(self, clock):
        self.clock = clock
        self.seq = 0
        self.ids = count(1)
        self.event = asyncio.Event()
        self.calls = {}
        self.done = deque(maxlen=HISTORY)
        self.results = {}
        self.workers = set()
        self.tools = {}
        self.samples = defaultdict(list)
        self.mode = self.gates = None

    def changed(self):
        self.seq += 1
        self.event.set()
        self.event = asyncio.Event()
        return self.seq

    def sync(self, state, host):
        gates = dict(run_first=state.after.status(host)["enabled"], review_slots_free=host.monitor_slots.free,
                     open_calls_max=MAX_OPEN)
        if gates != self.gates or self.mode != state.mode.name:
            self.mode, self.gates = state.mode.name, gates
            self.changed()

    def check_capacity(self):
        if sum(c.accepted for c in self.calls.values()) >= MAX_OPEN:
            raise ApiError(429, "too_many_open_calls", "Collect a finished call before submitting more work.")

    def lookup(self, ident):
        if ident in self.calls:
            return self.calls[ident].completion
        if ident in self.results:
            return self.results[ident][0]
        raise ApiError(404, "unknown_call", "No such call in this connection's recent history.")

    async def result(self, ident, wait_s):
        done = self.lookup(ident)
        if not done.event.is_set() and wait_s:
            try:
                async with asyncio.timeout(wait_s):
                    await done.event.wait()
            except TimeoutError:
                pass
        if not done.event.is_set():
            return dict(id=ident, finished=False)
        self.lookup(ident)
        return self.results[ident][1].copy()

    async def shutdown(self):
        workers = tuple(self.workers)
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)

    def start(self, tool, after=(), handoff=None):
        dependencies = tuple(self.lookup(key) for key in after)
        ident = f"c{next(self.ids)}"
        call = self.calls[ident] = Call(self, ident, tool, self.clock(), self.changed(),
                                        after=after, dependencies=dependencies, handoff=handoff)
        return call

    def finish(self, call, result):
        call.measure()
        del self.calls[call.id]
        row = summary(call, result)
        call.completion.ok = row["ok"]
        call.completion.event.set()
        if len(self.done) == HISTORY:
            del self.results[self.done[0][1]["id"]]
        self.results[call.id] = call.completion, result
        self.done.append((self.changed(), row))
        if call.tool in self.tools and not row["ok"]:
            tool = self.tools[call.tool][1]
            rejected = row.get("monitor") == "reject"
            if rejected:
                self.touch(call.tool, state="rejected" if tool["state"] == "preparing" else tool["state"],
                           review="rejected")
            elif tool["state"] == "preparing" and result.get("state") != "card":
                self.touch(call.tool, state="failed", review="unreviewed")

    def touch(self, name, *, ran=False, **fields):
        prior = self.tools.get(name)
        row = prior[1].copy() if prior else dict(name=name, state="ready", review="unreviewed", params=[], runs=0)
        row.update(fields)
        row["runs"] += int(ran)
        if not prior or row != prior[1]:
            self.tools.pop(name, None)
            self.tools[name] = self.changed(), row

    async def read(self, since, wait_s):
        target = self.seq if since is None else since
        if wait_s:
            try:
                async with asyncio.timeout(wait_s):
                    while self.seq <= target:
                        await self.event.wait()
            except TimeoutError:
                pass
        return self.snapshot(since or 0)

    def snapshot(self, since):
        now = self.clock()
        active = list(islice((c for c in self.calls.values() if c.seq > since), 21))
        done = [row for seq, row in self.done if seq > since]
        reply = dict(seq=self.seq, mode=self.mode, calls=[c.public(now) for c in active[:20]],
                     done=[], tools=[], gates=self.gates, more=len(active) > 20 or len(done) > 20)
        # Reserve room for calls first. Even twenty very long names may not fit.
        while len(json.dumps(reply)) > LIMIT:
            reply["calls"].pop()
            reply["more"] = True
        for name in reversed(self.tools):
            seq, row = self.tools[name]
            if seq <= since:
                break
            reply["tools"].append(row)
            if len(json.dumps(reply)) > LIMIT:
                reply["tools"].pop()
                reply["more"] = True
                return reply
        reply["done"] = done[-20:]
        while len(json.dumps(reply)) > LIMIT:
            reply["done"].pop(0)
            reply["more"] = True
        return reply
