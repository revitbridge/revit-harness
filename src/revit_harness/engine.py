"""Drive the lean turn loop from Python, with caller-bound ports."""
from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, contextmanager
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import partial

from pydantic import ValidationError
from revit_bridge.validators.base import extract_ids
from revit_bridge.revit.capabilities import MethodUnavailable
from revit_bridge.execution import document_info, snapshot_document
from revit_bridge.spec.gate import GateError, confirmation_invalid

from revit_harness import ablation
from revit_harness import built, element_rows, evolution, lean, lean_spec, placement_offsets, ports, profiles, rules, run_history, template_review, write_batch, written_code, written_elements
from revit_harness.approval import check_prompt_size
from revit_harness.batch_results import batch_data
from revit_harness.cards import CodeSpec, OpenViewSpec, positive_zeros, single_card, unattended_code, validate_pack_spec
from revit_harness.code_checks import CountedCode, changed_instead, failure_fingerprint
from revit_harness.context import parse_context
from revit_harness.direct_reads import BuiltinStore, reserve_direct_run, retire_token
from revit_harness.change_evidence import document_key
from revit_harness.document_changes import (
    UNSUPPORTED, DocumentHeader, append_batch_record, check_report_path, document_changes, document_state,
    report_identity, state_evidence,
)
from revit_harness.call_timing import activity, mark_sent, set_stage, timed
from revit_harness.confirm_reads import REREAD_PAUSE, check_rows_guard
from revit_harness.errors import ApiError, ProjectCheckError, revit_unreachable, turn_in_progress
from revit_harness.events import Event
from revit_harness.lean_context import current_selection, remember_execution, remember_selection
from revit_harness.llm import LLMError
from revit_harness.ports import VIEW_ID_HINT, VIEW_SWITCH_HINT, Ports, TurnOptions, code_runner, current, view_opener
from revit_harness.profiles import HarnessProfile
from revit_harness.questions import DesignerAnswers
from revit_harness.read_client import StampedClient
from revit_harness.session import MAX_MESSAGE_CHARS, Session, SessionStore
from revit_harness.trace import Redactor
from revit_harness.packs import ApprovedPackStore, name_taken
from revit_harness.write_batch import BatchSpec, check_writer, execution_ok, pack_hash
from revit_harness.views import active_document_id, matching_views, view_candidates, view_error_text

MAX_EXECUTION_CHARS = 4_194_304
SELECTION_WRITERS = {"select_elements", "select_in_box", "select_by_filter", "clear_selection"}


@dataclass(frozen=True)
class RunAudit:
    """One card's host-only annotations, outside the executable spec."""
    on_run: Callable | None = None
    notes: tuple[str, ...] = ()
    task: str | None = None
    track_failures: bool = False
    fingerprint: str | None = None
    review_skip: template_review.Skipped | None = None
    monitor_fields: dict | None = None
    created_ids: tuple[int, ...] = ()
    tables: tuple[dict, ...] = ()
    published_sha256: str | None = None
    pack_category: str | None = None
    loops: bool = False
    # Host-only row outcomes of an element table: index, ok, category and the row's values.
    rows: tuple[dict, ...] = ()
    # Every addition in the write's journal interval, newest first. The closing summary names
    # the materials and element types among them.
    added: tuple[int, ...] = ()
    # The journal position right before the write, for the session's record of written elements.
    since: tuple | None = None
    # Saves a new row function. Set instead of saving it when its review follows the run.
    publish: Callable | None = None

    def review_fields(self, batch):
        if not self.review_skip:
            return self.monitor_fields or {}
        return self.review_skip.fields(batch["index"] - 1 if batch else 0)


def _validate_card(session, given, approved_hash=None):
    revit = ports.current().revit
    try:
        spec = lean_spec.stored_spec(given)
    except ValidationError as exc:
        raise ApiError(422, "invalid_spec", errors=[{"code": "invalid_spec", "param": None, "message": str(exc)}]) from None
    if isinstance(spec, OpenViewSpec):
        return spec, None
    if isinstance(spec, CodeSpec):
        if not spec.snapshot_fingerprint or not spec.snapshot_document_id:
            session.ready_card = session.spec = None
            session.model_card = False
            raise ApiError(409, "card_changed", "This code card has no project identity. Request a new card.")
        if errors := spec.validation_errors():  # Review the same pinned source again.
            raise ApiError(422, "invalid_spec", errors=[e.model_dump() for e in errors])
        if spec.elements:
            element_rows.recheck(revit, spec)
            return spec, None
        if spec.run_once:
            return spec, None
        if (not spec.generalizing and (work := written_code.generalization.get())
                and spec.save.name.casefold() in work.host.saves.active):
            raise ApiError(409, "card_changed", f"A tool named {spec.save.name} is saving. Request a new card.")
        if spec.replacement:
            try:
                evolution.recheck(revit, spec)
            except (OSError, ValueError):
                session.ready_card = session.spec = None
                session.model_card = False
                pack = revit.store.load(spec.save.name)
                if pack and pack.version != spec.replacement.version:
                    raise ApiError(409, "tool_changed", "The published tool changed. Call the tool again.") from None
                raise ApiError(409, "card_changed", "The extension target changed. Request a new card.") from None
        elif not spec.generalizing and name_taken(revit.store, spec.save.name):
            session.ready_card = session.spec = None
            session.model_card = False
            raise ApiError(409, "card_changed", f"A tool named {spec.save.name} exists now. Request a new card.")
        return spec, None
    pack = revit.pack_for(spec)
    if spec.published and (not pack or pack.version != spec.published.version):
        _verify_published(revit, session, spec, pack)
    if pack is None or pack.name != spec.action.tool:
        raise ApiError(404, "unknown_tool", f"Tool '{spec.action.tool}' not found", tool=spec.action.tool)
    if approved_hash is not None and pack_hash(pack) != approved_hash:
        raise ApiError(409, "card_changed", f"The approved pack {pack.name} changed.")
    supplied = [p for p in spec.parameters if p.source != "default"]
    if not lean_spec.same_json(lean_spec.omitted_defaults(pack, supplied), spec.applied_defaults()):
        session.ready_card = session.spec = None
        session.model_card = False
        raise ApiError(409, "card_changed", "Pack defaults changed. Request a new card.")
    if spec.published:
        _verify_published(revit, session, spec, pack)
    errors = validate_pack_spec(spec, pack)
    if errors:
        raise ApiError(422, "invalid_spec", errors=[e.model_dump() for e in errors])
    return spec, pack


