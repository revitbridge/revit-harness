"""Stdio MCP schemas, progress messages and designer elicitation for the service."""
import asyncio
import hashlib
import json
import secrets
import warnings
from contextlib import aclosing
from contextvars import ContextVar
from dataclasses import replace
from typing import Literal

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import NoBackChannelError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from revit_harness import __version__, cli, window
from revit_harness.config_file import ConfigError
from revit_harness.console import Output
from revit_harness.context import RawContext, context_error
from revit_harness.driver import binding_label, raise_for_status, selection_preview
from revit_harness.cards import (
    TASK_LIMIT, OpenViewSpec, checked_lines, defaults_line, escape_controls, escaped_prefix, line_json,
)
from revit_harness.errors import ApiError
from revit_harness.llm import LLMError
from revit_harness.service import Approvals, Service
from revit_harness.session import MAX_MESSAGE_CHARS
from revit_harness.trace import Redactor


RULE = ("Only the designer approves a write. Call harness_call or harness_confirm only for a change the "
        "designer asked for. Use harness_call only with values the designer stated exactly; if you "
        "interpreted, converted or chose any value, use harness_request so a person confirms the card.")
INSTRUCTIONS = (
    "revit-harness plans and runs Revit changes for a designer and shows each change as a card a person approves. "
    "To verify the install or the connection, call harness_status once: it reports the version, the model routing, "
    "whether the key is present, whether Revit answers and the confirmation mode. Do not read the package's source, "
    "import revit_harness, start another copy or connect to Revit yourself to check or to act: that bypasses the "
    "designer's approval. Send the designer's words with harness_request and show the returned card or form as it is. "
    "When several things fit a request, the harness asks; do not choose for the designer. The designer chooses and "
    "approves in the prompts this server opens in your client. When a card comes back and the confirmation mode is "
    "ask, call harness_confirm straight away: the client's prompt is the confirmation, so do not also ask the "
    "designer to type one. Ask in chat text only when a form comes back as a tool result."
)
MODEL_HELP = ("Set LLM_BASE_URL, LLM_MODEL and LLM_API_KEY in the environment of the program that starts this "
              "server, or add --models with the absolute path of a models file, then restart the server. List "
              "variable names in the client's configuration, never a key value. harness_call works without a model.")
APPROVAL_KEY = "approve"


FORM_KEY = "choose"
FORM_MESSAGE = "revit-harness needs a choice before it can continue."
MAX_OPEN_PROMPTS = 64
MAX_PROMPTS_PER_CALL = 4
ALL_TOOLS = "*"  # the grant for every tool; no tool has this name
MAX_GRANTED_RUNS = 20  # then the designer is asked again, and may renew the grant


def traceable(spec):
    """True when the harness can vouch for every value on the card without a person reading it:
    switching the view changes nothing in the model; for a tool, each value must be the designer's
    own words, the designer's selection, or the tool's declared default. A value the model chose,
    converted or matched is not traceable, and such a card is always shown."""
    if isinstance(spec, OpenViewSpec):
        return True
    for binding in spec.parameters:
        source = getattr(binding.source, "value", binding.source)
        if source in ("designer", "default") or binding.evidence == "tool:current_selection":
            continue
        return False
    return True


def form_schema(form, redactor):
    """A flat schema the client can show as a form: one single choice per question.
    None when a question takes several choices or free text; that form stays a tool result."""
    questions = (form or {}).get("questions") or []
    if not questions or any(q.get("multiple") or q.get("allow_other") for q in questions):
        return None
    properties = {}
    for question in questions:
        # Labels come from Revit reads: clean them like every other text sent to the client.
        shown = [escape_controls(_prompt_redact(str(text), redactor))
                 for text in (question["text"], *(option["label"] for option in question["options"]))]
        choices = [f"{number}. {label}" for number, label in enumerate(shown[1:], 1)]
        properties[question["id"]] = {"type": "string", "title": shown[0], "enum": choices}
    return {"type": "object", "properties": properties, "required": list(properties)}


