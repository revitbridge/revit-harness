"""Code the model writes when no tool fits: the duplicate guard, the checks, the card and the save.

One pipeline serves the planner's ``write_code`` function and the MCP tool ``harness_code``.
Nothing here executes code: the card it builds is run by the engine after approval.
"""
from __future__ import annotations

import asyncio
import json
import re
import tempfile
from copy import deepcopy
from pathlib import Path

from revit_bridge.capabilities import ToolStore
from revit_bridge.revit import sandbox
from revit_bridge.spec.rules import validate_spec

from revit_harness.cards import (
    CODE_CARD_CHARS, CODE_CARD_LINES, CODE_LINE_CHARS, DEFAULT_CHARS, DESCRIPTION_LIMIT, TASK_LIMIT, CodeSpec,
    code_too_long, one_line,
)
from revit_harness.lean_spec import ToolOutcome
from revit_harness.ports import code_checker, current, writes_code
from revit_harness.trace import readings


MAX_CODE_CHARS = CODE_CARD_CHARS  # one limit: the card shows every character it lets through
MIN_REASON_CHARS = 20             # of a considered entry's reason
MAX_PARAMETERS = 20
MAX_CONSIDERED = 20
MAX_CANDIDATES = 5
MAX_DIAGNOSTICS = 8
FIELDS = ("task", "code", "parameters", "name", "description", "considered")
REQUIRED = ("task", "code", "name", "description", "considered")
TOOL_NAME = re.compile(r"[a-z][a-z0-9_]{2,63}")
CANNOT_COMPILE = ("This Revit add-in cannot compile code without running it, so written code cannot be checked. "
                  "Nothing was proposed. Use an installed tool, or tell the designer the add-in needs an update.")
_STOP_WORDS = frozenset("a an the of on in to with and or for by at from into between all every each one this that "
                        "is are be it its as given new revit model element elements".split())


def refused(code: str, message: str, **extra) -> ToolOutcome:
    return ToolOutcome({"error": code, "message": message, **extra})


def arguments(args) -> dict:
    """The request with its shapes checked. ValueError names what is wrong, never a value."""
    if not isinstance(args, dict):
        raise ValueError("arguments must be a JSON object")
    unknown = [key for key in args if key not in FIELDS]
    missing = [key for key in REQUIRED if key not in args]
    if unknown or missing:
        raise ValueError(f"write_code takes {', '.join(FIELDS)} (parameters is optional). "
                         f"Unknown: {', '.join(map(str, unknown[:8])) or 'none'}. Missing: {', '.join(missing) or 'none'}.")
    task, code, name, description = (args[key] for key in ("task", "code", "name", "description"))
    if not isinstance(task, str) or not one_line(task, TASK_LIMIT):
        raise ValueError("task must be one sentence saying what the code does")
    if not isinstance(code, str) or not code.strip():
        raise ValueError("code must be C# text")
    if not isinstance(name, str) or not TOOL_NAME.fullmatch(name):
        raise ValueError("name must be snake_case: a lowercase ASCII letter, then 2 to 63 lowercase letters, digits or _")
    if not isinstance(description, str) or not 0 < len(" ".join(description.split())) <= DESCRIPTION_LIMIT:
        raise ValueError(f"description must say what the tool does, its inputs and what it returns, "
                         f"in at most {DESCRIPTION_LIMIT} characters")
    parameters = args.get("parameters")
    parameters = [] if parameters is None else parameters
    if (not isinstance(parameters, list) or len(parameters) > MAX_PARAMETERS
            or not all(isinstance(item, dict) for item in parameters)):
        raise ValueError(f"parameters must be a list of at most {MAX_PARAMETERS} parameter objects")
    for item in parameters:
        try:
            shown = json.dumps(item.get("default"), ensure_ascii=False)
        except (TypeError, ValueError):
            raise ValueError("a parameter default must be a JSON value") from None
        if len(shown) > DEFAULT_CHARS:
            raise ValueError(f"a parameter default must be at most {DEFAULT_CHARS} characters as JSON")
    considered = args["considered"]
    if (not isinstance(considered, list) or len(considered) > MAX_CONSIDERED
            or not all(isinstance(item, str) and len(item) <= 400 for item in considered)):
        raise ValueError("considered must be a list of 'tool_name: why it does not fit' strings")
    for item in considered:
        tool, colon, why = item.partition(":")
        if not colon or not tool.strip() or len(" ".join(why.split())) < MIN_REASON_CHARS:
            raise ValueError("each considered entry must be 'tool_name: why it does not fit', with a reason of "
                             f"at least {MIN_REASON_CHARS} characters")
    return {"task": one_line(task, TASK_LIMIT), "code": code, "name": name,
            "description": " ".join(description.split()), "parameters": parameters, "considered": considered}


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+|[㐀-鿿]", text.casefold())) - _STOP_WORDS


