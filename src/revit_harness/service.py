"""Transport-free conversation, approval and structured-call service."""
import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from contextvars import ContextVar
from copy import copy, deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Literal
from weakref import WeakValueDictionary

from anyio import CancelScope
from revit_bridge.validators.base import extract_ids

from revit_harness import auto, helpers, template_review, write_batch, written_code
from revit_harness.call_timing import activity, entry_timing, phase, timed
from revit_harness.write_batch import BatchSpec, execution_ok
from revit_harness.batch_results import batch_data, batch_response, json_preview
from revit_harness.cards import (
    CODE_CARD_CHARS, CODE_CARD_LINES, CODE_LINE_CHARS, OpenViewSpec, bound_card, line_json, one_line, single_card,
    unattended_code,
)
from revit_harness.driver import message_language, form_reply, outcome
from revit_harness.engine import Harness, RunAudit
from revit_harness.entry import Entry
from revit_harness.errors import ApiError, turn_in_progress
from revit_harness.code_checks import change_counts
from revit_harness.events import Event
from revit_harness.lean import planner_exclusions
from revit_harness.lean_spec import (
    check_batch_entry, load_pack, require_stated_write, stored_spec, targets_current_selection,
)
from revit_harness.profiles import HarnessProfile
from revit_harness.read_client import BridgeWait, current_wait
from revit_harness.trace import Redactor
from revit_harness.snapshots import batch_snapshots


CANCEL_RETRY_SECONDS = 0.05
PROBE_RESULT_CHARS = 20_000
PROBE_ADVICE = "Use harness_code with probe: true to read exact Revit API facts before writing a change."
CALL_IDENTITY = "designer:mcp-call"
CHAT_IDENTITY = "designer:mcp-chat"              # a once-only approval relayed by the calling agent
DIALOG_IDENTITY = "agent:mcp-dialog"
AUTONOMY_IDENTITY = "agent:mcp-autonomy"
GRANT_IDENTITY = "designer:mcp-grant"            # a model card run under the designer's standing grant, unprompted
CALL_GRANT_IDENTITY = "designer:mcp-call-grant"  # a structured call run under the grant for every change
PROJECT_GRANT_IDENTITY = "designer:mcp-project-grant"
CALL_PROJECT_GRANT_IDENTITY = "designer:mcp-call-project-grant"
AGENT_REVIEW_IDENTITY = "agent:mcp-review"       # a careful change the calling agent reviewed under that grant
MONITOR_REVIEW_IDENTITY = "monitor:mcp-review"
logger = logging.getLogger(__name__)


def refused_read(receipt):
    # run_pack strips the exception's REFUSED: marker and sets refused on a recognized refusal.
    return receipt.get("success") is False and (receipt.get("refused") is True
                                               or str(receipt.get("error")).startswith("REFUSED:"))

# Standing refusals for one proposal. Capability failures belong to the client
# that tried to display it; another client can still ask the designer.
BLOCK_REASONS = {
    "approvals_off": "this server does not run writes",
    "lean_needs_person": "this change needs a person",
    "client_cannot_ask": "this client cannot show an approval form",
    "client_did_not_show": ("this client answered the approval form itself without showing it, so nothing was "
                            "written; the owner can set REVIT_HARNESS_WINDOW=1 for this server to approve in the "
                            "harness's own window"),
    "auto_budget": "the remaining execution budget cannot cover this change",
    "prompt_too_long": "the complete approval prompt does not fit in the harness window",
    "code_too_long": (f"ask mode requires code within {CODE_CARD_LINES} lines, {CODE_CARD_CHARS} characters "
                      f"and {CODE_LINE_CHARS} characters per line"),
    "prompt_unsafe": "the server cannot safely display every field of this card",
    "invalid_args": "the complete card or approval prompt exceeds the display limit",
    "invalid_spec": "the server cannot validate this card for execution",
    "invalid_tool_name": "the card does not name a valid installed tool",
    "unknown_tool": "the approved tool is no longer installed",
    "declined": "the designer declined this card",
    "declined_while_queued": "the card was declined while waiting for its write turn",
}


@dataclass(frozen=True)
class Approved:
    """A prompt's acceptance that names, for the ledger, how this one approval was given.
    The name must be one the owner's ``Approvals.identities`` lists."""
    confirmed_by: str
    fresh_autonomy: bool = False  # Like the first chat approval, this card precedes the renewed budget.
    monitor_notes: tuple[str, ...] = ()
    review_skip: template_review.Skipped | None = None
    monitor_fields: dict | None = None


@dataclass(frozen=True)
class Approvals:
    """Owner configuration. A prompt returns None or ``Approved`` on acceptance, or a refusal code."""
    mode: Literal["none", "person", "unattended"] = "none"
    confirmed_by: str | None = "designer"
    call_confirmed_by: str | None = None
    person_present: bool = True
    prompt: Callable[..., Awaitable[str | None]] | None = None
    prompt_available: Callable[[], bool] | None = None
    budget: int | Literal["policy"] | None = "policy"
    identities: frozenset[str] = frozenset()  # ledger names a prompt may return in ``Approved``

    def __post_init__(self):
        if self.mode not in ("none", "person", "unattended"):
            raise ValueError("Unknown approval mode.")
        if self.mode != "person" and self.confirmed_by is not None:
            if self.mode == "unattended" and self.call_confirmed_by is None:
                object.__setattr__(self, "call_confirmed_by", self.confirmed_by)
            object.__setattr__(self, "confirmed_by", None)

    @classmethod
    def cli(cls, mode, terminal):
        if mode in ("yes", "auto"):
            return cls("unattended", None, budget=None)
        person = "designer:cli" if terminal and mode != "never" else None
        return cls("none" if mode == "never" else "person", person, "designer:cli-call", terminal)

    @classmethod
    def mcp(cls, mode, prompt, available, budget):
        policy = {"ask": "person", "client": "person", "never": "none", "auto": "unattended"}[mode]
        suffix = "-" + mode if mode in ("auto", "client") else ""
        if mode == "auto" and budget is None:
            budget = "policy"
        return cls(policy, "designer:mcp" if mode == "ask" else None, CALL_IDENTITY + suffix,
                   mode == "ask", prompt if mode == "ask" else None, available if mode == "ask" else None, budget,
                   frozenset({GRANT_IDENTITY, CALL_GRANT_IDENTITY, PROJECT_GRANT_IDENTITY, CALL_PROJECT_GRANT_IDENTITY,
                              AGENT_REVIEW_IDENTITY, MONITOR_REVIEW_IDENTITY, AUTONOMY_IDENTITY,
                              CHAT_IDENTITY, DIALOG_IDENTITY}) if mode == "ask" else frozenset())

    @classmethod
    def bench(cls, unattended):
        return cls("unattended" if unattended else "none", None, budget=None)

    @classmethod
    def app(cls, mode, name):
        label = re.sub(r"[^a-z0-9_-]", "-", name.lower())[:32] or "client"
        return cls(mode, "designer:app:" + label if mode == "person" else None)


