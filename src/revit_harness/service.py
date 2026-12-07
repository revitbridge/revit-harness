"""Transport-free conversation, approval and structured-call service."""
import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from copy import copy, deepcopy
from dataclasses import dataclass, field, replace
from typing import Literal
from weakref import WeakValueDictionary

from anyio import CancelScope
from revit_bridge.spec.models import TaskSpec

from revit_harness import auto
from revit_harness.driver import DesignerInput, form_reply, outcome
from revit_harness.engine import Harness
from revit_harness.entry import Entry
from revit_harness.errors import ApiError, turn_in_progress
from revit_harness.events import Event
from revit_harness.lean_spec import load_pack
from revit_harness.profiles import HarnessProfile


CANCEL_RETRY_SECONDS = 0.05


def execution_ok(receipt):
    validation = receipt.get("validation")
    return receipt.get("success") is True and (validation is None or
                                               isinstance(validation, dict) and validation.get("passed") is True)


@dataclass(frozen=True)
class Approvals:
    """Owner configuration. A prompt returns None on acceptance or a refusal code."""
    mode: Literal["none", "person", "unattended"] = "none"
    confirmed_by: str = "designer"
    call_confirmed_by: str | None = None
    person_present: bool = True
    prompt: Callable[..., Awaitable[str | None]] | None = None
    prompt_available: Callable[[], bool] | None = None
    budget: int | Literal["policy"] | None = "policy"
    allow_ui: bool = True

    def __post_init__(self):
        if self.mode not in ("none", "person", "unattended"):
            raise ValueError("Unknown approval mode.")

    @classmethod
    def cli(cls, mode, terminal):
        if mode in ("yes", "auto"):
            return cls("unattended", "designer:cli-yes", budget=None)
        return cls("none" if mode == "never" else "person", "designer:cli", "designer:cli-call", terminal)

    @classmethod
    def mcp(cls, mode, prompt, available, budget):
        policy = {"ask": "person", "client": "person", "never": "none", "auto": "unattended"}[mode]
        suffix = "-" + mode if mode in ("auto", "client") else ""
        if mode == "auto" and budget is None:
            budget = "policy"
        return cls(policy, "designer:mcp" + suffix, "designer:mcp-call" + suffix,
                   mode == "ask", prompt if mode == "ask" else None, available if mode == "ask" else None, budget)

    @classmethod
    def bench(cls, execute, unattended):
        mode = ("unattended" if unattended else "person") if execute else "none"
        return cls(mode, "designer:bench", person_present=False, budget=None, allow_ui=False)

    @classmethod
    def app(cls, mode, name):
        label = re.sub(r"[^a-z0-9_-]", "-", name.lower())[:32] or "client"
        return cls(mode, "designer:app:" + label)


@dataclass
class Proposal:
    card: dict
    turn: int
    user_message: str | None
    profile: HarnessProfile
    language: str | None
    refusal: str | None
    structured: bool


@dataclass
class ActiveTurn:
    worker: asyncio.Task
    executing_write: bool = False
    interrupted: bool = False
    shutdown_after_receipt: bool = False

    def emitted(self, event):
        if event.name == "execution":
            self.executing_write = False
        elif self.shutdown_after_receipt and not self.executing_write and event.name == "stage":
            # A model report starts a stage. A local report can drain through to completion.
            self.cancel()

    def cancel(self, *, shutdown=False):
        if self.worker.done():
            return False
        if self.executing_write:
            if shutdown:
                self.shutdown_after_receipt = True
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
    designer: DesignerInput = field(default_factory=DesignerInput)
    proposal: Proposal | None = None
    active: ActiveTurn | None = None

    def mark_write_started(self):
        if self.active.interrupted:
            raise asyncio.CancelledError
        self.active.executing_write = True

    def cancel(self, *, shutdown=False):
        return self.active is not None and self.active.cancel(shutdown=shutdown)


