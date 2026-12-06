"""Stdio MCP adapter. Each tools/call handler drives its turn on the requesting task."""
import hashlib
import json
import re
import unicodedata
import warnings
from dataclasses import dataclass, field
from typing import Literal
from weakref import finalize

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from revit_bridge.spec.models import TaskSpec

from revit_harness import auto, cli
from revit_harness.catalogue import TOOL_NAMES
from revit_harness.config_file import ConfigError
from revit_harness.console import Output
from revit_harness.driver import DesignerInput, drive_turn, form_reply, outcome
from revit_harness.engine import MAX_MESSAGE_CHARS
from revit_harness.errors import ApiError, turn_in_progress
from revit_harness.events import Event
from revit_harness.lean import execution_ok
from revit_harness.lean_spec import request_label
from revit_harness.llm import LLMError
from revit_harness.trace import Redactor


RULE = ("Only the designer approves a write. Call harness_call or harness_confirm only for a change the "
        "designer asked for. Use harness_call only with values the designer stated exactly; if you "
        "interpreted, converted or chose any value, use harness_request so a person confirms the card.")
HOW = {
    "ask": "Calling harness_confirm opens a yes/no prompt for the designer in the MCP client.",
    "auto": "Structured calls use the server execution budget. Model proposals follow the run --yes rule.",
    "client": "The owner configured the MCP client to ask the designer before every harness_confirm or harness_call.",
    "never": "The owner disabled execution on this server.",
}
SESSION_ID = "The session_id returned by harness_request."


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Request(Arguments):
    """Send one designer message to the configured Revit roles. Sessions live in this server process's memory.
    This turn can read Revit and prepare a proposal. It returns assistant text, a card, a form, a plan or an error."""

    message: str = Field(max_length=MAX_MESSAGE_CHARS, description="The designer's message in their own words.")
    session_id: str | None = Field(None, description=SESSION_ID + " Omit to start a new conversation.")
    profile: str | None = Field(None, description="Optional owner-configured role profile for this turn.")
    language: Literal["en", "zh"] | None = Field(None, description="Optional reply language, English or Chinese.")


class Call(Arguments):
    """Call one installed pack with values the designer stated in the pack's declared units.
    A write follows the server confirmation mode."""

    tool: str = Field(description="Installed pack name.")
    params: dict = Field(description="Named, typed parameter values in the pack's declared units.")
    task: str | None = Field(None, description="Optional description of the structured call.")


class Existing(Arguments):
    session_id: str = Field(description=SESSION_ID)


class Answer(Existing):
    """Answer the session's open question form. For a selection prompt, select elements in Revit
    or send a text reply through harness_request. Returns the next turn, including any proposed card."""

    answers: list[str] = Field(description="One reply per question in display order. Use a label or option number, "
                               "comma-separated choices for multiple selection, or free text where allowed.")


class Confirm(Existing):
    """Confirm the pending, ready card under the owner's confirmation mode. Returns the execution receipt and report."""

    step_id: str | None = Field(None, description="For a plan, the current unfinished step ID shown on the card.")


class Decline(Existing):
    """Dismiss the pending card and return the session state. Dismissing a card does not execute it."""


class Status(Arguments):
    """Inspect the owner's model routing, key availability, Revit connection and confirmation mode.
    Supply a session ID to see its pending card, questions, plan and total usage."""

    session_id: str | None = Field(None, description=SESSION_ID + " Omit to inspect the server configuration.")


INPUTS = {"harness_call": Call, "harness_request": Request, "harness_answer": Answer, "harness_confirm": Confirm,
          "harness_decline": Decline, "harness_status": Status}