@dataclass
class AutonomyRetry:
    connection: object
    text_hash: str
    mode: object
    fresh: bool
    remaining: int = 2


@dataclass
class MonitorQuestion:
    connection: object
    instance: object
    card_id: str
    text_hash: str
    sent: float
    question: str
    probes: tuple[dict, ...]
    why: str
    scope: str
    project: object
    mode: object
    fresh: dict | None
    reply: dict
    answer: str | None = None


@dataclass
class Proposal:
    card: dict
    language: str | None
    structured: bool
    blocked: str | None = None
    blocked_connection: object | None = None
    failed_prompt_connection: object | None = None
    caller_code: bool = False
    declined: bool = False
    reviewing: bool = False
    host_block_mode: bool | None = None
    monitor_rejection: str | None = None
    monitor_unavailable: str | None = None
    monitor_undecided: str | None = None  # the open question that keeps a high-risk card from running
    monitor_question: MonitorQuestion | None = None
    autonomy_blocked: bool = False  # Withhold grants and agent review, even on another connection.
    autonomy_retry: AutonomyRetry | None = None
    # Keep the original completion objects even after their results age off the board.
    dependencies: tuple = ()
    repair_plan: tuple | None = None
    # A reissued identical spec has the same card ID but needs a new decision.
    instance: object = field(default_factory=object, init=False, repr=False, compare=False)


@dataclass(frozen=True)
class PendingDecision:
    kind: str
    ident: str
    task: str = ""
    reason: str | None = None
    planner_card: bool = False


@dataclass
class ActiveTurn:
    worker: asyncio.Task
    executing_write: bool = False
    interrupted: bool = False
    stop_batch: asyncio.Event | None = None

    def emitted(self, event):
        if event.name == "execution":
            self.executing_write = False

    def cancel(self):
        if self.worker.done():
            return False
        if self.executing_write:
            if self.stop_batch:
                self.stop_batch.set()
                return True
            return False
        if not self.interrupted:
            self.interrupted = True
            self._retry_cancel()
        return True

    def _retry_cancel(self):
        if not self.worker.done():
            # A concurrent I/O completion can consume the first cancel on Python 3.11.
            self.worker.cancel()
            self.worker.get_loop().call_later(CANCEL_RETRY_SECONDS, self._retry_cancel)

    async def join_on_close(self):
        # Keep the caller's ports alive through the write, even on another Ctrl-C
        # or inside an already cancelled MCP request scope.
        joined = asyncio.gather(self.worker, return_exceptions=True)
        cancelled = None
        with CancelScope(shield=True):
            while not joined.done():
                try:
                    await asyncio.shield(joined)
                except asyncio.CancelledError as exc:
                    cancelled = exc
        if cancelled is not None:
            raise cancelled


@dataclass
class Thread:
    harness: Harness
    profile: HarnessProfile
    language: str | None
    proposal: Proposal | None = None
    active: ActiveTurn | None = None
    connection: object | None = None

    def mark_write_started(self):
        if self.active.interrupted:
            raise asyncio.CancelledError
        self.active.executing_write = True

    def cancel(self):
        return self.active is not None and self.active.cancel()


@dataclass(eq=False)
class Connection:
    mode_generation: int = 0
    grant_budget: auto.ExecutionBudget | None = None
    unverified_writes: list = field(default_factory=list)

    def unverified(self, tool, error):
        self.unverified_writes.append(dict(tool=tool, time=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                           error=one_line(error, 300)))


