"""Model calls, role hand-offs and event ordering within a turn."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import AsyncExitStack, aclosing
from dataclasses import dataclass, replace
from functools import partial

from revit_bridge import list_host_functions
from revit_bridge.mentions import mention_block
from revit_bridge.snapshot import snapshot_digest

from revit_harness import auto, ports, roles
from revit_harness.captures import Capture
from revit_harness.catalogue import PROPOSE_SPEC, tool_definitions
from revit_harness.entry import Entry
from revit_harness.config_file import SHOWN_ENTRY_MAX
from revit_harness.errors import ApiError
from revit_harness.events import Event
from revit_harness.handoffs import handoff_json, has_host_marker, quote_marked_json
from revit_harness.llm import CallStats, LLMError, ModelTarget, OutputLimitError, assistant_message, tool_message
from revit_harness.ports import TurnOptions
from revit_harness.profiles import BUILTINS, SINGLE as MODE_SINGLE, ROLES_ANALYST as MODE_ROLES_ANALYST, HarnessProfile
from revit_harness.questions import DesignerForm
from revit_harness.session import Session
from revit_harness.spec import REGISTRY, RoleSpec
from revit_harness.tools import ToolOutcome, call_tool, parse_arguments, proposal_checkpoint

_log = logging.getLogger(__name__)

HISTORY_WINDOW = 40          # messages sent to the model, cut at a user turn
MAX_TOOL_ROUNDS = REGISTRY[roles.PLANNER].max_rounds
TOOL_RESULT_KEEP = 8192      # characters of a tool result kept in the session after its turn
ELISION_NOTE = "[tool result elided after {kept} characters; the model saw all {total} in the turn that produced it]"
# An execution report (an ExecutionResult the page got from /run or /execute), as JSON
# text, enters the session and every later prompt. Up to EXECUTION_KEEP characters go in
# as they are; a longer report keeps its verdict fields whole and its ``result`` (a pack
# listing hundreds of elements runs past 100 KB) is cut to its head with
# EXECUTION_ELISION_NOTE, in the style of a capped tool result. Only a report beyond
# MAX_EXECUTION_CHARS - no legitimate result, protection against abuse - is refused (422).
EXECUTION_KEEP = 16_384
MAX_EXECUTION_CHARS = 4_194_304
EXECUTION_ELISION_NOTE = ("[execution result elided after {kept} characters; the {recipient} received all "
                          "{total} and the evidence ledger keeps the record]")

# The user message that carries an execution result back to the model (spec 10.8).
EXECUTION_PREFIX = "Execution result from the host (the designer did not write this):"

# bridge: false - the comparison baseline: no bridge instructions, no tools, no skills.
BASE_PROMPT = (
    "You are an assistant to an architect who works in Autodesk Revit. Answer their "
    "questions and requests as helpfully as you can, in their language."
)

# The role of the one loop (LLM_SINGLE_MODEL=1, and bridge: false): the planner's.
ROLE = roles.PLANNER
# Seconds the analyst's digest may take to read (a snapshot); past that it is "not available".
DIGEST_TIMEOUT = 15.0
TOOL_PREVIEW = 2000          # characters of a tool result in its closing ``tool`` event
TOOL_ERROR_TEXT = 500        # characters of the error text in a closing ``tool`` event
# Arguments whose JSON text is longer than TOOL_ARGS_LIMIT go out in both tool events as
# {"_truncated": true, "_chars": <length>, "_head": <first TOOL_ARGS_HEAD characters>}.
TOOL_ARGS_LIMIT = 8000
TOOL_ARGS_HEAD = 2000


def shown_arguments(raw: str, args: dict | None) -> dict:
    """A tool call's arguments as its ``tool`` events carry them: the object the model gave
    (``{"_raw": <text>}`` when that was not a JSON object), or, when its JSON text runs past
    ``TOOL_ARGS_LIMIT`` characters, the truncation marker with the length and the head."""
    shown = args if args is not None else {"_raw": raw}
    text = json.dumps(shown, ensure_ascii=False)
    if len(text) > TOOL_ARGS_LIMIT:
        return {"_truncated": True, "_chars": len(text), "_head": text[:TOOL_ARGS_HEAD]}
    return shown


def tool_error_text(result) -> str | None:
    """The error a tool result reports (``{error, message?}``), as one line; None when it
    reports none."""
    if not isinstance(result, dict) or not result.get("error"):
        return None
    error = result["error"]
    text = error if isinstance(error, str) else json.dumps(error, ensure_ascii=False)
    message = result.get("message")
    if isinstance(message, str) and message:
        text = f"{text}: {message}"
    return text[:TOOL_ERROR_TEXT]


def build_system_prompt(bridge: bool = True, *, entry: Entry = Entry.neutral()) -> str:
    if not bridge:
        return BASE_PROMPT
    return "\n".join((entry.instructions(mentions=True).rstrip("\n"), *entry.host_lines(None)))


def build_role_prompt(role: str, *, entry: Entry = Entry.neutral()) -> str:
    spec = REGISTRY.get(role)
    text = entry.instructions(spec.package_role if spec and spec.package_role else role)
    lines = entry.host_lines(role)
    return "\n".join((text.rstrip("\n"), *lines)) if lines else text


async def model_digest(session: Session, scope: str) -> str:
    """The analyst's digest of the open model of the device ``scope``: the package's
    ``snapshot_digest`` of a snapshot the host takes (no model call). Kept with the session per
    scope and read again only after the page has reported an execution (which drops it) - a new
    task on the page is a new session; changes made in Revit outside the chat reach the analyst
    only then (the planner reads the model itself). When the model cannot be read (no add-in,
    no answer within ``DIGEST_TIMEOUT`` seconds) the analyst is told so, and the host does not
    try again for ``roles.DIGEST_RETRY_SECONDS``."""
    if scope in session.digests:
        return session.digests[scope]
    failed = session.digest_failures.get(scope)
    if failed is not None and ports.current().clock.monotonic() - failed[0] < roles.DIGEST_RETRY_SECONDS:
        return failed[1]

    async def read():
        return await ports.current().revit.snapshot_now(await ports.current().revit.client())

    try:
        snapshot = await asyncio.wait_for(read(), DIGEST_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 - the analyst still routes, without the digest
        if isinstance(exc, TimeoutError):                  # before OSError: TimeoutError is one
            why = "timeout"
        elif isinstance(exc, ApiError):
            why = str(exc.payload.get("error") or "revit_unreachable")
        elif isinstance(exc, OSError):
            why = "revit_unreachable"
        else:
            _log.error("reading the digest failed", exc_info=True)
            why = "snapshot_failed"
        text = f"not available ({why})"
        session.digest_failures[scope] = (ports.current().clock.monotonic(), text)
        return text
    session.digest_failures.pop(scope, None)
    session.digests[scope] = snapshot_digest(snapshot, roles.DIGEST_MAX_CHARS)
    return session.digests[scope]


def execution_message(execution: dict, keep: int = EXECUTION_KEEP, *, entry: Entry = Entry.neutral()) -> str:
    """The fixed first line, then the ExecutionResult JSON as the page received it - at
    most ``keep`` characters of it. Past that the ``result`` field becomes its head plus
    ``EXECUTION_ELISION_NOTE`` (a string), so success, error, validation, evidence_id
    and warnings reach the model whole and the text is still JSON; only a report whose
    other fields alone are too long is cut as text."""
    text = json.dumps(execution, ensure_ascii=False)
    note_format = EXECUTION_ELISION_NOTE.replace("{recipient}", entry.result_recipient)
    if len(text) > keep and "result" in execution:
        result = json.dumps(execution["result"], ensure_ascii=False)
        room = max(0, keep - (len(text) - len(result)) - len(note_format) - 16)
        for _ in range(8):           # escaping the head as a JSON string makes it longer
            note = note_format.format(kept=room, total=len(result))
            text = json.dumps({**execution, "result": f"{result[:room]} {note}"}, ensure_ascii=False)
            if len(text) <= keep or room == 0:
                break
            room = max(0, room - (len(text) - keep))
    if len(text) > keep:
        note = note_format.format(kept=keep, total=len(text))
        text = f"{text[:keep]}\n{note}"
    return f"{EXECUTION_PREFIX}\n{text}"

MENTION_BLOCK_LANGUAGE = "en"


def kept_tool_message(message: dict, keep: int = TOOL_RESULT_KEEP) -> dict:
    """The tool message as the session stores it: a snapshot or an element listing can
    run to hundreds of KB, and every later turn would carry it again. The turn that
    produced it still sends it in full; later turns see the head and a note."""
    content = message.get("content") or ""
    if len(content) <= keep:
        return message
    note = ELISION_NOTE.format(kept=keep, total=len(content))
    return {**message, "content": f"{content[:keep]}\n{note}"}


# -- one request: its model calls, events and llm_calls rows ---------------------------------

@dataclass
class LoopResult:
    """The last round's text and, for a JSON chat role, its parsed hand-off."""
    text: str = ""
    parsed: roles.Routing | roles.Facts | roles.Verdict | roles.Review | None = None


