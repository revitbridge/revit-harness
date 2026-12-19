"""Connection-local public progress. All mutations run on the MCP event loop."""
import asyncio
import json
import secrets
from collections import defaultdict, deque
from dataclasses import dataclass, field
from itertools import count, islice
from statistics import median

from revit_harness import loop_results
from revit_harness.build import build_identity
from revit_harness.code_checks import change_counts
from revit_harness.errors import ApiError
from revit_harness.write_batch import execution_ok


MAX_OPEN = 8
HISTORY = 50
TOOL_LIMIT = 100
STAGE_SAMPLES = 200
LIMIT = 3000
MAP_WARNINGS = False
TOOL_NOTICE = "A tool now exists for work you ran as code. Call it with harness_call for the next unit."
UNVERIFIED_NOTICE = "It has not been run yet; give expect on its first call."


def repair_groups():
    yield "failed"
    if loop_results.CONFIRM_AFTER_COMMIT:
        yield "host_changed"
    if MAP_WARNINGS:
        yield "warned"


class Repairs:
    """The board owns both the open work and its outcomes, independently of call retention."""
    def __init__(self):
        self.open = {}
        self.history = []

    def plan(self, raw, clean):
        ids = raw.pop("repairs", [])
        abandon = raw.pop("abandon", [])
        if not isinstance(ids, list) or not isinstance(abandon, list):
            raise ApiError(422, "invalid_args", "Use lists for repairs and abandon.")
        actions = [(key, None) for key in ids]
        for item in abandon:
            if (not isinstance(item, dict) or set(item) != {"id", "reason"}
                    or not isinstance(item["reason"], str) or len(item["reason"].strip()) < 20):
                raise ApiError(422, "invalid_args", "Each abandon item needs an id and a reason of at least 20 characters.")
            actions.append((item["id"], clean(item["reason"].strip())))
        if (any(not isinstance(key, str) or key not in self.open for key, _ in actions)
                or len(dict(actions)) != len(actions)):
            raise ApiError(422, "invalid_args", "Name each open repair on this connection only once.")
        return actions

    def close(self, actions):
        for key, reason in actions:
            # Two queued writes can name the same item. Keep the first successful outcome.
            if item := self.open.pop(key, None):
                item.update(outcome="repaired" if reason is None else "abandoned")
                if reason is not None:
                    item["reason"] = reason

    def record(self, call, task, receipt, clean):
        label = build_identity()["label"]
        if summary := receipt.get("element_result"):
            for check in ("count_ok", "nothing_removed", "nothing_moved"):
                if not summary[check]:
                    key = secrets.token_hex(10)
                    item = clean(dict(id=key, build=label, call=call, task=task, index=None, row=None,
                                      check=check, error=f"{check} failed",
                                      notices=summary.get("notices", []), moved=receipt.get("moved", []),
                                      removed=receipt.get("removed", [])))
                    self.open[key] = item
                    self.history.append(item)
        for group in repair_groups():
            for row in receipt.get(group, ()):
                if group == "warned":
                    if (not isinstance(row, dict) or type(row.get("index")) is not int
                            or type(row.get("id")) is not int or not isinstance(row.get("text"), str)):
                        continue
                    row = dict(index=row["index"], row="", error=row["text"], check="warning", element_id=row["id"])
                key = secrets.token_hex(10)
                item = clean(dict(id=key, build=label, call=call, task=task, **{k: row[k] for k in
                                  ("index", "row", "error", "check", "element_id") if k in row}))
                self.open[key] = item
                self.history.append(item)

    def public(self):
        result = {"repairs": list(islice(self.open.values(), HISTORY))}
        if len(self.open) > HISTORY:
            result["repairs_more"] = len(self.open) - HISTORY
        return result

    def report(self):
        return [{"outcome": "open", **r} for r in self.history]


class Suggestions:
    """A connection delivers each tool once on code replies and once on its board, if present."""
    def __init__(self):
        self.suggested = set()
        self.for_code = {}
        self.for_state = {}

    def add(self, tool, board):
        name = tool["name"]
        if name in self.suggested:
            return
        self.suggested.add(name)
        self.for_code[name] = tool
        if board:
            self.for_state[name] = tool
            board.touch(name, state="ready", params=[p["name"] for p in tool["parameters"]])
            board.changed()

    def advise(self, reply, *, bounded=False):
        pending = self.for_state if bounded else self.for_code
        base = " ".join(filter(None, (reply.get("next"), TOOL_NOTICE)))
        for name, tool in list(pending.items()):
            rows = [*reply.get("next_tools", []), tool]
            note = base + (" " + UNVERIFIED_NOTICE if any(r.get("verified") is False for r in rows) else "")
            if bounded and len(json.dumps(dict(reply, next_tools=rows, next=note))) > LIMIT:
                if len(rows) > 1:
                    reply["more"] = True
                    break
                # Full parameter declarations are also delivered on the next code reply.
                rows = [dict(tool, parameters=[{"name": p["name"]} for p in tool["parameters"]])]
                if len(json.dumps(dict(reply, next_tools=rows, next=note))) > LIMIT:
                    reply["more"] = True
                    break
            reply.update(next_tools=rows, next=note)
            del pending[name]


