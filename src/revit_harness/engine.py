"""Drive the lean turn loop from Python, with caller-bound ports."""
from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing, asynccontextmanager, contextmanager
from copy import deepcopy
from dataclasses import replace

from pydantic import ValidationError
from revit_bridge.spec.models import TaskSpec
from revit_bridge.spec.rules import validate_spec

from revit_harness import lean, lean_spec, ports, profiles
from revit_harness.errors import ApiError, turn_in_progress
from revit_harness.events import Event
from revit_harness.llm import LLMError
from revit_harness.ports import Ports, TurnOptions, current
from revit_harness.profiles import HarnessProfile
from revit_harness.questions import DesignerAnswers
from revit_harness.session import MAX_MESSAGE_CHARS, Session, SessionStore

MAX_EXECUTION_CHARS = 4_194_304


async def _issue_spec(session, given, confirmed_by, on_write_start):
    revit = ports.current().revit
    try:
        spec = TaskSpec.model_validate(given)
    except ValidationError as exc:
        raise ApiError(422, "invalid_spec", errors=[{"code": "invalid_spec", "param": None, "message": str(exc)}]) from None
    pack = revit.pack_for(spec)
    if pack is None or pack.name != spec.action.tool:
        raise ApiError(404, "unknown_tool", f"Tool '{spec.action.tool}' not found", tool=spec.action.tool)
    errors = validate_spec(spec, pack)
    if errors:
        raise ApiError(422, "invalid_spec", errors=[e.model_dump() for e in errors])
    conf = await asyncio.to_thread(revit.gate.issue, spec, confirmed_by=confirmed_by.strip() or "designer",
                                   channel=revit.channel, scope=revit.scope)
    if on_write_start is not None and not pack.read_only:
        on_write_start()
    session.confirmed_spec = spec.model_dump(mode="json")
    return spec.execution_projection(), conf.token


async def _drive(profile, options, session, message, *, answers=None, language=None, run_label=None):
    scope = current().revit.scope
    pending = session.pending_form
    if (answers is None and session.model_card and session.ready_card
            and session.ready_card[0] == scope and lean.affirmation(message)):
        yield Event("token", session.entry.pending_hint_for(session.chinese))
        yield Event("done", None)
        return
    verified = None
    if answers is not None:
        try:
            verified = DesignerAnswers.model_validate(answers).verified_items(pending)
        except ValidationError:
            raise ApiError(422, "invalid_answers") from None
        if verified is None:
            raise ApiError(422, "invalid_answers", "answers must match this session's open form")
    session.ready_card = session.spec = session.confirmed_spec = None
    session.model_card = False
    try:
        models = current().models
        target = await models.resolve_entry(profile.model) if profile.model else await models.resolve("planner")
        if not target or not target.llm.configured:
            raise LLMError("No model configured for the planner.", 400)
    except LLMError as exc:
        yield Event("error", {"detail": str(exc)})
        return
    language = language or (session.language if answers is not None else None)
    session.chinese = _prefers_chinese(language) if language else bool(re.search(r"[\u3400-\u9fff]", message))
    session.language = "zh" if session.chinese else "en"
    session.direct_reads = 0
    if pending:
        session.request_answers.append({"ask_id": pending["ask_id"], "questions": [q["text"] for q in pending["questions"]],
                                       "answers": verified or message})
    else:
        session.request_text = message
        session.request_answers.clear()
    session.pending_form = None
    run = lean.Turn(session, profile, options, run_label)
    async with aclosing(lean.frames(run, target, message)) as frames:
        async for frame in frames:
            if frame.name == "spec":
                ready = not frame.data["errors"] and frame.data["reconcile"].get("ready")
                session.ready_card = (scope, deepcopy(frame.data["spec"])) if ready else None
                session.model_card = bool(ready)
            yield deepcopy(frame)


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
    def __init__(self, ports: Ports, *, profile: HarnessProfile | str = "lean",
                 harness: profiles.Harness | None = None, options: TurnOptions = TurnOptions(),
                 language: str | None = None):
        self.ports = ports
        self.registry = harness or profiles.Harness()
        self.profile = self.registry.profile(profile) if isinstance(profile, str) else profile
        self.language = language
        self.options = options
        self._sessions = SessionStore()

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
        previous_limit = session.direct_run_limit
        try:
            session.entry = self.options.entry
            session.direct_run_limit = self.options.direct_run_limit
            yield
        finally:
            session.direct_run_limit = previous_limit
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

    async def _report_turn(self, session, receipt, language):
        session.next_turn()
        if language:
            session.chinese = _prefers_chinese(language)
        report = lean.report(receipt, session)
        session.lean_last_execution = report
        yield Event("execution", deepcopy(receipt))
        yield Event("token", report)
        yield Event("done", None)

    async def report(self, session: Session, receipt: dict, *, language: str | None = None) -> AsyncIterator[Event]:
        """Present an execution receipt without issuing a token."""
        if not isinstance(receipt, dict):
            raise ApiError(422, "invalid_args", "execution must be a JSON object")
        try:
            size = len(json.dumps(receipt, ensure_ascii=False, allow_nan=False))
        except (ValueError, TypeError, RecursionError):
            raise ApiError(422, "invalid_args", "execution must be a JSON object") from None
        if size > MAX_EXECUTION_CHARS:
            raise ApiError(422, "invalid_args", f"execution is too large: {size} characters as JSON, at most {MAX_EXECUTION_CHARS}")
        with self._turn(session):
            stream = self._report_turn(session, deepcopy(receipt), language or self.language or session.language)
            async with aclosing(stream):
                async for event in stream:
                    yield event

    async def confirm(self, session: Session, *, confirmed_by: str = "designer",
                      language: str | None = None, unattended: bool | None = None,
                      on_write_start: Callable[[], None] | None = None) -> AsyncIterator[Event]:
        with self._turn(session):
            if confirmed_by.strip().casefold() == "designer:auto-run":
                raise ApiError(422, "invalid_confirmer", "This identity belongs to automatic execution.")
            card = session.ready_card
            if not card or card[0] != self.ports.revit.scope:
                raise ApiError(422, "invalid_spec", "There is no ready card for this device.")
            if session.model_card and self._options(unattended).unattended:
                raise ApiError(422, "lean_needs_person", "A person must confirm this lean proposal.")
            projection, token = await _issue_spec(session, card[1], confirmed_by, on_write_start)
            session.ready_card = None
            revit = self.ports.revit
            try:
                result = await revit.run_pack(store=revit.store, client=await revit.client(),
                                              name=projection["tool"], params=projection["params"], token=token)
                execution = revit.execution_payload(result)
            except ApiError:
                session.ready_card = card
                raise
            if execution.get("error") in ("confirmation_required", "confirmation_invalid") or execution.get("success") is False:
                session.ready_card = card
            stream = self._report_turn(session, execution, language or self.language or session.language)
            async with aclosing(stream):
                async for event in stream:
                    yield event

    async def decline(self, session: Session) -> None:
        """Dismiss the displayed proposal without issuing a token or starting a report."""
        if not session.bridge_turn.acquire(blocking=False):
            raise turn_in_progress()
        try:
            session.ready_card = None
            session.model_card = False
        finally:
            session.bridge_turn.release()


def _prefers_chinese(accept_language: str) -> bool:
    """Negotiate the two sets of host labels using the language preference."""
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