class TurnLimitError(LLMError):
    """A budget or output limit with its designer-facing notice."""


class TurnBudgetError(TurnLimitError):
    """The turn stopped before dispatching another model call."""


def capture_parts(item: Capture) -> list[dict]:
    parts = [{"type": "text", "text": "Session capture " + roles.FROM_HOST + ": " + quote_marked_json(item.summary)}]
    if item.png:
        parts.append({"type": "image_url", "image_url": {"url": "data:image/png;base64," + item.png}})
    return parts


class Turn:
    """One conversation turn: the session, its turn number, the run label, the chat mode it
    runs in, and the model calls made so far (``round`` numbers them across the roles of the
    turn, from 1). Every ``stage``, ``tool`` and ``usage`` event and every ``llm_calls`` row
    names the role and the model of the call; the turn's first ``stage`` event and every row
    name the mode too."""

    def __init__(self, session: Session, turn: int, run_label: str | None, bridge: bool,
                 profile: HarnessProfile = BUILTINS[MODE_SINGLE],
                 execution: dict | None = None, *, options: TurnOptions = TurnOptions(), designer_text: str = ""):
        self.session = session
        self.turn = turn
        self.run_label = run_label
        self.bridge = bridge
        self.profile = profile
        self.mode = profile.name
        self.started = ports.current().clock.monotonic()
        self.warned_roles: set[str] = set()
        self.options = options
        self.tools = tool_definitions(options.entry)
        self.designer_text = designer_text
        self.review_sent_back = False
        self.card_withheld = False
        self.warned_missing_reviewer = False
        self.routing = roles.FALLBACK_ROUTING
        self.mode_sent = False
        self.execution = execution                      # the run this turn reports, if it reports one
        # The last spec card this turn sent the page: "ready" (accepted: it can be confirmed),
        # "not_ready" (errors, or reconcile not ready), None (no spec event in this turn).
        self.card: str | None = None
        self.question_tools = False
        self.capture_context = []
        self.capture_entries: list[Capture] = []
        self.image_notice: str | None = None
        self.calls_log = ports.current().call_log
        self.round = 0
        self.open_stages: list[tuple[str, str]] = []
        self.ran: dict[str, str] = {}                   # role -> model, in the order the roles ran

    def role_prompt(self, role):
        return self.session.role_prompt(role, partial(build_role_prompt, entry=self.options.entry))

    def limit_notice(self, role: str, target: ModelTarget, exc: OutputLimitError) -> str:
        """The ``error`` event's text when ``role``'s reply used up its output limit: who and which
        model, the limit as it was sent, what of the task is still there (``limit_state``) and how
        the limit can be raised (``limit_advice``). The turn ends there: no repair call, no
        fallback."""
        if self.session.chinese:
            label = {roles.PLANNER: "规划员", roles.ANALYST: "分析员", roles.SUPERVISOR: "监督员",
                     roles.REVIEWER: "审稿员", roles.SCOUT: "侦察员", roles.LOOKER: "看图员"}.get(role, role)
            state = self.limit_state(role)
            return (f"{label}（{target.model}）已用完输出额度（{exc.param} {exc.limit}）。{state} "
                    f"{ports.current().limit_advice(target)}")
        head = (f"Output limit used up: the {role} ({target.model}) spent its whole output limit ({exc.param} "
                f"{exc.limit}) before it wrote a reply or called a tool - most likely on thinking, which "
                f"counts toward the limit.")
        return f"{head} {self.limit_state(role)} {ports.current().limit_advice(target)}"

    def limit_state(self, role: str) -> str:
        """What the designer still has after a used-up limit, read from what this turn did: the last
        card it sent (ready to confirm or not), the run it reports; the page keeps both as they are."""
        if self.card_withheld:
            return ("规划员已提议任务卡，但审阅未完成，因此未显示该卡。" if self.session.chinese else
                    "The planner proposed a card, but its review did not finish, so the card was not shown.")
        if self.session.chinese:
            if self.execution is not None:
                return self.options.entry.retained_result_zh
            if self.card == "ready":
                return self.options.entry.ready_notice_zh
            if self.card:
                return "本轮任务卡已保留，仍需处理待解决的问题。"
            return "本轮未生成任务卡。"
        cards = {"ready": "The spec card proposed in this turn is kept: it can still be confirmed and run; only "
                          "the text after it is missing.",
                 "not_ready": "The last spec card proposed in this turn cannot be confirmed as it stands (it has "
                              "errors, or its reconcile is not ready)."}
        card = cards.get(self.card or "", "")
        if self.execution is not None:
            evidence = self.execution.get("evidence_id")
            where = f" (evidence {evidence})" if isinstance(evidence, str) and evidence else ""
            run = f"The run you reported and its result{where} stay as the {self.options.entry.result_recipient} received them."
            if role == roles.SUPERVISOR:
                # execution_roles: the confirmed spec is used up, no verdict is pending and the run
                # is not in the planner's history - nothing of it reaches the planner.
                return (f"{run} The supervisor's report on it is missing, and the planner has not been told "
                        f"of this run: say what it did in your next message.")
            if roles.SUPERVISOR in self.ran:
                # The supervisor sent the task back (its report is above) and the planner ran again.
                new = {"ready": "the planner's new card is kept: it can still be confirmed and run.",
                       "not_ready": "the planner proposed a new card, but it cannot be confirmed as it stands (it "
                                    "has errors, or its reconcile is not ready)."}
                return f"{run} The supervisor's report is above; {new.get(self.card or '', 'the planner proposed no new card.')}"
            return f"{run} Only the report on it is missing.{' ' + card if card else ''}"
        if card:
            return card
        earlier = " Cards and results from earlier turns stay as they were." if self.session.spec else ""
        if role == roles.ANALYST:
            return (f"Your message was not passed on to the planner and nothing was proposed; send it again "
                    f"once the limit is raised.{earlier}")
        return f"No spec card was proposed in this turn.{earlier}"

    def reached_budget(self) -> tuple[str, int] | None:
        budget = self.profile.budget
        if budget.model_calls is not None and self.round >= budget.model_calls:
            return "model_calls", budget.model_calls
        if budget.seconds is not None and ports.current().clock.monotonic() - self.started >= budget.seconds:
            return "seconds", budget.seconds
        return None

    def check_budget(self, role: str) -> None:
        reached = self.reached_budget()
        if reached is None:
            return
        item, value = reached
        notice = (f"本轮已达到预算上限（{item} = {value}）。" if self.session.chinese
                  else f"Turn budget reached ({item} = {value}).")
        gap = "" if self.session.chinese else " "
        raise TurnBudgetError(f"{notice}{gap}{self.limit_state(role)}")

    async def escalation_target(self, role: str, normal: ModelTarget) -> ModelTarget:
        entry = self.profile.escalate.get(role)
        if entry is None:
            return normal
        try:
            target = await ports.current().models.resolve_entry(entry)
        except LLMError:
            if role in (roles.REVIEWER, roles.SCOUT):
                raise
            target = None
        if target and target.llm.configured:
            return target
        if role not in self.warned_roles:
            label = entry if len(entry) <= SHOWN_ENTRY_MAX else "<entry not shown>"
            _log.warning("Harness profile %s: %s escalation entry %s unavailable; using the role's normal model",
                         self.mode, role, label)
            self.warned_roles.add(role)
        return normal

    def stage(self, role: str, model: str, status: str) -> Event:
        if status == "start":
            self.open_stages.append((role, model))
            self.ran.pop(role, None)
            self.ran[role] = model
        else:
            self.open_stages.pop()
        payload = {"role": role, "model": model, "status": status}
        if not self.mode_sent:
            # The turn's first event with run metadata carries the mode it runs in.
            payload["mode"] = self.mode
            self.mode_sent = True
        return Event("stage", payload)

    def models_ran(self) -> str | None:
        """The interaction log's model of a turn with the roles: each role that ran and its
        model (``analyst m1, planner m2``); None when none ran."""
        return ", ".join(f"{role} {model}" for role, model in self.ran.items()) or None

    def close(self) -> list[Event]:
        """``stage end`` of the stage still open, if any: every way the turn ends sends it."""
        return [self.stage(role, model, "end") for role, model in reversed(self.open_stages.copy())]

    def tool_event(self, role: str, event_id: str, name: str, args: dict, status: str, **extra) -> Event:
        return Event("tool", {"id": event_id, "role": role, "name": name, "args": args,
                              "status": status, **extra})

    async def usage(self, role: str, model: str, round_no: int, stats: CallStats, started: float, *, failed=False) -> Event:
        """The ``usage`` event of one model call; its ``llm_calls`` row is written first."""
        ms = int((ports.current().clock.monotonic() - started) * 1000)
        counts = stats.usage.as_dict()
        plan = self.session.plan if self.bridge else None
        step = plan.current if plan else None
        trace_fields = {"failed": True} if failed and getattr(self.calls_log, "include_failed", False) else {}
        await asyncio.to_thread(self.calls_log.record_call, session_id=self.session.session_id, turn=self.turn,
                                round=round_no, role=role, model=model, usage=counts, ms=ms,
                                run_label=self.run_label, mode=self.mode,
                                plan_id=plan.id if step else None, step_id=step.id if step else None, **trace_fields)
        return Event("usage", {"role": role, "model": model, "round": round_no, **counts, "ms": ms})

    def missing_tool(self):
        zh = self.session.chinese
        return Event("missing_tool", {
            "request": self.session.request_text or self.session.designer_message,
            "question": self.options.entry.missing_tool_question(zh),
            "choices": self.options.entry.missing_tool_choices(zh),
        })

    def add_designer_message(self, text: str):
        message = {"role": "user", "content": text}
        self.session.add(message)

    def model_context(self, role: str, messages: list[dict], *, vision: bool) -> list[dict]:
        """Apply the host context to a copy. Session history contains only text."""
        context = list(messages)
        if role in (roles.REVIEWER, roles.SCOUT, roles.LOOKER):
            return context
        plan = self.session.plan if self.bridge else None
        if plan and plan.current:
            index = next(i for i in range(len(context) - 1, -1, -1) if context[i]["role"] == "user")
            data = handoff_json(plan.context())
            instruction = ("Judge only the current step. If it completes the final unfinished step, "
                           "summarize every step in the final report." if role == roles.SUPERVISOR else
                           "Use the original request, verified form answers and previous results throughout the plan.")
            context[index] = {**context[index], "content": context[index]["content"] +
                              f"\n\nPlan {roles.FROM_HOST}: {instruction}\n{data}"}
        if self.options.unattended and role in (roles.PLANNER, roles.SUPERVISOR):
            guidance = ("\nThe host automatically runs eligible ready cards. Do not ask for a click "
                        "unless the host requires manual confirmation. Ask whenever information is missing.")
            if role != roles.SUPERVISOR:
                guidance += (" For a value from a read in this message or a completed step in this plan, cite "
                             "result:<evidence_id>#<path> (e.g. result:ev_123#Items.0.Mid.X). Use the exact leaf "
                             "value and source tool. Designer and answer need the designer's words or form answer.")
            context[0] = {**context[0], "content": context[0]["content"] + guidance}
        if vision and role == roles.PLANNER and self.capture_context:
            # Context frames are ephemeral. Anchor each at the first planner turn
            # that saw it, so later messages append to the same prefix.
            positions = {id(message): i for i, message in enumerate(messages)}
            frames = {}
            for item, parts in self.capture_context:
                index = positions.get(id(item.anchor), len(messages) - 1)
                item.anchor = messages[index]
                frames.setdefault(index, []).append({"role": "user", "content": parts})
            expanded = []
            for index, message in enumerate(context):
                expanded.append(message)
                expanded.extend(frames.get(index, ()))
            context = expanded
        return context

    def show_form(self, form):
        self.session.pending_form = form
        self.session.form_routing = roles.FALLBACK_ROUTING
        return Event("questions", form)

    def next_step_question(self, question, *, chinese, allow_skip):
        options = [{"value": "revise", "label": "调整任务要求" if chinese else "Revise the task"},
                   {"value": "stop", "label": "结束此任务" if chinese else "End this task"}]
        if allow_skip:
            options.insert(0, {"value": "continue", "label": "跳过这一步并继续" if chinese else "Skip this step and continue"})
        self.session.form_stop_reply = "此任务已结束。" if chinese else "This task has ended."
        form = DesignerForm(questions=[{"id": "next_step", "text": question[:500],
                                       "allow_other": True, "options": options}])
        return self.show_form(form.event())

    # TODO(workflows): advance saved workflow steps and issue their cards.

    def capture_events(self, *, described: bool = False):
        """Report delivery once, including when the analyst or a limit ends the turn early."""
        entries, self.capture_entries = self.capture_entries, []
        if entries:
            notice = None if described else self.image_notice
            picture_state = "described" if described else "used"
            states = {item.id: ("hidden" if item.hidden else notice or (picture_state if item.png else "summary"))
                      for item in entries}
            yield Event("capture_context", {"states": states})
            if notice:
                yield Event("image_notice", {"reason": notice})

    async def looker(self, target: ModelTarget, out: LoopResult):
        parts = [{"type": "text", "text": roles.looker_text(self.designer_text)}]
        for item in self.capture_entries:
            if not item.hidden and item.png:
                parts.extend(capture_parts(item))
        messages = [{"role": "system", "content": self.role_prompt(roles.LOOKER)},
                    {"role": "user", "content": parts}]
        yield self.stage(roles.LOOKER, target.model, "start")
        try:
            async for frame in self.run_role(REGISTRY[roles.LOOKER], target, messages, out):
                yield frame
            if not out.text.strip():
                _log.warning("Harness profile %s: looker returned an empty description", self.mode)
        except (TurnLimitError, OutputLimitError):
            raise
        except LLMError as exc:
            _log.warning("Harness profile %s: looker unavailable (%s)", self.mode, type(exc).__name__)
        yield self.stage(roles.LOOKER, target.model, "end")

    async def scout(self, needs: list[str], digest: str, out: LoopResult):
        stage_model = None
        try:
            target = await ports.current().models.resolve(roles.SCOUT)
            if not target.llm.configured:
                _log.warning("Harness profile %s: scout has no configured model; skipping scout", self.mode)
                return
            messages = [{"role": "system", "content": self.role_prompt(roles.SCOUT)},
                        {"role": "user", "content": roles.scout_message(needs, digest, self.designer_text)}]
            stage_model = target.model
            yield self.stage(roles.SCOUT, stage_model, "start")
            async for frame in self.run_role(REGISTRY[roles.SCOUT], target, messages, out, needs=needs):
                yield frame
        except (TurnLimitError, OutputLimitError):
            raise
        except LLMError as exc:
            _log.warning("Harness profile %s: scout unavailable (%s)", self.mode, type(exc).__name__)
        if stage_model is not None:
            yield self.stage(roles.SCOUT, stage_model, "end")

    async def review_card(self, outcome: ToolOutcome, out: LoopResult):
        stage_model = None
        try:
            target = await ports.current().models.resolve(roles.REVIEWER)
            if not target.llm.configured:
                if not self.warned_missing_reviewer:
                    _log.warning("Harness profile %s: reviewer has no configured model; skipping review", self.mode)
                    self.warned_missing_reviewer = True
                return
            plan = self.session.plan
            brief = self.session.request_text if self.session.role_task else ""
            if plan and plan.current:
                brief = plan.original_request
            messages = [{"role": "system", "content": self.role_prompt(roles.REVIEWER)},
                        {"role": "user", "content": roles.reviewer_message(
                            self.designer_text, outcome.spec_event["spec"], outcome.result["reconcile"],
                            designer_request=brief)}]
            stage_model = target.model
            yield self.stage(roles.REVIEWER, stage_model, "start")
            async for frame in self.run_role(REGISTRY[roles.REVIEWER], target, messages, out):
                yield frame
        except (TurnLimitError, OutputLimitError):
            raise
        except LLMError as exc:
            _log.warning("Harness profile %s: reviewer unavailable (%s)", self.mode, type(exc).__name__)
        if out.parsed is None:
            out.parsed = roles.Review(roles.REVIEW_PASS, "")
        if stage_model is not None:
            yield self.stage(roles.REVIEWER, stage_model, "end")

    async def completion(self, role, target, context, tools, parts, calls, *, stream=True):
        """Stream one metered request, collecting the text and native calls for its loop."""
        stats = CallStats()
        started = ports.current().clock.monotonic()
        memory = None if role in (roles.REVIEWER, roles.SCOUT, roles.LOOKER) else self.session.provider_memory
        self.check_budget(role)
        self.round += 1
        this_round = self.round
        try:
            source = ports.current().models.stream(target, context, tools=tools, stats=stats, memory=memory)
            async with AsyncExitStack() as resources:
                if close := getattr(source, "aclose", None):
                    resources.push_async_callback(close)
                async for item in source:
                    if isinstance(item, str):
                        parts.append(item)
                        if stream:
                            yield Event("token", item)
                    else:
                        calls[:] = item
        except LLMError as exc:
            if stats.accepted:          # the endpoint took the call: it may have cost tokens
                yield await self.usage(role, target.llm.model, this_round, stats, started, failed=True)
            elif getattr(self.calls_log, "include_failed", False):
                await self.usage(role, target.llm.model, this_round, stats, started, failed=True)
            if isinstance(exc, OutputLimitError):
                # The turn ends with the designer's notice: no repair call, no fallback.
                raise TurnLimitError(self.limit_notice(role, target, exc), status=exc.status) from None
            raise
        except BaseException:
            if getattr(self.calls_log, "include_failed", False):
                await self.usage(role, target.llm.model, this_round, stats, started, failed=True)
            raise
        yield await self.usage(role, target.llm.model, this_round, stats, started)

    async def loop(self, role: str, target: ModelTarget, messages: list[dict], tools: list[dict] | None, *,
                   max_rounds: int, stream: bool, keep: Callable[[dict], None] | None,
                   offered: tuple[str, ...] | None, out: LoopResult) -> AsyncGenerator[Event, None]:
        """A role's model calls until it answers in text: each call streamed (its text to the page
        only when ``stream``), each tool call run and fed back, at most ``max_rounds`` rounds with
        tools and one more without. ``keep`` stores what the session keeps (the assistant turns
        and the capped tool results); ``offered`` is the role's tool subset - a call of any other
        tool is answered ``tool_not_offered`` and never run (None: the one loop, every tool).
        The last round's text ends in ``out``. ``LLMError`` and a raising tool end the turn."""
        normal_target = next_target = target

        def record_tool(reply):
            if keep is not None:
                keep(kept_tool_message(reply))
            messages.append(reply)

        def close_remaining(remaining):
            for pending in remaining:
                record_tool(tool_message(pending, {"error": "card_pending"}))

        initial_length = len(messages)
        # Keep planner capture frames byte-identical across tool rounds, including
        # when set_plan changes the host context. Its result carries the new plan.
        prefix = self.model_context(role, messages, vision=target.vision) if self.capture_context and role == roles.PLANNER else None
        for round_no in range(max_rounds + 1):
            target, next_target = next_target, normal_target
            if target.max_tokens is None:
                target = replace(target, max_tokens=self.options.llm_max_tokens)
            # The last round goes out without tools so the model has to answer in text.
            round_tools = tools if round_no < max_rounds else None
            parts: list[str] = []
            calls = []
            if prefix is not None and target.vision == normal_target.vision:
                context = prefix + messages[initial_length:]
            else:
                context = self.model_context(role, messages, vision=target.vision)
            completion = self.completion(role, target, context, round_tools, parts, calls, stream=stream)
            async with aclosing(completion):
                async for event in completion:
                    yield event
            this_round = self.round
            content = "".join(parts)
            out.text = content
            if role == roles.LOOKER:
                return  # Only the text is used, including if the provider volunteered a tool call.
            if calls and round_tools is None:
                # Nothing was offered, so nothing runs: the round ends with the text.
                _log.warning("not run: %d tool call(s) (%s) from a round without tools "
                             "(bridge=%s, session %s)", len(calls), ", ".join(c.name for c in calls),
                             self.bridge, self.session.session_id)
                if keep is not None:
                    keep({"role": "assistant", "content": content})
                break
            if not calls:
                link = self.options.entry.workbench_link
                if self.bridge and role == roles.PLANNER and link and link in content:
                    yield self.missing_tool()
                if content and keep is not None:
                    keep(assistant_message(content))
                    if self.bridge and role == roles.PLANNER and not (self.session.plan and self.session.plan.current):
                        # A text clarification can precede the plan, including one grounded in
                        # reconcile.questions. Preserve the brief until its designer answers.
                        open_task = self.profile.base != MODE_SINGLE and self.routing.route == roles.TOOL
                        if self.card != "ready" and (open_task or self.question_tools or "?" in content or "？" in content):
                            self.session.clarification = content
                break
            assistant = assistant_message(content, calls)
            if keep is not None:
                keep(assistant)
            messages.append(assistant)
            questions = None
            stop_reply = None
            for index, call in enumerate(calls, start=1):
                before_proposal = None
                event_id = f"{self.turn}.{this_round}.{index}"     # unique in the session
                args = parse_arguments(call.arguments)
                shown_args = shown_arguments(call.arguments, args)
                yield self.tool_event(role, event_id, call.name, shown_args, "running")
                tool_started = ports.current().clock.monotonic()
                try:
                    if questions is not None:
                        outcome = ToolOutcome({"error": "awaiting_designer"})
                    elif offered is not None and call.name not in offered and (role == roles.SCOUT or args is not None):
                        # The scout refuses by name even with malformed arguments. Existing roles
                        # report invalid_args first for compatibility with their recorded streams.
                        outcome = ToolOutcome({"error": "tool_not_offered", "tool": call.name,
                                               "message": f"the {role} has only: {', '.join(offered)}"})
                    elif args is None:
                        outcome = ToolOutcome({"error": "invalid_args",
                                               "message": "arguments must be a JSON object"})
                    else:
                        if call.name == PROPOSE_SPEC and role == roles.PLANNER and roles.REVIEWER in self.profile.roles:
                            before_proposal = proposal_checkpoint(self.session)
                        outcome = await call_tool(call.name, args, self.session)
                    if self.options.unattended and outcome.spec_event is not None:
                        reason = auto.inspect(outcome.spec_event, self.session,
                                              self.session.designer_message or None,
                                              self.options.auto_policy or auto.Policy())
                        outcome.spec_event["run"] = "confirm" if reason else "auto"
                        if reason:
                            outcome.spec_event["run_reason"] = reason
                    accepted = isinstance(outcome.result, dict) and outcome.result.get("accepted") is True
                    release = None
                    if before_proposal and outcome.spec_event is not None and accepted:
                        # Keep the displayed card current while the tool trace and review
                        # stream, including a budget stop or disconnected client.
                        release = proposal_checkpoint(self.session)
                        before_proposal()
                    reply = tool_message(call, outcome.result)
                    if call.name == "list_tools":
                        reply["content"] = handoff_json(outcome.result, reply["content"])
                except Exception as exc:
                    # The turn fails as before; the row still closes. The browser gets the
                    # exception's type only - its text (paths, internals) goes to the log.
                    _log.error("tool %s raised in session %s", call.name, self.session.session_id,
                               exc_info=True)
                    yield self.tool_event(role, event_id, call.name, shown_args, "error",
                                          ms=int((ports.current().clock.monotonic() - tool_started) * 1000),
                                          error=type(exc).__name__)
                    raise
                result_text = reply["content"]
                if call.name == "reconcile" and isinstance(outcome.result, dict) and outcome.result.get("questions"):
                    self.question_tools = True
                if call.name == "missing_params" and isinstance(outcome.result, list) and outcome.result:
                    self.question_tools = True
                error = tool_error_text(outcome.result)
                closing = {"ms": int((ports.current().clock.monotonic() - tool_started) * 1000), "size": len(result_text),
                           "preview": result_text[:TOOL_PREVIEW]}
                if outcome.read_tool is not None:
                    closing["read"] = {"name": outcome.read_tool, "result": outcome.result}
                if error is not None:
                    closing["error"] = error
                tool_end = self.tool_event(role, event_id, call.name, shown_args, "error" if error else "ok", **closing)
                review = None
                if release:
                    plan = self.session.plan
                    step = plan.current if plan else None
                    reviewed = LoopResult()
                    self.card_withheld = True
                    try:
                        yield tool_end
                        async for frame in self.review_card(outcome, reviewed):
                            yield frame
                        if step and (plan.current is not step or plan.confirmed or plan.reporting):
                            raise LLMError("审阅任务卡期间，计划步骤已更改。" if self.session.chinese else
                                           "The plan step changed while its card was being reviewed.")
                    except BaseException:
                        record_tool(tool_message(call, {
                            "accepted": False, "error": "card_withheld",
                            "message": "This card was not shown to the designer: its review did not finish. "
                                       "Propose it again if it is still wanted.",
                        }))
                        close_remaining(calls[index:])
                        raise
                    self.card_withheld = False
                    review = reviewed.parsed
                    if (review and review.verdict == roles.REVIEW_REVISE and not self.review_sent_back
                            and round_no + 1 < max_rounds and self.reached_budget() is None):
                        self.review_sent_back = True
                        record_tool(reply)
                        close_remaining(calls[index:])
                        note = json.dumps(roles.review_note(review), ensure_ascii=False)
                        retry = {"role": "user", "content": f"{roles.REVIEW_PREFIX} {note}"}
                        if keep is not None:
                            keep(retry)
                        messages.append(retry)
                        yield Event("review", {"verdict": review.verdict, "note": review.note[:roles.TEXT_MAX],
                                                          "sent_back": True})
                        next_target = await self.escalation_target(role, normal_target)
                        break
                    release()
                else:
                    yield tool_end
                if outcome.image_event:
                    reason = "context_disabled" if not self.options.capture_context else "vision_unavailable" if not target.vision else None
                    yield Event("view_image", {**outcome.image_event, "context_reason": reason})
                if outcome.plan_event is not None:
                    yield Event("plan", outcome.plan_event)
                if review and (review.note or review.verdict == roles.REVIEW_REVISE):
                    event = {"verdict": review.verdict, "note": review.note[:roles.TEXT_MAX]}
                    if review.verdict == roles.REVIEW_REVISE:
                        event["sent_back"] = False
                    yield Event("review", event)
                if outcome.spec_event is not None:
                    # The page shows this card instead of any earlier one: the turn's card is the last.
                    # A refusal that sends no card (no spec event) leaves it as it was.
                    self.card = "ready" if accepted else "not_ready"
                    if self.options.unattended:
                        # A consumer can stop reading at the card. Close the history first.
                        record_tool(reply)
                        close_remaining(calls[index:])
                        yield Event("spec", outcome.spec_event)
                        # TODO(auto_run): execute eligible cards inline if the host gains same-stream execution.
                        return
                    yield Event("spec", outcome.spec_event)
                # The session keeps at most the head; this turn sees all of it.
                record_tool(reply)
                if outcome.questions_event is not None:
                    questions = outcome.questions_event
                    stop_reply = outcome.stop_reply
                if call.name == "use_workflow" and (offered is None or call.name in offered):
                    close_remaining(calls[index:])
                    if not questions:
                        # TODO(workflows): emit the next card here when a saved workflow is pending.
                        yield Event("token", outcome.result.get("message") or str(outcome.result))
                        return
                    break
            if questions is not None:
                self.session.pending_form = questions
                self.session.form_routing = self.routing
                self.session.form_stop_reply = stop_reply
                if "selection" in questions:
                    self.session.pending_form = {**questions, "scope": ports.current().revit.scope}
                    yield Event("ask_selection", questions)
                else:
                    yield Event("questions", questions)
                return

    async def run_role(self, spec: RoleSpec, target: ModelTarget, messages: list[dict], out: LoopResult, *,
                       route: str = roles.TOOL, **parse_context) -> AsyncGenerator[Event, None]:
        """Run one chat role with its tool subset. A malformed JSON hand-off gets one repair."""
        offered = spec.tools[route] if isinstance(spec.tools, Mapping) else spec.tools
        tools = roles.definitions(offered, self.tools) if offered else None
        keep = self.session.add if spec.keeps_history else None
        rounds = self.loop(spec.name, target, messages, tools, max_rounds=spec.max_rounds,
                           stream=spec.stream, keep=keep, offered=offered or None, out=out)
        async with aclosing(rounds):
            async for frame in rounds:
                yield frame
        if spec.output == "text":
            return
        assert spec.parse is not None
        try:
            out.parsed = spec.parse(out.text, **parse_context)
            return
        except roles.RoleOutputError as exc:
            _log.info("%s reply not readable (%s): one repair call (session %s)", spec.name, exc,
                      self.session.session_id)
        messages.append({"role": "assistant", "content": out.text})
        messages.append({"role": "user", "content": roles.REPAIR_INSTRUCTION})
        target = await self.escalation_target(spec.name, target)
        async for frame in self.loop(spec.name, target, messages, None, max_rounds=0, stream=spec.stream,
                                     keep=None, offered=offered or None, out=out):
            yield frame
        try:
            out.parsed = spec.parse(out.text, **parse_context)
        except roles.RoleOutputError as exc:
            _log.warning("%s reply not readable after the repair (%s): the host falls back (session %s)",
                         spec.name, exc, self.session.session_id)
            out.parsed = None

    async def planner(self, target: ModelTarget, route: str, out: LoopResult) -> AsyncGenerator[Event, None]:
        """The planner's segment: the session's conversation (the caller added its user message)
        under the planner's prompt, with the route's tools - or all planner tools on every route with
        ``ROLES_PLANNER_TOOLS=all``, every one of them offered and run."""
        session = self.session
        messages = [{"role": "system", "content": self.role_prompt(roles.PLANNER)}]
        messages.extend(session.window(HISTORY_WINDOW))
        if self.options.roles_planner_tools == "all":
            route = roles.TOOL                    # the tool route offers the full planner tool list
        yield self.stage(roles.PLANNER, target.model, "start")
        async with aclosing(self.run_role(REGISTRY[roles.PLANNER], target, messages, out, route=route)) as frames:
            async for frame in frames:
                yield frame
        yield self.stage(roles.PLANNER, target.model, "end")


