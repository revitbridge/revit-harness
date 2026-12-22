"""The add-in's document clock, bounded change journal and ledger provenance."""
from collections import Counter, OrderedDict, deque
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timezone
import json
from threading import Lock

from pydantic import BaseModel, ConfigDict, Field
from revit_bridge.evidence.ledger import Ledger, RECORD_FIELDS, new_id
from revit_bridge.revit.capabilities import discover
from revit_harness.build import build_identity
from revit_harness.call_timing import phase, timed


JOURNALS = 8
JOURNAL_ENTRIES = 500  # as many as the add-in keeps
JOURNAL_IDS = 200_000


class DocumentStamp(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)
    watch_id: str = Field(min_length=1)
    document_id: str = Field(min_length=1)
    change_seq: int = Field(ge=0)
    selection_seq: int | None = Field(ge=0)
    active_view_id: int

    def same_document(self, other):
        return other is not None and (self.watch_id, self.document_id) == (other.watch_id, other.document_id)

    def same_project(self, other):
        return self.same_document(other) and self.change_seq == other.change_seq


class DocumentHeader(DocumentStamp):
    title: str
    path_hash: str
    is_modifiable: bool
    oldest_seq: int = Field(ge=0)

    def stamp(self):
        return DocumentStamp(watch_id=self.watch_id, document_id=self.document_id, change_seq=self.change_seq,
                             selection_seq=self.selection_seq, active_view_id=self.active_view_id)


class Change(BaseModel):
    model_config = ConfigDict(strict=True)
    seq: int = Field(ge=1)
    added: list[int] = Field(max_length=2000)
    modified: list[int] = Field(max_length=2000)
    deleted: list[int] = Field(max_length=2000)
    transactions: list[str]
    truncated: bool

    def summary(self):
        kinds = ("added", "modified", "deleted")
        return {"seq": self.seq, "counts": {k: len(getattr(self, k)) for k in kinds},
                "transactions": [name[:240] for name in self.transactions[:50]], "truncated": self.truncated,
                **{k: getattr(self, k)[:50] for k in kinds}}


class ChangeSet(DocumentHeader):
    complete: bool
    changes: list[Change] = Field(max_length=500)