@dataclass
class Completion:
    event: asyncio.Event = field(default_factory=asyncio.Event)
    ok: bool = False

    def require_success(self):
        if not self.event.is_set() or not self.ok:
            raise ApiError(409, "dependency_failed", "A required call did not succeed. Nothing was sent.")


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
    dependencies_checked: bool = False
    handoff: asyncio.Future | None = None
    accepted: bool = False
    prepare: bool = False
    repair_plan: list = field(default_factory=list)
    write_started: float | None = None

    def accept(self, **ids):
        if self.handoff is None or self.accepted:
            return
        self.board.check_capacity()
        self.accepted = True
        self.handoff.set_result(dict(accepted=True, id=self.id, **ids))

    async def check_dependencies(self):
        for done in self.dependencies:
            await done.event.wait()
            done.require_success()
        self.dependencies_checked = True

    def move(self, stage, tool=None):
        if stage != self.stage:
            self.started = self.measure()
            self.stage = stage
            if stage == "write":
                self.write_started = self.started
        elif not tool or tool == self.tool:
            return
        if tool:
            self.tool = tool
        self.seq = self.board.changed()

    def written(self):
        """One guarded dispatch through verification, only for a spent token."""
        if self.write_started is not None:
            self.board.samples["entry"].append(max(0, self.board.clock() - self.write_started))
            self.write_started = None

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
    ok = execution_ok(receipt) if receipt else bool(entries) and all(
        e.get("status") == "done" or "ids" in e and "index" in e for e in entries)
    if "rows_ok" in result:
        ok = result.get("state") == "done"
    if call.prepare:
        ok = result.get("prepared") is True
    elif call.repair_plan and not receipt and not entries and result.get("state") == "answered":
        ok = True
    state = result.get("state")
    pending = state in ("card", "ask_in_chat", "autonomy_ready", "input_required")
    if pending:
        ok = False
    row = dict(id=call.id, tool=call.tool, ok=ok)
    if not ok:
        code = result.get("code")
        if not code and state == "card":
            confirm = result.get("confirm") or (result.get("card") or {}).get("confirm") or {}
            if confirm.get("reason") in ("ask_in_chat", "autonomy_ready"):
                code = confirm["reason"]
        row["code"] = code or (state if pending else "execution_failed")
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
        self.closing = False
        self.calls = {}
        self.done = deque(maxlen=HISTORY)
        self.results = {}
        self.workers = set()
        self.tools = {}
        self.tool_changes = deque(maxlen=20)
        self.suggestions = Suggestions()
        self.repairs = Repairs()
        self.samples = defaultdict(lambda: deque(maxlen=STAGE_SAMPLES))
        self.mode = self.gates = None

    def changed(self):
        self.seq += 1
        self.event.set()
        self.event = asyncio.Event()
        return self.seq

    def sync(self, state, host):
        gates = dict(run_first=state.after.status(host)["enabled"], review_slots_free=host.monitor_slots.free,
                     open_calls_max=MAX_OPEN, **state.remaining())
        if len(state.after.review_ms) >= 3:
            gates["review_s"] = median(state.after.review_ms) / 1000
        if entries := self.samples["entry"]:
            gates["write_s_per_entry"] = round(median(entries), 3)
        # Free slots fluctuate across connections. Sample them without signalling progress.
        if self.mode != state.mode.name or not self.gates or any(
                self.gates.get(key) != gates.get(key) for key in gates if key != "review_slots_free"):
            self.changed()
        self.mode, self.gates = state.mode.name, gates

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
        if wait_s:
            try:
                async with asyncio.timeout(wait_s):
                    while not self.closing and not done.event.is_set():
                        await self.event.wait()
            except TimeoutError:
                pass
        if not done.event.is_set():
            return dict(id=ident, finished=False)
        self.lookup(ident)
        return self.results[ident][1].copy()

    async def shutdown(self):
        self.closing = True
        self.event.set()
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
        row = dict(id=call.id, tool=call.tool, ok=False, code="turn_interrupted")
        try:
            row = summary(call, result)
            call.completion.ok = row["ok"]
        finally:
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
            if len(self.tools) > TOOL_LIMIT:
                del self.tools[next(iter(self.tools))]

    def record_change(self, change):
        self.tool_changes.append((self.changed(), change))

    async def read(self, since, wait_s):
        target = self.seq if since is None else since
        if wait_s:
            try:
                async with asyncio.timeout(wait_s):
                    while not self.closing and self.seq <= target:
                        await self.event.wait()
            except TimeoutError:
                pass
        # The 3,000-character progress budget must never truncate repair rows.
        return {**self.snapshot(since or 0), **self.repairs.public()}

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
        self.suggestions.advise(reply, bounded=True)
        changes = [row for seq, row in self.tool_changes if seq > since]
        while changes and len(json.dumps(dict(reply, tool_changes=changes))) > LIMIT:
            changes.pop(0)
            reply["more"] = True
        if changes:
            reply["tool_changes"] = changes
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