async def message_roles(run: Turn, targets: dict[str, ModelTarget], text: str, scope: str,
                        *, form_routing: roles.Routing | None = None) -> AsyncGenerator[Event, None]:
    """A message with the roles: in mode ``roles_analyst`` the analyst routes it (``scope``: the
    device the request drives, whose digest it reads); chat and none end with its note, query and
    tool go on to the planner, the routing after the message. In mode ``roles`` the message goes
    straight to the planner with route tool."""
    session = run.session
    scout = None
    if form_routing is not None:
        routing = form_routing
    elif run.profile.base == MODE_ROLES_ANALYST:
        analyst = targets[roles.ANALYST]
        yield run.stage(roles.ANALYST, analyst.model, "start")
        packs = await asyncio.to_thread(ports.current().revit.list_packs)
        packs.extend(list_host_functions())
        # TODO(workflows): include saved workflows in the analyst catalogue.
        names = [p["name"] for p in packs if isinstance(p, dict) and isinstance(p.get("name"), str)]
        digest = await model_digest(session, scope)
        messages = [{"role": "system", "content": run.role_prompt(roles.ANALYST)},
                    {"role": "user", "content": roles.analyst_message(roles.tool_lines(packs), digest,
                                                                       session.role_task, text)}]
        out = LoopResult()
        async for frame in run.run_role(REGISTRY[roles.ANALYST], analyst, messages, out, tool_names=names):
            yield frame
        routing = out.parsed or roles.FALLBACK_ROUTING
        yield run.stage(roles.ANALYST, analyst.model, "end")
        if routing.route in roles.ANSWERED_BY_ANALYST:
            yield Event("token", roles.analyst_reply(routing, run.options.entry))
            if routing.route == roles.NONE:
                yield run.missing_tool()
            return
        if roles.SCOUT in run.profile.roles and out.parsed is not None and routing.facts_needed:
            result = LoopResult()
            async for frame in run.scout(routing.facts_needed, digest, result):
                yield frame
            if result.parsed is not None:
                scout = roles.scout_line(result.parsed)
    else:
        routing = roles.FALLBACK_ROUTING
    run.routing = routing
    # Only a tool routing opens or continues the open task (roles.next_task).
    task = roles.next_task(session.role_task, routing) if routing.route == roles.TOOL else None
    if task is not None:
        session.role_task = task
    looker = None
    if roles.LOOKER in targets:
        result = LoopResult()
        async for frame in run.looker(targets[roles.LOOKER], result):
            yield frame
        looker = roles.looker_line(result.text)
        for frame in run.capture_events(described=looker is not None):
            yield frame
    message = roles.planner_message(text, routing, session.pending_verdict, scout=scout, looker=looker)
    run.add_designer_message(message)
    session.pending_verdict = None
    out = LoopResult()
    async with aclosing(run.planner(targets[roles.PLANNER], routing.route, out)) as frames:
        async for frame in frames:
            yield frame
    if task is not None:
        task.last = out.text


