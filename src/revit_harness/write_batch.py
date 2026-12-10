"""One approval over an ordered set of fully bound structured writes."""
import json
from typing import Literal

from pydantic import BaseModel, Field
from revit_bridge.capabilities import ToolStore
from revit_bridge.spec.models import projection_hash

from revit_harness import lean_spec
from revit_harness.call_timing import entry_timing
from revit_harness.cards import TASK_LIMIT, CardSpec, line_json, one_line
from revit_harness.errors import ApiError
from revit_harness.lean_context import Reads, bounded_result, choice_source
from revit_harness.snapshots import project_snapshot


MAX_WRITES = 20
CARD_CHARS = 60_000


def execution_ok(receipt):
    validation = receipt.get("validation")
    return receipt.get("success") is True and (validation is None or
                                               isinstance(validation, dict) and validation.get("passed") is True)


class BatchEntry(BaseModel):
    params: dict
    derived: list[str]
    spec: CardSpec
    pack_hash: str


def pack_hash(pack):
    return projection_hash([pack.name, pack.code_template, pack.parameters, pack.read_only, pack.validator,
                            pack.preconditions])


class ApprovedPackStore(ToolStore):
    """Render, check and validate the same pack whose contents were just reverified."""

    def __init__(self, store, pack):
        super().__init__(user_dir=store.user_dir, builtin_dir=store.builtin_dir)
        self.pack = pack

    def load(self, name):
        return self.pack if self.pack.name == name else None


class BatchSpec(BaseModel):
    kind: Literal["batch"] = "batch"
    entries: list[BatchEntry] = Field(min_length=1, max_length=MAX_WRITES)
    task: str | None = None

    def spec_hash(self):
        return projection_hash(self.model_dump(mode="json"))

    def card(self):
        first = self.entries[0].spec
        card = {"kind": self.kind, "card_id": self.spec_hash(), "entries": [],
                "snapshot_document_id": first.snapshot_document_id, "snapshot_fingerprint": first.snapshot_fingerprint}
        if first.snapshot_document_state:
            card["snapshot_document_state"] = first.snapshot_document_state.model_dump()
        if self.task is not None:
            card["task"] = self.task
        for index, entry in enumerate(self.entries, 1):
            card["entries"].append({"index": index, "tool": entry.spec.action.tool, "params": entry.params,
                                    "derived": entry.derived, "lines": entry.spec.card(confirmation=False).splitlines()})
        return card


def bound_card(card):
    """Share the available JSON characters across displays. Never cut a binding or a mark."""
    if len(line_json(card)) <= CARD_CHARS:
        return card
    entries = card["entries"]
    displays = [e["lines"] for e in entries]
    for entry in entries:
        entry["lines"] = []
    remaining = CARD_CHARS - len(line_json(card))
    sizes = sorted((len(line_json(lines)) - 2, i) for i, lines in enumerate(displays))
    for n, (size, i) in enumerate(sizes):
        room = remaining // (len(entries) - n)
        lines = displays[i]
        if size > room:
            original = "\n".join(lines)
            low, high = 0, min(room, len(original) - 1)
            while low < high:
                mid = (low + high + 1) // 2
                if len(line_json(bounded_result(original, mid).splitlines())) - 2 <= room:
                    low = mid
                else:
                    high = mid - 1
            lines = bounded_result(original, low).splitlines()
            size = len(line_json(lines)) - 2
            if size > room:
                raise ApiError(422, "invalid_args", "The complete batch parameters exceed the card limit. Send fewer writes.")
        entries[i]["lines"] = lines
        remaining -= size
    return card


def check_writer(tool, params, derived, eligibility):
    pack = lean_spec.load_pack(tool)
    builtin, reason = eligibility(tool)
    if reason:
        raise ValueError(reason)
    if builtin and pack.read_only:
        raise ValueError("send the reads first, then send the writes")
    if lean_spec.selection_parameter(tool, pack.parameters, params, builtin=builtin) is not None:
        raise ValueError("selection targets require a separate call")
    lean_spec.check_derived(params, derived)
    lean_spec.check_params(pack, params)
    return pack


async def prepare(calls, task, session, eligibility, unattended):
    problems, levels, hashes = [], [], []
    for index, call in enumerate(calls, 1):
        try:
            with entry_timing(index):
                pack = check_writer(call.tool, call.params, call.derived, eligibility)
            levels.extend(call.params[p["name"]] for p in pack.parameters if p["name"] in call.params
                          and choice_source(p) == "levels")
            hashes.append(pack_hash(pack))
        except (ValueError, ApiError, OSError) as exc:
            problems.append(f"{index} ({call.tool}): {exc}")
    if problems:
        raise ApiError(422, "invalid_args", "Invalid batch entries: " + "; ".join(problems))
    reads = Reads(await project_snapshot(level_names=levels))
    entries = []
    for index, (call, digest) in enumerate(zip(calls, hashes), 1):
        try:
            with entry_timing(index):
                prepared = await lean_spec.prepare_pack(call.tool, call.params, call.tool, session, reads=reads,
                                                        direct=True, derived=call.derived, unattended=unattended)
            if not prepared.spec_event or prepared.read_tool:
                raise ValueError(json.dumps(prepared.result, ensure_ascii=False))
            spec = CardSpec.model_validate(prepared.spec_event["spec"])
            if not spec.snapshot_document_id or not spec.snapshot_fingerprint:
                raise ValueError("could not establish the active project")
            entries.append(BatchEntry(params=call.params, derived=call.derived, spec=spec, pack_hash=digest))
        except (ValueError, ApiError) as exc:
            problems.append(f"{index} ({call.tool}): {exc}")
    if problems:
        raise ApiError(422, "invalid_args", "Invalid batch entries: " + "; ".join(problems))
    return BatchSpec(entries=entries, task=one_line(task, TASK_LIMIT) if task is not None else None)
