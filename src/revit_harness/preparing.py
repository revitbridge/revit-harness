"""Check a new tool in a private session that cannot be confirmed as a write."""
import secrets

from revit_harness import after_review, ports
from revit_harness.call_timing import set_stage
from revit_harness.cards import stored_spec
from revit_harness.code_checks import expected_counts
from revit_harness.errors import ApiError
from revit_harness.session import Session


async def proposal(host, args, work):
    session = Session(secrets.token_hex(16))
    if args.session_id:
        source = host.h.find_session(args.session_id, touch=False)
        if not source:
            raise ApiError(404, "unknown_session", "Unknown preparation session.")
        session.executions = list(source.executions)
    await host.saves.wait(work, {args.name.casefold()})
    request = args.model_dump(exclude={"session_id", "context", "on_generalizing"}, exclude_unset=True)
    events = await host.h.collect(host.h.prepare_code, session, request, context=args.context or None,
                                  run_label=host.label)
    card = next(event.data for event in events if event.name == "spec")
    if args.context:
        card = host.service._with_context(session, card, args.context)
    if not session.ready_card:
        raise ApiError(422, "not_ready", "The tool failed its proposal checks.")
    spec = stored_spec(card["spec"])
    if spec.replacement or spec.generalizing:
        raise ApiError(422, "not_an_extension", "An extension requires a real checked run. Submit without prepare.")
    return spec, session


async def publish(host, work, spec, session, answer):
    state, name = work.state, spec.save.name
    run = ports.code_prober(host.h.ports.revit)
    if not run:
        raise ApiError(503, "probe_unavailable", "The bridge cannot dry-run this tool.")
    set_stage("verify")
    expected = expected_counts(spec)
    guarded = await after_review.measured_callback(spec, spec.source().code, expected)
    async with state.write_lock:
        await work.prepare_check()
        await host.h.check_review_document(spec)
        measured = await after_review.rollback_run(host, state, name, run, guarded,
                                                   spec.action.code_parameters, "prepare_dry_run")
    if isinstance(measured, str):
        raise ApiError(409, measured, f"Preparation dry run failed ({measured}). No tool was published.")
    receipt, _ = measured
    if reason := after_review.measured_reason(receipt, expected, spec.snapshot_document_id, preparing=True):
        raise ApiError(409, reason, f"Preparation dry run failed ({reason}). No tool was published.")
    await work.prepare_check()
    state.board.touch(name, review="approved")
    set_stage("save")
    started = host.saves.start(work, spec, session_id=session.session_id, turn=session.turns,
                               author_template=session.author_template, budget=host.h.options.monitor_budget,
                               profile=host.h.profile.name, label=host.label, execution=receipt)
    if "error" in started:
        raise ApiError(409, "save_failed", started["error"])
    # The acceptance already returned. Keep the call open until atomic publication.
    work.returned.set()
    saved = await host.saves.result(name)
    host.saves.check(name, saved)
    return dict(state="answered", session_id=None, usage=[], prepared=True, saved_tool=saved,
                **({"auto_fixed": spec.auto_fixed} if spec.auto_fixed else {}),
                text=f"Prepared {name}, pending designer review. Use harness_call with expect.",
                evidence_id=receipt.get("evidence_id"), rolled_back=True, monitor_reviewed=True,
                monitor_reason=answer.reason, monitor_notes=answer.notes)


def unused(revit, name, rows=None, *, include_extracted=False):
    """Use the installed version's usage counters, including runs on other connections."""
    if rows is None:
        rows = revit.new_tools.pending(strict=True)
    if any(row["name"] == name and (row.get("prepared") or include_extracted and row.get("extracted_from"))
           for row in rows):
        pack = revit.store.load(name)
        return not pack or not (pack.execution_count or pack.failure_count)
    return False