def similar_tools(store: ToolStore, tools, request: dict) -> list:
    """Tools that may already do the task, best first, at most ``MAX_CANDIDATES``.

    The bridge's ``match_tool`` gives its one best match for the task and for the description,
    and nothing when two tools score alike. ``search`` matches only a whole phrase, so it is
    asked for the name. The word overlap below covers the cases both leave out: a tool that
    shares at least two words and most of the task's words is a candidate."""
    spaced = request["name"].replace("_", " ")
    found = {}
    for text in (request["task"], request["description"]):
        tool = store.match_tool(text)
        if tool is not None:
            found.setdefault(tool.name, tool)
    wanted = _words(request["task"] + " " + spaced)
    ranked = []
    for tool in tools:
        hits = len(wanted & _words(" ".join([tool.name, tool.display_name, tool.description, *tool.applies_when])))
        if hits >= 2 and hits >= 0.6 * len(wanted):
            ranked.append((-hits, tool.name, tool))
    for _, _, tool in sorted(ranked)[:3]:
        found.setdefault(tool.name, tool)
    for query in (request["name"], spaced):
        for tool in store.search(query):
            found.setdefault(tool.name, tool)
    return list(found.values())[:MAX_CANDIDATES]


def same_code(code: str) -> str:
    """Code for the exact-duplicate check: runs of whitespace collapsed, comments left as they are."""
    return " ".join(code.split())


