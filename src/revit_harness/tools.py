"""Model-facing tools and the events they produce for the driver."""
from __future__ import annotations

import json
from dataclasses import dataclass
from functools import partial
from uuid import uuid4

from pydantic import ValidationError
from revit_bridge import view_commands
from revit_bridge.snapshot import RevitQueryExecutor
from revit_bridge.snapshot.project import validate_categories
from revit_bridge.snapshot.query import run_query
from revit_bridge.spec.models import TaskSpec
from revit_bridge.spec.rules import missing_params, reconcile, validate_spec

from revit_harness import ports
from revit_harness.catalogue import CODE_NOT_OFFERED, CODE_NOT_OFFERED_MESSAGE, PROPOSE_SPEC, TOOL_NAMES
from revit_harness.direct_reads import reserve_direct_run, selection_for_card, try_read
from revit_harness.errors import ApiError
from revit_harness.handoffs import step_result
from revit_harness.llm import clean_surrogates
from revit_harness.mention_check import mention_errors
from revit_harness.plans import Plan, catalogue
from revit_harness.questions import DesignerForm, SelectionQuestion
from revit_harness.selection import uses_current_selection
from revit_harness.session import Session


@dataclass
class ToolOutcome:
    """What one tool call produced: the model's result and, for ``propose_spec``,
    the payload of the ``spec`` event for the page."""
    result: object
    spec_event: dict | None = None
    questions_event: dict | None = None
    plan_event: dict | None = None
    read_tool: str | None = None
    stop_reply: str | None = None
    image_event: dict | None = None


def parse_arguments(raw: str) -> dict | None:
    """The call's arguments as a dict; None when the text is not a JSON object."""
    if not raw or not raw.strip():
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    return clean_surrogates(value) if r"\u" in raw else value


async def call_tool(name: str, arguments: dict | None, session: Session) -> ToolOutcome:
    """Dispatch a model call and return any structured refusal as its tool result."""
    if not isinstance(arguments, dict):
        return ToolOutcome({"error": "invalid_args", "message": "arguments must be a JSON object"})
    handler = _HANDLERS.get(name)
    if handler is None:
        return ToolOutcome({"error": "unknown_tool", "tool": name, "known": sorted(TOOL_NAMES)})
    try:
        return await handler(arguments, session)
    except ApiError as exc:
        return ToolOutcome(exc.payload)


# -- the package's read-only tools ---------------------------------------------------

async def _ask_designer(args: dict, session: Session) -> ToolOutcome:
    try:
        event = DesignerForm.model_validate(args).event()
    except ValidationError as exc:
        return ToolOutcome({"error": "invalid_questions", "message": str(exc)})
    return ToolOutcome(event, questions_event=event)


async def _ask_selection(args: dict, session: Session) -> ToolOutcome:
    try:
        question = SelectionQuestion.model_validate(args)
    except ValidationError:
        return ToolOutcome({"error": "invalid_selection"})
    event = {"ask_id": uuid4().hex, "selection": question.model_dump(exclude_none=True)}
    return ToolOutcome({"awaiting_designer": True}, questions_event=event)


