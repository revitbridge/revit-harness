"""Execute read-only and UI-only built-ins from the installed wheel."""
import asyncio

from revit_bridge.capabilities import ToolStore
from revit_bridge.spec.gate import GateError
from revit_bridge.spec.rules import reconcile, validate_spec

from revit_harness import ports
from revit_harness.errors import ApiError
from revit_harness.mention_check import mention_errors
from revit_harness.selection import SELECTION_WRITERS, uses_current_selection

MAX_CARD_IDS = 20


def selection_record(name, params, result):
    result = result if isinstance(result, dict) else {}
    count = result.get("Count")
    ids = result.get("ElementIds", result.get("Ids"))
    if not isinstance(ids, list):
        ids = []
        # Only replace makes the supplied IDs the complete resulting selection.
        if name == "select_elements" and params.get("mode") in (None, "replace"):
            ids = list(dict.fromkeys(s.strip().lstrip("0") for s in str(params["element_ids"]).split(",")))
            if count is not None and count != len(ids):
                ids = []
    if type(count) is not int or count < 0:
        count = len(ids) if ids or name == "clear_selection" else None
    return {"tool": name, "count": count, "ids": [str(i) for i in ids[:MAX_CARD_IDS]]}


def selection_for_card(spec, pack, session):
    if uses_current_selection(spec, pack):
        return session.assistant_selections.get(ports.current().revit.scope)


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


async def try_read(spec, session, *, step=None):
    revit = ports.current().revit
    store = revit.store
    name = revit.require_tool_name(spec.action.tool)
    pack = store.load(name)
    if pack is None or not (pack.read_only or pack.ui_only) or revit.pack_origin(name)[0] != "builtin":
        return None
    readers = BuiltinStore(user_dir=store.user_dir, builtin_dir=store.builtin_dir)
    pack = readers.load(name)
    if pack is None or not (pack.read_only or pack.ui_only):
        return None
    if pack.ui_only and not ports.current().allow_direct_ui:
        return None  # The host can present a card for this UI action.
    if step and step.status != "pending":
        return {"error": "invalid_step", "message": "Omit step_id for a supporting read or revise the plan."}
    if limit := reserve_direct_run(session):
        return limit
    scope = revit.scope
    errors = validate_spec(spec, pack) + mention_errors(spec, pack, session.picks_for(scope))
    if not errors:
        errors = await revit.recheck_picks(spec, session)
    if errors:
        return {"error": "invalid_spec", "errors": [e.model_dump() for e in errors]}
    client = await revit.client()
    report = reconcile(spec, await revit.snapshot_now(client), pack)
    if not report.ready:
        return {"error": "not_ready", "reconcile": report.model_dump(mode="json")}
    origin = session.selection_messages.get(scope)
    if origin and origin[1] and uses_current_selection(spec, pack):
        turn, reference = origin
        if turn != session.turns:
            return None  # Present a card for confirmation.
        owner = revit.device_selection
        try:
            latest = await owner.verify(client, reference)
        except ApiError:
            return None
        if not owner.designer(latest):
            return None
    gate = revit.gate
    confirmer = "host:ui-only" if pack.ui_only else "host:read-only"
    confirmation = await asyncio.to_thread(gate.issue, spec, confirmed_by=confirmer,
                                          channel=revit.channel, scope=scope)
    projection = spec.execution_projection()
    try:
        result = await revit.run_pack(store=readers, client=client, name=name,
                                      params=projection["params"], token=confirmation.token)
        payload = revit.execution_payload(result)
        if pack.ui_only:
            payload["ui_only"] = True
            if pack.name in SELECTION_WRITERS and payload.get("success"):
                session.assistant_selections[scope] = selection_record(pack.name, projection["params"], payload.get("result"))
        return payload
    finally:
        try:
            await asyncio.to_thread(gate.consume, confirmation.token, projection, scope)
        except GateError:
            pass  # run_pack consumed it