def secret_in(args, secrets) -> bool:
    """Whether any text of the request contains a configured key value, written plainly or with
    character escapes (``-`` as a unicode or hex escape still spells the key in C#)."""
    def texts(value):
        if isinstance(value, str):
            yield value
        elif isinstance(value, dict):
            for key, item in value.items():
                yield from texts(key)
                yield from texts(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                yield from texts(item)

    keys = [key for key in secrets if key]
    return any(key in reading for text in texts(args) for reading in readings(text) for key in keys)


def _too_long(code: str) -> ToolOutcome | None:
    problem = code_too_long(code)
    if problem is None:
        return None
    return refused("code_too_long",
                   f"A code card shows the whole code, and this cannot be shown whole: {problem}. Split the work "
                   f"into smaller tools, each at most {CODE_CARD_LINES} lines and {CODE_CARD_CHARS} characters "
                   f"with no line over {CODE_LINE_CHARS} characters, and propose them one at a time.")


def _guard(store: ToolStore, request: dict) -> ToolOutcome | None:
    """Refuse a name that exists, code an installed tool already has, and any likely duplicate
    the caller did not list in ``considered``."""
    name = request["name"]
    tools = store.list_tools()
    if store.path_of(name) is not None or any(tool.name.casefold() == name.casefold() for tool in tools):
        return refused("name_taken", f"A tool named {name} exists. Use run with it if it does the task, "
                                     "or call write_code again with another name.")
    wanted = same_code(request["code"])
    for tool in tools:
        if same_code(tool.code_template or "") == wanted:
            return refused("duplicate_code", f"The installed tool {tool.name} has exactly this code. "
                                             "Use run with it; nothing new is saved.",
                           candidates=[{"name": tool.name, "description": one_line(tool.description, 300)}])
    listed = {item.partition(":")[0].strip().casefold() for item in request["considered"]}
    unseen = [tool for tool in similar_tools(store, tools, request) if tool.name.casefold() not in listed]
    if unseen:
        return refused(
            "similar_tools",
            "These installed tools may already do this. Use run with one of them, or call write_code again "
            "and list each of them in considered as 'tool_name: why it does not fit'.",
            candidates=[{"name": tool.name, "description": one_line(tool.description, 300)} for tool in unseen])
    return None


def _render(request: dict):
    """Validate the tool as a bridge pack and render its code with the declared defaults, in a
    scratch store that is deleted afterwards. Returns (code, normalized parameters, problems)."""
    with tempfile.TemporaryDirectory(prefix="revit-harness-code-") as scratch_dir:
        scratch = ToolStore(user_dir=Path(scratch_dir, "user"), builtin_dir=Path(scratch_dir, "builtin"))
        try:
            tool = scratch.solidify(name=request["name"], code=request["code"], description=request["description"],
                                    parameters=deepcopy(request["parameters"]), source_query=request["task"])
        except ValueError as exc:
            return None, [], [str(exc)]
        code, problems = scratch.render(request["name"], {})
        return code, tool.parameters, problems


def _diagnostics(check: dict) -> list[str]:
    rows = [d for d in check.get("diagnostics") or [] if isinstance(d, dict)]
    rows.sort(key=lambda d: d.get("severity") != "error")
    return [one_line(f"line {d.get('line')}, column {d.get('column')}: {d.get('id')} {d.get('message')}"
                     + (" (in the wrapper, not your code)" if d.get("in_wrapper") else ""), 240)
            for d in rows[:MAX_DIAGNOSTICS]]


async def propose(args, session, *, fingerprint=None) -> ToolOutcome:
    """Run the guard and the checks. A refusal is a tool result; success carries the card's event."""
    request = arguments(args)
    if secret_in(args, current().known_secrets()):
        return refused("secret_in_code", "The request contains a configured key value. Nothing was proposed. "
                                         "Never put a key in code, a task, a name, a description, a default or a "
                                         "reason: saved tools and the ledger are kept on disk.")
    if long := _too_long(request["code"]):
        return long
    revit = current().revit
    revit.require_tool_name(request["name"])
    if not await writes_code(revit):
        return refused("unsupported_addin", CANNOT_COMPILE)
    if duplicate := await asyncio.to_thread(_guard, revit.store, request):
        return duplicate
    code, parameters, problems = await asyncio.to_thread(_render, request)
    if problems or code is None:
        return refused("invalid_tool", one_line("; ".join(problems) or "the code could not be rendered", 1200)
                       + " Every parameter needs a default: the first run uses the defaults. Put a {name} "
                         "placeholder inside an ordinary string literal, or bare for a number or boolean.")
    if long := _too_long(code):  # the defaults may lengthen the template
        return long
    safe, warnings = sandbox.review(code)
    if not safe:
        return refused("blocked_code", "The sandbox review refused this code: " + one_line("; ".join(warnings), 600))
    check = await code_checker(revit)(code, [])
    if not isinstance(check, dict) or check.get("checked") is not True:
        reason = one_line((check.get("reason") if isinstance(check, dict) else None) or "no reason given", 300)
        return refused("not_compiled", f"The add-in did not compile-check this code ({reason}). " + CANNOT_COMPILE)
    if check.get("blocked"):
        return refused("blocked_code", "The sandbox review refused this code: "
                       + one_line("; ".join(map(str, check.get("warnings") or [])), 600))
    if check.get("compiled") is not True:
        hints = [one_line(h.get("text"), 300) for h in (check.get("hints") or [])[:3] if isinstance(h, dict)]
        return refused("compile_failed", "The code does not compile. Fix it and call write_code again.",
                       diagnostics=_diagnostics(check), hints=hints)
    spec = CodeSpec(task=request["task"], parameters=[], card_hint=session.entry.card_hint,
                    action={"kind": "execute_code", "code": code, "code_parameters": []},
                    save={"name": request["name"], "description": request["description"],
                          "code_template": request["code"], "parameters": parameters},
                    snapshot_fingerprint=fingerprint, language=session.language or "en")
    errors = validate_spec(spec, None)
    if errors:
        return refused("invalid_spec", one_line("; ".join(e.message for e in errors), 600))
    event = {"spec": spec.model_dump(mode="json"), "errors": [], "reconcile": {"ready": True}}
    return ToolOutcome({"accepted": True, "note": f"The designer sees a code card. A successful run is saved "
                                                  f"as tool {request['name']}."}, spec_event=event)


def _failure(exc: Exception) -> str:
    detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
    return one_line(f"{type(exc).__name__}: {detail}", 240)


async def save(revit, spec: CodeSpec) -> dict:
    """Save code that ran as a user tool and list it for the designer's review. Never raises:
    the execution report stands whatever happens here."""
    saved = spec.save
    result = {"name": saved.name, "description": saved.description, "saved": False}

    def write():
        store = revit.store
        if store.path_of(saved.name) is not None:
            raise ValueError(f"a tool named {saved.name} exists now")
        store.solidify(name=saved.name, code=saved.code_template, description=saved.description,
                       parameters=deepcopy(saved.parameters), source_query=spec.task)

    try:
        await asyncio.to_thread(write)
    except Exception as exc:
        return {**result, "error": _failure(exc)}
    result["saved"] = True
    registry = getattr(revit, "new_tools", None)
    if registry is not None:
        try:
            await asyncio.to_thread(registry.add, name=saved.name, description=saved.description,
                                    task=spec.task, code=saved.code_template)
            result["review"] = "pending"
        except Exception as exc:
            result["review_error"] = _failure(exc)
    return result