async def _view(name: str, args: dict, session: Session) -> ToolOutcome:
    revit = ports.current().revit
    capture = name == "capture_view_image"
    if capture and not ports.current().allow_direct_packs:
        return ToolOutcome({"error": "capture_unavailable", "message": "View capture is unavailable in the bench."})
    if not capture and not ports.current().allow_direct_ui:
        return ToolOutcome({"error": "designer_action_required", "message": "Ask the designer to open the view in Revit."})
    allowed = {"width", "view_id"} if capture else {"name"}
    if args.keys() - allowed or (not capture and not isinstance(args.get("name"), str)):
        return ToolOutcome({"error": "invalid_args"})
    plan = session.plan
    step = plan.current if plan and plan.current and plan.current.tool == name else None
    if step and step.status != "pending":
        return ToolOutcome({"error": "invalid_step"})
    if limit := reserve_direct_run(session):
        return ToolOutcome(limit)
    command = view_commands.capture_view_image if capture else view_commands.open_view
    scope = revit.scope
    reply = await command(await revit.client(), **args, ledger=revit.ledger, host=revit.host, scope=scope)
    # The native diagnostic, warnings and view name could echo the PNG. Allow only safe
    # metadata into the model result, tool trace, plan, and interaction log.
    success = reply["error"] is None
    result = {"success": success, "evidence_id": reply["evidence_id"]}
    image = None
    if capture:
        if success:
            result.update(width=reply["width"], height=reply["height"])
            image = {k: reply[k] for k in ("width", "height", "view_name", "png_base64")}
            image["capture_id"] = session.captures.add(scope, image)
        else:
            result["error"] = reply["error"] if reply["error"] in ("invalid_args", "unsupported_addin") else "capture_failed"
    else:
        result.update(reply, ui_only=True)
    outcome = _direct_outcome(name, result, session, step, chinese=session.chinese, recorded=result)
    outcome.image_event = image
    return outcome


def _direct_outcome(name, read, session, step, *, chinese, recorded):
    if "success" not in read:
        return ToolOutcome(read)
    outcome = ToolOutcome(read, read_tool=name)
    evidence = read.get("evidence_id")
    if read["success"] and evidence:
        session.read_results[ports.current().revit.scope, evidence] = recorded
    if step:
        step.status = "done" if read["success"] else "failed"
        step.result = step_result(read)
        step.recorded_result = recorded
        step.evidence_id = evidence
        session.spec = session.plan.proposed = None
        outcome.plan_event = session.plan.event()
        if step.status == "failed":
            session.auto_pause_reason = "previous_failure"
            question = ("读取失败，接下来怎么做？" if chinese else "The read failed. How should we proceed?")
            if read.get("ui_only"):
                question = "Revit 操作失败，接下来怎么做？" if chinese else "The Revit action failed. How should we proceed?"
            outcome.questions_event = DesignerForm(questions=[{
                "id": "next_step", "text": question,
                "options": [{"value": "revise", "label": "修改" if chinese else "Revise"},
                            {"value": "continue", "label": "跳过" if chinese else "Skip"},
                            {"value": "stop", "label": "结束" if chinese else "End task"}],
            }]).event()
            outcome.stop_reply = "任务已结束。" if chinese else "This task has ended."
    return outcome


async def _set_plan(args: dict, session: Session) -> ToolOutcome:
    plan = session.plan if session.plan and session.plan.current else None
    if plan and plan.workflow:
        # Ordinary plan revisions may skip saved steps, but cannot insert or rewrite one.
        saved = [{k: s[k] for k in ("id", "title", "tool")} for s in plan.workflow.definition["steps"]]
        steps = args.get("steps")
        if not isinstance(steps, list) or steps != [s for s in saved if s in steps]:
            return ToolOutcome({"error": "invalid_plan", "message": "A saved workflow's steps cannot be rewritten."})
    if plan is None:
        if session.proposed_in_request:
            return ToolOutcome({"error": "plan_after_card", "message": "Set the plan before proposing its first card."})
        plan = Plan(session.request_text, list(session.request_answers), ports.current().revit.scope)
    try:
        if args.keys() != {"steps"}:
            raise ValueError("Supply the steps array.")
        previously_active = {s.id for s in plan.steps if s.status != "skipped"} if plan.workflow else set()
        plan.revise(args["steps"])
    except ValueError as exc:
        return ToolOutcome({"error": "invalid_plan", "message": str(exc)})
    if any(s.status == "skipped" and s.id in previously_active for s in plan.steps):
        session.auto_pause_reason = "workflow_changed"
    session.plan = plan
    if not plan.proposed:
        session.spec = None
    return ToolOutcome(plan.context(), plan_event=plan.event())


