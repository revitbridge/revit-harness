"""Process-wide project facts and the document clock that justified each observation."""
import asyncio
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace

from revit_bridge.snapshot.project import ActiveView, ProjectSnapshot, SelectedElement, fingerprint_of, levels_of
from revit_bridge.snapshot.query import LEVELS_CODE

from revit_harness.ports import current
from revit_harness.call_timing import timed
from revit_harness.errors import ApiError
from revit_harness.document_changes import UNSUPPORTED, DocumentHeader, DocumentStamp, document_changes, document_state
from revit_harness.read_client import StampedClient


SNAPSHOT_REUSE_SECONDS = 5


@dataclass(frozen=True, eq=False)
class SnapshotEntry:
    value: ProjectSnapshot
    categories: frozenset[str]
    taken: float
    write_count: int | None
    stamp: DocumentStamp | None = None       # Parts actually collected.
    observed: DocumentStamp | None = None    # Latest state, possibly ahead after a write.
    basis: str = "reread"
    watched: bool = False
    facts: dict = field(default_factory=dict)  # Supplemental queries at this project revision.


@dataclass
class _Batch:
    epoch: int | None = None
    state: DocumentHeader | None = None


_batch = ContextVar("snapshot_batch", default=None)


@contextmanager
def batch_snapshots():
    token = _batch.set(_Batch())
    try:
        yield
    finally:
        _batch.reset(token)


VIEW_CODE = """var view = document.ActiveView;
return new { id = view.Id.ToString(), name = view.Name, view_type = view.ViewType.ToString(),
             level = view.GenLevel?.Name };"""
SELECTION_CODE = """var ids = new UIDocument(document).Selection.GetElementIds();
return new { count = ids.Count, items = ids.Take(20).Select(id => document.GetElement(id))
    .Where(e => e != null).Select(e => new { id = e.Id.ToString(), name = e.Name,
                                             category = e.Category?.Name ?? "" }).ToList() };"""


async def _refresh_ui(client, entry, state, selection, view):
    stamped = StampedClient(client)
    updates = {}
    stamp = entry.stamp
    try:
        if view and stamp.active_view_id != state.active_view_id:
            reply = await stamped.send_code(VIEW_CODE)
            if not reply.success or stamped.document_id != state.document_id or int(reply.result["id"]) != state.active_view_id:
                return None
            updates["active_view"] = ActiveView.model_validate(reply.result)
            stamp = stamp.model_copy(update={"active_view_id": state.active_view_id})
        if selection and (stamp.selection_seq is None or stamp.selection_seq != state.selection_seq):
            reply = await stamped.send_code(SELECTION_CODE)
            if not reply.success or stamped.document_id != state.document_id:
                return None
            count = reply.result["count"]
            if type(count) is not int or count < 0 or len(reply.result["items"]) != min(count, 20):
                return None
            updates.update(selection_count=count, selection=[SelectedElement.model_validate(row) for row in reply.result["items"]])
            stamp = stamp.model_copy(update={"selection_seq": state.selection_seq})
    except (ValueError, KeyError, TypeError, OSError):
        return None
    value = entry.value.model_copy(update=updates) if updates else entry.value
    return replace(entry, value=value, stamp=stamp, observed=state.stamp(), basis="unchanged")


async def _apply_level_changes(client, entry, report):
    """Levels are the one complete ID table in the snapshot. Other parts contain names or samples."""
    if not report.complete or report.oldest_seq > entry.stamp.change_seq + 1 or not report.changes:
        return None
    names = {lv.id: lv.name for lv in entry.value.levels}
    if any(e.truncated or e.added or e.deleted or not e.modified or not names.keys() >= set(e.modified)
           for e in report.changes):
        return None
    stamped = StampedClient(client)
    try:
        reply = await stamped.send_code(LEVELS_CODE)
        if not reply.success or stamped.document_id != report.document_id:
            return None
        rows = reply.result
        fields = {"Id", "Name", "ElevationMm"}
        if (not isinstance(rows, list) or len(rows) != len(names)
                or any(not isinstance(row, dict) or not fields <= row.keys() for row in rows)):
            return None
        levels = levels_of(rows)
    except (OSError, TypeError, KeyError, ValueError):
        return None
    # A rename can also appear in the active view and selected-element names.
    if names != {lv.id: lv.name for lv in levels}:
        return None
    doc = entry.value.document
    value = entry.value.model_copy(update={"levels": levels, "fingerprint": fingerprint_of(doc["title"], doc["revit_version"], levels)})
    return replace(entry, value=value, stamp=entry.stamp.model_copy(update={"change_seq": report.change_seq}))


@timed("snapshot")
def unreadable(snapshot):
    """Revit answered but could not read the active project at all (still opening, or no project active)."""
    return not snapshot.document.get("title") and any(str(w).startswith("snapshot code failed")
                                                       for w in snapshot.warnings)