async def _drive_turn(harness, session, stream, observe, *, policy=None, user_message=None,
                     stop_after_plan_report=False):
    """Consume in the caller's task, inspecting proposals while their evidence is current."""
    selection_target = False
    lean_proposal = False

    async def events():
        nonlocal selection_target, lean_proposal
        async for event in stream:
            if event.name == "spec" and event.data.get("selection_target"):
                selection_target = True
            await observe(event)
            if event.name == "spec" and session.lean_card_profile:
                lean_proposal = True
                continue
            yield event
            if stop_after_plan_report and event.name == "token":
                break

    try:
        async with aclosing(stream), aclosing(events()) as frames:
            if policy is not None:
                refusal = await auto.decide(harness, session, frames, user_message, policy)
                if lean_proposal:
                    return "lean_needs_person"
                return "selection_target" if selection_target else refusal
            async for _ in frames:
                pass
    except (KeyboardInterrupt, asyncio.CancelledError):
        # A provider needs a reply for every interrupted assistant tool call.
        replied = set()
        for message in reversed(session.history):
            if message["role"] == "tool":
                replied.add(message["tool_call_id"])
                continue
            for call in message.get("tool_calls", []):
                if call["id"] not in replied:
                    session.add({"role": "tool", "tool_call_id": call["id"],
                                 "content": '{"error":"turn_interrupted"}'})
            break
        raise