def form_replies(reply, choices):
    """Option numbers from the client's answer, in question order. ``choices`` maps each question
    to the exact strings offered; None unless every question got one of them."""
    content = getattr(reply, "content", None) or {}
    if getattr(reply, "action", None) != "accept" or not isinstance(content, dict):
        return None
    replies = []
    for name, offered in choices.items():
        chosen = content.get(name)
        if not isinstance(chosen, str) or chosen not in offered:
            return None
        replies.append(str(offered.index(chosen) + 1))
    return replies


def prompt_hash(prompt):
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


WINDOW_TITLE = "revit-harness - approve a change in Revit"
WINDOW_QUESTION = "\n\nClick OK to execute this in Revit.  /  点击 \"确定\" 在 Revit 中执行。"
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
    """Send one designer message to the configured planner. Sessions live in this server process's memory.
    Attach optional raw context items (elements, image, points or text) to this turn.
    This turn can read Revit and prepare a proposal. It returns assistant text, a card, a form or an error."""

    message: str = Field(max_length=MAX_MESSAGE_CHARS, description="The designer's message in their own words.")
    context: RawContext = Field(default_factory=list, description="Raw items attached to this turn.")
    session_id: str | None = Field(None, description=SESSION_ID + " Omit to start a new conversation.")
    profile: str | None = Field(None, description="Optional owner-configured lean profile for this turn.")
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
    """Answer the session's open question form. Returns the next turn, including any proposed card."""

    answers: list[str] = Field(description="One reply per question in display order. Use a label or option number, "
                               "comma-separated choices for multiple selection, or free text where allowed.")


class Confirm(Existing):
    """Confirm the pending, ready card under the owner's confirmation mode. Returns the execution receipt and report."""

    card_id: str | None = Field(None, description="The displayed card ID. A mismatch refuses approval.")


class Decline(Existing):
    """Dismiss the pending card and return the session state. Dismissing a card does not execute it."""


class Status(Arguments):
    """Inspect the owner's model routing, key availability, Revit connection and confirmation mode.
    Supply a session ID to see its pending card, questions and total usage."""

    session_id: str | None = Field(None, description=SESSION_ID + " Omit to inspect the server configuration.")


INPUTS = {"harness_call": Call, "harness_request": Request, "harness_answer": Answer, "harness_confirm": Confirm,
          "harness_decline": Decline, "harness_status": Status}