def _verify_published(revit, session, spec, pack):
    try:
        origin, path = revit.pack_origin(spec.action.tool)
        if (origin == "user" and path and pack
                and evolution.file_stamp(path, pack.version) == spec.published):
            return
    except OSError:
        pass
    session.ready_card = session.spec = None
    session.model_card = False
    raise ApiError(409, "tool_changed", "The published tool changed. Call the tool again.")


@timed("gate")
async def _gate_call(fn, *args, **kwargs):
    """Finish gate file I/O before delivering cancellation to the token owner."""
    task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
    cancelled = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancelled = exc
    return task.result(), cancelled


@asynccontextmanager
async def _confirmation_token(revit, session, spec, projection, scope, confirmed_by, on_spent=None):
    gate = revit.gate
    conf, cancelled = await _gate_call(gate.issue, spec, confirmed_by=confirmed_by.strip() or "designer",
                                       channel=revit.channel, scope=scope)
    try:
        if cancelled:
            raise cancelled
        yield conf.token
    finally:
        used, cancelled = await _gate_call(retire_token, gate, conf.token, projection, scope)
        if used:
            session.ready_card = None
            if on_spent:
                on_spent()
        if cancelled:
            raise cancelled


async def _open_confirmed_view(revit, session, approval, projection, scope, on_write_start, unchanged, watched_spec):
    open_view = view_opener(revit)
    view_id = projection.get("view_id")
    if open_view is None:
        reply = {"error": "unsupported_addin"}
    else:
        client = await revit.client()
        if watched_spec and not unchanged:
            snapshot = await _verified_snapshot(revit, client)
            try:
                _compare_project(watched_spec, snapshot)
                if view_id is not None and snapshot.document.get("document_id") != projection["document_id"]:
                    raise ApiError(409, "card_changed", "The active document changed; query views again.")
            except ApiError as exc:
                if exc.payload["error"] == "card_changed":
                    session.ready_card = session.spec = None
                    session.model_card = False
                    session.queried_views.clear()
                    session.views_document_id = None
                raise
        elif view_id is not None and not unchanged:
            doc = await active_document_id(client)
            current().writes.observe_document(doc)
            if doc is not None and doc != projection["document_id"]:
                session.ready_card = session.spec = None
                session.model_card = False
                session.queried_views.clear()
                session.views_document_id = None
                raise ApiError(409, "card_changed", "The active document changed; query views again.")
        async with approval as token:
            # Unlike run_pack, the native command doesn't consume an approval token.
            try:
                _, cancelled = await _gate_call(revit.gate.consume, token, projection, scope)
            except GateError as exc:
                return confirmation_invalid(exc)
            if cancelled:
                raise cancelled
            if on_write_start is not None:
                on_write_start()
            try:
                reply = await open_view(view_id=view_id) if view_id is not None else await open_view(projection["name"])
            except MethodUnavailable:
                reply = {"error": "unsupported_addin"}
    if not isinstance(reply, dict):
        reply = {"error": "bad_reply"}
    if reply.get("error") is None and any(reply.get(key) is None for key in ("view_id", "view_name", "view_type")):
        reply = {**reply, "error": "bad_reply"}
    if view_id is not None and reply.get("error") is None:
        if (type(reply["view_id"]) is not int or not isinstance(reply["view_name"], str)
                or not isinstance(reply["view_type"], str)):
            reply = {**reply, "error": "bad_reply"}
        elif reply["view_id"] != view_id:
            reply = {**reply, "error": "view_id_mismatch",
                     "message": f"Revit reported view id {reply['view_id']}. The approved view id was {view_id}."}
        elif reply["view_type"] != projection["view_type"]:
            reply = {**reply, "error": "view_changed",
                     "message": f"Revit opened {reply['view_name']} ({reply['view_type']}, id {view_id}). "
                                f"The approved view was a {projection['view_type']}. The active document may have changed."}
    if view_id is not None and reply.get("error") == "no_view_id":
        session.no_view_id_scope = scope
        matches = matching_views(session.queried_views.values(), projection["name"])
        fallback = "Give a unique view name."
        if len(matches) > 1:
            reply = {**reply, "message": view_candidates("Matching views:", matches)}
            fallback = "Switch in Revit or rename one."
        reply = {**reply, "hint": f"{VIEW_ID_HINT.capitalize()}. {fallback}"}
    elif reply.get("error") == "unsupported_addin":
        reply = {**reply, "hint": VIEW_SWITCH_HINT}
    elif isinstance(reply.get("error"), str) and (suggestions := view_error_text(reply["error"])):
        reply = {**reply, "error": suggestions}
    return {**reply, "tool": "open_view", "success": reply.get("error") is None}


async def _run_verified(revit, client, session, spec, pack, on_write_start, execute, *, loops, batch_continuation=False,
                        row_guard=None, **kwargs):
    checked = None
    try:
        if spec.snapshot_fingerprint:
            if check := getattr(revit, "checked_client", None):
                client = checked = check(client, spec, pack)
                if row_guard:
                    checked.row_guard = row_guard
                if batch_continuation:
                    # Earlier approved writes can change the card's starting fingerprint.
                    # Keep the checked client's document guard around each remaining body.
                    checked.pending = False
            else:
                snapshot = await _verified_snapshot(revit, client)
                if batch_continuation:
                    if spec.snapshot_document_id != snapshot.document.get("document_id"):
                        raise ProjectCheckError(409, "card_changed", ProjectCheckError.DOCUMENT_CHANGED)
                else:
                    _compare_project(spec, snapshot)
        work = written_code.generalization.get()
        limit = bool(work and work.host.chat_approval and isinstance(spec, CodeSpec) and not spec.elements
                     and rules.refuses("use_rows", unattended_code.get())
                     and (spec.run_once or spec.replacement) and not work.host.asking.get().get("row_measurement")
                     and not ablation.skipped("no-tables", "transaction_table_limit"))
        if spec.expect or loops or limit:
            client = CountedCode(client, spec, loops=loops, limit=limit)
        if on_write_start is not None:
            on_write_start()
        pins = getattr(pack, "uses", {}) if pack is not None else spec.save.uses
        current().helpers_used.update(iter(pins))
        result = await execute(client=client, **kwargs)
        if isinstance(client, CountedCode):
            result = result.model_copy(update=client.verdict(result.success, result.validation))
            if client.refused_rows:
                raise await asyncio.to_thread(element_rows.use_rows, revit, *client.refused_rows)
        if checked and checked.verification_error:
            raise checked.verification_error
        # A post-write validator can also see a switch. Preserve its failed
        # validation and receipt: the approved write already ran in that case.
        if (getattr(checked, "changed", False) and result.validation is None
                and not (isinstance(client, CountedCode) and client.loop_fields.get("created_unverified"))):
            raise ProjectCheckError(409, "card_changed", ProjectCheckError.PROJECT_CHANGED,
                                    evidence_id=result.evidence_id)
        execution = revit.execution_payload(result)
        if isinstance(client, CountedCode):
            execution.update(client.loop_fields)
        if spec.expect and result.validation is not None and "checks" in result.validation.after:
            execution["checks"] = result.validation.after["checks"]
        return execution
    except ApiError as exc:
        if exc.payload["error"] == "card_changed":
            session.ready_card = session.spec = None
            session.model_card = False
        raise