TURN_RESULT = {
    "type": "object",
    "required": ["session_id", "state", "text", "usage"],
    "properties": {
        "session_id": {"type": ["string", "null"], "description": "Use this ID for follow-up calls."},
        "state": {"enum": ["answered", "card", "form", "plan", "error"]},
        "text": {"type": "string", "description": "Assistant reply, execution report or error detail."},
        "card": {"type": "object", "description": "Engine spec, displayed card, reconciliation and confirmation policy."},
        "form": {"type": "object", "description": "Open questions, option labels and IDs, or a selection prompt."},
        "plan": {"type": "object", "description": "Plan ID and ordered steps with their statuses."},
        "review": {"type": "object", "description": "Reviewer's verdict on the proposal."},
        "execution": {"type": "object", "description": "Revit execution receipt."},
        "confirm": {"type": "object", "description": "On refusal, the decision and its reason code."},
        "errors": {"type": "array", "items": {"type": "object"}},
        "usage": {"type": "array", "items": {"type": "object"},
                  "description": "Calls, tokens and milliseconds grouped by role and model. Session totals on status."},
    },
}
CONFIG_RESULT = {
    "type": "object",
    "required": ["profile", "roles", "revit_reachable", "confirm_mode"],
    "properties": {
        "profile": {"type": "string"}, "roles": {"type": "object", "description": "Role routing and key availability."},
        "revit_reachable": {"type": "boolean"}, "confirm_mode": {"enum": list(HOW)},
    },
}
STATUS_RESULT = {
    "type": "object",
    "oneOf": [CONFIG_RESULT, TURN_RESULT],
    "properties": {
        "auto": {"type": "object", "required": ["budget", "used"],
                 "properties": {"budget": {"type": "integer"}, "used": {"type": "integer"}}},
    },
}


@dataclass
class Proposal:
    card: dict
    turn: int
    events: list[Event]
    user_message: str | None
    profile: str
    language: str | None
    refusal: str | None
    structured: bool = False


@dataclass
class Conversation:
    designer: DesignerInput = field(default_factory=DesignerInput)
    profile: str | None = None
    proposal: Proposal | None = None
    busy: bool = False


def can_ask(ctx):
    caps = ctx.session.client_capabilities
    elicitation = caps.elicitation if caps else None
    # An empty elicitation capability is the original form-only declaration.
    return elicitation is not None and (elicitation.form is not None or elicitation.url is None)


def error_result(session_id, exc, output):
    if not isinstance(exc, (ApiError, LLMError, ConfigError)):
        output.diagnostic(f"{type(exc).__name__}: {exc}")
        exc = ApiError(500, "harness_error", "The harness failed unexpectedly. See the server's stderr.")
    elif not isinstance(exc, ApiError):
        exc = ApiError(500, "harness_error", str(exc))
    return {"session_id": session_id, "state": "error", "text": str(exc), "code": exc.payload["error"],
            "status": exc.status, "errors": [exc.payload], "usage": []}


