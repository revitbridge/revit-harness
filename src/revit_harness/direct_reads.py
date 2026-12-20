"""Execute read-only built-ins from the installed wheel."""
import asyncio
from dataclasses import replace

from revit_bridge.spec.gate import GateError
from revit_bridge.spec.rules import reconcile

from revit_harness import ports
from revit_harness.call_timing import phase
from revit_harness.cards import validate_pack_spec
from revit_harness.errors import ApiError
from revit_harness.packs import LocalToolStore
from revit_harness.document_changes import state_evidence
from revit_harness.read_client import (
    INLINE_COUNT, DirectReadClient, StampedClient, element_guard, inline_reader, register_inline_validator,
)
from revit_harness.snapshots import project_snapshot, readable_snapshot


def _reconcile_read(spec, snapshot, pack):
    if spec.snapshot_document_id and spec.snapshot_document_id != snapshot.document.get("document_id"):
        return {"error": "document_changed", "message": "The active document changed. Request the read again."}
    report = reconcile(spec, snapshot, pack)
    if not report.ready:
        return {"error": "not_ready", "reconcile": report.model_dump(mode="json")}


def reserve_direct_run(session):
    limit = session.direct_run_limit if session.direct_run_limit is not None else ports.TurnOptions.direct_run_limit
    if session.direct_reads >= limit:
        return {"error": "read_limit", "message": "Direct run limit reached for this message. Use the results already returned."}
    session.direct_reads += 1


class BuiltinStore(LocalToolStore):
    """Keep every package lookup on the selected built-in, including render after validation."""

    def path_of(self, name):
        path = super().path_of(name)
        return path if path is not None and path.parent == self.builtin_dir else None


class DirectReaderStore(BuiltinStore):
    inline_count = False

    def load(self, name):
        pack = super().load(name)
        if self.inline_count and pack and (pack.validator or {}).get("kind") == "count_delta":
            return replace(pack, validator={**pack.validator, "kind": INLINE_COUNT.kind})
        return pack


def retire_token(gate, token, projection, scope):
    """Retire an unused token. Return True if the executor already consumed it."""
    try:
        gate.consume(token, projection, scope)
    except GateError as exc:
        return exc.reason == "used"
    return False


async def try_read(spec, session, prepared=None):
    revit = ports.current().revit
    store = revit.store
    name = revit.require_tool_name(spec.action.tool)
    pack = store.load(name)
    if pack is None or not pack.read_only or revit.pack_origin(name)[0] != "builtin":
        return None
    readers = DirectReaderStore(user_dir=store.user_dir, builtin_dir=store.builtin_dir)
    pack = readers.load(name)
    if pack is None or not pack.read_only:
        return None
    if limit := reserve_direct_run(session):
        return limit
    scope = revit.scope
    errors = validate_pack_spec(spec, pack)
    if errors:
        return {"error": "invalid_spec", "errors": [e.model_dump() for e in errors]}
    bound = {p.name for p in spec.parameters}
    categories = [source.partition(":")[2] for p in pack.parameters if p["name"] in bound
                  and (source := p.get("choices_from", "")).startswith("family_types:")]
    entry = await readable_snapshot(categories, checked=prepared)
    snapshot = entry.value
    if refusal := _reconcile_read(spec, snapshot, pack):
        return refusal
    gate = revit.gate
    confirmer = "host:read-only"
    with phase("gate"):
        confirmation = await asyncio.to_thread(gate.issue, spec, confirmed_by=confirmer,
                                              channel=revit.channel, scope=scope)
    projection = spec.execution_projection()
    try:
        client = await revit.client()
        # Issuing the gate token yields. Another session can write or reconnect during file I/O.
        at_dispatch = await project_snapshot(categories, client=client, checked=entry)
        if at_dispatch.value is not snapshot:
            snapshot = at_dispatch.value
            if refusal := _reconcile_read(spec, snapshot, pack):
                return refusal
        inline = getattr(revit, "inline_reads", False) and inline_reader(snapshot, pack)
        guards = []
        for p in pack.parameters:
            if any(b.name == p["name"] and "tool:element_at_dispatch" in
                   (b.evidence, getattr(b, "choice_evidence", None)) for b in spec.parameters):
                guard = element_guard(p, projection["params"][p["name"]], snapshot)
                if not inline or guard is None:
                    raise ApiError(409, "not_ready", "Could not verify the supplied element in this project.")
                guards.append(guard)
        snapshot_age = None
        if inline:
            if pack.validator:
                register_inline_validator()
                readers.inline_count = True
            client = DirectReadClient(client, snapshot, guards)
            snapshot_age = max(0., ports.current().clock.monotonic() - at_dispatch.taken)
        elif getattr(revit, "inline_reads", False) and spec.snapshot_document_id:
            client = StampedClient(client, expected=spec.snapshot_document_id)
        with state_evidence(at_dispatch.stamp, at_dispatch.basis, snapshot_age=snapshot_age):
            result = await revit.run_pack(store=readers, client=client, name=name,
                                          params=projection["params"], token=confirmation.token)
        if not result.success:
            ports.current().writes.forget_snapshot()
            if inline and client.invalid_choice:
                raise ApiError(422, "invalid_choice", result.error, evidence_id=result.evidence_id)
            if isinstance(client, (DirectReadClient, StampedClient)) and client.changed:
                raise ApiError(409, "document_changed", result.error, evidence_id=result.evidence_id)
        return revit.execution_payload(result)
    except BaseException:
        ports.current().writes.forget_snapshot()
        raise
    finally:
        with phase("gate"):
            await asyncio.to_thread(retire_token, gate, confirmation.token, projection, scope)
