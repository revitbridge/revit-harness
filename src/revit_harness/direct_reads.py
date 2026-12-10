"""Execute read-only built-ins from the installed wheel."""
import asyncio

from revit_bridge.capabilities import ToolStore
from revit_bridge.spec.gate import GateError
from revit_bridge.spec.rules import reconcile

from revit_harness import ports
from revit_harness.cards import validate_pack_spec


def reserve_direct_run(session):
    limit = session.direct_run_limit if session.direct_run_limit is not None else ports.TurnOptions.direct_run_limit
    if session.direct_reads >= limit:
        return {"error": "read_limit", "message": "Direct run limit reached for this message. Use the results already returned."}
    session.direct_reads += 1


class BuiltinStore(ToolStore):
    """Keep every package lookup on the selected built-in, including render after validation."""

    def path_of(self, name):
        path = super().path_of(name)
        return path if path is not None and path.parent == self.builtin_dir else None


def retire_token(gate, token, projection, scope):
    """Retire an unused token. Return True if the executor already consumed it."""
    try:
        gate.consume(token, projection, scope)
    except GateError as exc:
        return exc.reason == "used"
    return False


async def try_read(spec, session):
    revit = ports.current().revit
    store = revit.store
    name = revit.require_tool_name(spec.action.tool)
    pack = store.load(name)
    if pack is None or not pack.read_only or revit.pack_origin(name)[0] != "builtin":
        return None
    readers = BuiltinStore(user_dir=store.user_dir, builtin_dir=store.builtin_dir)
    pack = readers.load(name)
    if pack is None or not pack.read_only:
        return None
    if limit := reserve_direct_run(session):
        return limit
    scope = revit.scope
    errors = validate_pack_spec(spec, pack)
    if errors:
        return {"error": "invalid_spec", "errors": [e.model_dump() for e in errors]}
    client = await revit.client()
    report = reconcile(spec, await revit.snapshot_now(client), pack)
    if not report.ready:
        return {"error": "not_ready", "reconcile": report.model_dump(mode="json")}
    gate = revit.gate
    confirmer = "host:read-only"
    confirmation = await asyncio.to_thread(gate.issue, spec, confirmed_by=confirmer,
                                          channel=revit.channel, scope=scope)
    projection = spec.execution_projection()
    try:
        result = await revit.run_pack(store=readers, client=client, name=name,
                                      params=projection["params"], token=confirmation.token)
        return revit.execution_payload(result)
    finally:
        await asyncio.to_thread(retire_token, gate, confirmation.token, projection, scope)