class Service:
    def __init__(self, harness, approvals=Approvals(), *, run_label=None, on_decision=None,
                 batch_eligibility=None, max_batch_writes=write_batch.LEGACY_MAX_WRITES, grant_limit=None,
                 delegate=False, on_run=None, track_failures=False, compact_writes=False):
        if isinstance(approvals, str):
            approvals = Approvals(approvals)
        self.on_decision = on_decision
        self.on_run = on_run
        self.track_failures = track_failures
        self.compact_writes = compact_writes
        self.harness = harness
        self.approvals = approvals
        self.delegate = delegate
        self.run_label = run_label
        self.threads = WeakValueDictionary()
        self.connection = ContextVar("service_connection", default=None)
        self.policy = None
        self.budget = None
        self.batch_eligibility = batch_eligibility
        self.max_batch_writes = max_batch_writes
        self._grant_budget = auto.ExecutionBudget(grant_limit) if grant_limit is not None else None
        self._primary_connection = None
        self.unattended = approvals.mode == "unattended" or harness.options.unattended
        if approvals.mode == "unattended":
            self.policy = auto.Policy.from_env(store=harness.ports.revit.store)
            if approvals.budget is not None:
                limit = self.policy.max_steps if approvals.budget == "policy" else approvals.budget
                self.budget = auto.ExecutionBudget(limit)

    @property
    def grant_budget(self):
        # The single-client host can inspect/configure its budget outside a request.
        # Additional connections never spend or renew that budget, including in batch producers.
        connection = self.connection.get()
        if connection is None or self._grant_budget is None:
            return self._grant_budget
        if self._primary_connection is None:
            self._primary_connection = connection
            connection.grant_budget = self._grant_budget
        if connection.grant_budget is None:
            connection.grant_budget = auto.ExecutionBudget(self._grant_budget.limit)
        return connection.grant_budget

    async def _stream(self, thread_id, operation, *args):
        """Bind ports in the producer. Yield JSON data with backpressure and join on close."""
        thread, session = self._thread(thread_id)
        if call := activity.get():
            call.session_id = thread_id
        queue = asyncio.Queue()
        closing = False
        pending_ack = None
        stages = []
        wait = current_wait.get() or BridgeWait(thread.harness.ports.known_secrets)

        async def emit(event):
            nonlocal pending_ack
            active.emitted(event)
            if closing:
                return
            pending_ack = asyncio.get_running_loop().create_future()
            queue.put_nowait((event, pending_ack))
            await pending_ack

        async def produce():
            try:
                with wait.bound():
                    async with thread.harness.bound():
                        return await operation(thread, session, emit, *args)
            except ApiError as exc:
                error = exc
            except KeyboardInterrupt as exc:
                # asyncio otherwise lets a child task's KeyboardInterrupt escape the event loop.
                return exc
            except Exception as exc:
                # Port exceptions can include request data. Keep the stack and type only.
                safe_error = Exception(type(exc).__name__)
                logger.exception("Unexpected turn failure", exc_info=(Exception, safe_error, exc.__traceback__))
                error = ApiError(500, "turn_error", "The turn failed unexpectedly.")
            code = error.payload["error"]
            result = {"session_id": thread_id, "state": "error", "text": str(error), "status": error.status,
                      "code": code, "errors": [error.payload]}
            if self.policy and code in ("excluded_tool", "selection_target"):
                result["refusal"] = code
            return result

        worker = asyncio.create_task(produce())
        active = thread.active = ActiveTurn(worker)
        session.service_turn = True

        def finished(_):
            if thread.active is active:
                thread.active = None
                session.service_turn = False
            queue.put_nowait(None)

        worker.add_done_callback(finished)
        try:
            while (item := await queue.get()) is not None:
                event, consumed = item
                if event.name == "stage":
                    if event.data["status"] == "start":
                        stages.append((event.data["role"], event.data["model"]))
                    else:
                        stages.pop()
                yield {"thread_id": thread_id, "event": event.name, "data": deepcopy(event.data)}
                if not consumed.done():
                    consumed.set_result(None)
            result, = await asyncio.gather(worker, return_exceptions=True)
            # Pair any remaining starts outside the worker, beyond the reach of cancellation retries.
            if active.interrupted or isinstance(result, (asyncio.CancelledError, KeyboardInterrupt)):
                for role, model in reversed(stages):
                    yield {"thread_id": thread_id, "event": "stage",
                           "data": {"role": role, "model": model, "status": "end"}}
            if active.interrupted or isinstance(result, asyncio.CancelledError):
                result = {"session_id": thread_id, "state": "error", "code": "turn_interrupted",
                          "text": "Turn interrupted."}
            elif isinstance(result, BaseException):
                raise result
        finally:
            closing = True
            if not worker.done():
                active.cancel()
                if pending_ack is not None and not pending_ack.done():
                    pending_ack.set_result(None)
                await active.join_on_close()
            if thread.active is active and worker.done():
                thread.active = None
                session.service_turn = False
        if refusal := result.get("refusal"):
            result["code"] = refusal
        elif (receipt := result.get("execution")) and receipt.get("error") in ("expect_mismatch", "expect_unverified"):
            result.update(state="error", code=receipt["error"])
        elif "execution" in result and not execution_ok(result["execution"]):
            result.setdefault("code", "execution_failed")
        yield {"thread_id": thread_id, "event": "turn_completed", "data": deepcopy(wait.attach(result))}

    def _peek_session(self, thread_id):
        if isinstance(thread_id, str) and thread_id in self.threads:
            return self.harness.find_session(thread_id, touch=False)

    def has_thread(self, thread_id: str) -> bool:
        return self._peek_session(thread_id) is not None

    def pending_proposal(self, thread_id):
        thread = self.threads.get(thread_id)
        return thread.proposal if thread else None

    def proposal_instance(self, thread_id):
        proposal = self.pending_proposal(thread_id)
        return proposal.instance if proposal else None

    def review_context(self, thread_id):
        """The current proposal owns review state, even across connections and ticket invalidations."""
        return self.threads[thread_id].proposal, self._peek_session(thread_id)

    def clear_reviews(self, connection):
        """Discard only the review continuations belonging to this connection."""
        for thread in self.threads.values():
            if proposal := thread.proposal:
                if proposal.monitor_question and proposal.monitor_question.connection is connection:
                    proposal.monitor_question = None
                if proposal.autonomy_retry and proposal.autonomy_retry.connection is connection:
                    proposal.autonomy_retry = None

    def invalidate_proposal_tickets(self, thread_id):
        """Keep the card ready, but invalidate any ticket already taken by a waiting call."""
        thread = self.threads.get(thread_id)
        if thread and thread.proposal:
            thread.proposal.instance = object()

    def pending_decision(self, thread_id: str | None) -> PendingDecision | None:
        """Peek at the live question or ready card, even while the thread is busy."""
        session = self._peek_session(thread_id)
        if session is None:
            return None
        card = session.ready_card
        proposal = self.threads[thread_id].proposal
        if proposal and card is not None and card[0] == self.harness.ports.revit.scope:
            spec = card[1]
            reason = self._reason(self.threads[thread_id], session)
            return PendingDecision("card", proposal.card["card_id"], spec.get("task") or "", reason,
                                   not proposal.structured and not proposal.caller_code)
        if session.pending_form is not None:
            return PendingDecision("form", session.pending_form["ask_id"])

    def other_pending_cards(self, thread_id, connection):
        for sid, thread in self.threads.items():
            if sid != thread_id and thread.connection is connection:
                pending = self.pending_decision(sid)
                if pending and pending.kind == "card":
                    yield sid, pending

    def card_in_progress(self, connection):
        return (any(t.connection is connection and t.active and (t.active.executing_write or t.active.stop_batch)
                    for t in self.threads.values()) or any(self.other_pending_cards(None, connection)))

    def awaiting_designer(self, thread_id: str) -> bool:
        """Whether this live thread has a ready card or an open form, without touching its LRU."""
        session = self._peek_session(thread_id)
        if session is None:
            return False
        card = session.ready_card
        return session.pending_form is not None or (card is not None and card[0] == self.harness.ports.revit.scope)

    def any_awaiting_designer(self) -> bool:
        return any(self.awaiting_designer(thread_id) for thread_id in self.threads)

    def _thread(self, thread_id, *, allow_busy=False):
        session = self.harness.find_session(thread_id)
        thread = self.threads.get(thread_id)
        if session is None or thread is None:
            raise ApiError(404, "unknown_session", "This session expired or belongs to another server process.")
        if not allow_busy and (thread.active is not None or session.bridge_turn.locked()):
            raise turn_in_progress()
        return thread, session

    def _profile(self, name):
        if name is None or name == self.harness.profile.name:
            return self.harness.profile
        try:
            return self.harness.registry.profile(name)
        except KeyError:
            raise ApiError(422, "unknown_profile", "Unknown harness profile.") from None

    async def thread_start(self, profile=None, language=None, entry=None):
        profile = self._profile(profile)
        h = self.harness
        if entry is not None:
            entries = {"neutral": Entry.neutral, "terminal": Entry.terminal, "mcp": Entry.mcp}
            if entry not in entries:
                raise ApiError(422, "invalid_args", "Unknown thread entry.")
            h = copy(h)  # Share ports and session store, isolate entry instructions.
            # Who writes code when no tool fits is the host's setting, not the thread's.
            h.options = replace(h.options, entry=replace(entries[entry](), planner_code=h.options.entry.planner_code))
        session = h.session()
        sid = session.session_id
        # Lifetime follows the engine's bounded session store, including expiry and eviction.
        session.service_thread = Thread(h, profile, language or h.language, connection=self.connection.get())
        self.threads[sid] = session.service_thread
        return {"thread_id": sid}

    def excluded_tools(self):
        """Tools the owner keeps out of any execution without a prompt (case-folded names)."""
        policy = self.policy or auto.Policy.from_env(store=self.harness.ports.revit.store)
        return policy.excluded

    def configure_thread(self, thread_id, profile, language=None):
        thread, _ = self._thread(thread_id)
        thread.profile = self._profile(profile)
        thread.language = language or self.harness.language

    def cancel_turn(self, thread_id):
        thread, _ = self._thread(thread_id, allow_busy=True)
        return thread.cancel()

    def cancel_all_turns(self):
        for thread in self.threads.values():
            thread.cancel()

    async def turn_interrupt(self, thread_id):
        return {"interrupted": self.cancel_turn(thread_id)}

    def _approval_block(self, session):
        if self.approvals.mode == "none":
            return "approvals_off"
        if (self.unattended or not self.approvals.person_present) and session.needs_card_review():
            return "lean_needs_person"

    def _reason(self, thread, session):
        p = thread.proposal
        if blocked := self._approval_block(session):
            return blocked
        count = len(p.card["spec"]["entries"]) if p and p.card["spec"].get("kind") == "batch" else 1
        if reason := self._budget_limit(count):
            return reason
        if not p or p.card["spec"] != thread.harness.pending(session) or thread.harness.pending_form(session):
            return "not_ready"
        # Capacity was just rechecked. An overlapping run may have returned its reservation.
        if self.delegate and p.blocked and (
                p.blocked_connection is None or p.blocked_connection is self.connection.get()):
            return p.blocked
        if self.approvals.prompt_available and not self.approvals.prompt_available():
            return "client_cannot_ask"
        return None

    def _checked_card(self, card, confirm):
        bound_card(card)
        if keys := self.harness.ports.known_secrets():
            # Replacing even a short key with "[redacted]" can enlarge the wire card.
            bound_card(card, clean=Redactor(*keys).clean)
        return {**card, "confirm": confirm}

    def _snapshot(self, thread, session, events=()):
        if p := thread.proposal:
            reason = self._reason(thread, session)
            confirm = {"allowed": not reason}
            if reason:
                confirm["reason"] = reason
            card = p.card
            if card["spec"].get("kind") == "batch":
                card = BatchSpec.model_validate(card["spec"]).card()
            events = (*events, Event("spec", self._checked_card(card, confirm)))
        return outcome(thread.harness, session, events, redactor=None)

    def _publish(self, thread, session, proposal, events=()):
        if (call := activity.get()) and call.progress and call.progress.repair_plan:
            proposal.repair_plan = self.connection.get(), call.progress.repair_plan
        thread.proposal = proposal
        try:
            return self._snapshot(thread, session, events)
        except ApiError:
            # The completed card could not be issued.
            thread.proposal = session.ready_card = session.spec = None
            session.model_card = False
            raise

    async def thread_status(self, thread_id, *, allow_busy=False):
        return deepcopy(self._snapshot(*self._thread(thread_id, allow_busy=allow_busy)))

    def has_pending_card(self, thread_id):
        thread, session = self._thread(thread_id)
        return thread.harness.pending(session) is not None

    def turn_count(self, thread_id):
        return self._thread(thread_id)[1].turns

    @staticmethod
    def _with_context(session, card, context):
        """Bind the account to the full spec only. Execution projections stay unchanged."""
        given = {**card["spec"], "context": context}
        if given.get("kind") == "batch":
            batch = BatchSpec.model_validate(given)
            bound_card(batch.card())
            card = {"spec": given, "card_id": batch.spec_hash()}
        else:
            card = single_card(stored_spec(given), card)
        session.spec = card["spec"]
        if session.ready_card:
            session.ready_card = (session.ready_card[0], deepcopy(session.spec))
        return card

    async def _drive(self, thread, session, emit, stream, *, structured=False, context=None, mode_generation=None):
        events = []
        previous = thread.proposal
        previous_card = session.ready_card
        thread.proposal = None
        try:
            async with aclosing(stream):
                async for event in stream:
                    if context and event.name == "spec":
                        try:
                            event = Event("spec", self._with_context(session, event.data, context))
                        except ApiError:
                            session.ready_card = session.spec = None
                            session.model_card = False
                            raise
                    events.append(event)
                    await emit(event)
        finally:
            if previous and previous_card is not None and session.ready_card is previous_card:
                thread.proposal = previous
        latest = {event.name: event.data for event in events}
        if "spec" in latest and "error" not in latest:
            if mode_generation is not None and self.connection.get().mode_generation != mode_generation:
                session.ready_card = session.spec = None
                session.model_card = False
                raise ApiError(409, "card_changed", "The mode changed during planning. Start a fresh request.")
            result = self._publish(thread, session, Proposal(latest["spec"], session.language, structured), events)
        else:
            result = self._snapshot(thread, session, events)
        if "spec" in latest and self.unattended and not structured:
            result["refusal"] = "lean_needs_person"
        return result

    async def _message(self, thread, session, emit, text, answers, context=..., profile=None, language=None):
        if not isinstance(text, str) or not text.strip():
            raise ApiError(422, "invalid_message", "Supply a designer message.")
        requested = profile is not None
        profile = self._profile(profile) if requested else thread.profile
        language = (language or thread.harness.language) if requested else thread.language
        before = session.turns
        connection = self.connection.get()
        generation = connection.mode_generation if connection is not None else None
        stream = thread.harness.message(session, text, answers=answers, context=context,
                                         profile=profile, unattended=self.unattended or unattended_code.get(),
                                         language=message_language(text, session.language if answers is not None else language),
                                         run_label=self.run_label)
        exclusions = planner_exclusions.set(self.excluded_tools()) if unattended_code.get() else None
        try:
            return await self._drive(thread, session, emit, stream, mode_generation=generation)
        finally:
            if exclusions is not None:
                planner_exclusions.reset(exclusions)
            # The planner starts a numbered turn only after its profile's model resolves.
            if requested and session.turns != before:
                thread.profile, thread.language = profile, language

    async def turn_start(self, thread_id, text, answers=None, context=..., *, profile=None, language=None):
        async with aclosing(self._stream(thread_id, self._message, text, answers, context, profile, language)) as frames:
            async for frame in frames:
                yield frame

    async def turn_answer(self, thread_id, replies, ask_id=None):
        async with aclosing(self._stream(thread_id, self._answer, replies, ask_id)) as frames:
            async for frame in frames:
                yield frame

    async def _answer(self, thread, session, emit, replies, ask_id=None):
        form = thread.harness.pending_form(session)
        if not form:
            raise ApiError(422, "no_open_form", "There is no open question form in this session.")
        if ask_id is not None and form["ask_id"] != ask_id:
            # The reply was given to an earlier form; it must not answer this one.
            raise ApiError(409, "form_changed", "The open question form has changed. Answer the current form.")
        text, answers = form_reply(form, replies, session.language)
        return await self._message(thread, session, emit, text, answers)

    async def fixture_report(self, thread_id, receipt):
        async with aclosing(self._stream(thread_id, self._report, receipt)) as frames:
            async for frame in frames:
                yield frame

    async def _report(self, thread, session, emit, receipt):
        stream = thread.harness.report(session, receipt)
        return await self._drive(thread, session, emit, stream)

    async def approval_respond(self, thread_id, decision, expected=None, *, context=None):
        async with aclosing(self._stream(thread_id, self._respond, decision, expected, context)) as frames:
            async for frame in frames:
                yield frame

    async def _respond(self, thread, session, emit, decision, expected, context=None):
        if decision not in ("approve", "decline"):
            raise ApiError(422, "invalid_args", "Expected approve or decline.")
        if expected is not None:
            pending = thread.harness.pending(session)
            if not pending or not thread.proposal:
                raise ApiError(422, "not_ready", "There is no ready card.")
            if expected != thread.proposal.card["card_id"] or pending != thread.proposal.card["spec"]:
                return self._refused(thread, session, "card_changed")
        if decision == "decline":
            return await self._dismiss(thread, session)
        if self.approvals.mode == "none":
            return self._refused(thread, session, "approvals_off")
        p = thread.proposal
        if context and p and context != p.card["spec"].get("context"):
            if not expected or p.monitor_question or p.autonomy_retry:
                raise ApiError(422, "invalid_args", "Bind context with the card ID before the monitor question or retry.")
            p.card = self._with_context(session, p.card, context)
            p.instance = object()  # Prior tickets and reviews cannot be applied to the new ID.
            return self._snapshot(thread, session)
        return await self._approve(thread, session, emit)

    async def dismiss(self, thread_id, *, allow_form=False):
        """Dismiss the pending card. A delegate may also close its open question."""
        proposal = self.pending_proposal(thread_id)
        return await self._dismiss(*self._thread(thread_id, allow_busy=bool(proposal and proposal.reviewing)),
                                   allow_form=allow_form)

    async def _dismiss(self, thread, session, *, allow_form=False):
        if not thread.harness.pending(session):
            if allow_form and session.pending_form is not None:
                await thread.harness.decline(session, form=True)
                return self._snapshot(thread, session) | {"text": "Form declined."}
            message = "There is no ready card or open question form." if allow_form else "There is no ready card."
            raise ApiError(422, "invalid_spec", message)
        if self.on_decision:
            self.on_decision("decline", None)
        await thread.harness.decline(session)
        if thread.proposal:
            thread.proposal.declined = True
        thread.proposal = None
        return self._snapshot(thread, session) | {"text": "Card declined."}

    def _refused(self, thread, session, reason):
        if self.delegate and reason == "client_prompt_failed":
            proposal = thread.proposal
            connection = self.connection.get()
            if proposal.failed_prompt_connection is connection:
                reason = "client_cannot_ask"
            else:
                proposal.failed_prompt_connection = connection
        self._remember_block(thread.proposal, reason)
        result = self._snapshot(thread, session)
        decision = {"allowed": False, "reason": reason}
        if "card" in result:
            result["card"]["confirm"] = decision
        return result | {"refusal": reason, "confirm": decision}

    async def _approve(self, thread, session, emit):
        proposal = thread.proposal
        try:
            return await self._confirm_proposal(thread, session, emit)
        except ApiError as exc:
            self._remember_block(proposal, exc.payload["error"])
            raise

    def _remember_block(self, proposal, reason):
        if self.delegate and proposal and reason in BLOCK_REASONS and reason != "auto_budget":
            proposal.blocked = reason
            client_specific = reason in ("client_cannot_ask", "client_did_not_show", "prompt_too_long")
            proposal.blocked_connection = self.connection.get() if client_specific else None

    async def _confirm_proposal(self, thread, session, emit):
        h, p = thread.harness, thread.proposal
        if not p:
            raise ApiError(422, "not_ready", "There is no ready card.")
        reason = self._reason(thread, session)
        batch = BatchSpec.model_validate(p.card["spec"]) if p.card["spec"].get("kind") == "batch" else None
        if not reason:
            card = batch.card() if batch else p.card
            self._checked_card(card, {"allowed": True})
        if not reason and self.approvals.prompt:
            spec = batch or stored_spec(p.card["spec"])
            pack = None if batch or isinstance(spec, OpenViewSpec) else h.ports.revit.pack_for(spec)
            reason = await self.approvals.prompt(spec, pack, p.structured)
            if self.delegate and batch and reason == "card_changed":
                thread.proposal = session.ready_card = session.spec = None
                session.model_card = False
                raise ApiError(409, "card_changed", "An approved batch tool is no longer eligible. Plan again.")
        who = self.approvals.confirmed_by
        approval = reason if isinstance(reason, Approved) else None
        named = approval.confirmed_by if approval else None
        if named is not None:
            reason = None
            if named not in self.approvals.identities:
                raise ApiError(500, "approval_misconfigured", "The prompt named an identity the owner did not list.")
        if named is not None:
            who = named
        elif p.structured:
            who = self.approvals.call_confirmed_by or who or "designer"
        elif not reason and (not who or not who.strip()):
            raise ApiError(500, "approval_misconfigured", "Model card approval requires a person label.")
        audit = RunAudit(self.on_run, approval.monitor_notes if approval else (), p.card["spec"].get("task"),
                         track_failures=self.track_failures, loops=self.compact_writes,
                         review_skip=approval.review_skip if approval else None,
                         monitor_fields=approval.monitor_fields if approval else None)
        if batch and not reason:
            fresh = who == AUTONOMY_IDENTITY and approval and approval.fresh_autonomy
            return await self._execute_batch(thread, session, batch, who, fresh_autonomy=fresh, audit=audit)
        if not reason and self.budget is not None and not self.budget.reserve():
            reason = self._budget_limit(1) or "auto_budget"  # a failed reservation always refuses
        if reason:
            return self._refused(thread, session, reason)

        if self.on_decision:
            self.on_decision("confirm", who)
        stream = h.confirm(session, confirmed_by=who, expected=p.card["card_id"], language=p.language, audit=audit,
                           unattended=self.unattended, on_write_start=thread.mark_write_started, run_label=self.run_label)
        try:
            return await self._drive(thread, session, emit, stream)
        finally:
            # An unspent card may still be pending or have been invalidated before the gate.
            if self.budget is not None:
                self.budget.settle(1, int(session.ready_card is None and session.spec is not None))

    def _budget_limit(self, count):
        if self.budget and not self.budget.covers(count):
            if self.delegate and self.budget.used - self.budget.reserved + count <= self.budget.limit:
                return "auto_budget_pending"
            return "auto_budget"

    async def write_batch(self, calls, task, *, validate_prompt=None, context=None):
        sid = (await self.thread_start(profile="lean"))["thread_id"]
        async with aclosing(self._stream(sid, self._write_batch, calls, task, validate_prompt, context)) as stream:
            async for frame in stream:
                yield frame

    @timed("prepare")
    async def _write_batch(self, thread, session, emit, calls, task, validate_prompt, context):
        if not self.batch_eligibility:
            raise ApiError(422, "invalid_args", "This host does not support write batches.")
        if not 1 <= len(calls) <= self.max_batch_writes:
            raise ApiError(422, "invalid_args", f"A batch card takes at most {self.max_batch_writes} writes.")

        def capacity():
            if reason := self._budget_limit(len(calls)):
                raise ApiError(422, reason, "The remaining run budget cannot cover every entry.")

        unattended = self.unattended or (not self.approvals.person_present and self.approvals.mode == "person")
        if unattended:
            for i, entry in enumerate(calls, 1):
                if entry.derived:
                    raise ApiError(422, "lean_needs_person",
                                   f"{i} ({entry.tool}): a write with agent-derived values requires review.")
        if self.policy:
            excluded = [f"{i} ({entry.tool})" for i, entry in enumerate(calls, 1)
                        if entry.tool.casefold() in self.policy.excluded]
            if excluded:
                raise ApiError(403, "excluded_tool", "Excluded from unattended execution: " + ", ".join(excluded))
        capacity()
        batch = await thread.harness.prepare_batch(session, calls, task, self.batch_eligibility, unattended)
        batch.context = context
        capacity()  # Other sessions can spend the budget during live choice resolution.
        given = batch.model_dump(mode="json")
        bound_card(batch.card())
        if validate_prompt:
            validate_prompt(batch)
        session.spec = given
        session.ready_card = (thread.harness.ports.revit.scope, deepcopy(given))
        return self._publish(thread, session, Proposal({"spec": given, "card_id": batch.spec_hash()}, session.language, True))

    async def _execute_batch(self, thread, session, batch, who, *, fresh_autonomy=False, audit=None):
        count = len(batch.entries)
        budget = self.budget
        builtin = who == AUTONOMY_IDENTITY and audit and isinstance(audit.review_skip, template_review.Builtin)
        if budget is None and who not in (CALL_IDENTITY, CHAT_IDENTITY) and not (fresh_autonomy or builtin):
            budget = self.grant_budget
        if budget and not budget.reserve(count):
            limit = (self._budget_limit(count) or "auto_budget") if budget is self.budget else "grant_budget"
            return self._refused(thread, session, limit)
        spent = 0

        def consumed():
            nonlocal spent
            spent += 1

        card_id = thread.proposal.card["card_id"]
        stop = thread.active.stop_batch = asyncio.Event()
        try:
            if self.on_decision:
                self.on_decision("confirm", who)
            rows, notices = await thread.harness.execute_batch(session, card_id, who, self.batch_eligibility,
                                                               thread.mark_write_started, consumed, stop, audit)
            if self.track_failures and spent and (connection := self.connection.get()):
                # Account once, including interruption or a guard failure between spent entries.
                incomplete = next((row for row in rows if row["status"] != "done"), None)
                if incomplete:
                    error = incomplete.get("error", {}).get("error") or "interrupted"
                    reason = f"Batch entry {incomplete['index']} of {count} failed or did not run. {error}"
                    clean = Redactor(*thread.harness.ports.known_secrets()).clean_text
                    connection.unverified(incomplete["tool"], clean(reason))
        finally:
            if budget:
                budget.settle(count, spent)
            if session.ready_card is None:
                thread.proposal = None
        revit = thread.harness.ports.revit
        redactor = Redactor(*thread.harness.ports.known_secrets())
        failure = next((r for r in rows if r["status"] == "failed"), None)
        failed = failure["index"] if failure else None
        project_check = bool(failure and failure.pop("project_check", False))
        rows = redactor.clean(batch_data(rows))
        completed = sum(r["status"] == "done" for r in rows)
        summary = {"text": f"Completed {completed} of {count} writes."}
        if notices:
            summary["notices"] = redactor.clean(notices)
        if spent and who == AUTONOMY_IDENTITY:
            summary["autonomous"] = True
        elif spent and budget is not None and budget is self.grant_budget:
            reviewed = {AGENT_REVIEW_IDENTITY: "agent_reviewed", MONITOR_REVIEW_IDENTITY: "monitor_reviewed"}
            summary[reviewed.get(who, "granted")] = True
        if self.compact_writes:
            if failed:
                summary["text"] += f" Failed: {failed}."
        else:
            for row in rows:
                receipt = row.get("execution") or row.get("error") or {}
                ids = extract_ids(receipt.get("result"))
                if ids:
                    label = "created" if row["tool"].startswith("create_") else "reported"
                    summary["text"] += f" Entry {row['index']} {label} element IDs {', '.join(map(str, ids[:50]))}."

        def entry_outcome(first, last, outcome):
            subject = f"Entry {first} was" if first == last else f"Entries {first}-{last} were"
            return f"{subject} {outcome}."

        if failed and spent == completed:
            # Every completed write spent a token. The refused entry did not.
            project_check = project_check or failure["error"].get("error") in ("document_changed", "snapshot_failed")
            kept = entry_outcome(1, completed, "kept") + " " if completed else ""
            remaining = entry_outcome(failed, count, "not run") + " " if failed < count else ""
            advice = ("Check the model, then send only the unrun entries as a new call." if project_check else
                      "Re-sending the same entry will be refused until the cause is resolved.")
            summary.update(state="partial", next=f"Entry {failed} did not run; see results[{failed - 1}].error "
                           f"(zero-based index). {kept}{remaining}{advice}")
        elif failed and failure["error"].get("error") in ("expect_mismatch", "expect_unverified"):
            if not self.compact_writes and (changes := failure["error"].get("changed_instead")):
                summary["text"] += " changed instead: " + ", ".join(changes)
            remaining = " " + entry_outcome(failed + 1, count, "not run") if failed < count else ""
            summary.update(state="partial", next=f"Entry {failed} ran. Inspect the category counts and the model "
                           f"before correcting the change. Do not repeat the write.{remaining}")
        elif failed:
            remaining = " " + entry_outcome(failed + 1, count, "not run") if failed < count else ""
            summary.update(state="partial", next=f"Inspect the failure at entry {failed} before retrying.{remaining} "
                           "Check the reported elements first. Completed writes were kept.")
        elif completed < count:
            remaining = entry_outcome(completed + 1, count, "not run")
            summary.update(state="partial", next=f"Interrupted. {remaining} Check the reported elements before continuing.")
        return await asyncio.to_thread(batch_response, session.session_id, rows, revit.ledger,
                                       summary=summary, compact_writes=self.compact_writes)

    async def read_batch(self, calls):
        sid = (await self.thread_start(profile="lean"))["thread_id"]
        async with aclosing(self._stream(sid, self._read_batch, calls)) as stream:
            async for frame in stream:
                yield frame

    async def _read_batch(self, thread, session, emit, calls):
        problems = []
        for i, entry in enumerate(calls, 1):
            try:
                with entry_timing(i):
                    check_batch_entry(entry.tool, entry.params, entry.derived)
                if self.unattended and entry.tool.casefold() in self.policy.excluded:
                    raise ValueError("excluded from unattended execution")
            except (ApiError, ValueError, OSError) as exc:
                problems.append(f"{i} ({entry.tool}): {exc}")
        if problems:
            raise ApiError(422, "invalid_args", "Invalid batch entries: " + "; ".join(problems))

        with batch_snapshots():
            return await self._batch_entries(thread, session, emit, calls)

    async def _batch_entries(self, thread, session, emit, calls):
        results = []
        revit = thread.harness.ports.revit
        redactor = Redactor(*thread.harness.ports.known_secrets())
        for index, entry in enumerate(calls, 1):
            try:
                stream = thread.harness.prepare_call(session, entry.tool, entry.params, derived=entry.derived, read_only=True)
                with entry_timing(index):
                    result = await self._drive(thread, session, emit, stream, structured=True)
                receipt = result["execution"]
            except ApiError as exc:
                receipt = exc.payload.copy()
            except Exception as exc:
                receipt = {"error": "read_failed", "message": type(exc).__name__}
            key = "execution" if execution_ok(receipt) else "error"
            if key == "error" and not receipt.get("evidence_id"):
                # A choice lookup or another preparation step failed before the bridge wrote a receipt.
                record = {"action": "run_tool", "tool": entry.tool, "params": entry.params, "success": False,
                          "host": revit.host, "scope": revit.scope, "channel": revit.channel, "error": receipt.get("error")}
                try:
                    with phase("ledger"):
                        receipt["evidence_id"] = await asyncio.to_thread(revit.ledger.append, redactor.clean(batch_data(record)))
                except OSError:
                    receipt.setdefault("warnings", []).append("Evidence could not be recorded.")
            results.append(redactor.clean(batch_data({"tool": entry.tool, "params": entry.params, key: receipt})))
        summary = {"next": PROBE_ADVICE} if any(refused_read(r.get("error", {})) for r in results) else None
        return await asyncio.to_thread(batch_response, session.session_id, results, revit.ledger, summary=summary)

    async def call(self, tool, params, task=None, dry_run=False, *, derived=(), read_only=False,
                   expect=None, require_expect=False, context=None):
        sid = (await self.thread_start(profile="lean"))["thread_id"]
        async with aclosing(self._stream(sid, self._call, tool, params, task, dry_run, derived, read_only,
                                    expect, require_expect, context)) as stream:
            async for frame in stream:
                yield frame

    async def _call(self, thread, session, emit, tool, params, task, dry_run, derived, read_only, expect, require_expect,
                    context):
        if self.approvals.mode == "unattended" and tool.casefold() in self.policy.excluded:
            if derived:
                require_stated_write(derived, builtin_read=self.read_only_pack(tool))
            raise ApiError(403, "excluded_tool", f"{tool} is excluded from unattended execution.")
        # MCP client mode delegates its permission UI to the client. It supplies no card review.
        unattended = self.unattended or (self.approvals.mode == "person" and not self.approvals.person_present)
        allow_selection = dry_run or self.approvals.prompt is not None
        stream = thread.harness.prepare_call(session, tool, params, task, derived=derived, unattended=unattended,
                                             read_only=read_only, allow_selection=allow_selection,
                                             expect=expect, require_expect=require_expect)
        with entry_timing(1):
            result = await self._drive(thread, session, emit, stream, structured=True, context=context)
        if "card" in result and not dry_run:
            prepared = result["card"]
            with entry_timing(1):
                result = await self._approve(thread, session, emit)
            result.setdefault("card", prepared)
        elif "execution" in result:
            result["text"] = json.dumps(result["execution"], ensure_ascii=False)
        if "execution" in result and not execution_ok(result["execution"]):
            result.update(state="error", code="execution_failed")
        return result

    async def elements(self, request, thread_id=None):
        sid = thread_id or (await self.thread_start())["thread_id"]
        async with aclosing(self._stream(sid, self._code, request, True)) as stream:
            async for frame in stream:
                yield frame

    async def code(self, request, thread_id=None):
        """Select the rollback-only read before entering any card or approval handling."""
        sid = thread_id or (await self.thread_start())["thread_id"]
        operation = self._probe if request.get("probe") is True else self._code
        body = {k: v for k, v in request.items() if k != "probe"}
        async with aclosing(self._stream(sid, operation, body)) as stream:
            async for frame in stream:
                yield frame

    async def _probe(self, thread, session, emit, request):
        if self.budget and not self.budget.reserve():
            raise ApiError(403, self._budget_limit(1), "The unattended execution budget cannot cover this probe.")
        spent = False

        def dispatched():
            nonlocal spent
            spent = True

        try:
            receipt = await thread.harness.probe(session, request, profile=thread.profile, on_dispatch=dispatched)
            if receipt.get("error") == "no_dry_run":
                spent = False
                raise ApiError(422, "probe_unavailable", "This add-in cannot probe.")
        finally:
            if self.budget:
                self.budget.settle(1, int(spent))

        rolled_back = receipt.get("rolled_back") is True
        changes = change_counts(receipt.get("changes"))
        receipt["changes"] = changes
        result = {"session_id": session.session_id, "probe": True, "rolled_back": rolled_back,
                  "changes": changes, "execution": receipt}
        if not rolled_back:
            receipt["success"] = False
            result.update(state="error", code="dry_run_not_rolled_back", text="Revit did not confirm rollback.")
        elif receipt.get("success") is not True:
            result.update(state="error", code="execution_failed", text=receipt.get("error") or "The probe failed.")
        else:
            changed = sum(n for n in changes.values() if n is not None)
            text = (f"The code changed {changed} elements; all changes were rolled back." if changed else
                    "The probe completed and was rolled back.")
            result.update(state="answered", text=text)
        if receipt.get("uses"):
            result["text"] += "\n" + receipt["code"] + "\n" + helpers.label(receipt["uses"])
        if added := receipt.pop("uses_added", None):
            result["uses_added"] = added
        if fixed := receipt.pop("auto_fixed", None):
            result["auto_fixed"] = fixed
        value = line_json(receipt.get("result"))
        if len(value) > PROBE_RESULT_CHARS:
            receipt["result"] = json_preview(value, PROBE_RESULT_CHARS - 2)
            result["cut"] = True
        return result

    async def _code(self, thread, session, emit, request, elements=False):
        context = request.pop("context", None)
        if context and written_code.secret_in(context, thread.harness.ports.known_secrets()):
            raise ApiError(422, "secret_in_code", "The request contains a configured key value.")
        stream = thread.harness.prepare_code(session, request, profile=thread.profile, run_label=self.run_label, elements=elements,
                                             context=context)
        result = await self._drive(thread, session, emit, stream, context=context)
        if "card" in result and result["state"] == "card":
            thread.proposal.caller_code = True
            prepared = result["card"]
            result = await self._approve(thread, session, emit)
            result.setdefault("card", prepared)
            if added := prepared["spec"].get("uses_added"):
                result["uses_added"] = added
            if fixed := prepared["spec"].get("auto_fixed"):
                result["auto_fixed"] = fixed
        return result

    def read_only_pack(self, tool, params=None):
        revit = self.harness.ports.revit
        try:
            revit.require_tool_name(tool)
        except ApiError:
            return False
        pack = revit.store.load(tool)
        return bool(pack and pack.name == tool and revit.pack_origin(tool)[0] == "builtin" and pack.read_only
                    and (params is None or not targets_current_selection(tool, pack.parameters, params)))

    async def parameter_types(self, tool):
        async with self.harness.bound():
            return {p["name"]: p["type"] for p in load_pack(tool).parameters}
