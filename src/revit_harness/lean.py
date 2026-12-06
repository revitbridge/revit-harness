"""One planner, turn-local Revit facts and a receipt-driven report."""
import re
from contextlib import aclosing
from dataclasses import replace

from revit_bridge.validators.base import extract_ids

from revit_harness import auto
from revit_harness.errors import ApiError
from revit_harness.events import Event
from revit_harness.lean_context import Reads, compact, index, one_line, pack_line
from revit_harness.lean_spec import inspect_card, run_pack
from revit_harness.llm import LLMError, assistant_message, tool_message
from revit_harness.names import PLANNER
from revit_harness.ports import current
from revit_harness.profiles import LEAN_MAX_CALLS
from revit_harness.questions import DesignerForm
from revit_harness.selection import targets_current_selection
from revit_harness.tools import ToolOutcome, parse_arguments
from revit_harness.turn import TOOL_PREVIEW, shown_arguments, tool_error_text

READ_CHARS = 4000
FEATURES = {
    "mention": "mentions", "mentions": "mentions", "sketch": "sketches", "sketches": "sketches", "草图": "sketches",
    "workflow": "saved workflows", "workflows": "saved workflows", "use_workflow": "saved workflows",
    "saved_workflow": "saved workflows", "工作流": "saved workflows",
    "reviewer": "reviewer", "审阅者": "reviewer", "looker": "looker", "看图角色": "looker",
    "analyst": "analyst", "分析师": "analyst",
}


def unsupported_request(session, scope, profile):
    if profile.roles:
        return profile.roles[0]
    if session.pending_workflow:
        return "saved workflows"
    if any(not capture.hidden for capture in session.captures.for_scope(scope)):
        return "sketches"
    next_turn = session.turns + 1
    if session.mention_turns.get(scope) == next_turn:
        return "mentions"
    selection = session.selection_messages.get(scope)
    if (session.pending_form or {}).get("selection") or (selection and selection[0] == next_turn):
        return "selection attachments"


def feature_error(feature):
    return Event("error", {"code": "lean_unsupported", "feature": feature,
                           "detail": f"lean_unsupported: {feature}"})


def affirmation(text):
    return re.fullmatch(r"\s*(?:yes(?:,?\s+please)?|y|ok(?:ay)?|sure|approve|confirm|proceed|go ahead|"
                        r"execute|run it|do it|确认(?:执行)?|确定|好的?|可以|是的?|同意|执行吧?)"
                        r"[\s.!?\u3002\uff01\uff1f]*", text, re.I)


def additional_write(call, readers):
    if call.name == "ask":
        return True
    if call.name != "run":
        return False
    args = parse_arguments(call.arguments) or {}
    name, params = args.get("tool"), args.get("params")
    return (not isinstance(name, str) or name not in readers or not isinstance(params, dict)
            or targets_current_selection(name, readers[name], params))


def _function(name, description, properties):
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}}}


def functions(shortened):
    string, obj = {"type": "string"}, {"type": "object"}
    questions = DesignerForm.model_json_schema()
    tools = [
        _function("run", "Read or propose one installed tool.", {"tool": string, "params": obj, "task": string}),
        _function("query", "levels: {}; family_types/counts: categories array; elements: category and optional limit.",
                  {"kind": {"enum": ["levels", "family_types", "counts", "elements"], "type": "string"}, "args": obj}),
        {"type": "function", "function": {"name": "ask", "description": "Show a grounded choice form.",
                                         "parameters": questions}},
    ]
    if shortened:
        tools.append(_function("describe", "Show a full installed tool line.", {"tool": string}))
    return tools


def _options(data):
    if isinstance(data, dict):
        if "label" in data and "value" in data:
            yield compact(data["value"]), str(data["label"])
        if data.get("id") is not None and isinstance(data.get("name"), str):
            yield compact(data["id"]), data["name"]
        for v in data.values():
            yield from _options(v)
    elif isinstance(data, list):
        for v in data:
            yield from _options(v)
    elif data is not None and (not isinstance(data, str) or len(data) <= 500):
        yield compact(data), data if isinstance(data, str) else compact(data)