async def _get_project_snapshot(args: dict, session: Session) -> ToolOutcome:
    revit = ports.current().revit
    try:
        cats = validate_categories(args.get("categories"))
    except ValueError as exc:
        return ToolOutcome({"error": "invalid_category", "message": str(exc)})
    snapshot = await revit.snapshot_now(await revit.client(), cats)
    session.snapshot_fingerprint = snapshot.fingerprint
    return ToolOutcome(snapshot.model_dump(mode="json"))


async def _query(args: dict, session: Session) -> ToolOutcome:
    revit = ports.current().revit
    kind = str(args.get("kind", ""))
    query_args = args.get("args") or {}
    try:
        client = await revit.client()
        return ToolOutcome(await run_query(RevitQueryExecutor(client), kind, query_args))
    except ApiError as exc:
        return ToolOutcome({**exc.payload, "kind": kind})
    except OSError as exc:
        return ToolOutcome({"error": "revit_unreachable", "kind": kind, "message": str(exc) or type(exc).__name__})
    except Exception as exc:  # noqa: BLE001 - a bug in the query is reported, not raised
        return ToolOutcome({"error": "query_failed", "kind": kind, "message": f"{type(exc).__name__}: {exc}"})


async def _list_tools(args: dict, session: Session) -> ToolOutcome:
    """Read from disk on every call; no directory paths for the model."""
    packs = ports.current().revit.list_packs()
    for pack in packs:
        if pack["read_only"] and pack["builtin"]:
            pack["description"] += " Propose this reader to get its result directly in this turn."
        if pack.get("ui_only") and pack["builtin"] and ports.current().allow_direct_ui:
            pack["description"] += " Propose this view or selection tool to run it directly in Revit."
    return ToolOutcome(packs + catalogue())  # TODO(workflows): include saved workflows when available.


async def _get_tool_choices(args: dict, session: Session) -> ToolOutcome:
    revit = ports.current().revit
    name = revit.require_tool_name(args.get("name"))         # call_tool reports the refusal
    store = revit.store
    if store.load(name) is None:
        return ToolOutcome({"error": "unknown_tool", "tool": name})
    dynamic = store.get_dynamic_params(name)
    if not dynamic:
        return ToolOutcome({"message": f"Tool '{name}' has no dynamic parameters"})
    try:
        client = await revit.client()
        return ToolOutcome(await RevitQueryExecutor(client).get_tool_choices(dynamic))
    except ApiError as exc:
        return ToolOutcome({"success": False, **exc.payload})
    except Exception as exc:  # noqa: BLE001 - same shape as the MCP tool
        return ToolOutcome({"success": False, "error": str(exc) or type(exc).__name__})


async def _missing_params(args: dict, session: Session) -> ToolOutcome:
    revit = ports.current().revit
    name = revit.require_tool_name(args.get("tool"))         # call_tool reports the refusal
    pack = revit.store.load(name)
    if pack is None:
        return ToolOutcome({"error": "unknown_tool", "tool": name})
    known = args.get("known") or {}
    if not isinstance(known, dict):
        return ToolOutcome({"error": "invalid_args", "message": "known must be an object {name: value}"})
    given = args.get("snapshot")
    if given is not None:
        snapshot = revit.parse_snapshot(given)
    else:
        try:
            snapshot = await revit.snapshot_now(await revit.client())
        except Exception:  # noqa: BLE001 - best effort: questions still go out, without options
            snapshot = None
    language = session.language or str(args.get("language") or "zh")
    return ToolOutcome([q.model_dump(mode="json") for q in missing_params(pack, known, snapshot, language)])


