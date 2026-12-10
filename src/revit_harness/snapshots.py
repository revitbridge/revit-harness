"""Short-lived project facts shared by the sessions on one set of ports."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from revit_bridge.snapshot.project import ProjectSnapshot

from revit_harness.ports import current


SNAPSHOT_REUSE_SECONDS = 5


@dataclass(frozen=True, eq=False)
class SnapshotEntry:
    value: ProjectSnapshot
    categories: frozenset[str]
    taken: float
    write_count: int


@dataclass
class _Batch:
    epoch: int | None = None


_batch = ContextVar("snapshot_batch", default=None)


@contextmanager
def batch_snapshots():
    token = _batch.set(_Batch())
    try:
        yield
    finally:
        _batch.reset(token)


async def project_snapshot(categories=(), *, fresh=False, level_names=(), client=None):
    ports = current()
    writes = ports.writes
    try:
        if client is None:
            client = await ports.revit.client()
        connection = (ports.revit.scope, client, getattr(client, "connection_generation", None))
        entry, epoch, count = writes.snapshot_state(connection)
        needed = frozenset(categories)
        now = ports.clock.monotonic()
        batch = _batch.get()
        if not fresh and entry is not None and count == entry.write_count and needed <= entry.categories:
            pinned = batch is not None and batch.epoch == epoch
            exact = not level_names or set(level_names) <= {lv.name for lv in entry.value.levels}
            if pinned or (exact and 0 <= now - entry.taken <= SNAPSHOT_REUSE_SECONDS):
                if batch:
                    batch.epoch = epoch
                return entry.value
        snapshot = await ports.revit.snapshot_now(client, sorted(needed))
        if snapshot.warnings or not snapshot.document.get("document_id"):
            writes.forget_snapshot()
        elif count is not None and connection[-1] == getattr(client, "connection_generation", None):
            entry = SnapshotEntry(snapshot, needed, now, count)
            writes.remember_snapshot(entry, epoch)
            if batch:
                batch.epoch = epoch
        return snapshot
    except BaseException:
        writes.forget_snapshot()
        raise