def _prompt_prefix(text, max_length, *, escape="", json_spaces=False):
    parts = []
    for match in re.finditer(r" {2,}|.", text, re.DOTALL):
        ch = match.group()
        if ch == "\\" or ch == escape:
            ch = "\\" + ch
        elif len(ch) > 1:
            # Inside JSON, use its standard space escape instead of the display shorthand.
            if json_spaces and max_length is not None and len(ch) * 6 > max_length:
                parts.append(r"\u0020" * (max_length // 6))
                return "".join(parts), False
            ch = r"\u0020" * len(ch) if json_spaces else rf"\s{{{len(ch)}}}"
        elif ch != " " and (ch.isspace() or unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Co", "Cn")):
            ch = json.dumps(ch)[1:-1]
        if max_length is not None:
            max_length -= len(ch)
            if max_length < 0:
                return "".join(parts), False
        parts.append(ch)
    return "".join(parts), True


def _prompt_text(text, *, max_length=None):
    return _prompt_prefix(text, max_length)[0]


def _prompt_redact(value, redactor):
    # Redactor.clean also replaces lone surrogates. Keep them distinct until escaping.
    if isinstance(value, str):
        for key in sorted(redactor.keys, key=len, reverse=True):
            value = value.replace(key, "[redacted]")
    elif isinstance(value, list):
        return [_prompt_redact(item, redactor) for item in value]
    elif isinstance(value, dict):
        return {_prompt_redact(k, redactor): _prompt_redact(v, redactor) for k, v in value.items()}
    return value


def _prompt_literal(value, limit, *, label=False, nested=False):
    """Return a bounded preview and whether it contains the entire value."""
    if isinstance(value, str):
        quote = "" if label else '"'
        room = limit - 2 * len(quote)
        if room < 0:
            return "", False
        shown, complete = _prompt_prefix(value, room, escape="=" if label else '"', json_spaces=nested)
        return quote + shown + quote, complete
    if not isinstance(value, (list, dict)):
        shown = json.dumps(value)
        if len(shown) > limit:
            return "" if nested else shown[:limit], False
        return shown, True

    # Reserve the closing delimiter so the server's suffix always follows the JSON preview.
    if limit < 2:
        return "", False
    is_object = isinstance(value, dict)
    start, end = ("{", "}") if is_object else ("[", "]")
    room = limit - 2
    parts = []
    for key, item in value.items() if is_object else enumerate(value):
        prefix = ", " if parts else ""
        if is_object:
            key_text, complete = _prompt_literal(key, room - len(prefix), nested=True)
            if not complete:
                break
            prefix += key_text + ": "
        if len(prefix) >= room:
            break
        shown, complete = _prompt_literal(item, room - len(prefix), nested=True)
        if shown:
            parts.append(prefix + shown)
            room -= len(parts[-1])
        if not complete:
            break
    else:
        return start + "".join(parts) + end, True
    return start + "".join(parts) + end, False


def _prompt_field(value, redactor, *, label=False):
    value = _prompt_redact(value, redactor)
    quoted = isinstance(value, str) and not label
    limit = 202 if quoted else 200
    shown, complete = _prompt_literal(value, limit, label=label)
    if not complete:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        digest = hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()[:8]
        shown += f" ... ({len(text)} characters, sha256 {digest})"
    return shown


def approval_prompt(spec, pack, redactor, *, structured=False, lean_model=False):
    projection = spec.execution_projection()
    params = projection["params"]
    declared = {p["name"]: p for p in pack.parameters}
    bindings = {b.name: b for b in spec.parameters}
    names = dict.fromkeys((*params, *declared))
    if len(names) > 60:
        return None

    tool_label = "Tool: "
    task_label = "Task: " if structured else "Task (written by the model): "
    lines = [tool_label + _prompt_field(projection["tool"], redactor, label=True)]
    for name in names:
        parameter = declared.get(name, {})
        binding = bindings.get(name)
        unset = name in declared and params.get(name) is None
        sent_null = unset and name in params
        if unset and "default" not in parameter:
            shown = "(not set; the request sent null; the tool decides)" if sent_null else "(not set; the tool decides)"
        else:
            value = parameter["default"] if unset else params[name]
            shown = _prompt_field(value, redactor)
            if unit := parameter.get("unit"):
                shown += " " + _prompt_text(_prompt_redact(unit, redactor))
            if name not in declared:
                shown += " (not declared by the tool)"
            elif sent_null:
                shown += " (default; the request sent null)"
            elif unset or (structured and binding.source == "default"):
                shown += " (default, not set by the request)"
        if lean_model and binding and binding.source in ("designer", "preference"):
            shown += " (" + request_label(binding.source, spec.language == "zh") + ")"
        lines.append(f"  {_prompt_field(name, redactor, label=True)} = {shown}")
    if spec.task:
        lines.append(task_label + _prompt_text(_prompt_redact(spec.task, redactor), max_length=300))
    prompt = "\n".join(lines)
    rendered = prompt.splitlines()
    end_params = 1 + len(names)
    if (len(rendered) != end_params + bool(spec.task)
            or not rendered[0].startswith(tool_label)
            or any(not line.startswith("  ") for line in rendered[1:end_params])
            or (spec.task and not rendered[-1].startswith(task_label))):
        return None
    return prompt


class MCPHost:
    def __init__(self, options, output):
        self.h, self.redactor, self.trace = cli.build(cli.BuildOptions.from_cli(options), output=output)
        self.output = output
        self.mode = options.confirm
        self.label = options.label
        self.policy = self.h.options.auto_policy
        self.budget = None
        if self.policy is not None:
            limit = self.policy.max_steps if options.auto_budget is None else options.auto_budget
            self.budget = auto.ExecutionBudget(limit)
        self.conversations = {}
        self.server = Server("revit-harness", on_list_tools=self.list_tools, on_call_tool=self.call_tool)

    async def list_tools(self, ctx, params):
        tools = []
        for name, model in INPUTS.items():
            schema = model.model_json_schema()
            description = " ".join(schema.pop("description").split()) + " " + RULE
            output = STATUS_RESULT if model is Status else TURN_RESULT
            tools.append(types.Tool(name=name, description=description, input_schema=schema,
                                    output_schema=output,
                                    annotations=types.ToolAnnotations(read_only_hint=model is Status,
                                                                      destructive_hint=model in (Confirm, Call))))
        return types.ListToolsResult(tools=tools)

    async def call_tool(self, ctx, params):
        session_id = None
        try:
            model = INPUTS.get(params.name)
            if model is None:
                raise ApiError(404, "unknown_tool")
            try:
                args = model.model_validate(params.arguments or {})
            except ValidationError:
                raise ApiError(422, "invalid_arguments", "Supply the fields described by the tool schema.") from None
            session_id = getattr(args, "session_id", None)
            async with self.h.bound():
                result = await self.dispatch(ctx, args)
            if isinstance(args, Status) and self.budget is not None:
                result["auto"] = {"budget": self.budget.limit, "used": self.budget.used}
        except Exception as exc:
            result = error_result(session_id, exc, self.output)
        result = self.redactor.clean(result)
        return types.CallToolResult(structured_content=result, is_error=result.get("state") == "error",
                                    content=[types.TextContent(text=json.dumps(result, ensure_ascii=False))])

    async def dispatch(self, ctx, args):
        if isinstance(args, Status) and args.session_id is None:
            models = self.h.ports.models
            rows = cli.routing(models.models, models.allow_http, self.h.profile.model_roles)
            try:
                await self.h.ports.revit.client()
                reachable = True
            except ApiError:
                reachable = False
            return {"profile": self.h.profile.name, "roles": rows, "revit_reachable": reachable, "confirm_mode": self.mode}

        if isinstance(args, Call) or args.session_id is None:
            session = self.h.session()
            conversation = Conversation()
            self.conversations[session.session_id] = conversation
            # Adapter state expires with the engine's bounded session store.
            finalize(session, self.conversations.pop, session.session_id, None)
        else:
            session = self.h.find_session(args.session_id)
            if session is None:
                raise ApiError(404, "unknown_session", "This session expired or belongs to another server process.")
            conversation = self.conversations[session.session_id]
        if conversation.busy or session.bridge_turn.locked():
            raise turn_in_progress()
        # Reserve the card across the human prompt too. No await between checking and reserving.
        conversation.busy = True
        before = session.turns
        try:
            if isinstance(args, Status):
                return self.snapshot(ctx, session, conversation) | {"usage": self.trace.totals(session.session_id)}
            result = await self.action(ctx, session, conversation, args)
        except Exception as exc:
            result = error_result(session.session_id, exc, self.output)
        finally:
            conversation.busy = False
        result["usage"] = self.trace.totals(session.session_id, after_turn=before)
        return result

    def confirmation(self, ctx, session, conversation):
        reason = None
        if self.mode in ("auto", "client") and session.lean_card_profile:
            reason = "lean_needs_person"
        elif self.budget is not None and self.budget.exhausted:
            reason = "auto_budget"
        elif self.mode == "auto" and conversation.proposal.turn != session.turns:
            reason = "stale"
        elif self.mode == "auto" and conversation.proposal.refusal:
            reason = conversation.proposal.refusal
        elif conversation.proposal.card["spec"] != self.h.pending(session) or self.h.pending_form(session):
            reason = "not_ready"
        elif self.mode == "never":
            reason = "never"
        elif self.mode == "ask" and not can_ask(ctx):
            reason = "client_cannot_ask"
        if reason == "stale":
            return {"allowed": False, "reason": reason}
        return {"allowed": reason is None, "how": HOW[self.mode], **({"reason": reason} if reason else {})}

    def snapshot(self, ctx, session, conversation, events=()):
        if conversation.proposal:
            card = {**conversation.proposal.card, "confirm": self.confirmation(ctx, session, conversation)}
            events = (*events, Event("spec", card))
        # call_tool redacts the entire MCP response, including usage and adapter errors.
        return outcome(self.h, session, events, redactor=None)

    async def action(self, ctx, session, conversation, args):
        if isinstance(args, Call):
            if self.mode == "auto" and args.tool.casefold() in self.policy.excluded:
                error = ApiError(403, "excluded_tool", f"{args.tool} is excluded from unattended execution.")
                return error_result(session.session_id, error, self.output) | {
                    "confirm": {"allowed": False, "reason": "excluded_tool"}}
            conversation.profile = "lean"
            stream = self.h.prepare_call(session, args.tool, args.params, args.task)
            prepared = await self.turn(ctx, session, conversation, stream, structured=True)
            if "card" in prepared:
                result = await self.confirm(ctx, session, conversation, None)
                result.setdefault("card", prepared["card"])
            else:
                result = prepared
                result["text"] = json.dumps(result["execution"], ensure_ascii=False)
            if "execution" in result and not execution_ok(result["execution"]):
                result.update(state="error", code="execution_failed")
            return result
        if isinstance(args, Request):
            try:
                profile = self.h.registry.profile(args.profile or self.h.profile.name)
            except KeyError:
                raise ApiError(422, "unknown_profile", "Unknown harness profile.") from None
            if not args.message.strip():
                raise ApiError(422, "invalid_message", "Supply a designer message.")
            conversation.profile = profile.name
            stream = conversation.designer.message(self.h, session, args.message, profile=conversation.profile,
                                                   language=args.language or self.h.language, run_label=self.label)
        elif isinstance(args, Answer):
            form = self.h.pending_form(session)
            if not form:
                raise ApiError(422, "no_open_form", "There is no open question form in this session.")
            if form.get("selection") and not form.get("questions"):
                raise ApiError(422, "invalid_answers",
                               "Select elements in Revit or send a text reply through harness_request.")
            text, answers = form_reply(form, args.answers, session.language)
            stream = conversation.designer.message(self.h, session, text, answers=answers, profile=conversation.profile,
                                                   language=session.language, run_label=self.label)
        else:
            proposal = conversation.proposal
            if not proposal or self.h.pending(session) != proposal.card["spec"]:
                raise ApiError(422, "invalid_spec", "There is no ready card in this session.")
            if isinstance(args, Decline):
                await self.h.decline(session)
                conversation.proposal = None
                return self.snapshot(ctx, session, conversation) | {"text": "Card declined."}
            return await self.confirm(ctx, session, conversation, args.step_id)
        return await self.turn(ctx, session, conversation, stream)

    async def confirm(self, ctx, session, conversation, step_id):
        if step_id is not None:
            step = session.plan.current if session.plan else None
            if not step or step.id != step_id:
                raise ApiError(422, "invalid_step", "The card must identify the current unfinished step.")
        reason = await self.approve(ctx, session, conversation)
        if not reason and self.budget is not None and not self.budget.reserve():
            reason = "auto_budget"
        if reason:
            result = self.snapshot(ctx, session, conversation)
            decision = {"allowed": False, "reason": reason}
            if reason != "prompt_unsafe":
                decision = {**result["card"]["confirm"], **decision}
            result["card"]["confirm"] = decision
            return {**result, "state": "card", "confirm": decision,
                    "text": f"Confirmation refused ({reason}). The owner can run the same request in "
                            "revit-harness chat or start the server with another confirmation mode."}

        proposal = conversation.proposal
        conversation.profile = proposal.profile
        who = "designer:mcp-call" if proposal.structured else "designer:mcp"
        if self.mode != "ask":
            who += "-" + self.mode
        options = dict(confirmed_by=who, step_id=step_id, profile=proposal.profile,
                       language=proposal.language, run_label=self.label)
        if self.budget is not None:
            stream = auto.confirm(self.h, session, reserved_budget=self.budget, **options)
        else:
            stream = self.h.confirm(session, **options)
        return await self.turn(ctx, session, conversation, stream)

    async def approve(self, ctx, session, conversation):
        decision = self.confirmation(ctx, session, conversation)
        if not decision["allowed"]:
            return decision["reason"]
        if self.mode == "auto" and not conversation.proposal.structured:
            async def proposals():
                for event in conversation.proposal.events:
                    yield event
            return await auto.decide(self.h, session, proposals(), conversation.proposal.user_message, self.policy)
        if self.mode == "ask":
            spec = TaskSpec.model_validate(conversation.proposal.card["spec"])
            pack = self.h.ports.revit.pack_for(spec)
            prompt = approval_prompt(spec, pack, self.redactor, structured=conversation.proposal.structured,
                                     lean_model=bool(session.lean_card_profile)) if pack is not None else None
            if prompt is None:
                return "prompt_unsafe"
            schema = {"type": "object", "properties": {"yes": {"type": "boolean", "title": "Execute this change?"}},
                      "required": ["yes"]}
            try:
                reply = await ctx.session.elicit_form(prompt, schema, related_request_id=ctx.request_id)
            except Exception:
                return "client_cannot_ask"
            if reply.action != "accept" or (reply.content or {}).get("yes") is not True:
                return "declined"
        return None

    async def turn(self, ctx, session, conversation, stream, *, structured=False):
        events = []
        progress = 0

        async def observe(event):
            nonlocal progress
            events.append(event)
            data = event.data
            if event.name == "stage" and data["status"] == "start":
                name = data["model"]
            elif event.name == "tool" and data["status"] == "running":
                known = TOOL_NAMES
                if self.h.registry.profile(conversation.profile).base == "lean":
                    known = known.union(("run", "describe", "ask"))
                name = data["name"] if data["name"] in known else "unknown_tool"
            else:
                return
            progress += 1
            await ctx.session.report_progress(progress, message=self.redactor.clean(f"{data['role']} {name}"))

        # A partial or cancelled turn cannot authorize a later write.
        previous, conversation.proposal = conversation.proposal, None
        original = conversation.designer.original
        completed = False
        try:
            refusal = await drive_turn(self.h, session, stream, observe, policy=None if structured else self.policy,
                                       user_message=original)
            completed = True
        finally:
            latest = {e.name: e.data for e in events}
            if (previous and (completed or self.mode == "auto") and "execution" not in latest
                    and self.h.pending(session) == previous.card["spec"]):
                conversation.proposal = previous
                # A lean confirmation hint leaves the proposing turn and its evidence intact.
                kept_turn = (completed and session.lean_card_profile and session.turns == previous.turn
                             and latest.keys() == {"token", "done"})
                if self.mode == "auto" and events and not kept_turn:
                    previous.refusal = "stale"
        if "spec" in latest:
            refusal = "not_ready" if "error" in latest else refusal
            conversation.proposal = Proposal(latest["spec"], session.turns, events, auto.proposal_message(session, original),
                                             conversation.profile, session.language, refusal, structured)
        return self.snapshot(ctx, session, conversation, events)


async def serve(options):
    output = Output(options, Redactor())
    host = None

    def show_warning(message, category, filename, lineno, file=None, line=None):
        output.diagnostic(f"{category.__name__}: {message}")

    with warnings.catch_warnings(), output.logs("mcp", ""):
        warnings.showwarning = show_warning
        try:
            host = MCPHost(options, output)
            if host.mode == "client":
                output.diagnostic("MCP client confirmation mode: " + HOW["client"])
            async with stdio_server() as streams:
                await host.server.run(*streams, host.server.create_initialization_options())
        except Exception as exc:
            output.diagnostic(str(exc))
            return 2
        finally:
            if host is not None:
                await host.h.ports.revit.disconnect()
    return 0