async def _reconcile(args: dict, session: Session) -> ToolOutcome:
    revit = ports.current().revit
    try:
        draft = TaskSpec.model_validate(args.get("spec"))
        if session.language:
            draft = draft.model_copy(update={"language": session.language})
    except ValidationError as exc:
        return ToolOutcome({"error": "invalid_spec", "message": str(exc)})
    pack = revit.pack_for(draft)          # a bad tool name is refused before Revit is asked
    # The pick check of POST /spec/reconcile, so the model learns of a bad binding before it proposes.
    refused = mention_errors(draft, pack, session.picks_for(revit.scope))
    if refused:
        return ToolOutcome({"error": "invalid_spec", "message": "; ".join(e.message for e in refused),
                            "errors": [e.model_dump() for e in refused]})
    given = args.get("snapshot")
    snapshot = revit.parse_snapshot(given) if given is not None else await revit.snapshot_now(await revit.client())
    return ToolOutcome(reconcile(draft, snapshot, pack).model_dump(mode="json"))


# -- the host's tool -----------------------------------------------------------------

def _refused(code: str, message: str) -> ToolOutcome:
    """A verdict for the model only: no card for the page, the session's last spec unchanged."""
    return ToolOutcome({"accepted": False, "errors": [{"code": code, "param": None, "message": message}],
                        "reconcile": None})


def proposal_checkpoint(session: Session):
    """Capture the proposal, any plan step and the auto-run inspection of this card."""
    spec, proposed, selection = session.spec, session.proposed_in_request, session.card_selection
    direct_reads = session.direct_reads  # A guarded direct read can fall back to a card.
    assumptions = session.auto_assumptions
    pending = session.pending_interpretations.copy()
    plan = session.plan
    step = plan.current if plan else None
    if step:
        plan_spec, interpretations, status = plan.proposed, plan.interpretations, step.status

    def restore():
        session.spec, session.proposed_in_request, session.card_selection = spec, proposed, selection
        session.direct_reads = direct_reads
        session.auto_assumptions, session.pending_interpretations = assumptions, pending
        if step:
            plan.proposed, plan.interpretations, step.status = plan_spec, interpretations, status

    return restore