async def _verified_snapshot(revit, client):
    """A fresh snapshot, read once more when it could not verify the document (task book 31 M1)."""
    snapshot = await revit.snapshot_now(client, [])
    if not snapshot_document(snapshot)["fingerprint"]:
        await asyncio.sleep(REREAD_PAUSE)
        snapshot = await revit.snapshot_now(client, [])
    return snapshot


def _compare_project(spec, snapshot):
    fingerprint = snapshot_document(snapshot)["fingerprint"]
    if not fingerprint:
        raise ProjectCheckError(503, "revit_unreachable", ProjectCheckError.FINGERPRINT)
    if (fingerprint != spec.snapshot_fingerprint or spec.snapshot_document_id
            and spec.snapshot_document_id != snapshot.document.get("document_id")):
        raise ProjectCheckError(409, "card_changed", ProjectCheckError.PROJECT_CHANGED)


async def _run_confirmed_pack(revit, client, session, spec, pack, token, projection, on_write_start, batch, state, loops,
                              row_guard=None):
    if spec.published:
        _verify_published(revit, session, spec, pack)
    store = ApprovedPackStore(revit.store, pack) if batch or spec.published else revit.store
    selection_writer = (not pack.read_only and pack.name in SELECTION_WRITERS
                        and revit.pack_origin(pack.name)[0] == "builtin")
    if selection_writer and not batch:
        store = BuiltinStore(user_dir=store.user_dir, builtin_dir=store.builtin_dir)
    execution = await _run_verified(revit, client, session, spec, pack, on_write_start, revit.run_pack,
                                    loops=loops and bool(spec.published), row_guard=row_guard,
                                    batch_continuation=batch is not None and batch["index"] > 1,
                                    store=store, name=projection["tool"], params=projection["params"], token=token)
    if (spec.published and not pack.execution_count and not pack.failure_count
            and getattr(revit, "new_tools", None)):
        try:
            work = written_code.generalization.get()
            if document := report_identity(state, work.state if work else None):
                await asyncio.to_thread(revit.new_tools.first_run, pack, document)
        except (OSError, ValueError):
            pass  # Review metadata cannot change a completed execution.
    if not execution.get("success") and pack.failure_count == 1 and hasattr(revit, "new_tools"):
        usage = await asyncio.to_thread(store.usage.get, pack.name)
        if usage["failure_count"] == 2:
            revit.new_tools.changes.append({"event": "quarantined", "name": pack.name, "state": "stored"})
    if execution.get("success"):
        session.ready_card = None
        if selection_writer:
            await remember_selection(session, pack.name)
    return execution


async def _run_confirmed_code(revit, client, session, spec, token, projection, on_write_start, loops, continuation=False,
                              row_guard=None):
    """Run approved code through the bridge (sandbox review, gate, ledger)."""
    run_code = code_runner(revit)
    if run_code is None:
        return {"success": False, "error": "unsupported_addin", "message": written_code.CANNOT_COMPILE}
    execution = await _run_verified(revit, client, session, spec, None, on_write_start, run_code,
                                    loops=loops, batch_continuation=continuation, row_guard=row_guard,
                                    code=projection["code"], parameters=projection["parameters"], token=token)
    if execution.get("success") is True:
        session.ready_card = None
    return execution


def _store_card(session, data):
    session.spec = data["spec"]
    ready = not data["errors"] and data["reconcile"].get("ready")
    session.ready_card = (current().revit.scope, deepcopy(session.spec)) if ready else None


async def _check_selection(session, spec):
    try:
        selection = await current_selection(session)
        if selection != spec.selection.model_dump(exclude={"set_by"}):
            raise ApiError(409, "selection_changed", "The selection changed. Request a new card.")
        if spec.snapshot_document_id and selection["document_id"] != spec.snapshot_document_id:
            raise ApiError(409, "card_changed", "The active project changed. Request a new card.")
    except ApiError as exc:
        if exc.payload["error"] in ("selection_changed", "card_changed"):
            session.ready_card = session.spec = None
            session.model_card = False
        raise


async def _drive(profile, options, session, message, attachments, *, answers=None, language=None, run_label=None):
    scope = current().revit.scope
    pending = session.pending_form
    if (not attachments.items and answers is None and session.model_card and session.ready_card
            and session.ready_card[0] == scope and lean.affirmation(message)):
        yield Event("token", session.entry.pending_hint_for(session.chinese))
        yield Event("done", None)
        return
    verified = None
    if answers is not None:
        try:
            verified = DesignerAnswers.model_validate(answers).verified_items(pending)
        except ValidationError:
            raise _answer_error(pending) from None
        if verified is None:
            raise _answer_error(pending)
    try:
        models = current().models
        target = await models.resolve_entry(profile.model) if profile.model else await models.resolve("planner")
        if not target or not target.llm.configured:
            raise LLMError("No model configured for the planner.", 400)
    except LLMError as exc:
        details = {"code": "model_not_configured"} if options.delegate else {}
        yield Event("error", {"detail": str(exc), **details})
        return
    session.ready_card = session.spec = session.confirmed_spec = None
    session.model_card = False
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
    async with aclosing(lean.frames(run, target, message, attachments)) as frames:
        async for frame in frames:
            if frame.name == "spec":
                _store_card(session, frame.data)
                session.model_card = session.ready_card is not None
            yield deepcopy(frame)


def _answer_error(form, question=None, reason=""):
    questions = (form or {}).get("questions", [])
    if not questions:
        return ApiError(422, "invalid_answers", "No open question. Check the session before answering.")
    prompts = []
    for q in [question] if question else questions:
        labels = ", ".join(f"{i}. {o['label']}" for i, o in enumerate(q["options"], 1))
        extra = " or free text" if q.get("allow_other") else ""
        prompts.append(f"{q['id']} ({q['text']}): {labels}{extra}")
    return ApiError(422, "invalid_answers", reason + f"Supply one reply per question ({len(questions)} total). "
                    "Use a label or option number. " + " | ".join(prompts))