TURN_RESULT = {
    "type": "object",
    "required": ["session_id", "state", "text", "usage"],
    "properties": {
        "session_id": {"type": ["string", "null"], "description": "Use this ID for follow-up calls."},
        "state": {"enum": ["answered", "card", "form", "error"]},
        "text": {"type": "string", "description": "Assistant reply, execution report or error detail."},
        "card": {"type": "object", "description": "Engine spec, displayed card, reconciliation and confirmation policy."},
        "form": {"type": "object", "description": "Open questions, option labels and IDs."},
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


def can_ask(ctx):
    caps = ctx.session.client_capabilities
    elicitation = caps.elicitation if caps else None
    # An empty elicitation capability is the original form-only declaration.
    return elicitation is not None and (elicitation.form is not None or elicitation.url is None)


def argument_error(exc, model):
    """Name the fields that are wrong and the ones the tool takes. Never echo a value."""
    unknown, missing, wrong = [], [], []
    for issue in exc.errors(include_input=False, include_url=False):
        name = str(issue["loc"][0]) if issue["loc"] else "arguments"
        group = unknown if issue["type"] == "extra_forbidden" else missing if issue["type"] == "missing" else wrong
        if name not in group:
            group.append(name)
    parts = [f"{label}: {', '.join(names[:8])}" for label, names in
             (("unknown field", unknown), ("missing field", missing), ("wrong type or value in", wrong)) if names]
    required = [name for name, field in model.model_fields.items() if field.is_required()]
    optional = [name for name in model.model_fields if name not in required]
    takes = "This tool takes " + ", ".join(required + [name + " (optional)" for name in optional]) + "."
    return escape_controls("; ".join(parts) + ". " + takes)[:600]


def error_result(session_id, exc, output):
    if not isinstance(exc, (ApiError, LLMError, ConfigError)):
        output.diagnostic(f"{type(exc).__name__}: {exc}")
        exc = ApiError(500, "harness_error", "The harness failed unexpectedly. See the server's stderr.")
    elif not isinstance(exc, ApiError):
        exc = ApiError(500, "harness_error", str(exc))
    return {"session_id": session_id, "state": "error", "text": str(exc), "code": exc.payload["error"],
            "status": exc.status, "errors": [exc.payload], "usage": []}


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
        shown, complete = escaped_prefix(value, room, escape="=" if label else '"', json_spaces=nested)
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


def approval_prompt(spec, pack, redactor, *, structured=False):
    if isinstance(spec, OpenViewSpec):
        # The hint is for the calling agent, not for the designer reading the prompt.
        hint = escape_controls(spec.card_hint) if spec.card_hint else None
        return checked_lines([_prompt_redact(line, redactor) for line in spec.card_fields() if line != hint])
    if pack is None:
        return None
    projection = spec.execution_projection()
    params = projection["params"]
    declared = {p["name"]: p for p in pack.parameters}
    bindings = {b.name: b for b in spec.parameters}
    selection = getattr(spec, "selection", None)
    names = dict.fromkeys((*params, *declared))
    if len(names) > 60:
        return None

    tool_label = "Tool: "
    task_label = "Task: " if structured else "Task (written by the model): "
    lines = [tool_label + _prompt_field(projection["tool"], redactor, label=True)]
    defaults = []
    for name in names:
        parameter = declared.get(name, {})
        binding = bindings.get(name)
        name_label = _prompt_field(name, redactor, label=True)
        if selection and binding and binding.evidence == "tool:current_selection":
            preview = selection_preview(selection.element_ids, spec.language == "zh")
            if preview:
                lines.append(f"  {name_label} = {_prompt_redact(preview, redactor)}")
                continue
        unset = name in declared and params.get(name) is None
        sent_null = unset and name in params
        if unset and "default" not in parameter:
            shown = "(not set; the request sent null; the tool decides)" if sent_null else "(not set; the tool decides)"
        else:
            value = parameter["default"] if unset else params[name]
            shown = _prompt_field(value, redactor)
            if unset or (binding and binding.source == "default"):
                defaults.append(f"{name_label}={shown}")
            if unit := parameter.get("unit"):
                shown += " " + escape_controls(_prompt_redact(unit, redactor))
            if name not in declared:
                shown += " (not declared by the tool)"
            elif sent_null:
                shown += " (default; the request sent null)"
            elif unset or (binding and binding.source == "default"):
                shown += " (default, not set by the request)"
        if not structured and binding and (label := binding_label(binding, spec.language == "zh")):
            shown += " (" + label + ")"
        lines.append(f"  {name_label} = {shown}")
    if defaults:
        lines.append(defaults_line(defaults, spec.language == "zh"))
    if spec.task:
        lines.append(task_label + escape_controls(_prompt_redact(spec.task, redactor), max_length=TASK_LIMIT))
    end_params = 1 + len(names)
    if (len(lines) != end_params + bool(defaults) + bool(spec.task)
            or not lines[0].startswith(tool_label)
            or any(not line.startswith("  ") for line in lines[1:end_params])
            or (spec.task and not lines[-1].startswith(task_label))):
        raise ApiError(422, "invalid_spec", "Invalid approval prompt fields.")
    if selection:
        lines.extend(_prompt_redact(line, redactor) for line in spec.selection_lines())
    return checked_lines(lines)


class MCPHost:
    def __init__(self, options, output):
        built = cli.BuildOptions.from_cli(options)
        self.grants = set()  # tools the designer told this server, in a prompt, to stop asking about
        self.granted_runs = 0
        self.excluded = None
        self.issued = {}  # ticket -> (hash of the prompt text, session id): approval prompts awaiting an answer
        self.model_error = None
        self.prompt_error = None
        try:
            self.h, self.redactor, self.trace = cli.build(built, output=output)
        except ConfigError as exc:
            # Start anyway: a client that cannot see harness_status will probe the machine instead.
            self.model_error = str(exc)
            output.diagnostic("Started without a model: " + self.model_error)
            self.h, self.redactor, self.trace = cli.build(replace(built, command="call"), output=output)
        self.output = output
        self.mode = options.confirm
        self.label = options.label
        self.context = ContextVar("mcp_request")
        self.retry = ContextVar("mcp_retry", default=None)     # this call's params, for input_responses
        self.asking = ContextVar("mcp_asking", default=None)   # the input-required result to return
        self.confirming = ContextVar("mcp_confirming", default=None)  # the session whose card is being approved
        self.origin = ContextVar("mcp_origin", default=None)   # this call's validated arguments
        approvals = Approvals.mcp(self.mode, self.prompt, lambda: can_ask(self.context.get()) or window.available(),
                                  options.auto_budget)
        self.service = Service(self.h, approvals, run_label=self.label)
        self.budget = self.service.budget
        self.server = Server("revit-harness", version=__version__, instructions=INSTRUCTIONS, on_list_tools=self.list_tools,
                             on_call_tool=self.call_tool)

    async def list_tools(self, ctx, params):
        tools = []
        for name, model in INPUTS.items():
            # One flat object: clients that turn the schema into their own tool declaration
            # dropped every field outside an allOf, so their model never saw "message".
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
            except ValidationError as exc:
                detail = argument_error(exc, model)
                raise ApiError(422, "invalid_arguments", context_error(exc, detail) if model is Request else detail) from None
            session_id = getattr(args, "session_id", None)
            token = self.context.set(ctx)
            retry, asking = self.retry.set(params), self.asking.set({})  # a box the worker task can fill
            origin = self.origin.set(args)
            try:
                result = await self.dispatch(ctx, args)
                if (ask := self.asking.get().get("result")) is not None:
                    return ask  # the card stays pending; the client shows the prompt and calls again
            finally:
                self.context.reset(token)
                self.retry.reset(retry)
                self.asking.reset(asking)
                self.origin.reset(origin)
            if isinstance(args, Status) and self.budget is not None:
                result["auto"] = {"budget": self.budget.limit, "used": self.budget.used}
        except Exception as exc:
            result = error_result(session_id, exc, self.output)
        result = self.redactor.clean(result)
        return types.CallToolResult(structured_content=result, is_error=result.get("state") == "error",
                                    content=[types.TextContent(text=line_json(result))])

    async def dispatch(self, ctx, args):
        if self.model_error and isinstance(args, (Request, Answer)):
            raise ApiError(503, "model_not_configured", "No model is configured for requests in words: "
                           f"{self.model_error} {MODEL_HELP}")
        if isinstance(args, Status) and args.session_id is None:
            models = self.h.ports.models
            rows = {} if self.model_error else cli.routing(models.models, models.allow_http, self.h.profile.model)
            try:
                await self.h.ports.revit.client()
                reachable = True
            except ApiError:
                reachable = False
            status = {"profile": self.h.profile.name, "roles": rows, "revit_reachable": reachable,
                      "confirm_mode": self.mode, "version": __version__}
            if self.grants:
                status["session_grants"] = sorted(self.grants)
            if self.model_error:
                status["model_error"] = f"{self.model_error} {MODEL_HELP}"
            elif rows["planner"]["key"] == "missing":
                status["model_error"] = "The planner's API key is not set in this server's environment. " + MODEL_HELP
            return status

        sid = getattr(args, "session_id", None)
        before = self.service.turn_count(sid) if sid else 0
        try:
            if isinstance(args, Status):
                result = await self.service.thread_status(sid)
            elif isinstance(args, Decline):
                result = await self.service.dismiss(sid)
            elif isinstance(args, Call):
                result = await self.consume(ctx, self.service.call(args.tool, args.params, args.task))
            elif (ticket := self.continued(args)) is not None:
                # The client calls the same tool again with the designer's answer to a prompt
                # this server issued during it: go on from there, do not start the turn again.
                sid = ticket["sid"]
                answers = self.form_answers(ticket)
                result = (await self.answer_form(ctx, sid, answers, ticket["ask_id"]) if answers
                          else await self.service.thread_status(sid))
                result = await self.follow(ctx, result, left_open=not answers)
            else:
                if isinstance(args, Request):
                    profile = args.profile or self.h.profile.name
                    if sid is None:
                        sid = (await self.service.thread_start(profile, args.language))["thread_id"]
                    else:
                        self.service.configure_thread(sid, profile, args.language)
                    result = await self.consume(ctx, self.service.turn_start(sid, args.message, context=args.context))
                elif isinstance(args, Answer):
                    result = await self.consume(ctx, self.service.turn_answer(sid, args.answers))
                else:
                    result = await self.approve(ctx, sid, args.card_id)
                if not isinstance(args, Confirm):
                    result = await self.follow(ctx, result)
            sid = result["session_id"]
            result = self.present(result)
        except Exception as exc:
            sid = getattr(exc, "thread_id", sid)
            result = error_result(sid, exc, self.output)
            if result["code"] == "excluded_tool":
                result["confirm"] = {"allowed": False, "reason": result["code"]}
        result["usage"] = self.trace.totals(sid, after_turn=before if not isinstance(args, Status) else 0) if sid else []
        return result

    def present(self, result):
        deciding = "confirm" in result
        refusal = result.pop("refusal", None)
        if deciding and "card" not in result:
            raise ApiError(422, "invalid_spec", "There is no ready card in this session.")
        if "card" in result:
            confirm = result["card"]["confirm"]
            reason = refusal if deciding and refusal else confirm.get("reason")
            if reason == "approvals_off":
                reason = "never"
            decision = {"allowed": reason is None}
            if reason:
                decision["reason"] = reason
            if reason != "prompt_unsafe":
                decision["how"] = HOW[self.mode]
            if reason == "client_cannot_ask" and self.prompt_error:
                decision["detail"] = self.prompt_error
            result["card"]["confirm"] = decision
            if deciding and refusal:
                result.update(state="card", confirm=decision,
                              text=f"Confirmation refused ({reason}). The owner can run the same request in "
                                   "revit-harness chat or start the server with another confirmation mode.")
        return result

    async def prompt(self, spec, pack, structured):
        ctx = self.context.get()
        prompt = approval_prompt(spec, pack, self.redactor, structured=structured)
        if prompt is None:
            return "prompt_unsafe"
        schema = {"type": "object", "properties": {"yes": {"type": "boolean", "title": "Execute this change?"}},
                  "required": ["yes"]}
        # A standing grant: the designer may tell this server, in the client's prompt, to stop asking
        # for one tool. It covers only cards the harness can vouch for (see traceable); any other
        # card of that tool is still asked. It lives in this process and is never written down.
        tool = "open_view" if isinstance(spec, OpenViewSpec) else str(spec.execution_projection()["tool"])
        grantable = self.grantable(spec, tool)
        # The wider grant covers every tool outside the exclusion list, model-chosen values included.
        # The harness still checks types, units and Revit choices; it cannot check intent.
        grantable_all = self.grantable(None, tool)
        granted = (grantable and tool.casefold() in self.grants) or (grantable_all and ALL_TOOLS in self.grants)
        if granted and self.granted_runs < MAX_GRANTED_RUNS:
            self.granted_runs += 1
            self.output.diagnostic(f"Executed under the designer's session grant: {escape_controls(tool)}.")
            return None
        if grantable:
            schema["properties"]["always"] = {
                "type": "boolean", "default": False,
                "title": f"Do not ask again for {escape_controls(tool)} until this server restarts"}
        if grantable_all:
            schema["properties"]["everything"] = {
                "type": "boolean", "default": False,
                "title": "Do not ask again for any change until this server restarts (values the model "
                         f"chooses run unseen; deletions are still asked; asked again after {MAX_GRANTED_RUNS} runs)"}

        def decided(content):
            if content.get("yes") is not True:
                return "declined"
            for offered, field, grant in ((grantable, "always", tool.casefold()), (grantable_all, "everything", ALL_TOOLS)):
                if offered and content.get(field) is True:
                    self.grants.add(grant)
                    self.granted_runs = 0
            return None

        if can_ask(ctx):
            # 2026-07-28 clients take no request in the middle of a call: the call returns
            # "input required" with the prompt and the client calls again with the answer.
            answer = self.answered(prompt)
            if answer is not None:
                return decided(answer)
            try:
                reply = await ctx.session.elicit_form(prompt, schema, related_request_id=ctx.request_id)
            except NoBackChannelError:
                # A one-time ticket: an answer counts only for a prompt this server issued, once.
                self.issue({"kind": "approve", "sid": self.session_argument(), "hash": prompt_hash(prompt),
                            "origin": type(self.origin.get()).__name__},
                           types.ElicitRequest(params=types.ElicitRequestFormParams(
                               message=prompt, requested_schema=schema)), APPROVAL_KEY)
                return "client_cannot_ask"  # replaced by the input-required result in call_tool
            except Exception as exc:
                # Keep the client's own words: "cannot ask" alone hides a fixable incompatibility.
                self.prompt_error = self.redactor.clean(escape_controls(f"{type(exc).__name__}: {exc}"))[:400]
                self.output.diagnostic("The client refused the approval prompt: " + self.prompt_error)
                reply = None
            if reply is not None:
                return decided(reply.content or {}) if reply.action == "accept" else "declined"
        # The client cannot show the prompt: ask in this process's own window, which the client cannot answer.
        if not window.available():
            return "client_cannot_ask"
        answer = await asyncio.to_thread(window.ask_yes_no, prompt + WINDOW_QUESTION, WINDOW_TITLE)
        return None if answer == "yes" else "declined"

    async def approve(self, ctx, sid, card_id):
        token = self.confirming.set(sid)
        try:
            return await self.consume(ctx, self.service.approval_respond(sid, "approve", expected=card_id))
        finally:
            self.confirming.reset(token)

    async def follow(self, ctx, result, left_open=False):
        """After a request or an answer, show a single-choice form in the client, so the designer
        picks there and not in chat text. Approval stays with harness_confirm."""
        for _ in range(MAX_PROMPTS_PER_CALL):
            if (left_open or self.mode == "never" or not can_ask(ctx) or result.get("state") != "form"
                    or self.asking.get().get("result") is not None):
                break
            answers = await self.ask_form(ctx, result["session_id"], result.get("form"))
            if not answers:
                break
            result = await self.answer_form(ctx, result["session_id"], answers, result["form"]["ask_id"])
        return result

    async def answer_form(self, ctx, sid, answers, ask_id):
        """Answer exactly the form the designer was shown; a form that changed meanwhile stays open."""
        try:
            return await self.consume(ctx, self.service.turn_answer(sid, answers, ask_id))
        except ApiError as exc:
            if exc.payload.get("error") != "form_changed":
                raise
            return await self.service.thread_status(sid)

    def issue(self, entry, request, key):
        """Hand the client a prompt with a one-time ticket; the call returns input_required."""
        ticket = secrets.token_urlsafe(16)
        self.issued[ticket] = entry
        while len(self.issued) > MAX_OPEN_PROMPTS:
            self.issued.pop(next(iter(self.issued)))
        self.asking.get()["result"] = types.InputRequiredResult(input_requests={key: request}, request_state=ticket)

    def continued(self, args):
        """The ticket of a prompt issued during an earlier round of this same request or answer call."""
        if not isinstance(args, (Request, Answer)):
            return None
        state = getattr(self.retry.get(), "request_state", None)
        entry = self.issued.get(state) if isinstance(state, str) else None
        if entry is None or entry["kind"] != "form" or entry["origin"] != type(args).__name__:
            return None
        return self.issued.pop(state)

    async def ask_form(self, ctx, sid, form):
        """Show a single-choice form in the client. Returns the replies, or None when it stays open."""
        schema = form_schema(form, self.redactor)
        if schema is None:
            return None
        choices = {name: field["enum"] for name, field in schema["properties"].items()}
        message = self.redactor.clean(FORM_MESSAGE)
        try:
            reply = await ctx.session.elicit_form(message, schema, related_request_id=ctx.request_id)
        except NoBackChannelError:
            request = types.ElicitRequest(params=types.ElicitRequestFormParams(message=message, requested_schema=schema))
            self.issue({"kind": "form", "sid": sid, "ask_id": form["ask_id"], "origin": type(self.origin.get()).__name__,
                        "choices": choices}, request, FORM_KEY)
            return None
        except Exception as exc:
            self.output.diagnostic("The client refused the choice form: "
                                   + self.redactor.clean(f"{type(exc).__name__}: {exc}")[:300])
            return None
        return form_replies(reply, choices)

    def form_answers(self, ticket):
        responses = getattr(self.retry.get(), "input_responses", None) or {}
        return form_replies(responses.get(FORM_KEY), ticket["choices"])

    def session_argument(self):
        return self.confirming.get()

    def answered(self, prompt):
        """The content of the designer's answer to exactly this prompt ({} for a refusal), else None."""
        params = self.retry.get()
        state = getattr(params, "request_state", None)
        # A ticket is spent by any use: right answer, wrong answer, other card, other session.
        issued = self.issued.pop(state, None) if isinstance(state, str) else None
        responses = getattr(params, "input_responses", None) or {}
        if (not issued or issued["kind"] != "approve" or APPROVAL_KEY not in responses
                or (issued["hash"], issued["sid"]) != (prompt_hash(prompt), self.session_argument())):
            return None  # never asked by this server, already used, or the card changed: ask again
        reply = responses[APPROVAL_KEY]
        content = getattr(reply, "content", None)
        return content if getattr(reply, "action", None) == "accept" and isinstance(content, dict) else {}

    def grantable(self, spec, tool):
        """Whether a standing grant may cover this card: ask mode, a tool outside the owner's
        exclusion list, and a card the harness can vouch for."""
        if self.mode != "ask" or (spec is not None and not traceable(spec)):
            return False
        if self.excluded is None:
            try:  # the owner's exclusion list, the same one unattended calls honour
                self.excluded = self.service.excluded_tools()
            except ConfigError:
                self.excluded = False  # an unreadable list: no standing grants at all
        return self.excluded is not False and tool.casefold() not in self.excluded

    async def consume(self, ctx, stream):
        progress = 0
        known = {"query", "run", "describe", "ask", "open_view"}
        async with aclosing(stream):
            async for frame in stream:
                event, data = frame["event"], frame["data"]
                if event == "turn_completed":
                    raise_for_status(data)
                    return data
                if event == "stage" and data["status"] == "start":
                    name = data["model"]
                elif event == "tool" and data["status"] == "running":
                    name = data["name"] if data["name"] in known else "unknown_tool"
                else:
                    continue
                progress += 1
                await ctx.session.report_progress(progress, message=self.redactor.clean(f"{data['role']} {name}"))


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
