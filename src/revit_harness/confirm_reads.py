"""Use the executor's own fresh precondition/ledger probes to verify the pending card."""
import asyncio
from collections import deque

from revit_bridge.execution import document_info, preconditions

from revit_harness.document_changes import DocumentHeader, document_state
from revit_harness.errors import ApiError, ProjectCheckError
from revit_harness.ports import current
from revit_harness.read_client import StampedClient

# One unverified document on a write not yet sent is read again once after this pause (task book 31 M1):
# an add-in still finishing an earlier request can refuse a single probe.
REREAD_PAUSE = .25


def check_rows_guard(state, guard):
    stamp, key = guard
    if not isinstance(state, DocumentHeader) or not state.same_project(stamp):
        raise ProjectCheckError(409, "rows_changed", "The document changed. Preview the rows again.",
                                rows_changed=True, row_key=key)


class ConfirmReads(StampedClient):
    """Collect at the executor's first probe, after its gate, health and sandbox checks."""
    def __init__(self, client, spec, pack):
        super().__init__(client)
        self.spec = spec
        self.pack = pack
        self.pending = True
        self.recording = False
        self.replies = deque()
        self.generation = client.connection_generation
        self.documents = set()
        self.invalid = False
        self.verification_error = None
        self.row_guard = None

    async def _read(self, method, args, kwargs):
        if self.pending:
            self.pending = False
            self.recording = True
            try:
                await self._verify()
            except ApiError as exc:
                self.verification_error = exc
                self.invalid = True
                # Transport errors stop the bridge's best-effort preconditions before token consumption.
                raise ConnectionError(str(exc)) from exc
            except BaseException:
                self.invalid = True
                raise
            finally:
                self.recording = False
        if self.invalid or self.generation != self.client.connection_generation:
            raise ConnectionError("Project verification was interrupted during confirmation.")
        request = method, args, kwargs
        if self.recording:
            if method == "send_code":
                reply = await super().send_code(*args, **kwargs)
                self.documents.add(self.document_id)
            else:
                reply = await self.client.send_command(*args, **kwargs)
            self.replies.append((request, reply))
            return reply
        if self.replies:
            expected, reply = self.replies.popleft()
            if request != expected:
                self.invalid = True
                raise RuntimeError("Revit precondition probes changed during confirmation.")
            return reply
        if method == "send_code":
            stamp = self.spec.snapshot_document_state
            latest = current().writes.history.latest
            if stamp and latest and not stamp.same_document(latest):
                self.changed = self.invalid = True
                raise ConnectionError("The document watcher or the active document changed.")
            self.expected = self.spec.snapshot_document_id or self.expected
            if getattr(self.spec, "elements", None) and args[0] == self.spec.execution_projection()["code"]:
                kwargs["elements"] = self.spec.elements.get("looped", True)
            reply = await super().send_code(*args, **kwargs)
            if self.changed:
                self.invalid = True
            return reply
        return await getattr(self.client, method)(*args, **kwargs)

    async def send_code(self, *args, **kwargs):
        return await self._read("send_code", args, kwargs)

    async def send_command(self, *args, **kwargs):
        return await self._read("send_command", args, kwargs)

    async def _document(self):
        warnings = []
        if self.pack is None:
            document = await document_info(self, warnings)
        else:
            _, document = await preconditions(self, self.pack, warnings)
        unverified = (not document.get("fingerprint") or None in self.documents or not self.documents
                      or any(w.startswith("preconditions skipped:") for w in warnings))
        return document, unverified

    async def _verify(self):
        document, unverified = await self._document()
        if unverified:
            # The executor replays only the probes of the reading that verified the document.
            self.replies.clear()
            self.documents.clear()
            await asyncio.sleep(REREAD_PAUSE)
            document, unverified = await self._document()
        # The bridge's own probes yield between the earlier gate check and
        # dispatch. Only the first chunk runs _verify, before consuming the token.
        if self.row_guard:
            state = await document_state(self.client, current().writes)
            check_rows_guard(state, self.row_guard)
        if unverified:
            raise ProjectCheckError(503, "revit_unreachable", ProjectCheckError.FINGERPRINT)
        if (document["fingerprint"] != self.spec.snapshot_fingerprint or len(self.documents) != 1
                or self.spec.snapshot_document_id and self.spec.snapshot_document_id not in self.documents):
            raise ProjectCheckError(409, "card_changed", ProjectCheckError.PROJECT_CHANGED)
        self.expected, = self.documents
