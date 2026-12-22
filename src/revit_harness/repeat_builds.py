"""Task book 32 P3: a creating call repeated on the same document does not build twice.

A row table or a single call to a built-in creating tool gets a key: the tool, its installed file digest and
the final rows in order (after mapping). The connection keeps the last 50 keys with the reply, the evidence id,
the created ids and the document stamp right after the write. A call with a remembered key is answered from
memory, with nothing sent, while the change journal shows its elements unchanged. Without that proof
one guarded presence read must find every sampled ID on that document. A call that left rows out is not
remembered: the record per row (written_elements) decides about it."""
from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass, field
import hashlib
import json

from revit_harness import built as closing, builtin_rows
from revit_harness.element_rows import CREATING_BUILTINS


KEPT = 50
PRESENT_IDS = 2000
ALREADY = ("Already built by {evidence}: the same call ran on this document and {presence}. "
           "Nothing was sent. Set run_again: true only if the designer asked to build them again.")
PARTIAL = ("The same call ran on this document ({evidence}) and {failed} of its {rows} rows failed. Nothing was sent. "
           "Send only the failed rows; the others were built.")


def tool_digest(revit, tool):
    """The installed file that would run, so a changed tool is a new call."""
    if tool in builtin_rows.HARNESS:
        return "harness:" + builtin_rows.HARNESS[tool].fingerprint
    try:
        origin, path = revit.pack_origin(tool)
        return f"{origin}:{hashlib.sha256(path.read_bytes()).hexdigest()}" if path else None
    except (OSError, ValueError):
        return None


def key(revit, kind, tool, rows):
    """None when the tool or its file is unknown; such a call is never answered from memory.
    The kind (a row table or a single call) keeps the reply shape of the earlier call."""
    if not isinstance(tool, str) or not isinstance(rows, list) or not rows:
        return None
    digest = tool_digest(revit, tool)
    if digest is None:
        return None
    try:
        text = json.dumps([kind, tool, digest, rows], sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def creating_single(revit, tool):
    """A single call to a built-in creating tool. Row tables qualify for every installed creating tool."""
    try:
        return tool in CREATING_BUILTINS and revit.pack_origin(tool)[0] == "builtin"
    except (OSError, ValueError):
        return False


@dataclass
class Record:
    reply: dict
    evidence_id: str | None
    ids: list
    failed: list
    rows: int
    document_id: str
    change_seq: int | None
    document: tuple | None = None  # change_evidence.document_key()
    since: tuple | None = None  # the journal position right before the write

    def sample(self):
        """At most 2,000 ids for one presence read: all of them, else the first and last thousand."""
        ids = list(dict.fromkeys(self.ids))
        return set(ids if len(ids) <= PRESENT_IDS else ids[:PRESENT_IDS // 2] + ids[-PRESENT_IDS // 2:])

    def answer(self, proven=False):
        """proven: the journal covered every id, so none was sampled."""
        evidence = self.evidence_id or "an earlier run"
        if self.failed:
            return dict(session_id=self.reply.get("session_id"), state="partial", already_ran=True,
                        evidence_id=self.evidence_id, rows=self.rows, ok=self.rows - len(self.failed),
                        failed=deepcopy(self.failed), ids=list(self.ids), usage=[],
                        text=PARTIAL.format(evidence=evidence, failed=len(self.failed), rows=self.rows),
                        next="Send only the failed rows, corrected if needed.")
        reply = deepcopy(self.reply)
        count = len(set(self.ids))
        presence = (f"we checked {PRESENT_IDS} of {count} created elements and found all {PRESENT_IDS}"
                    if count > PRESENT_IDS and not proven else f"the {count} elements it created still exist")
        reply.update(already_ran=True, evidence_id=self.evidence_id, usage=[],
                     text=ALREADY.format(evidence=evidence, presence=presence))
        reply.pop("next", None)
        return reply


def record(result, latest):
    """What a finished creating call leaves to remember, or None when nothing was built, rows were left out or it
    is unknown."""
    if latest is None or not getattr(latest, "document_id", None) or any("id" in r for r in result.get("existing") or ()):
        return None
    reply = {k: v for k, v in result.items() if k not in ("usage", "state_seq")}
    if "rows" in result and "ids" in result:
        ids, failed, evidence = result.get("ids") or [], result.get("failed") or [], result.get("evidence_id")
        rows = result["rows"]
    else:
        receipt = result.get("execution") or {}
        if receipt.get("success") is not True:
            return None
        value = receipt.get("result")
        ids = [value] if type(value) is int and value > 0 else list(closing.extract_ids(value))
        failed, evidence, rows = [], receipt.get("evidence_id"), 1
    if not ids or not all(type(i) is int for i in ids):
        return None  # nothing built, so running again is the only way to build it
    return Record(deepcopy(reply), evidence, list(ids), deepcopy(failed), rows, latest.document_id,
                  getattr(latest, "change_seq", None))


@dataclass
class Memory:
    entries: OrderedDict = field(default_factory=OrderedDict)
    pending: dict = field(default_factory=dict)  # session id of a card -> key, until it is confirmed

    def remember(self, key, item):
        self.entries.pop(key, None)
        self.entries[key] = item
        while len(self.entries) > KEPT:
            self.entries.popitem(last=False)

    async def answer(self, key, client, proof=None, named=()):
        """The earlier reply when its elements are still as written on that document, else None.
        proof: gives the change_evidence.Chain of a document, or None when the journal proves nothing.
        named: ids of other elements that the rows refer to."""
        item = self.entries.get(key)
        if item is None:
            return None
        chain = proof and item.document and await proof(item.document)
        status = chain and chain.status([*item.ids, *named], item.since)
        if status == "written":
            return item.answer(proven=True)
        if status:
            self.entries.pop(key, None)  # changed or deleted since: run normally
            return None
        sample = item.sample()
        present = await closing.present_ids(client, item.document_id, sample)
        if present is None:
            return None  # unknown or another document: run normally
        if present != sample:
            self.entries.pop(key, None)  # deleted since: run normally
            return None
        return item.answer()