class ChangeHistory:
    """Process totals begin at first observation. Missing ring entries have no invented counts."""
    def __init__(self):
        self.latest = None
        self.oldest_seq = None
        self.cursor = None
        self.total = 0
        self.recent = deque(maxlen=100)
        self._ambiguous_through = {}
        self._journals = OrderedDict()  # (watch_id, document_id) -> {number: its whole entry}
        self._epochs = Counter()  # how often the numbers of a document started again
        self._lock = Lock()

    def journal(self, document):
        with self._lock:
            return dict(self._journals.get(document, ()))

    def epoch(self, document):
        with self._lock:
            return self._epochs[document]

    def _keep(self, report):
        """Whole entries for change_evidence. recent has only counts and the first ids."""
        kept = self._journals.setdefault((report.watch_id, report.document_id), {})
        self._journals.move_to_end((report.watch_id, report.document_id))
        while len(self._journals) > JOURNALS:
            self._journals.popitem(last=False)
        kept.update((event.seq, event) for event in report.changes)
        size = sum(len(e.added) + len(e.modified) + len(e.deleted) for e in kept.values())
        for seq in sorted(kept):
            if len(kept) <= JOURNAL_ENTRIES and size <= JOURNAL_IDS:
                break
            event = kept.pop(seq)
            size -= len(event.added) + len(event.modified) + len(event.deleted)

    def observe(self, state):
        with self._lock:
            previous = self.latest
            self.latest = state.stamp()
            self.oldest_seq = state.oldest_seq
            if previous is None or previous.watch_id != state.watch_id:
                self._ambiguous_through.clear()
            if state.same_document(previous) and state.change_seq < previous.change_seq:
                self._journals.pop((state.watch_id, state.document_id), None)
                self._epochs[state.watch_id, state.document_id] += 1
                self._ambiguous_through[state.document_id] = max(
                    previous.change_seq, self._ambiguous_through.get(state.document_id, 0))
            ceiling = self._ambiguous_through.get(state.document_id)
            if ceiling is not None:
                # Pending cards can carry any of the reused numbers, including the
                # old high-water mark. They cannot prove which revision they describe.
                self.cursor = self.latest
                if state.change_seq <= ceiling:
                    return False
                del self._ambiguous_through[state.document_id]
                self.total += state.change_seq - ceiling
                return True
            if state.same_document(previous):
                self.total += state.change_seq - previous.change_seq
                return True
            self.cursor = self.latest
            return True

    def record(self, report):
        with self._lock:
            if not report.same_project(self.latest):
                return
            self.cursor = report.stamp()
            self._keep(report)
            last = self.recent[-1][0] if self.recent else 0
            for event in report.changes:
                index = self.total - report.change_seq + event.seq
                if index > last:
                    self.recent.append((index, dict(watch_id=report.watch_id, document_id=report.document_id,
                                                    **event.summary())))

    def status(self):
        with self._lock:
            return {"change_seq": self.latest.change_seq if self.latest else None,
                    "selection_seq": self.latest.selection_seq if self.latest else None,
                    "changes_since_start": self.total, "recent_changes": [deepcopy(e) for _, e in self.recent]}

    def since(self, cursor):
        with self._lock:
            rows = [row for index, row in self.recent if index > cursor]
            names = dict.fromkeys(name for row in rows for name in row["transactions"])
            summary = {"events": self.total - cursor, "transactions": list(names)[:20],
                       "unavailable_events": self.total - cursor - len(rows),
                       **{k: sum(row["counts"][k] for row in rows) for k in ("added", "modified", "deleted")}}
            if truncated := sum(row["truncated"] for row in rows):
                summary["truncated_events"] = truncated
            return self.total, summary

    def interval(self, before, after):
        """Identify this dispatch's slice of the journal even across document switches."""
        with self._lock:
            if (after and after.same_document(before) and after.same_project(self.latest)
                    and after.change_seq >= before.change_seq):
                return self.total - (after.change_seq - before.change_seq), self.total

    def counts(self, start, end):
        with self._lock:
            rows = [row for index, row in self.recent if start < index <= end]
            if len(rows) == end - start and not any(row["truncated"] for row in rows):
                return {key: sum(row["counts"][key] for row in rows) for key in ("added", "modified", "deleted")}

    def verifies_write(self, state, start, end):
        """Check journal continuity and the elements touched by a failed run, without a bridge call."""
        with self._lock:
            if (not state.same_document(self.latest) or start is None or not start <= end <= state.change_seq
                    or self.latest.change_seq < end or self.oldest_seq > start + 1
                    or state.document_id in self._ambiguous_through):
                return False
            affected = set()
            cursor = start
            for _, row in self.recent:
                if (row["watch_id"] != state.watch_id or row["document_id"] != state.document_id
                        or not start < row["seq"] <= self.latest.change_seq):
                    continue
                if (row["seq"] != cursor + 1 or row["truncated"]
                        or any(len(row[k]) != count for k, count in row["counts"].items())):
                    return False
                cursor = row["seq"]
                ids = row["added"] + row["modified"] + row["deleted"]
                if cursor <= end:
                    affected.update(ids)
                elif not affected.isdisjoint(ids):
                    return False
            return cursor == self.latest.change_seq


UNSUPPORTED = object()


async def supported(client):
    if not callable(getattr(client, "send_command", None)):
        return False
    generation = getattr(client, "connection_generation", None)
    if getattr(client, "_unknown_document_method", UNSUPPORTED) == generation:
        return False
    flag = getattr(client, "document_feature", None)
    if flag and flag[0] == generation:
        return flag[1]
    with phase("discover"):
        caps = await discover(client)
    if caps.state == "unknown":
        # The published parser also expects a protocol or methods list. The
        # document watcher is advertised by its boolean feature alone.
        flag = getattr(client, "document_feature", None)
        if flag and flag[0] == generation:
            return flag[1]
        return None
    return caps.features.get("document_changes") is True


async def _command(client, method, params, model):
    try:
        reply = await client.send_command(method, params)
        if not reply.success:
            message = (reply.error or "").strip().casefold()
            if (getattr(reply, "error_code", None) == -32601 or message.startswith("unknown method")
                    or message in ("method not found", f"method '{method}' not found")):
                client._unknown_document_method = getattr(client, "connection_generation", None)
            return None
        return model.model_validate(reply.result)
    except Exception:  # A failed optional command is never proof of an unchanged project.
        return None


@timed("state")
async def document_state(client, writes):
    feature = await supported(client)
    if feature is False:
        return UNSUPPORTED
    state = await _command(client, "get_document_state", {}, DocumentHeader) if feature else None
    previous = writes.history.latest
    if state is None or state.oldest_seq > state.change_seq + 1 or not writes.history.observe(state):
        writes.forget_snapshot()
        return None
    if previous and not state.same_document(previous):
        writes.forget_snapshot()
    writes.observe_document(state.document_id)
    return state