async def execution_roles(run: Turn, targets: dict[str, ModelTarget], execution: dict,
                          scope: str, *, chinese: bool) -> AsyncGenerator[Event, None]:
    """An execution report with the roles: the supervisor's verdict, held to the package's
    (``roles.enforce`` reads the raw result; the supervisor and the session get capped
    copies); retry runs the planner again with the supervisor's fix."""
    session = run.session
    # The open model may have changed: the analyst reads this device's model again.
    session.digests.pop(scope, None)
    session.digest_failures.pop(scope, None)
    task = session.role_task or roles.RoleTask(route=roles.TOOL)
    session.role_task = task
    plan = session.plan
    step = plan.current if plan else None
    if step:
        task.retries = step.retries
        step.evidence_id = execution.get("evidence_id")
        step.result = roles.step_result(execution)
        step.recorded_result = execution.get("result")
    supervisor = targets[roles.SUPERVISOR]
    # The spec the page confirmed with this session, once: a report without one (the page did
    # not say, or the bench's fixed result) shows the last proposal as proposed, never confirmed.
    confirmed = session.confirmed_spec is not None
    spec = session.confirmed_spec if confirmed else session.spec
    if not step:
        session.confirmed_spec = None
    yield run.stage(roles.SUPERVISOR, supervisor.model, "start")
    messages = [{"role": "system", "content": run.role_prompt(roles.SUPERVISOR)},
                {"role": "user", "content": roles.supervisor_message(spec, execution, task.retries,
                                                                     confirmed=confirmed)}]
    out = LoopResult()
    async for frame in run.run_role(REGISTRY[roles.SUPERVISOR], supervisor, messages, out):
        yield frame
    verdict = roles.enforce(out.parsed or roles.fallback_verdict(execution, chinese=chinese),
                            execution, task.retries, chinese=chinese)
    if step:
        if isinstance(step.evidence_id, str):
            session.reported_evidence.add(step.evidence_id)
        plan.confirmed = False
        plan.reporting = False
        plan.proposed = None
        plan.token_digest = None
        plan.receipt = None
        session.confirmed_spec = None
        session.spec = None
        failed = execution.get("success") is not True or roles.validator_failed(execution) or roles.is_refused(execution)
        step.status = {roles.DONE: "done", roles.RETRY: "pending", roles.ASK: "failed" if failed else "pending"}[verdict.verdict]
    if verdict.forced:
        _log.info("the supervisor's verdict became %s (%s) in session %s", verdict.verdict, verdict.forced,
                  session.session_id)
    yield run.stage(roles.SUPERVISOR, supervisor.model, "end")
    if step:
        yield Event("plan", plan.event())
    reply = verdict.reply()
    report = Event("token", reply + "\n\n" if verdict.verdict == roles.RETRY else verdict.report)
    next_step = plan.current if step and verdict.verdict == roles.DONE else None
    if verdict.verdict == roles.RETRY:
        task.retries += 1
        if step:
            step.retries = task.retries
        task.route = roles.TOOL
        session.pending_verdict = None
        session.add({"role": "user", "content": roles.retry_message(verdict, task.retries)})
    else:
        session.pending_verdict = verdict.note()
        if verdict.verdict == roles.DONE:
            session.role_task = None
            if next_step:
                session.pending_verdict = None
                session.role_task = task = roles.RoleTask(route=roles.TOOL)
                session.add_message("user", f"Continue the plan with step {next_step.id} {roles.FROM_HOST}.")
        else:
            task.last = reply
    yield report
    if verdict.verdict == roles.ASK:
        question = verdict.question or ("接下来要怎么做？" if chinese else "How would you like to proceed?")
        yield run.next_step_question(question, chinese=chinese, allow_skip=bool(step))
        return
    if verdict.verdict == roles.DONE and not next_step:
        return
    out = LoopResult()
    # TODO(workflows): a saved workflow supplies its own next card here.
    planner = targets[roles.PLANNER]
    if verdict.verdict == roles.RETRY:
        planner = await run.escalation_target(roles.PLANNER, planner)
    continuation = run.planner(planner, roles.TOOL, out)
    async with aclosing(continuation):
        async for frame in continuation:
            yield frame
    task.last = f"{reply}\n\n{out.text}".strip() if verdict.verdict == roles.RETRY else out.text


def selection_block(items: list[dict]) -> str:
    """Keep marked model names as JSON string literals, including normalized lookalikes."""
    def escape_marked(match: re.Match) -> str:
        literal = match.group()
        name = json.loads(literal)
        if not has_host_marker(name):
            return literal
        return quote_marked_json(name).replace("h", r"\u0068").replace("H", r"\u0048")

    return re.sub(r'"(?:\\.|[^"\\])*"', escape_marked, mention_block(items, MENTION_BLOCK_LANGUAGE))