class Service:
    def __init__(self, harness, approvals=Approvals(), *, run_label=None, stop_after_plan_report=False, on_decision=None):
        if isinstance(approvals, str):
            approvals = Approvals(approvals)
        self.on_decision = on_decision
        self.harness = harness
        self.approvals = approvals
        self.run_label = run_label
        self.stop_after_plan_report = stop_after_plan_report
        self.threads = WeakValueDictionary()
        self.policy = None
        self.budget = None
        # A fixture-only bench can measure the unattended rule with execution disabled.
        if approvals.mode == "unattended" or (approvals.mode == "none" and harness.options.unattended):
            self.policy = harness.options.auto_policy or auto.Policy.from_env(store=harness.ports.revit.store)
            if harness.options.auto_policy is None:
                self.harness = copy(harness)
                self.harness.options = replace(harness.options, auto_policy=self.policy)
            if approvals.budget is not None:
                limit = self.policy.max_steps if approvals.budget == "policy" else approvals.budget
                self.budget = auto.ExecutionBudget(limit)

    async def _stream(self, thread_id, operation, *args):
        """Bind ports in the producer. Yield JSON data with backpressure and join on close."""
        thread, session = self._thread(thread_id)
        queue = asyncio.Queue()
        closing = False
        pending_ack = None
        stages = []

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
                async with thread.harness.bound():
                    return await operation(thread, session, emit, *args)
            except ApiError as exc:
                code = exc.payload["error"]
                result = {"session_id": thread_id, "state": "error", "text": str(exc), "status": exc.status,
                          "code": code, "errors": [exc.payload]}
                if self.policy and code in ("excluded_tool", "selection_target"):
                    result["refusal"] = code
                return result
            except KeyboardInterrupt as exc:
                # asyncio otherwise lets a child task's KeyboardInterrupt escape the event loop.
                return exc

        worker = asyncio.create_task(produce())
        active = thread.active = ActiveTurn(worker)

        def finished(_):
            if thread.active is active:
                thread.active = None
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
                active.cancel(shutdown=True)
                if pending_ack is not None and not pending_ack.done():
                    pending_ack.set_result(None)
                await active.join_on_close()
            if thread.active is active and worker.done():
                thread.active = None
        yield {"thread_id": thread_id, "event": "turn_completed", "data": deepcopy(result)}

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
            entries = {"web": Entry.web, "neutral": Entry.neutral, "terminal": Entry.terminal, "mcp": Entry.mcp}
            if entry not in entries:
                raise ApiError(422, "invalid_args", "Unknown thread entry.")
            h = copy(h)  # Share ports and session store, isolate entry instructions.
            h.options = replace(h.options, entry=entries[entry]())
        session = h.session()
        sid = session.session_id
        # Lifetime follows the engine's bounded session store, including expiry and eviction.
        session.service_thread = Thread(h, profile, language or h.language)
        self.threads[sid] = session.service_thread
        return {"thread_id": sid}

    def configure_thread(self, thread_id, profile, language=None):
        thread, _ = self._thread(thread_id)
        thread.profile = self._profile(profile)
        thread.language = language or self.harness.language

    def cancel_turn(self, thread_id):
        thread, _ = self._thread(thread_id, allow_busy=True)
        return thread.cancel()

    def cancel_all_turns(self, *, shutdown=False):
        for thread in self.threads.values():
            thread.cancel(shutdown=shutdown)

    async def turn_interrupt(self, thread_id):
        return {"interrupted": self.cancel_turn(thread_id)}

    def _reason(self, thread, session, *, check_budget=True):
        p = thread.proposal
        if self.approvals.mode == "none":
            return "approvals_off"
        if session.lean_card_profile and (self.policy or not self.approvals.person_present):
            return "lean_needs_person"
        if check_budget and self.budget is not None and self.budget.exhausted:
            return "auto_budget"
        if p and self.policy:
            if p.turn != session.turns:
                return "stale"
            if p.refusal:
                return p.refusal
        if not p or p.card["spec"] != thread.harness.pending(session) or thread.harness.pending_form(session):
            return "not_ready"
        if not self.approvals.allow_ui:
            pack = thread.harness.ports.revit.store.load(p.card["spec"]["action"]["tool"])
            if pack and pack.ui_only:
                return "designer_action_required"
        if self.approvals.prompt_available and not self.approvals.prompt_available():
            return "client_cannot_ask"
        return None

    def _snapshot(self, thread, session, events=()):
        if p := thread.proposal:
            reason = self._reason(thread, session)
            confirm = {"allowed": not reason}
            if reason:
                confirm["reason"] = reason
            events = (*events, Event("spec", {**p.card, "confirm": confirm}))
        return outcome(thread.harness, session, events, redactor=None)

    async def thread_status(self, thread_id):
        return deepcopy(self._snapshot(*self._thread(thread_id)))

    def has_pending_card(self, thread_id):
        thread, session = self._thread(thread_id)
        return thread.harness.pending(session) is not None

    def turn_count(self, thread_id):
        return self._thread(thread_id)[1].turns

    async def _drive(self, thread, session, emit, stream, *, structured=False, stop_after_report=False):
        events = []
        previous, thread.proposal = thread.proposal, None
        original = thread.designer.original
        h = thread.harness

        async def observe(event):
            events.append(event)
            await emit(event)

        completed = False
        try:
            refusal = await _drive_turn(h, session, stream, observe, policy=None if structured else self.policy,
                                       user_message=original, stop_after_plan_report=stop_after_report)
            completed = True
        finally:
            latest = {e.name: e.data for e in events}
            if (previous and (completed or self.policy) and "execution" not in latest
                    and h.pending(session) == previous.card["spec"]):
                thread.proposal = previous
                kept = (completed and session.lean_card_profile and session.turns == previous.turn
                        and latest.keys() == {"token", "done"})
                if self.policy and events and not kept:
                    previous.refusal = "stale"
        if "spec" in latest:
            refusal = "not_ready" if "error" in latest else refusal
            thread.proposal = Proposal(latest["spec"], session.turns, auto.proposal_message(session, original),
                                       thread.profile, session.language, refusal, structured)
        result = self._snapshot(thread, session, events)
        if "spec" in latest and refusal:
            result["refusal"] = refusal
        return result

    async def _message(self, thread, session, emit, text, answers):
        if not isinstance(text, str) or not text.strip():
            raise ApiError(422, "invalid_message", "Supply a designer message.")
        stream = thread.designer.message(thread.harness, session, text, answers=answers,
                                         profile=thread.profile, unattended=bool(self.policy),
                                         language=session.language if answers is not None else thread.language,
                                         run_label=self.run_label)
        return await self._drive(thread, session, emit, stream)

    async def turn_start(self, thread_id, text, answers=None):
        async with aclosing(self._stream(thread_id, self._message, text, answers)) as frames:
            async for frame in frames:
                yield frame

    async def turn_answer(self, thread_id, replies):
        async with aclosing(self._stream(thread_id, self._answer, replies)) as frames:
            async for frame in frames:
                yield frame

    async def _answer(self, thread, session, emit, replies):
        form = thread.harness.pending_form(session)
        if not form:
            raise ApiError(422, "no_open_form", "There is no open question form in this session.")
        if form.get("selection") and not form.get("questions"):
            raise ApiError(422, "invalid_answers", "Select elements in Revit or send a text reply.", selection=True)
        text, answers = form_reply(form, replies, session.language)
        return await self._message(thread, session, emit, text, answers)

    async def fixture_report(self, thread_id, receipt):
        async with aclosing(self._stream(thread_id, self._report, receipt)) as frames:
            async for frame in frames:
                yield frame

    async def _report(self, thread, session, emit, receipt):
        stream = thread.harness.report(session, receipt, profile=thread.profile, run_label=self.run_label,
                                       unattended=bool(self.policy))
        return await self._drive(thread, session, emit, stream)

    async def approval_respond(self, thread_id, decision, step_id=None):
        async with aclosing(self._stream(thread_id, self._respond, decision, step_id)) as frames:
            async for frame in frames:
                yield frame

    async def _respond(self, thread, session, emit, decision, step_id):
        if decision not in ("approve", "decline"):
            raise ApiError(422, "invalid_args", "Expected approve or decline.")
        if decision == "decline":
            return await self._dismiss(thread, session)
        if self.approvals.mode == "none":
            return self._refused(thread, session, "approvals_off")
        return await self._approve(thread, session, emit, step_id)

    async def dismiss(self, thread_id):
        """Discard a card without making an approval request (MCP harness_decline)."""
        return await self._dismiss(*self._thread(thread_id))

    async def _dismiss(self, thread, session):
        if not thread.harness.pending(session):
            raise ApiError(422, "invalid_spec", "There is no ready card.")
        if self.on_decision:
            self.on_decision("decline", None)
        await thread.harness.decline(session)
        thread.proposal = None
        return self._snapshot(thread, session) | {"text": "Card declined."}

    def _refused(self, thread, session, reason):
        result = self._snapshot(thread, session)
        decision = {"allowed": False, "reason": reason}
        if "card" in result:
            result["card"]["confirm"] = decision
        return result | {"refusal": reason, "confirm": decision}

    async def _approve(self, thread, session, emit, step_id=None):
        h, p = thread.harness, thread.proposal
        plan = session.plan
        resume = plan and plan.current and plan.confirmed and plan.receipt is not None
        if step_id is not None and not (plan and plan.current and plan.current.id == step_id):
            raise ApiError(422, "invalid_step", "The card must identify the current unfinished step.")
        if not resume and (not p or h.pending(session) != p.card["spec"]):
            raise ApiError(422, "invalid_spec", "There is no ready card.")
        reason = self._reason(thread, session, check_budget=not resume)
        if resume and reason == "not_ready":
            reason = None
        if not reason and self.policy and p and not p.structured and not resume:
            # decide consumed the entire proposing turn. Recheck the displayed card against live evidence.
            reason = auto.inspect(p.card, session, p.user_message, self.policy)
        if not reason and self.approvals.prompt and not resume:
            spec = TaskSpec.model_validate(p.card["spec"])
            reason = await self.approvals.prompt(spec, h.ports.revit.pack_for(spec), p.structured,
                                                 bool(session.lean_card_profile))
        if not reason and not resume and self.budget is not None and not self.budget.reserve():
            reason = "auto_budget"
        if reason:
            return self._refused(thread, session, reason)

        who = self.approvals.confirmed_by
        if p and p.structured:
            who = self.approvals.call_confirmed_by or who
        if self.on_decision:
            self.on_decision("confirm", who)
        options = dict(confirmed_by=who, step_id=step_id, profile=p.profile if p else thread.profile,
                       language=p.language if p else session.language, run_label=self.run_label,
                       unattended=bool(self.policy), on_write_start=thread.mark_write_started)
        stream = (auto.confirm(h, session, reserved_budget=self.budget, **options) if self.policy and not resume
                  else h.confirm(session, **options))
        stop = self.stop_after_plan_report and self.policy and plan and plan.current
        return await self._drive(thread, session, emit, stream, stop_after_report=stop)

    async def call(self, tool, params, task=None, dry_run=False):
        sid = (await self.thread_start(profile="lean"))["thread_id"]
        async with aclosing(self._stream(sid, self._call, tool, params, task, dry_run)) as stream:
            async for frame in stream:
                yield frame

    async def _call(self, thread, session, emit, tool, params, task, dry_run):
        if self.approvals.mode == "unattended" and tool.casefold() in self.policy.excluded:
            raise ApiError(403, "excluded_tool", f"{tool} is excluded from unattended execution.")
        stream = thread.harness.prepare_call(session, tool, params, task)
        result = await self._drive(thread, session, emit, stream, structured=True)
        if "card" in result and not dry_run:
            prepared = result["card"]
            result = await self._approve(thread, session, emit)
            result.setdefault("card", prepared)
        elif "execution" in result:
            result["text"] = json.dumps(result["execution"], ensure_ascii=False)
        if "execution" in result and not execution_ok(result["execution"]):
            result.update(state="error", code="execution_failed")
        return result

    def read_only_pack(self, tool):
        pack = self.harness.ports.revit.store.load(tool) if tool else None
        return bool(pack and pack.name == tool and pack.read_only)

    async def parameter_types(self, tool):
        async with self.harness.bound():
            return {p["name"]: p["type"] for p in load_pack(tool).parameters}
