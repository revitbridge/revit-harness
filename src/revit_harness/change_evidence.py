"""What the add-in's change journal proves about elements this connection wrote.

The journal gives one number per transaction with the ids it added, modified and deleted. A chain follows those
numbers without a gap. Nothing is compared or predicted: an id counts as changed when the journal names it as
modified, whoever did it. The one exception is a creating write of this connection, such as a later wall that joins:
its entry adds an id that the write returned."""
from collections import deque

from revit_harness.document_changes import JOURNAL_ENTRIES, DocumentHeader, document_changes, document_state
from revit_harness.read_client import leave_running, within

DRY_RUN = "revit-bridge dry run"  # the add-in's transaction name for a run that it rolls back
HELD = 200_000  # changed or deleted ids of one document
SECONDS = 1.


def document_key(stamp):
    """The Revit session and the document of a stamp or header, or None without one."""
    return (stamp.watch_id, stamp.document_id) if stamp else None


class Chain:
    """One document. Its numbers from start (exclusive) through seq are known."""
    def __init__(self, seq, epoch):
        self.start = self.seq = seq
        self.epoch = epoch  # the add-in can start its numbers again
        self.writing = None  # the number before a write that has not ended: its ids are not known yet
        self.created = deque(maxlen=JOURNAL_ENTRIES)  # ids of each own creating write whose entry was not passed
        self.modified = {}  # id -> the last number that modified it, own creating writes left out
        self.deleted = {}  # id -> the last number that deleted it

    def restart(self, seq):
        """What happened before seq is not known completely. Known changes stay known."""
        self.start = self.seq = max(seq, self.seq)

    def creating(self, change):
        """This entry is a creating write of this connection. One write is one transaction."""
        for i, ids in enumerate(self.created):
            if not ids.isdisjoint(change.added):
                for _ in range(i + 1):
                    self.created.popleft()
                return True
        return False

    def advance(self, journal):
        """Follow the entries that are held, up to a missing one or to a write that has not ended."""
        while (change := journal.get(self.seq + 1)) and (self.writing is None or change.seq <= self.writing):
            after = journal.get(change.seq + 1)
            if change.truncated:
                # All three lists share one limit, so a deletion can be missing after many additions.
                self.restart(change.seq)
                continue
            if change.transactions == [DRY_RUN] and after and after.transactions == [DRY_RUN] and not (
                    after.added or after.modified or after.deleted or after.truncated):
                self.seq = after.seq  # rolled back: the second entry is the rollback
                continue
            self.deleted.update(dict.fromkeys(change.deleted, change.seq))
            if not self.creating(change):
                self.modified.update(dict.fromkeys(change.modified, change.seq))
            self.seq = change.seq
        if len(self.modified) + len(self.deleted) > HELD:
            self.modified.clear()
            self.deleted.clear()
            self.restart(self.seq)

    def status(self, ids, since):
        """written, changed or removed since the number before their write, or None when the journal has a gap."""
        if since is None or since[0] != self.epoch:
            return None
        if any(self.deleted.get(key, 0) > since[1] for key in ids):
            return "removed"
        if any(self.modified.get(key, 0) > since[1] for key in ids):
            return "changed"
        return "written" if self.start <= since[1] <= self.seq else None


class Evidence:
    """The chains of one connection, by document_key()."""
    def __init__(self, documents):
        self.limit = documents
        self.chains = {}

    def known(self, document, history):
        """The chain with everything already read, or None. No Revit read."""
        chain = self.chains.get(document)
        if chain and history.epoch(document) == chain.epoch:
            chain.advance(history.journal(document))
            return chain

    def begin(self, state, history):
        """A write of this connection starts from this state."""
        document = document_key(state)
        chain = self.known(document, history)
        if chain is None:
            self.chains.pop(document, None)
            chain = self.chains[document] = Chain(state.change_seq, history.epoch(document))
            while len(self.chains) > self.limit:
                del self.chains[next(iter(self.chains))]
        chain.writing = state.change_seq

    def end(self, state, history, created=()):
        """The write ended. created: the ids that a guarded built-in creating tool returned. Gives the position its
        elements are followed from, which is right before it."""
        chain = self.chains.get(document_key(state))
        if chain is None or chain.writing is None:
            return None
        before, chain.writing = chain.writing, None
        if created:
            chain.created.append(frozenset(created))
        self.known(document_key(state), history)
        return chain.epoch, before

    async def current(self, client, writes, document):
        """The chain through the document's present number, or None. One state read and at most one journal
        read. A late answer is kept for the next call and this one goes on without it."""
        if not client or not self.known(document, writes.history):
            return None
        try:
            return await within(leave_running(self._current(client, writes, document)), SECONDS)
        except Exception:
            return None

    async def _current(self, client, writes, document):
        state = await document_state(client, writes)
        if not isinstance(state, DocumentHeader) or document_key(state) != document:
            return None
        chain = self.known(document, writes.history)
        if chain is None:
            return None
        if chain.seq < state.change_seq:
            state = await document_changes(client, chain.seq, state, writes)
            if state is None or (chain := self.known(document, writes.history)) is None:
                return None
            if not state.complete:
                chain.restart(state.oldest_seq - 1)
                chain.advance(writes.history.journal(document))
            if chain.seq < state.change_seq and chain.writing is None:
                chain.restart(state.change_seq)  # more ids than are held
        return chain if chain.seq == state.change_seq else None

    def observed(self, writes, document):
        """The chain, when what was already read reaches the last state seen of this document."""
        latest = writes.history.latest
        chain = document_key(latest) == document and self.known(document, writes.history)
        return chain if chain and chain.seq == latest.change_seq else None
