"""Drive the host turn loop from Python, with caller-bound ports."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing, asynccontextmanager, contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from functools import partial

from pydantic import ValidationError
from revit_bridge.spec.gate import GateError, confirmation_invalid, confirmation_required
from revit_bridge.spec.models import TaskSpec, projection_hash
from revit_bridge.spec.rules import validate_spec

from revit_harness import lean, lean_spec, ports, profiles, roles
from revit_harness.errors import ApiError, turn_in_progress
from revit_harness.events import Event
from revit_harness.handoffs import handoff_json, has_host_marker, quote_marked_json
from revit_harness.llm import LLMError
from revit_harness.mention_check import mention_errors
from revit_harness.plans import Plan
from revit_harness.ports import Ports, TurnOptions, current
from revit_harness.profiles import HarnessProfile
from revit_harness.questions import DesignerAnswers
from revit_harness.selection import uses_current_selection
from revit_harness.session import MAX_MESSAGE_CHARS, Session, SessionStore
from revit_harness.turn import (
    HISTORY_WINDOW, MAX_EXECUTION_CHARS, MAX_TOOL_ROUNDS, ROLE, LoopResult, Turn, build_system_prompt,
    capture_parts, execution_message, execution_roles, message_roles,
)

_log = logging.getLogger(__name__)

# TODO(http): request validation, rate limits, device/admin mode checks, no_model
# HTTP responses and the clear_captures route belong to a web adapter.

async def _issue_spec(session, sessions, given, confirmed_by, on_write_start):
    revit = ports.current().revit
    try:
        spec = TaskSpec.model_validate(given)
    except ValidationError as exc:
        raise ApiError(422, "invalid_spec", errors=[{"code": "invalid_spec", "param": None, "message": str(exc)}]) from None
    pack = revit.pack_for(spec)
    errors = validate_spec(spec, pack) + mention_errors(spec, pack, session.picks_for(revit.scope))
    if errors:
        raise ApiError(422, "invalid_spec", errors=[e.model_dump() for e in errors])
    changed = await revit.recheck_picks(spec, session)
    if changed:
        raise ApiError(422, "invalid_spec", errors=[e.model_dump() for e in changed])
    refused = mention_errors(spec, pack, session.picks_for(revit.scope))
    if refused:
        raise ApiError(422, "invalid_spec", errors=[e.model_dump() for e in refused])
    guard = session.card_selection if uses_current_selection(spec, pack) else None
    if guard:
        scope, reference = guard
        if scope != revit.scope:
            raise ApiError(409, "selection_changed")
        latest = await revit.device_selection.verify(await revit.client(), reference)
        if session.card_selection is not guard or not revit.device_selection.designer(latest):
            raise ApiError(409, "selection_changed")
    plan = session.plan
    proposal = plan.proposed if plan else None
    given = spec.model_dump(mode="json")
    marked = bool(spec.workflow and re.search(r"\[plan [0-9a-f]{32}\]\Z", spec.workflow.name)
                  and re.search(r"\[step [\s\S]+; card [0-9a-f]{32}\]\Z", spec.workflow.stage))
    if marked or (plan and plan.current):
        if not plan or not plan.current or not proposal or plan.scope != revit.scope or not plan.matches_card(given):
            raise ApiError(422, "invalid_spec", "This card no longer belongs to the current plan step.")
        if plan.confirmed and (plan.expires_at == 0 or plan.expires_at > ports.current().clock.time() or plan.receipt or plan.running):
            raise ApiError(422, "invalid_spec", "This plan step has already been confirmed.")
        plan.confirmed = True
        plan.expires_at = 0
    try:
        conf = await asyncio.to_thread(revit.gate.issue, spec, confirmed_by=confirmed_by.strip() or "designer",
                                       channel=revit.channel, scope=revit.scope)
        if on_write_start is not None and pack is not None and not pack.read_only:
            on_write_start()
    except BaseException:
        if marked and plan:
            plan.confirmed = False
        raise
    if marked and plan:
        plan.token_digest = Plan.fingerprint(conf.token)
        plan.receipt = None
        plan.expires_at = datetime.fromisoformat(conf.expires_at).timestamp()
        sessions.bind_plan_token(plan.token_digest, plan, conf.projection_hash)
    session.confirmed_spec = given
    return spec.execution_projection(), conf.token


async def _execute_pack(sessions, name, params, token):
    revit = ports.current().revit
    revit.require_tool_name(name)

    def unknown_tool():
        return ApiError(404, "unknown_tool", f"Tool '{name}' not found", tool=name)

    if not token.strip() and revit.store.load(name) is None:
        raise unknown_tool()
    if not token.strip():
        refusal = confirmation_required()
        raise ApiError(400, refusal.pop("error"), **refusal)
    token = token.strip()
    projection = {"kind": "run_tool", "tool": name, "params": params}
    scope = revit.scope
    try:
        plan = sessions.claim_plan_token(Plan.fingerprint(token), projection_hash(projection), scope)
    except GateError as exc:
        return confirmation_invalid(exc)
    try:
        if revit.store.load(name) is None:
            raise unknown_tool()
        client = await revit.client()
        result = await revit.run_pack(store=revit.store, client=client, name=name, params=params, token=token)
        payload = revit.execution_payload(result)
        if plan:
            if payload.get("error") in ("confirmation_required", "confirmation_invalid"):
                plan.confirmed = False
                plan.token_digest = None
            else:
                plan.receipt = payload
        return payload
    except ApiError as exc:
        if plan:
            plan.receipt = {"success": False, **exc.payload}
            return plan.receipt
        raise
    except Exception:
        if not plan:
            raise
        _log.exception("The confirmed plan execution did not return its result")
        plan.receipt = {"success": False, "error": "execution_failed",
                        "message": "The host could not determine the execution outcome. Check the model before retrying."}
        return plan.receipt
    finally:
        if plan:
            try:
                await asyncio.to_thread(revit.gate.consume, token, projection, scope)
            except GateError:
                pass
            finally:
                plan.running = False


def _compose_text(message, execution, verified, pending, entry):
    text = message if message is not None else execution_message(execution, entry=entry)
    if message and has_host_marker(text):
        text = "Designer wrote: " + quote_marked_json(text)
    if verified:
        block = {"ask_id": pending["ask_id"], "items": verified}
        text += f"\n\n{roles.ANSWERS_PREFIX} {handoff_json(block)}"
    # TODO(mentions): attach verified picks and current-selection references.
    # TODO(sketch): append the projected strokes and retain the capture.
    return text


async def _targets(profile, execution, stop_reply, form_routing, visible, options, step):
    targets = {}
    if stop_reply:
        return targets, form_routing

    async def resolve(role):
        target = await ports.current().models.resolve(role)
        if not target.llm.configured:
            raise LLMError(f"No model configured for the {role}.", 400)
        return target

    targets[ROLE] = target = await resolve(ROLE)
    if visible and execution is None and options.capture_context and target.vision:
        form_routing = roles.FALLBACK_ROUTING
    if profile.base != profiles.SINGLE:
        first = (roles.SUPERVISOR if execution is not None
                 else roles.ANALYST if profile.base == profiles.ROLES_ANALYST and form_routing is None else None)
        if first is not None:
            targets[first] = await resolve(first)
    elif execution is not None and (step or options.unattended):
        targets[roles.SUPERVISOR] = target
    return targets, form_routing


def _check_report(session, plan, step, execution):
    evidence = execution.get("evidence_id")
    if isinstance(evidence, str) and evidence in session.reported_evidence:
        raise ApiError(422, "invalid_step", "This execution report has already been used.")
    if step:
        if (session.plan is not plan or plan.current is not step or not plan.confirmed or plan.reporting
                or plan.running or not plan.matches_report(execution)):
            raise ApiError(422, "invalid_step", "The report does not match this step's confirmed execution.")
        execution = plan.receipt
    if evidence:
        session.evidence_id = str(evidence)
    return execution


def _prepare_session(session, message, verified, decision, language, stop_reply):
    plan = session.plan
    step = plan.current if plan else None
    pending = session.pending_form
    changed_plan = None
    session.designer_message = message if message and not verified else ""
    if message:
        session.direct_reads = 0
        session.read_results.clear()
        session.auto_count = 0
        if not step and pending is None and session.clarification is None:
            if session.pending_workflow is None:
                session.auto_pause_reason = None
            session.assistant_selections.clear()
            session.request_text = message
            session.request_answers = []
            session.pending_interpretations.clear()
            session.proposed_in_request = False
        elif not step and pending is None and session.clarification:
            session.request_answers.append({"question": session.clarification, "answer": message})
        session.clarification = None
        if pending:
            selection = pending.get("selection")
            answer = {"ask_id": pending["ask_id"], "questions": [selection["prompt"]] if selection else [q["text"] for q in pending["questions"]],
                      "answers": verified if verified else message}
            (plan.answers if step else session.request_answers).append(answer)
        if step and decision in ("revise", "continue"):
            step.status = "skipped" if decision == "continue" else "pending"
            changed_plan = plan.event()
            if not plan.current:
                stop_reply = "计划已结束。" if _prefers_chinese(language or "") else "The plan has ended."
    session.pending_form = None
    session.chinese = _prefers_chinese(language or "")
    session.language = ("zh" if session.chinese else "en") if language else None
    session.form_routing = None
    session.form_stop_reply = None
    return changed_plan, stop_reply


async def _role_frames(run, targets, text, form_routing, changed_plan):
    session = run.session
    execution = run.execution
    if changed_plan:
        yield Event("plan", changed_plan)
    if execution is not None:
        yield Event("execution", execution)
    scope = ports.current().revit.scope
    segments = (message_roles(run, targets, text, scope, form_routing=form_routing) if execution is None
                else execution_roles(run, targets, execution, scope, chinese=session.chinese))
    try:
        async with aclosing(segments):
            async for frame in segments:
                yield frame
    except LLMError as exc:
        for frame in run.close():
            yield frame
        for frame in run.capture_events():
            yield frame
        yield Event("error", {"detail": str(exc)})
        return
    except (Exception, KeyboardInterrupt, asyncio.CancelledError):
        for frame in run.close():
            yield frame
        for frame in run.capture_events():
            yield frame
        raise
    for frame in run.capture_events():
        yield frame
    yield Event("done", None)


async def _single_frames(run, target, messages, changed_plan):
    session = run.session
    execution = run.execution
    if changed_plan:
        yield Event("plan", changed_plan)
    if execution is not None:
        yield Event("execution", execution)
    yield run.stage(ROLE, target.model, "start")
    try:
        rounds = run.loop(ROLE, target, messages, run.tools, max_rounds=MAX_TOOL_ROUNDS, stream=True,
                          keep=session.add, offered=None, out=LoopResult())
        async with aclosing(rounds):
            async for frame in rounds:
                yield frame
    except LLMError as exc:
        yield run.stage(ROLE, target.model, "end")
        yield Event("error", {"detail": str(exc)})
        return
    except (Exception, KeyboardInterrupt, asyncio.CancelledError):
        yield run.stage(ROLE, target.model, "end")
        raise
    yield run.stage(ROLE, target.model, "end")
    yield Event("done", None)


async def _drive(profile, options, session, message, *, answers=None, language=None, run_label=None, execution=None):
    scope = ports.current().revit.scope
    plan = session.plan
    step = plan.current if plan else None
    if step and plan.scope != scope:
        raise ApiError(422, "invalid_step", "This plan belongs to another device.")
    if step and plan.reporting:
        raise ApiError(409, "step_in_progress", "The current execution report is already being reviewed.")
    pending = session.pending_form
    if profile.base == profiles.LEAN:
        feature = "multi-step plans" if step else None
        if message is not None:
            feature = feature or lean.unsupported_request(session, scope, profile)
        if feature:
            if not step and message is not None:
                session.next_turn()
                session.ready_card = session.lean_card_profile = session.spec = session.pending_form = None
            yield lean.feature_error(feature)
            yield Event("done", None)
            return
        if (message is not None and answers is None and session.lean_card_profile and session.ready_card
                and session.ready_card[0] == scope and lean.affirmation(message)):
            yield Event("token", session.entry.pending_hint_for(session.chinese))
            yield Event("done", None)
            return
        if execution is not None:
            receipt = _check_report(session, plan, step, execution)
            session.next_turn()
            if language:
                session.chinese = _prefers_chinese(language)
            report = lean.report(receipt, session)
            session.lean_last_execution = report
            yield Event("execution", deepcopy(receipt))
            yield Event("token", report)
            yield Event("done", None)
            return
        language = language or (session.language if answers is not None else None)
        language = language or ("zh" if re.search(r"[\u3400-\u9fff]", message) else "en")
    verified = None
    if answers is not None:
        if not (pending or {}).get("selection"):
            try:
                answers = DesignerAnswers.model_validate(answers)
            except ValidationError:
                raise ApiError(422, "invalid_answers") from None
            verified = answers.verified_items(pending)
        if verified is None:
            raise ApiError(422, "invalid_answers", "answers must match this session's open form")
    if profile.base == profiles.LEAN:
        session.ready_card = session.lean_card_profile = session.spec = session.confirmed_spec = None
    else:
        session.lean_last_execution = None
    form_routing = session.form_routing if verified else None
    decision = verified[0]["value"] if verified and session.form_stop_reply and not verified[0].get("other") else None
    stop_reply = session.form_stop_reply if decision == "stop" else None
    entries = session.captures.for_scope(scope) if not stop_reply else []
    visible = [item for item in entries if not item.hidden]
    try:
        targets, form_routing = await _targets(profile, execution, stop_reply, form_routing, visible, options, step)
    except LLMError as exc:
        # A valid receipt still reaches the caller when its report model is
        # offline. A rejected receipt must not mask the model error or be echoed.
        if execution is not None:
            try:
                receipt = _check_report(session, plan, step, execution)
            except ApiError:
                pass
            else:
                yield Event("execution", deepcopy(receipt))
        yield Event("error", {"detail": str(exc)})
        return
    if execution is not None:
        execution = _check_report(session, plan, step, execution)
    text = _compose_text(message, execution, verified, pending, options.entry)
    for item in entries:
        if item.hidden:
            item.anchor = None
    run = None
    if step and execution is not None:
        plan.reporting = True
    try:
        changed_plan, stop_reply = _prepare_session(session, message, verified, decision, language, stop_reply)
        run = Turn(session, session.next_turn(), run_label, True, profile, execution=execution,
                   options=options, designer_text=text if message is not None else "")
        run.capture_entries = entries
        if visible:
            run.image_notice = "context_disabled" if not options.capture_context else "vision_unavailable" if not targets[ROLE].vision else None
            if not run.image_notice:
                run.capture_context = [(item, capture_parts(item)) for item in visible]
        if stop_reply:
            session.role_task = None
            session.pending_verdict = None
            session.spec = None
            session.confirmed_spec = None
            session.clarification = None
            session.ready_card = None
            session.request_text = ""
            session.request_answers = []
            if step:
                plan.stop()
                changed_plan = plan.event()
            session.add_message("user", text)
            session.add_message("assistant", stop_reply)
            for frame in run.capture_events():
                yield frame
            if changed_plan:
                yield Event("plan", changed_plan)
            yield Event("token", stop_reply)
            yield Event("done", None)
            return

        if profile.base == profiles.LEAN:
            generate = lean.frames(run, targets[ROLE], message)
        elif profile.base != profiles.SINGLE or (execution is not None and (step or options.unattended)):
            generate = _role_frames(run, targets, text, form_routing, changed_plan)
        else:
            run.add_designer_message(text)
            prompt = session.system_prompt(True, partial(build_system_prompt, entry=options.entry))
            messages = [{"role": "system", "content": prompt}]
            messages.extend(session.window(HISTORY_WINDOW))
            generate = _single_frames(run, targets[ROLE], messages, changed_plan)

        if (roles.LOOKER in profile.roles and message and run.image_notice == "vision_unavailable"
                and any(item.png for item in visible)):
            try:
                looker = await ports.current().models.resolve(roles.LOOKER)
                if looker.llm.configured and looker.vision:
                    targets[roles.LOOKER] = looker
            except LLMError as exc:
                _log.warning("Harness profile %s: looker unavailable (%s)", run.mode, type(exc).__name__)
        if roles.LOOKER not in targets:
            for frame in run.capture_events():
                yield frame
        # TODO(auto_run): supervise automatic receipts before ending the same stream.
        # TODO(http): a web adapter can log interactions and stream serialized frames.
        async with aclosing(generate) as frames:
            async for frame in frames:
                if frame.name == "spec":
                    ready = not frame.data["errors"] and (frame.data["reconcile"] or {}).get("ready")
                    session.ready_card = (scope, deepcopy(frame.data["spec"])) if ready else None
                    session.lean_card_profile = profile if ready and profile.base == profiles.LEAN else None
                yield deepcopy(frame)
    finally:
        if run is not None:
            run.capture_context.clear()
        if step and execution is not None:
            plan.reporting = False


def answers_for(form: dict, replies: list[str]) -> dict:
    """Match displayed labels or one-based option numbers, preserving typed values."""
    questions = (form or {}).get("questions", [])
    if not questions or len(replies) != len(questions):
        raise ApiError(422, "invalid_answers", "Supply one reply per question.")
    items = []
    for question, reply in zip(questions, replies):
        if not isinstance(reply, str) or not reply.strip():
            raise ApiError(422, "invalid_answers", "An answer cannot be empty.")
        options = question["options"]
        labels = [o["label"] for o in options]
        numbered = {str(i): option for i, option in enumerate(options, 1)}
        reply = reply.strip()
        choices = reply.split(",") if question.get("multiple") and reply not in labels else [reply]
        for choice in choices:
            choice = choice.strip()
            option = numbered.get(choice)
            if option is None and choice in labels:
                if labels.count(choice) != 1:
                    raise ApiError(422, "invalid_answers", "That label occurs twice. Use an option number.")
                option = options[labels.index(choice)]
            if option is None and choice and question.get("allow_other"):
                option = {"label": choice, "value": choice}
            if option is None:
                raise ApiError(422, "invalid_answers", f"Choose a displayed option for {question['id']}.")
            items.append({"id": question["id"], **option})
    answers = {"ask_id": form["ask_id"], "items": items}
    try:
        verified = DesignerAnswers.model_validate(answers).verified_items(form)
    except ValidationError:
        verified = None
    if verified is None:
        raise ApiError(422, "invalid_answers", "The replies do not match the open form.")
    # Use the verified display options (deduplicated by typed value) on the wire.
    answers["items"] = [{k: item[k] for k in ("id", "label", "value")} for item in verified]
    return answers


class Harness:
    def __init__(self, ports: Ports, *, profile: HarnessProfile | str = "roles",
                 harness: profiles.Harness | None = None, options: TurnOptions = TurnOptions(),
                 language: str | None = None):
        self.ports = ports
        self.registry = harness or profiles.Harness()
        self.profile = self.registry.profile(profile) if isinstance(profile, str) else profile
        self.language = language
        self.options = options
        self._sessions = SessionStore(token_time=lambda: current().clock.time())

    def session(self, session_id: str | None = None) -> Session:
        return self._sessions.get_or_create(session_id)

    def find_session(self, session_id: str) -> Session | None:
        return self._sessions.get(session_id)

    def pending(self, session: Session) -> dict | None:
        card = session.ready_card
        return deepcopy(card[1]) if card and card[0] == self.ports.revit.scope else None

    def pending_form(self, session: Session) -> dict | None:
        return deepcopy(session.pending_form)

    def _profile(self, profile):
        return self.registry.profile(profile) if isinstance(profile, str) else profile or self.profile

    def _options(self, unattended):
        return self.options if unattended is None else replace(self.options, unattended=unattended)

    @asynccontextmanager
    async def bound(self):
        with ports.use(self.ports):
            yield self

    async def collect(self, method, *args, **kwargs) -> list[Event]:
        async with self.bound(), aclosing(method(*args, **kwargs)) as stream:
            return [event async for event in stream]

    @contextmanager
    def _turn(self, session):
        if ports.current() is not self.ports:
            raise RuntimeError("wrong ports bound: use this harness's bound() or collect()")
        if not session.bridge_turn.acquire(blocking=False):
            raise turn_in_progress()
        device = ports.current().revit.device_selection
        previous_limit = session.direct_run_limit
        try:
            device.streams += 1
            device.last_read = 0.0
            if session.entry != self.options.entry:
                session.system_prompts.clear()
                session.role_prompts.clear()
                session.entry = self.options.entry
            session.direct_run_limit = self.options.direct_run_limit
            yield
        finally:
            session.direct_run_limit = previous_limit
            device.streams -= 1
            device.last_read = 0.0
            session.bridge_turn.release()

    async def message(self, session: Session, text: str, *, answers: DesignerAnswers | dict | None = None,
                      language: str | None = None, run_label: str | None = None,
                      profile: HarnessProfile | str | None = None,
                      unattended: bool | None = None) -> AsyncIterator[Event]:
        if len(text) > MAX_MESSAGE_CHARS:
            raise ApiError(422, "invalid_message", f"message exceeds {MAX_MESSAGE_CHARS} characters")
        if not text.strip():
            raise ApiError(422, "invalid_args", "message is empty")
        with self._turn(session):
            stream = _drive(self._profile(profile), self._options(unattended), session, text, answers=answers,
                            language=language or self.language, run_label=run_label)
            async with aclosing(stream):
                async for event in stream:
                    yield event

    async def prepare_call(self, session, tool, params, task=None):
        """Prepare a structured call on its own session, without resolving a model."""
        with self._turn(session):
            if session.turns:
                raise ApiError(409, "invalid_session", "Start a new session for a structured call.")
            session.next_turn()
            session.chinese = _prefers_chinese(self.language or "en")
            session.language = "zh" if session.chinese else "en"
            try:
                result = await lean_spec.run_pack(tool, params, tool if task is None else task, session, direct=True)
            except ValueError as exc:
                raise ApiError(422, "invalid_args", str(exc)) from None
            if result.spec_event:
                session.spec = result.spec_event["spec"]
                session.ready_card = (self.ports.revit.scope, deepcopy(session.spec))
                yield Event("spec", result.spec_event)
            elif result.read_tool:
                yield Event("execution", result.result)
            else:
                raise ApiError(422, "invalid_spec", json.dumps(result.result, ensure_ascii=False))
            yield Event("done", None)

    def _report_turn(self, session, receipt, profile, language, run_label, unattended):
        selected = self._profile(profile or (session.lean_card_profile if session.ready_card else None))
        return _drive(selected, self._options(unattended), session, None, execution=receipt,
                      language=language or self.language or session.language, run_label=run_label)

    async def report(self, session: Session, receipt: dict, *, run_label: str | None = None,
                     profile: HarnessProfile | str | None = None, language: str | None = None,
                     unattended: bool | None = None) -> AsyncIterator[Event]:
        """Review a page-style execution result. An active plan requires its own confirmed receipt."""
        if not isinstance(receipt, dict):
            raise ApiError(422, "invalid_args", "execution must be a JSON object")
        try:
            size = len(json.dumps(receipt, ensure_ascii=False, allow_nan=False))
        except (ValueError, TypeError, RecursionError):
            raise ApiError(422, "invalid_args", "execution must be a JSON object") from None
        if size > MAX_EXECUTION_CHARS:
            raise ApiError(422, "invalid_args", f"execution is too large: {size} characters as JSON, at most {MAX_EXECUTION_CHARS}")
        with self._turn(session):
            stream = self._report_turn(session, deepcopy(receipt), profile, language, run_label, unattended)
            async with aclosing(stream):
                async for event in stream:
                    yield event

    async def confirm(self, session: Session, *, confirmed_by: str = "designer",
                      step_id: str | None = None, run_label: str | None = None,
                      profile: HarnessProfile | str | None = None, language: str | None = None,
                      unattended: bool | None = None, on_write_start: Callable[[], None] | None = None) -> AsyncIterator[Event]:
        with self._turn(session):
            selected = self._profile(profile)
            plan = session.plan
            step = plan.current if plan else None
            if selected.base == profiles.LEAN and step:
                yield lean.feature_error("multi-step plans")
                yield Event("done", None)
                return
            if step_id is not None and (not step or step.id != step_id):
                raise ApiError(422, "invalid_step", "The card must identify the current unfinished step.")
            if confirmed_by.strip().casefold() == "designer:auto-run":
                raise ApiError(422, "invalid_confirmer", "This identity belongs to automatic execution.")
            if step and plan.confirmed and plan.receipt is not None:
                execution = plan.receipt  # Retry a plan report without executing twice.
            else:
                card = session.ready_card
                if not card or card[0] != ports.current().revit.scope:
                    raise ApiError(422, "invalid_spec", "There is no ready card for this device.")
                given = card[1]
                selected = session.lean_card_profile or selected
                if session.lean_card_profile and self._options(unattended).unattended:
                    raise ApiError(422, "lean_needs_person", "A person must confirm this lean proposal.")
                projection, token = await _issue_spec(session, self._sessions, given, confirmed_by, on_write_start)
                session.ready_card = None
                try:
                    execution = await _execute_pack(self._sessions, projection["tool"], projection["params"], token)
                except ApiError:
                    session.ready_card = card
                    raise
                if execution.get("error") in ("confirmation_required", "confirmation_invalid"):
                    session.ready_card = card
                elif not step and execution.get("success") is False:
                    session.ready_card = card  # The designer can explicitly retry the failed operation.
            if selected.base != profiles.LEAN and execution.get("error") in ("confirmation_required", "confirmation_invalid"):
                yield Event("execution", execution)
                yield Event("done", None)
                return
            stream = self._report_turn(session, execution, selected, language, run_label, unattended)
            async with aclosing(stream):
                async for event in stream:
                    yield event

    async def decline(self, session: Session) -> None:
        """Dismiss the displayed proposal without issuing a token or starting a report."""
        if not session.bridge_turn.acquire(blocking=False):
            raise turn_in_progress()
        try:
            session.ready_card = None
            session.lean_card_profile = None
        finally:
            session.bridge_turn.release()


def _prefers_chinese(accept_language: str) -> bool:
    """Negotiate the two sets of host labels using the browser's language preferences."""
    best = 0.0
    preferred = "en"
    for entry in accept_language.lower().split(","):
        tag, _, weight = entry.strip().partition(";")
        lang = tag.split("-")[0]
        if lang not in ("zh", "en"):
            continue
        try:
            quality = float(weight.strip().removeprefix("q=")) if weight else 1.0
        except ValueError:
            continue
        if best < quality <= 1:
            best, preferred = quality, lang
    return preferred == "zh"