async def _propose_spec(args: dict, session: Session) -> ToolOutcome:
    """validate_spec + reconcile; the page sees the card, the model the verdict. An
    ``execute_code`` spec and a ``run_tool`` spec whose tool is not a tool name are
    refused before anything else, with no card."""
    revit = ports.current().revit
    plan = session.plan
    step = plan.current if plan else None
    if step and plan.workflow:
        return _refused("workflow_step", "The host builds this card from the saved workflow.")
    given = args.get("spec")
    try:
        spec = TaskSpec.model_validate(given)
        if session.language:
            spec = spec.model_copy(update={"language": session.language})
    except ValidationError as exc:
        # Nothing the page could render, nothing worth keeping: the verdict goes to
        # the model only and the session's last spec stays what it was.
        return _refused("invalid_spec", str(exc))
    if spec.action.kind == "execute_code":
        return _refused(CODE_NOT_OFFERED, CODE_NOT_OFFERED_MESSAGE)
    if spec.action.tool:
        try:
            revit.require_tool_name(spec.action.tool)
        except ApiError as exc:
            return _refused(exc.payload["error"], exc.payload["message"])
    if "step_id" in args and (not step or args["step_id"] != step.id):
        return _refused("invalid_step", "The proposal must identify the current unfinished step.")
    if step and (plan.confirmed or plan.reporting):
        return _refused("invalid_step", f"Step {step.id} is awaiting its execution report.")
    if spec.action.tool and ports.current().allow_direct_packs:
        read_step = step if "step_id" in args and step.tool == spec.action.tool else None
        read = await try_read(spec, session, step=read_step)
        if read is not None:
            return _direct_outcome(spec.action.tool, read, session, read_step,
                                   chinese=session.chinese, recorded=read.get("result"))
    if step and "step_id" not in args:
        return _refused("invalid_step", f"Propose only the current unconfirmed plan step {step.id}.")
    if step:
        # The existing workflow envelope travels unchanged from the card to /spec/confirm.
        # Even two identical actions in different steps have distinct confirmation identities.
        workflow = spec.workflow.model_dump() if spec.workflow else {"name": "", "stage": ""}
        workflow["name"] = f"{workflow['name']} [plan {plan.id}]".strip()
        workflow["stage"] = f"{workflow['stage']} [step {step.id}; card {uuid4().hex}]".strip()
        spec = TaskSpec.model_validate({**spec.model_dump(), "workflow": workflow})
    session.proposed_in_request = True
    normalized = spec.model_dump(mode="json")
    if not step:
        session.spec = normalized
    pack = revit.pack_for(spec)
    # A parameter bound to a pick (mention:<kind>#<id>) must be one verified in this session,
    # bound as that pick is: unknown_mention otherwise (revit_harness.mention_check).
    picks = session.picks_for(revit.scope)
    errors = [e.model_dump() for e in validate_spec(spec, pack) + mention_errors(spec, pack, picks)]
    event = {"spec": normalized, "card": spec.card(), "errors": errors, "reconcile": None}
    scope = revit.scope
    _, reference = session.selection_messages.get(scope, (None, None))
    session.card_selection = None
    if reference and uses_current_selection(spec, pack):
        session.card_selection = (scope, reference)
        event["selection_reference"] = reference.model_dump(exclude_defaults=True)
    if selection := selection_for_card(spec, pack, session):
        event["assistant_selection"] = selection
    try:
        snapshot = await revit.snapshot_now(await revit.client())
        report = reconcile(spec, snapshot, revit.pack_for(spec)).model_dump(mode="json")
    except ApiError as exc:
        # No Revit to reconcile against: not accepted; the page sees the card and why
        # (reconcile stays null, the package's payload rides in reconcile_error).
        event["reconcile_error"] = exc.payload
        if step:
            if session.plan is not plan or plan.current is not step or plan.confirmed or plan.reporting:
                return _refused("invalid_step", "The current plan step changed while checking this card.")
            step.status = "pending"
            session.spec = plan.proposed = None
        return ToolOutcome({"accepted": False, "errors": errors, "reconcile": exc.payload}, spec_event=event,
                           plan_event=plan.event() if step else None)
    event["reconcile"] = report
    accepted = not errors and bool(report["ready"])
    if step and (session.plan is not plan or plan.current is not step or plan.confirmed or plan.reporting):
        return _refused("invalid_step", "The current plan step changed while checking this card.")
    checkable = (not report["conflicts"] and not report["questions"]
                 and all(e["code"] == "unconfirmed_interpretation" for e in errors))
    if checkable and step:
        step.status = "proposed"
        session.spec = plan.proposed = normalized
        plan.interpretations = [*normalized["interpretations"], *report["interpretations_required"]]
    elif step:
        step.status = "pending"
        session.spec = plan.proposed = None
    return ToolOutcome({"accepted": accepted, "errors": errors, "reconcile": report}, spec_event=event,
                       plan_event=plan.event() if step else None)


async def _use_workflow(args, session):
    if session.proposed_in_request or (session.plan and session.plan.current):
        return ToolOutcome({"error": "plan_after_card", "message": "Finish the current task first."})
    if args.keys() - {"name", "inputs"} or not isinstance(args.get("inputs", {}), dict):
        message = "Supply a saved workflow name and an object of designer inputs."
        return ToolOutcome({"error": "invalid_workflow", "message": message, "errors": [message]})
    name = ports.current().revit.require_tool_name(args.get("name"))
    # TODO(workflows): look up the saved definition here before starting a run.
    return ToolOutcome({"error": "unknown_workflow", "message": f"Unknown workflow: {name}"})


_HANDLERS = {
    "use_workflow": _use_workflow,
    "set_plan": _set_plan,
    "get_project_snapshot": _get_project_snapshot,
    "query": _query,
    "list_tools": _list_tools,
    "get_tool_choices": _get_tool_choices,
    "missing_params": _missing_params,
    "reconcile": _reconcile,
    PROPOSE_SPEC: _propose_spec,
    "ask_designer": _ask_designer,
    "ask_selection": _ask_selection,
    "open_view": partial(_view, "open_view"),
    "capture_view_image": partial(_view, "capture_view_image"),
}