@timed("state")
async def document_changes(client, since, state, writes):
    report = await _command(client, "get_document_changes", {"since_seq": since}, ChangeSet)
    if (report is None or not report.same_document(state) or report.change_seq < state.change_seq
            or report.oldest_seq > report.change_seq + 1):
        return None
    start = max(since + 1, report.oldest_seq)
    sequences = [event.seq for event in report.changes]
    if (sequences != sorted(set(sequences)) or any(n < start or n > report.change_seq for n in sequences)
            or report.complete and len(sequences) != report.change_seq - since):
        return None
    if not writes.history.observe(report):
        return None
    writes.history.record(report)
    return report


def report_pair(state):
    return json.dumps([state.watch_id, state.document_id], separators=(",", ":"))


async def check_report_path(client, state, reports):
    if isinstance(state, DocumentHeader) and state.path_hash and reports is not None:
        await reports.check_path(client, state, report_pair(state))


async def missing_creations(client, state, ids):
    """Only a successful, guarded negative answer establishes a new file generation."""
    from revit_harness.read_client import StampedClient

    if not ids:
        return False
    code = ("var harnessCreatedIds = new long[] { " + ",".join(map(str, ids)) + " };\n"
            "foreach (long id in harnessCreatedIds)\n"
            "    if (document.GetElement(new ElementId(id)) != null) return true;\n"
            "return false;")
    try:
        reply = await StampedClient(client, expected=state.document_id).send_code(code)
        return reply.success and reply.result is False
    except Exception:
        return False


def report_identity(state, reports=None):
    """Only a successful header read identifies a run. Never use this key for a live write guard."""
    if not isinstance(state, DocumentHeader):
        return None
    # Both the wire schema and the pending-tool registry store a string.
    pair = report_pair(state)
    if state.path_hash:
        if reports is not None:
            reports.remember_path(pair, state.path_hash)
        return state.path_hash
    return reports.resolve_document(pair) if reports is not None else pair


async def read_status(client, writes, reports=None):
    state = await document_state(client, writes)
    if isinstance(state, DocumentHeader):
        await check_report_path(client, state, reports)
        cursor = writes.history.cursor
        if state.same_document(cursor) and state.change_seq > cursor.change_seq:
            if await document_changes(client, cursor.change_seq, state, writes) is None:
                writes.forget_snapshot()
        return writes.history.status(), report_identity(state, reports)


_evidence = ContextVar("document_state_evidence", default=None)


@contextmanager
def state_evidence(state, basis, *, snapshot_age=None, batch=None, notes=(), review=None):
    meta = {}
    if isinstance(state, DocumentStamp):
        meta["document_state"] = dict(watch_id=state.watch_id, document_id=state.document_id,
                                      change_seq=state.change_seq, basis=basis)
    if snapshot_age is not None:
        meta["document_basis"] = {"source": "snapshot", "age_seconds": snapshot_age}
    token = _evidence.set((meta, batch, notes, review))
    try:
        yield
    finally:
        _evidence.reset(token)


@timed("ledger")
def append_batch_record(ledger, record, batch, notes=()):
    # Bridge 0.15 filters top-level fields in Ledger.append. Keep its JSONL
    # layout and evidence IDs and append the extended row in a single write.
    from revit_harness.batch_results import batch_data
    from revit_harness.ports import current
    from revit_harness.trace import Redactor

    if batch:
        record = {**record, "batch": batch}
    if notes:
        record = {**record, "monitor_notes": list(notes)}
    record = Redactor(*current().known_secrets()).clean(dict(batch_data(record), build=build_identity()["label"]))
    if not isinstance(ledger, Ledger) or type(ledger).append is not Ledger.append:
        return ledger.append(record)
    now = datetime.now(timezone.utc)
    ident = new_id(now)
    row = dict.fromkeys(RECORD_FIELDS)
    row.update(record, id=ident, ts=now.isoformat(timespec="seconds").replace("+00:00", "Z"))
    ledger.directory.mkdir(parents=True, exist_ok=True)
    with (ledger.directory / f"{now:%Y-%m}.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return ident


class _DocumentLedger:
    def __init__(self, ledger, meta, batch, notes, review):
        self.ledger = ledger
        self.review = review
        self.meta = meta
        self.batch = batch
        self.notes = notes

    @timed("ledger")
    def append(self, record):
        if self.meta:
            record = {**record, "document": {**(record.get("document") or {}), **self.meta}}
        if self.review:
            record = {**record, **self.review}
        if self.batch or self.notes or self.review or "failed" in record:
            return append_batch_record(self.ledger, record, self.batch, self.notes)
        return self.ledger.append(record)


def execution_ledger(ledger):
    meta = _evidence.get()
    return _DocumentLedger(ledger, *meta) if meta else ledger
