"""One approval over an ordered set of fully bound structured writes."""
import json
from typing import Literal

from pydantic import BaseModel, Field
from revit_bridge.spec.models import projection_hash

from revit_harness import lean_spec
from revit_harness.call_timing import entry_timing
from revit_harness.cards import TASK_LIMIT, CardSpec, checked_lines, one_line
from revit_harness.errors import ApiError
from revit_harness.lean_context import Reads, choice_source
from revit_harness.snapshots import readable_snapshot


LEGACY_MAX_WRITES = 20
MAX_WRITES = 50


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
    fields = [pack.name, pack.code_template, pack.parameters, pack.read_only, pack.validator, pack.preconditions]
    if getattr(pack, "uses", None):
        fields.append(pack.uses)
    return projection_hash(fields)


class BatchSpec(BaseModel):
    kind: Literal["batch"] = "batch"
    entries: list[BatchEntry] = Field(min_length=1, max_length=MAX_WRITES)
    task: str | None = None
    context: str | None = Field(None, max_length=1500, exclude_if=lambda v: not v)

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
        if self.context:
            card["context"] = self.context
        for index, entry in enumerate(self.entries, 1):
            # Keep every value and source. Large batches need no column padding in JSON.
            lines = entry.spec.card_fields(align=len(self.entries) <= LEGACY_MAX_WRITES)
            checked_lines(lines)
            card["entries"].append({"index": index, "tool": entry.spec.action.tool, "params": entry.params,
                                    "derived": entry.derived, "lines": lines})
            if entry.spec.expect:
                card["entries"][-1]["expect"] = [item.model_dump() for item in entry.spec.expect]
        return card


def check_writer(tool, params, derived, eligibility):
    pack = lean_spec.load_pack(tool)
    builtin, reason = eligibility(tool, params)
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
    reads = Reads(await readable_snapshot(level_names=levels))
    entries = []
    for index, (call, digest) in enumerate(zip(calls, hashes), 1):
        try:
            with entry_timing(index):
                prepared = await lean_spec.prepare_pack(call.tool, call.params, call.tool, session, reads=reads,
                                                        direct=True, derived=call.derived, unattended=unattended,
                                                        expect=call.expect or None)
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
