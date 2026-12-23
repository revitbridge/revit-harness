"""Connection-local public progress. All mutations run on the MCP event loop."""
import asyncio
import hashlib
import json
import math
import secrets
from collections import defaultdict, deque
from dataclasses import dataclass, field
from itertools import count, islice
from statistics import median

from pydantic import BaseModel, ConfigDict, Field

from revit_harness import loop_results, reply_budgets
from revit_harness.build import build_identity
from revit_harness.cards import line_json, one_line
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
# Kinds whose rows are identified by name. Other kinds are identified by coordinates and level.
NAMED = {"OST_Grids", "OST_Levels", "OST_Views", "OST_Sheets", "OST_Materials"}
SUPERSEDED = "all_superseded"
ABANDON_SHAPE = ('Send abandon alone or with a write, never with a probe or a read: a list of {"id", "reason"} '
                 'objects, a list of ids with one top-level reason, or "all_superseded" (open repairs of a kind '
                 'that a later write created). Each reason has at least 20 characters. repairs takes ids and needs a write.')
ABANDON_EXAMPLE = {"abandon": ["<repair id>", "<repair id>"], "reason": "These grids were created again by make_grid."}
# A standalone abandon may carry these without a write.
ABANDON_EXTRA = {"task", "context", "session_id", "wait", "after"}
WRITE_KEYS = {"tool", "calls", "code"}
REPAIRS_SHAPE = ('repairs: {} for every group of open repairs, {"group": "<group from harness_state>"} for its rows with '
                 'ids and values; "offset" continues at next_offset. Send it alone.')