async def readable_snapshot(categories=(), **kwargs):
    """project_snapshot, read once more when Revit could not read the active project. Task book 31 M7: a call
    bound to an unreadable project was sent blind (validator_before_failed) or went stale (not_ready)."""
    from revit_harness import confirm_reads
    entry = await project_snapshot(categories, **kwargs)
    if not unreadable(entry.value):
        return entry
    await asyncio.sleep(confirm_reads.REREAD_PAUSE)
    entry = await project_snapshot(categories, **{k: v for k, v in kwargs.items() if k != "checked"})
    if unreadable(entry.value):
        cause = next(str(w) for w in entry.value.warnings if str(w).startswith("snapshot code failed"))
        raise ApiError(503, "revit_unreachable",
                       f"Revit could not read the active project ({cause[:300]}). Nothing was sent. Make sure a "
                       "project is open and active in Revit, then send the call again.")
    return entry


async def project_snapshot(categories=(), *, fresh=False, level_names=(), client=None, checked=None,
                           selection=False, view=False):
    ports = current()
    writes = ports.writes
    try:
        if client is None:
            client = await ports.revit.client()
        async with getattr(client, "snapshot_lock", nullcontext()):
            return await _snapshot(ports, client, frozenset(categories), fresh, level_names, checked, selection, view)
    except BaseException:
        writes.forget_snapshot()
        raise


async def _snapshot(ports, client, needed, fresh, level_names, checked, selection, view):
    writes = ports.writes
    connection = (ports.revit.scope, client, getattr(client, "connection_generation", None))
    entry, epoch, count = writes.snapshot_state(connection)
    # One structured read may reconcile before and after issuing its token. Only that
    # entry can carry its observation forward, and only across an undisturbed local gate.
    if (checked is not None and checked.watched and entry is checked and count is not None
            and count == checked.write_count and needed <= checked.categories
            and (not checked.observed or checked.observed.same_project(writes.history.latest))):
        return checked
    batch = _batch.get()
    pinned_state = (batch.state if batch and batch.epoch == epoch and batch.state and entry
                    and count is not None and count == entry.write_count and batch.state.same_project(entry.stamp)
                    and batch.state.same_project(writes.history.latest) else None)
    state = pinned_state or await document_state(client, writes)
    watched = state is not UNSUPPORTED
    now = ports.clock.monotonic()
    if state is UNSUPPORTED:
        if (not fresh and entry and entry.stamp is None and count == entry.write_count and needed <= entry.categories):
            pinned = batch is not None and batch.epoch == epoch
            exact = not level_names or set(level_names) <= {lv.name for lv in entry.value.levels}
            if pinned or (exact and 0 <= now - entry.taken <= SNAPSHOT_REUSE_SECONDS):
                if batch:
                    batch.epoch = epoch
                return entry
        state = None
    elif state and entry and state.same_document(entry.stamp):
        since = entry.stamp.change_seq
        if state.change_seq == since and state.oldest_seq <= since + 1 and needed <= entry.categories:
            hit = await _refresh_ui(client, entry, state, selection, view)
            if hit:
                hit = replace(hit, write_count=count, basis="batch" if pinned_state else "unchanged")
                writes.remember_snapshot(hit, epoch)
                if batch:
                    batch.epoch, batch.state = epoch, state
                return hit
        elif state.change_seq > since:
            report = await document_changes(client, since, state, writes)
            if report and state.oldest_seq <= since + 1 and needed <= entry.categories:
                updated = await _apply_level_changes(client, entry, report)
                if updated and (hit := await _refresh_ui(client, updated, report, selection, view)):
                    hit = replace(hit, write_count=count, basis="reread")
                    writes.remember_snapshot(hit, epoch)
                    if batch:
                        batch.epoch, batch.state = epoch, report
                    return hit
            if report is None:
                # The changes reply may belong to a new watcher. No clock from that
                # exchange can certify a card. A later state read can establish a baseline.
                state = None
            else:
                state = report
    elif state and state.same_document(writes.history.cursor) and state.change_seq > writes.history.cursor.change_seq:
        # Status or a confirm may have observed the project before this first collection.
        await document_changes(client, writes.history.cursor.change_seq, state, writes)
    if watched:
        _, epoch, _ = writes.snapshot_state(connection)
    snapshot = await ports.revit.snapshot_now(client, sorted(needed))
    doc = snapshot.document.get("document_id")
    stamp = state.stamp() if state and doc == state.document_id and not snapshot.warnings else None
    result = SnapshotEntry(snapshot, needed, now, count, stamp, stamp,
                           basis="batch" if pinned_state else "reread", watched=watched)
    if snapshot.warnings or not doc or state and stamp is None:
        writes.forget_snapshot()
    elif count is not None and connection[-1] == getattr(client, "connection_generation", None):
        writes.remember_snapshot(result, epoch)
        if batch:
            batch.epoch, batch.state = epoch, state if stamp else None
    return result