def answers_for(form: dict, replies: list[str]) -> dict:
    """Match displayed labels or one-based option numbers, preserving typed values."""
    questions = (form or {}).get("questions", [])
    if not questions or len(replies) != len(questions):
        raise _answer_error(form)
    items = []
    for question, reply in zip(questions, replies):
        if not isinstance(reply, str) or not reply.strip():
            raise _answer_error(form, question, "An answer cannot be empty. ")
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
                    raise _answer_error(form, question, "That label occurs twice. Use an option number. ")
                option = options[labels.index(choice)]
            if option is None and choice and question.get("allow_other"):
                option = {"label": choice, "value": choice}
            if option is None:
                raise _answer_error(form, question)
            items.append({"id": question["id"], **option})
    answers = {"ask_id": form["ask_id"], "items": items}
    try:
        verified = DesignerAnswers.model_validate(answers).verified_items(form)
    except ValidationError:
        verified = None
    if verified is None:
        raise _answer_error(form)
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

    def find_session(self, session_id: str, *, touch=True) -> Session | None:
        return self._sessions.get(session_id, touch=touch)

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

    async def message(self, session: Session, text: str, *, answers: DesignerAnswers | dict | None = None, context=...,
                      language: str | None = None, run_label: str | None = None,
                      profile: HarnessProfile | str | None = None,
                      unattended: bool | None = None) -> AsyncIterator[Event]:
        if len(text) > MAX_MESSAGE_CHARS:
            raise ApiError(422, "invalid_message", f"message exceeds {MAX_MESSAGE_CHARS} characters")
        if not text.strip():
            raise ApiError(422, "invalid_args", "message is empty")
        with self._turn(session):
            try:
                attachments = parse_context([] if context is ... else context, images=self.options.images)
            except ValueError as exc:
                # Delegate reserves invalid_args for a failed planner/coder proposal.
                raise ApiError(422, "invalid_arguments" if self.options.delegate else "invalid_args", str(exc)) from None
            stream = _drive(self._profile(profile), self._options(unattended), session, text, attachments, answers=answers,
                            language=language or self.language, run_label=run_label)
            async with aclosing(stream):
                async for event in stream:
                    yield event

    async def prepare_call(self, session, tool, params, task=None, *, derived=(), read_only=False, unattended=None,
                           allow_selection=False, expect=None, require_expect=False):
        """Prepare a structured call on its own session, without resolving a model."""
        with self._turn(session):
            if session.turns and not read_only:
                raise ApiError(409, "invalid_session", "Start a new session for a structured call.")
            if read_only:
                session.direct_reads = 0  # Each entry of a batch is a separate structured call.
            session.next_turn()
            session.chinese = _prefers_chinese(self.language or "en")
            session.language = "zh" if session.chinese else "en"
            try:
                result = await lean_spec.run_pack(tool, params, tool if task is None else task, session, direct=True,
                                                  expect=expect, require_expect=require_expect,
                                                  derived=derived, read_only=read_only, allow_selection=allow_selection,
                                                  unattended=self._options(unattended).unattended)
            except ValueError as exc:
                raise ApiError(422, "invalid_args", str(exc)) from None
            if result.spec_event:
                await lean_spec.bind_card(result.spec_event, session)
                _store_card(session, result.spec_event)
                yield Event("spec", result.spec_event)
            elif result.read_tool:
                yield Event("execution", result.result)
            else:
                raise ApiError(422, "invalid_spec", json.dumps(result.result, ensure_ascii=False))
            yield Event("done", None)

    async def prepare_batch(self, session, calls, task, eligibility, unattended):
        with self._turn(session):
            session.next_turn()
            session.chinese = _prefers_chinese(self.language or "en")
            session.language = "zh" if session.chinese else "en"
            return await write_batch.prepare(calls, task, session, eligibility, unattended)

    async def probe(self, session, request, *, profile, on_dispatch):
        """One direct read. Leave any live proposal or question in this session alone."""
        if not self._profile(profile).write_code:
            raise ApiError(403, "write_code_off", "Writing code is turned off for this profile.")
        with self._turn(session):
            session.next_turn()
            session.direct_reads = 0
            if limit := reserve_direct_run(session):
                raise ApiError(422, **limit)
            try:
                rendered = await written_code.prepare_probe(request)
            except ValueError as exc:
                raise ApiError(422, "invalid_args", str(exc)) from None
            if isinstance(rendered, lean_spec.ToolOutcome):
                raise ApiError(422, **rendered.result)
            run = ports.code_prober(current().revit)
            if run is None:
                return {"error": "no_dry_run"}
            version = current().writes.read_version()
            on_dispatch()
            current().helpers_used.update(iter(rendered.source.pins))
            reply = await run(rendered.code, rendered.values)
            receipt = {k: reply[k] for k in ("success", "rolled_back", "result", "changes", "evidence_id",
                                             "error", "diagnostics", "failures", "warnings", "hint") if k in reply}
            if rendered.source.functions and isinstance(receipt.get("diagnostics"), list):
                receipt["diagnostics"] = [rendered.source.diagnostic(d) if isinstance(d, dict) else d
                                          for d in receipt["diagnostics"]]
            receipt = batch_data(receipt)
            if rendered.source.functions:
                receipt["code"] = rendered.source.body
                receipt["uses"] = rendered.source.pins
            if rendered.uses_added:
                receipt["uses_added"] = list(rendered.uses_added)
            if rendered.auto_fixed:
                receipt["auto_fixed"] = list(rendered.auto_fixed)
            receipt = positive_zeros(Redactor(*current().known_secrets()).clean(receipt))
            if receipt.get("success") is True and receipt.get("rolled_back") is True:
                spec = {"action": {"kind": "probe"}, "task": request["task"], "parameters": rendered.parameters}
                remember_execution(session, receipt, version, spec=spec, direct_read=True)
                if work := written_code.generalization.get():
                    work.state.probes.append(session.executions[-1]["result"])
            return receipt

    async def prepare_code(self, session, request, *, elements=False, context=None, profile: HarnessProfile | str | None = None, run_label=None):
        """Check code a client wrote and prepare its card. The card is
        a model card: only a person, or the designer's grant for every tool, lets it run."""
        if not self._profile(profile).write_code and not (elements and "tool" in request):
            raise ApiError(403, "write_code_off", "Writing code is turned off for this profile.")
        with self._turn(session):
            session.next_turn()
            if not session.language:
                session.chinese = _prefers_chinese(self.language or "en")
                session.language = "zh" if session.chinese else "en"
            previous = (session.ready_card, session.spec, session.confirmed_spec, session.pending_form, session.model_card)
            session.ready_card = session.spec = session.confirmed_spec = session.pending_form = None
            session.model_card = False
            try:
                if elements:
                    result = await element_rows.propose(request, session)
                else:
                    result = await written_code.propose(request, session, client_options=self.options, context=context,
                                                        profile=self._profile(profile).name, label=run_label)
            except ValueError as exc:
                raise ApiError(422, "invalid_args", str(exc)) from None
            if not result.spec_event:
                refusal = dict(result.result)
                if refusal.get("error") == "tool_generalizing":
                    (session.ready_card, session.spec, session.confirmed_spec,
                     session.pending_form, session.model_card) = previous
                raise ApiError(422, refusal.pop("error"), refusal.pop("message", None), **refusal)
            card = result.spec_event
            _store_card(session, card)
            session.model_card = session.ready_card is not None
            yield Event("spec", card)
            yield Event("done", None)

    async def _report_turn(self, session, receipt, language, read_version=None):
        session.next_turn()
        if language:
            session.chinese = _prefers_chinese(language)
        report = lean.report(receipt, session)
        session.lean_last_execution = report
        remember_execution(session, receipt, read_version)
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

    async def check_review_document(self, spec):
        """Before committing a verdict, check the same project identity as the write gate."""
        if isinstance(spec, BatchSpec):
            spec = spec.entries[0].spec
        if not spec.snapshot_fingerprint:
            return
        # Only metadata and levels. The executor still performs its guarded probes at dispatch.
        checked = StampedClient(await self.ports.revit.client(), expected=spec.snapshot_document_id)
        try:
            document = await document_info(checked, [])
            if not checked.changed and not document.get("fingerprint"):
                await asyncio.sleep(REREAD_PAUSE)
                document = await document_info(checked, [])
        except OSError as exc:
            raise revit_unreachable(exc) from None
        if checked.changed:
            raise ProjectCheckError(409, "card_changed", ProjectCheckError.PROJECT_CHANGED)
        if not document.get("fingerprint"):
            raise ProjectCheckError(503, "revit_unreachable", ProjectCheckError.FINGERPRINT)
        if document["fingerprint"] != spec.snapshot_fingerprint:
            raise ProjectCheckError(409, "card_changed", ProjectCheckError.PROJECT_CHANGED)

    async def confirm(self, session: Session, *, confirmed_by: str = "designer", expected: str | None = None,
                      language: str | None = None, unattended: bool | None = None,
                      on_write_start: Callable[[], None] | None = None, run_label=None, audit=RunAudit()) -> AsyncIterator[Event]:
        with self._turn(session):
            card = session.ready_card
            if not card or card[0] != self.ports.revit.scope:
                raise ApiError(422, "not_ready", "There is no ready card for this device.")
            if self._options(unattended).unattended and session.needs_card_review():
                raise ApiError(422, "lean_needs_person", "This card requires review before execution.")
            spec, pack = _validate_card(session, card[1])
            if expected is not None and spec.spec_hash() != expected:
                raise ApiError(409, "card_changed", "A different card is pending.")
            single_card(spec, {})
            check_prompt_size(spec, pack, self.ports.known_secrets(), structured=not session.model_card)
            placements = placement_offsets.Placements() if isinstance(spec, CodeSpec) and spec.run_once else None
            with self.ports.writes.executing():
                if isinstance(spec, CodeSpec) and spec.elements:
                    execution, read_version = await self._elements(
                        session, spec, card[0], confirmed_by, on_write_start, audit)
                else:
                    execution, read_version, before, after = await self._execute(
                        session, spec, pack, card[0], confirmed_by, on_write_start, audit=audit, placements=placements)
            if isinstance(spec, CodeSpec) and spec.elements:
                execution["message"] = "Element rows processed." if execution_ok(execution) else execution.get("error")
            elif isinstance(spec, CodeSpec) and spec.run_once:
                if execution.get("success") is True:
                    execution["message"] = "Run once and not saved."
                if (work := written_code.generalization.get()) and work.host.run_once_default:
                    deferred = work.host.asking.get().get("after")
                    if execution_ok(execution) or deferred:
                        try:
                            history = self.ports.writes.history
                            interval = history.interval(before, after) if before and before is not UNSUPPORTED else None
                            row = run_history.example(spec, session.author_template, execution, report_identity(before, work.state),
                                                      history.counts(*interval) if interval else None, placements.categories)
                            await work.host.discovery.remember(work, row, spec, session.session_id, session.turns + 1, deferred)
                        except Exception:
                            work.host.output.diagnostic("Could not record the code example.")
            elif isinstance(spec, CodeSpec) and execution.get("success") is True:
                if spec.generalizing:
                    from revit_harness.generalize import RAN
                    execution.update(generalizing=spec.generalizing, message=RAN)
                    if work := written_code.generalization.get():
                        try:
                            await work.contribute(spec, execution)
                        except OSError:
                            execution["warnings"].append("The second example could not be recorded.")
                else:
                    options = dict(
                        session_id=session.session_id, turn=session.turns + 1,
                        author_template=session.author_template,
                        budget=self.options.monitor_budget, profile=self.profile.name, label=run_label, execution=execution,
                        probes=[r["result"] for r in session.executions if r.get("probe") and r.get("success")])
                    if work := written_code.generalization.get():
                        execution["saved_tool"] = work.host.saves.start(work, spec, **options)
                    else:
                        set_stage("save")
                        execution["saved_tool"] = await written_code.save(
                            self.ports.revit, spec, document_id=report_identity(before), **options)
            if isinstance(spec, CodeSpec) and spec.auto_fixed:
                execution["auto_fixed"] = spec.auto_fixed
            session.confirmed_spec = spec.model_dump(mode="json")
            stream = self._report_turn(session, execution, language or self.language or session.language, read_version)
            async with aclosing(stream):
                async for event in stream:
                    yield event

    async def _elements(self, session, spec, scope, who, start, audit):
        """Each chunk has its own consumed gate token, guard and complete journal slice."""
        clock = self.ports.clock.monotonic
        started = clock()
        plan = spec.elements
        parts = []
        first = previous = None
        spent = []
        calls = plan["calls"]
        results = [None] * len(calls)

        async def read(index, entry):
            local = Session(session.session_id)
            value = await lean_spec.run_pack(entry["tool"], entry["params"], entry["tool"], local, direct=True,
                                             derived=entry.get("derived", ()), read_only=True)
            results[index] = {"index": index + 1, "tool": entry["tool"], "params": entry["params"],
                              "execution" if value.read_tool else "error": value.result}

        groups = {plan["name"]: spec}
        groups.update((name, CodeSpec.model_validate(value)) for name, value in plan.get("siblings", {}).items())
        summaries, records = [], []
        work = written_code.generalization.get()
        table = work.state.elements if work else None
        found = await self._written_rows(table, spec, groups)

        def planned():
            """A program whose rows all exist is not sent. The marks of a card count only what is sent."""
            return sum(item.elements["looped"] or size != 1 or i not in found.get(name, ())
                       for name, item in groups.items() for i, (_, size) in enumerate(item.elements["programs"]))

        total = planned()
        sent, version = 0, self.ports.writes.read_version()
        order = [(i, e["tool"]) for i, e in enumerate(calls)] if calls else [(0, plan["name"])]
        for pos, name in order:
            if name not in groups:
                await read(pos, calls[pos])
                continue
            indices = [i for i, e in enumerate(calls) if e["tool"] == name]
            if indices and indices[0] != pos:
                continue
            item = groups[name]
            if sent and found.get(name):
                # An earlier entry of this batch can have edited or deleted one of them. That write read the journal.
                found[name] = (await self._written_rows(table, spec, {name: item})).get(name, {})
                total = planned()
            group = item.elements
            slices = []
            cursor = 0
            for i, (code, size) in enumerate(group["programs"]):
                rows = group["rows"][cursor:cursor + size]
                skip = {k - cursor: ids for k, ids in found.get(name, {}).items() if cursor <= k < cursor + size}
                cursor += size
                if skip and len(skip) == size:
                    part = dict(success=True, not_sent=True, additions=0, addition_ids={},
                                classes=dict.fromkeys(("added", "removed", "touched", "moved"), 0),
                                result=dict(created=[], failed=written_elements.skipped(skip)))
                    slices.append((part, size))
                    continue
                if skip:
                    code = written_elements.skip_rows(code, skip)
                more = bool(sent)
                if group["looped"]:
                    chunk = item.model_copy(update={"elements": {**group, "programs": [(code, size)]}})
                    pack = mark = None
                else:
                    given, digest = group["entries"][i]
                    chunk, pack = _validate_card(session, given, digest)
                    mark = {"card_id": spec.spec_hash(), "index": sent + 1, "of": total}
                part, version, before, after = await self._execute(
                    session, chunk, pack, scope, who, start, audit=replace(audit, on_run=None, loops=False),
                    previous_after=previous, on_spent=lambda: spent.append(True), continuation=more and group["looped"],
                    batch=mark, element_entry=not group["looped"],
                    row_guard=(spec.snapshot_document_state, plan["rows_guard"]) if not more and plan.get("rows_guard") else None)
                if not more:
                    first = before
                previous = after
                sent += 1
                if not execution_ok(part):
                    if spent and audit.on_run:
                        remaining = len(group["rows"]) - sum(n for _, n in slices)
                        slices.append(({}, remaining))
                        incomplete = element_rows.judge(group["rows"], slices, group, clock() - started)
                        audit = replace(audit, tables=(*audit.tables, built.table(
                            incomplete, element_rows.fixed_checks(group, slices, incomplete["ok"]))))
                        audit.on_run(spec, who, part, audit, first, after, None)
                    return part, version
                if not group["looped"]:
                    part["result"] = dict(created=extract_ids(part.get("result")), failed=[])
                if element_rows.valid_receipt(part.get("result"), size):
                    if skip:
                        part["result"] = dict(part["result"], failed=sorted(
                            [*part["result"]["failed"], *written_elements.skipped(skip)], key=lambda r: r["index"]))
                    if table is not None and isinstance(before, DocumentHeader):
                        table.add(document_key(before), written_elements.tool_key(group),
                                  item.save.parameters, written_elements.outcomes(rows, part, group, skip),
                                  written_elements.call_id(), part.pop("since", None))
                parts.append((part, size))
                slices.append((part, size))
            outcome = element_rows.judge(group["rows"], slices, group, clock() - started)
            records.append((name, element_rows.row_records(group, outcome)))  # before table() takes categories
            audit = replace(audit, tables=(*audit.tables, built.table(
                outcome, element_rows.fixed_checks(group, slices, outcome["ok"]))))
            try:
                document = report_identity(first, work.state if work else None)
                published = None
                if group["publish"] and audit.review_fields(None).get("monitor") == "after":
                    if element_rows.publishable(outcome):
                        outcome["tool"] = group["name"]
                        audit = replace(audit, publish=partial(
                            element_rows.finish, self.ports.revit, item, dict(outcome), document))
                elif not all(p.get("not_sent") for p, _ in slices):
                    published = await asyncio.to_thread(element_rows.finish, self.ports.revit, item, outcome, document)
                if published:
                    audit = replace(audit, published_sha256=published)
            except (ValueError, OSError) as exc:
                outcome["save_error"] = str(exc)
            failed = {row["index"]: row for row in outcome["failed"]}
            existing = {row["index"]: row for row in outcome.get("existing", ())}
            ids = iter(outcome["ids"])
            for position, index in enumerate(indices):
                if position in failed:
                    results[index] = dict(index=index + 1, tool=name, params=calls[index]["params"],
                                          status="failed", error=failed[position])
                elif position in existing:
                    results[index] = dict(index=index + 1, ids=[existing[position]["id"]] if "id" in existing[position] else [])
                else:
                    key = next(ids, None)
                    results[index] = dict(index=index + 1, ids=[key] if key else [])
            if table is not None and isinstance(first, DocumentHeader):
                rows = {indices[i] if len(groups) > 1 else i: row for i, row in enumerate(group["rows"])
                        if i not in failed and i not in existing}
                if line := table.again(self.ports.writes.history, document_key(first), written_elements.tool_key(group),
                                       item.save.parameters, rows):
                    outcome["notices"] = [line, *outcome.get("notices", ())][:5]
            summaries.append(outcome)
        summary = element_rows.combine(summaries, calls)
        rows = []
        for name, items in records:
            # Match the failed rows' indices: combine maps them to batch entries only for several kinds.
            indices = [i for i, e in enumerate(calls) if e["tool"] == name]
            rows.extend(dict(item, index=indices[item["index"]]) if len(summaries) > 1 else item for item in items)
        audit = replace(audit, rows=tuple(rows))
        if calls:
            summary["results"] = results
        summary.pop("name", None)
        summary.pop("category", None)
        receipt = {**(parts[-1][0] if parts else part), "element_result": summary, "failed": summary["failed"], "rows": summary["rows"],
                   "result": dict(created=summary["ids"], failed=summary["failed"])}
        for key in ("addition_ids", "additions", "first_category", "element_write", "deleted_ids", "since"):
            receipt.pop(key, None)
        if summary["failed"]:
            receipt["partial"] = True
        if not sent:
            # Every row exists. The card is done without a write token, and no run is spent.
            session.ready_card = session.spec = None
            if audit.on_run:
                audit.on_run(spec, who, receipt, audit, None, None, None)
        if len(parts) > 1:
            receipt["classes"] = {key: sum(p.get("classes", {}).get(key, 0) for p, _ in parts)
                                  for key in ("added", "removed", "touched", "moved")}
            if internal := sum(p.get("classes", {}).get("internal", 0) for p, _ in parts):
                receipt["classes"]["internal"] = internal
            for key in ("moved", "removed"):
                receipt[key] = [item for p, _ in parts for item in p.get(key, ())][:20]
        if spent and audit.on_run:
            audit.on_run(spec, who, receipt, replace(audit, created_ids=tuple(summary["ids"][-20:][::-1])),
                         first, after, None)
        return receipt, version

    async def _written_rows(self, table, spec, groups):
        """Tool -> position -> ids of the rows this session wrote earlier, with no change since except by its own
        creating writes."""
        document = document_key(spec.snapshot_document_state)
        if table is None or document is None:
            return {}
        names = [name for name, item in groups.items() if written_elements.guarded(item.elements)]
        try:
            client = await self.ports.revit.client() if names else None
        except OSError as exc:
            raise revit_unreachable(exc) from None
        found = await table.existing(client, self.ports.writes, document, [
            (written_elements.tool_key(item.elements), item.save.parameters, item.elements["rows"])
            for item in (groups[name] for name in names)])
        return {name: rows for name, rows in zip(names, found) if rows}

    async def _execute(self, session, spec, pack, scope, confirmed_by, on_write_start, *,
                       batch=None, on_spent=None, previous_after=None, audit=RunAudit(), placements=None, continuation=False,
                       element_entry=False, row_guard=None):
        """One gate token, document check, bridge execution and post-write observation."""
        set_stage("write")
        revit = self.ports.revit
        projection = spec.execution_projection()
        spent = False
        state = after = None
        execution = {}

        def consumed():
            nonlocal spent
            spent = True
            mark_sent()
            if on_spent:
                on_spent()

        def report():
            if spent and audit.on_run:
                category = None
                if pack and pack.name in element_rows.CREATING_BUILTINS:
                    category = (pack.validator or {}).get("category")
                elif pack and (pack.code_template or "").startswith(element_rows.cs.HEADER):
                    category = element_rows.cs.from_pack(pack, False).category
                audit.on_run(spec, confirmed_by, execution, replace(audit, pack_category=category), state, after, batch)

        work = written_code.generalization.get()
        evidence = work.state.elements.evidence if work else None

        def ended():
            nonlocal audit
            if evidence and isinstance(state, DocumentHeader):
                since = evidence.end(state, self.ports.writes.history, written_elements.created(
                    revit, spec, pack, execution.get("result")) if spent else ())
                if spent and since:
                    if (call := activity.get()) and call.first_write is None:
                        call.first_write = document_key(state), since
                    if element_entry or isinstance(spec, CodeSpec) and spec.elements:
                        execution["since"] = since
                    audit = replace(audit, since=since)

        approval = _confirmation_token(revit, session, spec, projection, scope, confirmed_by, consumed)
        async with AsyncExitStack() as stack:
            stack.callback(report)  # After token retirement, including interrupted or failed runs.
            stack.callback(ended)  # Before the report, which records the written elements.
            token = None
            native = isinstance(spec, OpenViewSpec)
            legacy_selection = isinstance(spec, lean_spec.SelectionSpec) and spec.snapshot_document_state is None
            if not native and not legacy_selection:
                # Gate file I/O yields to other sessions. Sample the watcher after it.
                read_version = stack.enter_context(self.ports.writes.attempt(False))
                token = await stack.enter_async_context(approval)
            try:
                client = await revit.client()
            except OSError as exc:
                raise revit_unreachable(exc) from None
            previous = self.ports.writes.history.latest
            state = await document_state(client, self.ports.writes)
            if evidence and isinstance(state, DocumentHeader):
                evidence.begin(state, self.ports.writes.history)
            if work:
                await check_report_path(client, state, work.state)
            if isinstance(spec, lean_spec.SelectionSpec):
                await _check_selection(session, spec)
            unchanged = (native and state is not UNSUPPORTED and state is not None
                         and state.same_project(spec.snapshot_document_state)
                         and state.document_id == spec.snapshot_document_id
                         and state.document_id == getattr(spec.action, "document_id", state.document_id))
            basis = "unchanged" if unchanged else "reread"
            if continuation:
                if not isinstance(state, DocumentHeader) or not state.same_project(previous_after):
                    raise ProjectCheckError(409, "card_changed", ProjectCheckError.BETWEEN_WRITES)
                basis = "batch"
            if batch and batch["index"] > 1:
                stamp = spec.snapshot_document_state
                if stamp and (state is UNSUPPORTED or state is None or not stamp.same_document(state)
                              or previous and not stamp.same_document(previous)
                              or not state.same_project(previous_after)):
                    raise ProjectCheckError(409, "card_changed", ProjectCheckError.BETWEEN_WRITES)
                # Earlier writes may have changed the fingerprint. The executor still checks
                # the approved document inside each request and runs its own preconditions.
                basis = "batch"
            marks = None
            track = (work and work.host.run_once_default and (element_entry or isinstance(spec, CodeSpec) or spec.published))
            unchecked = (element_entry or isinstance(spec, CodeSpec) and spec.elements) and ablation.on("no-row-checks")
            if track and not unchecked and isinstance(state, DocumentHeader) and state.document_id == spec.snapshot_document_id:
                marks = await work.state.marks.before(client, state, self.ports.writes)
            if row_guard:
                check_rows_guard(state, row_guard)
            if token is None:
                read_version = stack.enter_context(self.ports.writes.attempt(False))
                if not native:
                    token = await stack.enter_async_context(approval)
            review = audit.review_fields(batch)
            # Task book 32 N1: the ledger keeps the name asked beside the name sent in params.
            asked = lean_spec.asked_names(spec)
            with state_evidence(state, basis, batch=batch, notes=audit.notes,
                                review={**review, "asked": asked} if asked else review):
                if native:
                    watched_spec = spec if state is not UNSUPPORTED and spec.snapshot_document_state else None
                    execution = await _open_confirmed_view(revit, session, approval, projection, scope,
                                                           on_write_start, unchanged, watched_spec)
                elif isinstance(spec, CodeSpec):
                    execution = await _run_confirmed_code(revit, client, session, spec, token, projection, on_write_start,
                                                         audit.loops, continuation, row_guard)
                else:
                    execution = await _run_confirmed_pack(revit, client, session, spec, pack, token, projection,
                                                          on_write_start, batch, state, audit.loops, row_guard)
            execution.update(review)
            if element_entry or isinstance(spec, CodeSpec) and spec.elements:
                execution["element_write"] = True
            if track and isinstance(spec, CodeSpec) and spec.run_once and not spec.expect:
                execution.update(expect_missing=True, counts_measured=None)
            set_stage("verify")
            mismatch = execution.get("error") == "expect_mismatch"
            failed_check = audit.track_failures and (mismatch or execution.get("error") == "expect_unverified")
            if (execution.get("success") or mismatch or failed_check or marks and spent) and state is not UNSUPPORTED:
                after = await document_state(client, self.ports.writes)
                if after is None and batch and batch["index"] < batch["of"]:
                    after = await document_state(client, self.ports.writes)
                if after is UNSUPPORTED:
                    after = None
                self.ports.writes.after_write(after)
                deferred = review.get("monitor") == "after"
                check_offsets = not unchecked and execution_ok(execution) and (isinstance(spec, CodeSpec) or spec.published)
                if check_offsets:
                    if placements is None:
                        placements = placement_offsets.Placements()
                    placements.include(spec, pack)
                if marks and after and after.same_project(state):
                    marks.classify(execution, set(), set(), set(), {})
                    if execution.get("element_write"):
                        execution["additions"] = {}
                    if deferred:
                        execution.setdefault("changes", dict(added=0, modified=0, deleted=0))
                if ((deferred or check_offsets or marks) and after and state and after.same_document(state)
                        and after.change_seq > state.change_seq):
                    try:
                        journal = await document_changes(client, state.change_seq, after, self.ports.writes)
                        if journal and journal.same_project(after):
                            ids = placement_offsets.newest([change.added for change in journal.changes])
                            audit = replace(audit, created_ids=tuple(ids[:20]), added=tuple(ids))
                        if deferred and journal and journal.complete and journal.same_project(after) and not any(
                                change.truncated for change in journal.changes):
                            execution["created_ids"] = sorted({i for change in journal.changes for i in change.added})
                            # Bridge 0.15.1 supplies real write counts via the journal.
                            if "changes" not in execution:
                                execution["changes"] = {
                                    kind: sum(len(getattr(change, kind)) for change in journal.changes)
                                    for kind in ("added", "modified", "deleted")}
                        if marks and journal and journal.same_project(after):
                            placements = placements or placement_offsets.Placements()
                            await placements.observe(revit, marks, journal, execution, batch=batch, offsets=check_offsets)
                        elif check_offsets and journal and journal.same_project(after):
                            placements.additions(journal)
                            if not batch and (lines := await placements.check(revit)):
                                execution["notices"] = lines
                    except Exception:
                        pass  # The receipt still carries the IDs returned by the write.
            elif failed_check:
                audit = replace(audit, fingerprint=await failure_fingerprint(client, spec.snapshot_document_id))
            if mismatch and not execution.get("rolled_back"):
                execution["changed_instead"] = await changed_instead(
                    client, self.ports.writes, state, after, execution["checks"])
            if execution.get("expect_missing"):
                classes = execution.get("classes", {})
                execution.update(nothing_removed=classes.get("removed") == 0, nothing_moved=classes.get("moved") == 0)
        return execution, read_version, state, after

    async def execute_batch(self, session, expected, confirmed_by, eligibility, on_write_start, on_spent, stop,
                            audit=RunAudit()):
        with self._turn(session), self.ports.writes.executing():
            pending = self.pending(session)
            if not pending or pending.get("kind") != "batch":
                raise ApiError(422, "not_ready", "There is no ready batch card.")
            batch = BatchSpec.model_validate(pending)
            if batch.spec_hash() != expected:
                raise ApiError(409, "card_changed", "A different batch card is pending.")
            # The approval is spent on this sequence. A partial batch cannot be replayed.
            session.ready_card = None
            session.next_turn()
            results = []
            failed = False
            previous_after = None
            placements = placement_offsets.Placements()
            for index, entry in enumerate(batch.entries, 1):
                name = entry.spec.action.tool
                row = {"index": index, "tool": name, "params": entry.params, "status": "not_run"}
                results.append(row)
                if failed or stop.is_set():
                    continue
                mark = {"card_id": expected, "index": index, "of": len(batch.entries)}
                try:
                    check_writer(name, entry.params, entry.derived, eligibility)
                    given = entry.spec.model_dump(mode="json")
                    spec, pack = _validate_card(session, given, entry.pack_hash)
                    receipt, version, _, previous_after = await self._execute(
                        session, spec, pack, self.ports.revit.scope, confirmed_by, on_write_start,
                        batch=mark, on_spent=on_spent, previous_after=previous_after, audit=audit, placements=placements)
                    session.confirmed_spec = given
                    remember_execution(session, receipt, version, spec=given)
                except ApiError as exc:
                    receipt = exc.payload.copy()
                    if isinstance(exc, ProjectCheckError):
                        row["project_check"] = True
                except (ValueError, OSError) as exc:
                    receipt = {"error": "execution_failed", "message": str(exc)}
                except Exception as exc:
                    receipt = {"error": "execution_failed", "message": type(exc).__name__}
                failed = not execution_ok(receipt)
                if failed and not receipt.get("evidence_id"):
                    receipt.update(audit.review_fields(mark))
                    # Some refusals occur before the bridge can append its receipt.
                    revit = self.ports.revit
                    record = dict(host=revit.host, scope=revit.scope, channel=revit.channel, action="run_tool",
                                  tool=name, params=entry.params, confirmed_by=confirmed_by, success=False,
                                  **audit.review_fields(mark),
                                  error=receipt.get("error"), warnings=[], preconditions_failed=[], duration_ms=0)
                    try:
                        receipt["evidence_id"] = await asyncio.to_thread(append_batch_record, revit.ledger, record,
                                                                         mark, audit.notes)
                    except OSError:
                        receipt.setdefault("warnings", []).append("Evidence could not be recorded.")
                row.update(status="failed" if failed else "done")
                row["error" if failed else "execution"] = receipt
            return results, await placements.check(self.ports.revit)

    async def decline(self, session: Session, *, form=False) -> None:
        """Dismiss the displayed proposal without issuing a token or starting a report."""
        if not session.bridge_turn.acquire(blocking=False):
            raise turn_in_progress()
        try:
            if form:
                session.pending_form = None
            else:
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