class RepairLookup(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    group: str | None = None
    offset: int = Field(0, ge=0)


def repair_groups():
    yield "failed"
    if loop_results.CONFIRM_AFTER_COMMIT:
        yield "host_changed"
    if MAP_WARNINGS:
        yield "warned"


def identity(category, row):
    """Named kinds by name; placed kinds by coordinates in mm and base level. None if neither."""
    if not category or not isinstance(row, dict):
        return None
    row = {k: v for k, v in row.items() if k != "set"}
    noun = category.removeprefix("OST_").lower().removesuffix("s")
    name = next((row[k].strip() for k in ("name", noun + "_name")
                 if isinstance(row.get(k), str) and row[k].strip()), None)
    if name and category in NAMED:
        return ("name", name)
    from revit_harness.typed_sources import shape
    if row and (found := shape([row])):
        coords, levels = found
        level = next((row[k] for k, role in levels.items() if role == "level"), None)
        return ("at", tuple(sorted((field, float(row[key])) for key, field in coords.items())), level)
    return ("name", name) if name else None


class Created:
    """The identities one successful write created, by category."""
    def __init__(self, rows):
        self.names, self.places = set(), defaultdict(list)
        for row in rows:
            ident = identity(row["category"], row["row"]) if row["ok"] else None
            if ident and ident[0] == "name":
                self.names.add((row["category"], ident[1]))
            elif ident:
                self.places[self.bucket(row["category"], ident)].append(ident)

    @staticmethod
    def bucket(category, ident, shift=0):
        return category, ident[2], tuple(f for f, _ in ident[1]), math.floor(ident[1][0][1]) + shift

    def has(self, category, ident):
        if ident[0] == "name":
            return (category, ident[1]) in self.names
        return any(all(abs(a - b) <= 1 for (_, a), (_, b) in zip(ident[1], other[1]))
                   for shift in (-1, 0, 1) for other in self.places.get(self.bucket(category, ident, shift), ()))


def abandon_error():
    example = json.dumps(ABANDON_EXAMPLE)
    return ApiError(422, "invalid_args", f'{ABANDON_SHAPE} Example: {example} or {{"abandon": "{SUPERSEDED}"}}.',
                    expected=ABANDON_SHAPE, example=ABANDON_EXAMPLE)


def short(row):
    return row if isinstance(row, str) else "" if row is None else line_json(row)


class Repairs:
    """The board owns both the open work and its outcomes, independently of call retention."""
    def __init__(self):
        self.open = {}
        self.history = []
        # Host-only: repair id -> (document, category, identity, serial of the write that recorded it).
        self.keys = {}
        # (document, category) -> (serial, evidence id) of the latest write that created one.
        self.latest = {}
        self.serial = 0

    def plan(self, raw, clean):
        supplied = "abandon" in raw
        ids = raw.pop("repairs", [])
        abandon = raw.pop("abandon", [])
        shared = raw.pop("reason", None)
        everything = abandon == SUPERSEDED
        if everything:
            abandon = []
        elif not isinstance(abandon, list) or supplied and not abandon:
            raise abandon_error()
        if not isinstance(ids, list) or not supplied and shared is not None:
            raise abandon_error()

        def reason(text):
            if not isinstance(text, str) or len(text.strip()) < 20:
                raise abandon_error()
            return clean(text.strip())

        actions = [(key, None) for key in ids]
        for item in abandon:
            if isinstance(item, str):
                actions.append((item, reason(shared)))
            elif isinstance(item, dict) and set(item) == {"id", "reason"}:
                actions.append((item["id"], reason(item["reason"])))
            else:
                raise abandon_error()
        known = {item["id"] for item in self.history}
        if any(not isinstance(key, str) or key not in known for key, _ in actions) or len(dict(actions)) != len(actions):
            raise ApiError(422, "invalid_args", "Name each open repair on this connection only once.")
        # A later write of the same element may have closed an item since it was read.
        actions = [(key, why) for key, why in actions if key in self.open]
        if everything:
            actions.append((SUPERSEDED, SUPERSEDED))
        return actions

    def superseded(self):
        for key, (document, category, _, serial) in self.keys.items():
            later = self.latest.get((document, category))
            if key in self.open and category and later and later[0] > serial:
                yield key, later[1]

    def close(self, actions):
        closed = 0
        for key, reason in actions:
            if key == SUPERSEDED:
                for other, evidence in list(self.superseded()):
                    item = self.open.pop(other)
                    item["outcome"] = "superseded"
                    if evidence:
                        item["closed_by"] = evidence
                    closed += 1
            # Two queued writes can name the same item. Keep the first successful outcome.
            elif item := self.open.pop(key, None):
                item.update(outcome="repaired" if reason is None else "abandoned")
                if reason is not None:
                    item["reason"] = reason
                closed += 1
        return closed

    def succeed(self, document, rows, evidence):
        """A successful row with the same identifying values closes an open failed row of this document."""
        rows = [row for row in rows if row["ok"] and row["category"]]
        if not document or not rows:
            return 0
        self.serial += 1
        for row in rows:
            self.latest[(document, row["category"])] = (self.serial, evidence)
        made = Created(rows)
        closed = 0
        for key, (doc, category, ident, _) in self.keys.items():
            if key in self.open and doc == document and ident and made.has(category, ident):
                item = self.open.pop(key)
                item["outcome"] = "repaired"
                if evidence:
                    item["closed_by"] = evidence
                closed += 1
        return closed

    def record(self, call, task, receipt, clean, document=None, rows=(), tool=None):
        """tool: the tool of a row index, or None for a check of the whole write."""
        named = tool or (lambda index: task)
        label = build_identity()["label"]
        kinds = {row["category"] for row in rows if row["category"]}
        failures = {row["index"]: row for row in rows if not row["ok"]}
        if summary := receipt.get("element_result"):
            for check in ("count_ok", "nothing_removed", "nothing_moved"):
                if summary.get(check) is False:
                    key = secrets.token_hex(10)
                    item = clean(dict(id=key, build=label, call=call, tool=named(None), task=task, index=None, row=None,
                                      check=check, error=f"{check} failed",
                                      notices=summary.get("notices", []), moved=receipt.get("moved", []),
                                      removed=receipt.get("removed", [])))
                    self.open[key] = item
                    self.history.append(item)
                    if len(kinds) == 1:
                        self.keys[key] = (document, *kinds, None, self.serial)
        for group in repair_groups():
            for row in receipt.get(group, ()):
                if group == "warned":
                    if (not isinstance(row, dict) or type(row.get("index")) is not int
                            or type(row.get("id")) is not int or not isinstance(row.get("text"), str)):
                        continue
                    row = dict(index=row["index"], row="", error=row["text"], check="warning", element_id=row["id"])
                key = secrets.token_hex(10)
                item = clean(dict(id=key, build=label, call=call, tool=named(row.get("index")), task=task, **{k: row[k] for k in
                                  ("index", "row", "error", "check", "element_id") if k in row}))
                self.open[key] = item
                self.history.append(item)
                if group == "failed" and isinstance(row, dict) and (failure := failures.get(row.get("index"))):
                    category = failure["category"]
                    self.keys[key] = (document, category, identity(category, failure["row"]), self.serial)

    def groups(self):
        """The open items by tool, check and error text. The key stays the same while the group has items."""
        found = {}
        for item in self.open.values():
            parts = [item.get("tool"), item.get("check"), item.get("error")]
            key = hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()[:8]
            found.setdefault(key, []).append(item)
        return found

    @staticmethod
    def line(key, items):
        first = items[0]
        return dict(group=key, tool=first.get("tool"), check=first.get("check"), count=len(items),
                    error=one_line(str(first.get("error")), reply_budgets.NOTE_CHARS),
                    example=dict(id=first["id"], index=first.get("index"),
                                 row=one_line(short(first.get("row")), reply_budgets.EXAMPLE_ROW)))

    def public(self):
        """Counts and one example per group, always. The rows of a group come on request."""
        found = [self.line(key, items) for key, items in self.groups().items()]
        cut = reply_budgets.page({}, "repairs", found, 0, reply_budgets.REPAIRS)
        shown = cut["repairs"]
        return dict(repairs_open=len(self.open), repairs=shown,
                    **({"repairs_more": len(found) - len(shown)} if len(shown) < len(found) else {}))

    def lookup(self, args):
        """One page of every group, or of one group's items, with the full error on the first page."""
        found = self.groups()
        if args.group is None:
            return reply_budgets.page({}, "groups", [self.line(*pair) for pair in found.items()], args.offset,
                                      reply_budgets.REPAIRS_PAGE)
        items = found.get(args.group, [])
        head = dict(group=args.group)
        if items:
            head.update({k: items[0].get(k) for k in ("tool", "check") + (() if args.offset else ("error",))})
        elif found:
            head["open_groups"] = list(found)[:20]
        # Named once in the head or only in the report. Another task or an extra field stays with its row.
        rows = [{k: v for k, v in item.items() if k not in ("build", "tool", "check", "error")
                 and not (k == "task" and v == item.get("tool"))} for item in items]
        return reply_budgets.page(head, "rows", rows, args.offset, reply_budgets.REPAIRS_PAGE)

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
    abandoned: bool = False
    write_started: float | None = None
    stage_note: tuple | None = None  # (stage it is about, or None to give it always, text)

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
    if "rows_ok" in result or ("rows" in result and "ok" in result and result.get("verifier") is False):
        ok = result.get("state") == "done"
    if call.prepare:
        ok = result.get("prepared") is True
    elif (call.repair_plan or call.abandoned) and not receipt and not entries and result.get("state") == "answered":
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

    async def read(self, since, wait_s, written=None):
        """written: gives the counts of the written elements, which share the progress budget."""
        target = self.seq if since is None else since
        if wait_s:
            try:
                async with asyncio.timeout(wait_s):
                    while not self.closing and self.seq <= target:
                        await self.event.wait()
            except TimeoutError:
                pass
        # The repairs have their own budget beside the 3,000 characters of progress. Every row is one lookup away.
        return {**self.snapshot(since or 0, written() if written else None), **self.repairs.public()}

    def snapshot(self, since, elements=None):
        now = self.clock()
        active = list(islice((c for c in self.calls.values() if c.seq > since), 21))
        done = [row for seq, row in self.done if seq > since]
        reply = dict(seq=self.seq, mode=self.mode, calls=[c.public(now) for c in active[:20]],
                     done=[], tools=[], gates=self.gates, more=len(active) > 20 or len(done) > 20)
        if elements:
            reply["elements"] = elements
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