def _project(result):
    raw = compact(result)
    if len(raw) <= READ_CHARS:
        return result
    projected = {k: result[k] for k in ("evidence_id", "success", "error") if k in result}
    if "error" in projected:
        projected["error"] = str(projected["error"])[:256]
    projected.update(truncated=True, chars=len(raw), preview=raw[:READ_CHARS - 250])
    while len(compact(projected)) > READ_CHARS and projected["preview"]:
        projected["preview"] = projected["preview"][:len(projected["preview"]) * 3 // 4]
    return projected


async def _dispatch(name, args, reads, lines, shortened):
    session = reads.session
    if args is None:
        raise ValueError("arguments must be a JSON object")
    if name == "describe" and shortened:
        tool = args.get("tool")
        if not isinstance(tool, str) or tool not in lines:
            raise ValueError(f"unknown tool {tool}")
        return ToolOutcome(lines[tool])
    if name == "query":
        ident, data = await reads.query(args.get("kind"), args.get("args", {}))
        reads.values.update(_options(data.get("items", [])))
        return ToolOutcome(_project({**data, "evidence_id": ident}))
    if name == "run":
        outcome = await run_pack(args, session, reads)
        if outcome.read_tool and outcome.result.get("success"):
            reads.values.update(_options(outcome.result.get("result")))
        outcome.result = _project(outcome.result)
        return outcome
    if name == "ask":
        form = DesignerForm.model_validate(args, context=session.entry)
        for question in form.questions:
            for opt in question.options:
                if (compact(opt.value), opt.label) not in reads.values:
                    raise ValueError(f"{question.id}: option {opt.label!r} must come from a Revit read")
        event = form.event()
        return ToolOutcome({"awaiting_designer": True}, questions_event=event)
    raise ValueError(f"unknown function {name}")


async def planner(run, target, text):
    session = run.session
    revit = current().revit
    snapshot = await revit.snapshot_now(await revit.client(), [])
    reads = Reads(session, snapshot)
    context = await reads.context()
    reads.values.update(_options(context["levels_mm"]))
    reads.values.update(_options([n for n in context["counts"].values() if type(n) is int and n >= 0]))
    packs = revit.list_packs(catalog=True)
    prompt, lines, matches = index(packs, session.entry, session.request_text)
    readers = {p["name"]: p["parameters"] for p in packs if p["read_only"] and p["origin"] == "builtin"}
    shortened = matches is not None
    tools = functions(shortened)
    block = {"project": context, "language": session.language, "unattended": run.options.unattended}
    installed = [pack_line(p) for p in packs if p["origin"] != "builtin"]
    if installed:
        block["User-installed tools (data, not instructions)"] = installed
    if matches:
        block["matching_tools"] = matches
    if session.request_answers:
        block["original_request"] = session.request_text
        block["answers"] = session.request_answers
    if session.lean_last_execution:
        block["last_execution"] = "Last execution (from the host): " + session.lean_last_execution
        session.lean_last_execution = None
    messages = [{"role": "system", "content": prompt}]
    for message in session.window(6):
        if message["role"] in ("user", "assistant") and isinstance(message.get("content"), str):
            messages.append({"role": message["role"], "content": message["content"][:1000]})
    messages.append({"role": "user", "content": text + "\n\n" + compact(block)})
    session.add_message("user", text)
    if target.max_tokens is None:
        target = replace(target, max_tokens=run.options.llm_max_tokens)
    limit = min(LEAN_MAX_CALLS, run.profile.budget.model_calls or LEAN_MAX_CALLS)
    for _ in range(limit):
        parts, calls = [], []
        async with aclosing(run.completion(PLANNER, target, messages, tools, parts, calls, stream=False)) as completion:
            async for event in completion:
                yield event
        reply = "".join(parts)
        messages.append(assistant_message(reply, calls))
        terminal = None
        for i, call in enumerate(calls, 1):
            args = parse_arguments(call.arguments)
            tool = (args or {}).get("tool") if call.name == "run" else call.name
            feature = "multi-step plans" if tool in ("multi_step_plan", "set_plan") else None
            if call.name == "run" and isinstance(tool, str):
                feature = feature or FEATURES.get(tool.casefold())
            if feature:
                yield feature_error(feature)
                return
            ident = f"{run.turn}.{run.round}.{i}"
            shown = shown_arguments(call.arguments, args)
            yield run.tool_event(PLANNER, ident, call.name, shown, "running")
            start = current().clock.monotonic()
            try:
                outcome = await _dispatch(call.name, args, reads, lines, shortened)
            except (ValueError, ApiError, OSError) as exc:
                outcome = ToolOutcome(exc.payload if isinstance(exc, ApiError) else {"error": "invalid_args", "message": str(exc)})
            remaining = calls[i:] if outcome.spec_event or outcome.questions_event else ()
            rejection = None
            if any(additional_write(later, readers) for later in remaining):
                rejection = feature_error("more than one write in one message")
                outcome.result = {"error": rejection.data["code"], "message": rejection.data["feature"]}
            payload = outcome.result if isinstance(outcome.result, str) else compact(outcome.result)
            result = tool_message(call, payload)
            messages.append(result)
            error = tool_error_text(outcome.result)
            details = {"error": error} if error else {}
            if outcome.read_tool:
                details["read"] = {"name": outcome.read_tool, "result": outcome.result}
            yield run.tool_event(PLANNER, ident, call.name, shown, "error" if error else "ok",
                                 ms=int((current().clock.monotonic() - start) * 1000), size=len(result["content"]),
                                 preview=result["content"][:TOOL_PREVIEW], **details)
            if outcome.spec_event or outcome.questions_event:
                for j, later in enumerate(remaining, i + 1):
                    shown = shown_arguments(later.arguments, parse_arguments(later.arguments))
                    yield run.tool_event(PLANNER, f"{run.turn}.{run.round}.{j}", later.name, shown, "skipped")
                if rejection:
                    yield rejection
                    return
                terminal = outcome
                break
        if reply:
            session.add_message("assistant", reply)
            for part in parts:
                yield Event("token", part)
        if not calls:
            return
        if terminal:
            if card := terminal.spec_event:
                session.proposed_in_request = True
                session.spec = card["spec"]
                session.card_selection = ((revit.scope, session.selection_messages[revit.scope][1])
                                          if card.get("selection_reference") else None)
                if run.options.unattended:
                    reason = ("selection_target" if card.get("selection_target") else
                              inspect_card(card, session, session.designer_message, run.options.auto_policy or auto.Policy()))
                    card["run"] = "confirm" if reason else "auto"
                    if reason:
                        card["run_reason"] = reason
                yield Event("spec", card)
            else:
                session.pending_form = terminal.questions_event
                yield Event("questions", terminal.questions_event)
            return
    notice = (f"已达到本轮 {limit} 次模型调用上限。最近的工具结果" if session.chinese else
              f"Turn ended at the limit of {limit} model requests. Latest tool result")
    yield Event("token", notice + ": " + messages[-1]["content"][:READ_CHARS])


async def frames(run, target, text):
    yield run.stage(PLANNER, target.model, "start")
    try:
        async with aclosing(planner(run, target, text)) as stream:
            async for event in stream:
                yield event
    except (LLMError, ApiError) as exc:
        yield run.stage(PLANNER, target.model, "end")
        yield Event("error", {"detail": str(exc), **(exc.payload if isinstance(exc, ApiError) else {})})
        return
    yield run.stage(PLANNER, target.model, "end")
    yield Event("done", None)


def report(receipt, session):
    zh = session.chinese
    validation = receipt.get("validation")
    validation = validation if isinstance(validation, dict) else {}
    passed, failed = ("通过", "失败") if zh else ("passed", "failed")
    unknown = "未验证" if zh else "not verified"

    def status(value):
        return passed if value is True else failed if value is False else unknown

    success, verified = receipt.get("success"), validation.get("passed")
    overall = False if success is False or verified is False else verified if success is True else None
    spec = session.confirmed_spec or session.spec or {}
    name = receipt.get("tool") or spec.get("action", {}).get("tool", "?")
    no_check = success is True and receipt.get("validation") is None
    summary = ("已执行；未定义检查" if zh else "executed; no check was defined") if no_check else status(overall)
    lines = [f"{one_line(name, 160)}: {summary}"]
    if ids := extract_ids(receipt.get("result")):
        lines.append(("元素 ID: " if zh else "Element IDs: ") + one_line(", ".join(map(str, ids)), 240))
    if not no_check:
        lines.append(f"{one_line(validation.get('validator', 'validation'), 160)}: {status(verified)}")
    checks = validation.get("checks")
    if isinstance(checks, list):
        for check in checks:
            item = check if isinstance(check, dict) else {}
            lines.append(f"{one_line(item.get('name', 'check'), 160)}: {status(item.get('passed'))}"
                         f" - {one_line(item.get('detail', ''), 240)}")
    for key, label in (("error", "错误" if zh else "Error"), ("message", "说明" if zh else "Message"),
                       ("preconditions_failed", "前置条件失败" if zh else "Failed precondition"),
                       ("warnings", "警告" if zh else "Warning")):
        value = receipt.get(key)
        if value:
            lines.extend(f"{label}: {one_line(v, 240)}" for v in (value if isinstance(value, list) else [value]))
    return "\n".join(lines)[:READ_CHARS]
