"""Code the model writes when no tool fits: the duplicate guard, the checks, the card and the save.

The planner's ``write_code`` and MCP's ``harness_code`` share the checks. A probe stops
at checked code, before any card, approval or save. Nothing here executes code.
"""
from __future__ import annotations

import asyncio
import bisect
import hashlib
import re
import secrets
from copy import deepcopy
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass

from pydantic import TypeAdapter, ValidationError
from revit_bridge.capabilities import (
    PACK_SCHEMA_VERSION, SolidifiedTool, ToolStore, escape_param_value, normalize_pack, validate_pack,
)
from revit_bridge.capabilities.template import CODE, PLACEHOLDER_RE, STRING, Lexer
from revit_bridge.revit import sandbox

from revit_harness import ablation
from revit_harness import api_hints, code_literals, evolution, helpers, monitor, scene_inputs
from revit_harness.approval import check_prompt_size
from revit_harness.cards import (
    CODE_CARD_CHARS, CODE_CARD_LINES, CODE_LINE_CHARS, CODE_PROBE_CHARS, CODE_UNATTENDED_CHARS, DESCRIPTION_LIMIT,
    EXPECT_HELP, TASK_LIMIT, CodeExpectations, CodeSpec, SavedTool, careful_code,
    Expectations, _readable, code_too_long, combined_limit, csharp_lines, one_line, single_card,
    unattended_code, value_size_problems,
)
from revit_harness.errors import ApiError
from revit_harness.lean_spec import ToolOutcome
from revit_harness.new_tools import code_digest, fixed_units, pack_lock, single_use_names
from revit_harness.packs import (
    HARNESS_TABLE_NAMES, LocalToolStore, listed_tools, name_taken, pack_origin, ranked_tools, tool_row, tool_words,
)
from revit_harness.ports import code_checker, current, writes_code
from revit_harness.snapshots import project_snapshot
from revit_harness.trace import readings


MIN_REASON_CHARS = 20             # of a considered entry's reason
MAX_PARAMETERS = 20
MAX_CONSIDERED = 20
CONSIDERED_CHARS = 400
PARAMETER_TYPES = ("string", "double", "int", "bool", "number", "float", "integer", "boolean")
TYPE_ALIASES = {"long": "int", "int64": "int", "str": "string"}
DEFAULT_TYPES = {bool: "bool", int: "int", float: "double", str: "string"}
PARAMETER_KEYS = ("name", "type", "description", "default", "unit")
UNIT_HELP = ("Use unit only for numeric lengths in mm, m or feet. For areas, volumes, angles and counts, "
             "omit unit and put the unit in the name, e.g. area_m2 or angle_deg.")
MAX_CANDIDATES = 5
MAX_DIAGNOSTICS = 8
generalization = ContextVar("generalization", default=None)
# The host supplies this hint only for a planner turn under a wide grant. Confirmation checks scope again.
planner_expect = ContextVar("planner_expect", default=False)
_EXPECT = TypeAdapter(Expectations)
_CHAT_EXPECT = TypeAdapter(CodeExpectations)
FIELDS = ("task", "code", "parameters", "name", "description", "considered", "expect", "uses")
REQUIRED = ("task", "code", "name", "description", "considered")
PROBE_IGNORED = ("name", "description", "considered", "expect", "replaces", "single_use", "context")
TOOL_NAME = re.compile(r"[a-z][a-z0-9_]{2,63}")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_UTF8_SUFFIX = re.compile(r"[uU]8\b")
CANNOT_COMPILE = ("This Revit add-in cannot compile code without running it, so written code cannot be checked. "
                  "Nothing was proposed. Use an installed tool, or tell the designer the add-in needs an update.")


def refused(code: str, message: str, **extra) -> ToolOutcome:
    return ToolOutcome({"error": code, "message": message, **extra})


def integer_value(value):
    """Accept integer spellings without truncating fractional inputs or converting bools."""
    if type(value) is float and value.is_integer():
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]+(?:\.0+)?", value.strip()):
        try:
            return int(value.partition(".")[0])
        except ValueError:
            pass  # An overlong integer is still invalid.
    return value


def _english(text):
    letters = sum(ch.isalpha() for ch in text)
    return 10 * sum(ch.isascii() and ch.isalpha() for ch in text) >= 9 * letters


english_text = _english


def _parameters(parameters, problems, *, client, extending):
    """Apply aliases before pure pack validation, even when another field failed on the wire."""
    parameters = [] if parameters is None else parameters
    if (not isinstance(parameters, list) or len(parameters) > MAX_PARAMETERS
            or not all(isinstance(item, dict) for item in parameters)):
        problems.append(f"parameters must be a list of at most {MAX_PARAMETERS} parameter objects")
        return []
    parameters = [item.copy() for item in parameters]
    defaults = []
    for number, item in enumerate(parameters, 1):
        if isinstance(item.get("unit"), str) and not item["unit"].strip():
            del item["unit"]
        # A name is echoed only when it is a plain identifier; anything else is named by position.
        label = item.get("name") if isinstance(item.get("name"), str) and _IDENTIFIER.fullmatch(item["name"]) else None
        label = f"parameter {label}" if label else f"parameter {number}"
        if client:
            for key in sorted(item.keys() - set(PARAMETER_KEYS)):
                problems.append(f"{label}: omit unsupported key {key}. Use only {', '.join(PARAMETER_KEYS)}")
        if "type" not in item and type(item.get("default")) in DEFAULT_TYPES:
            item["type"] = DEFAULT_TYPES[type(item["default"])]
        if isinstance(item.get("type"), str):
            kind = item["type"].strip().lower()
            item["type"] = TYPE_ALIASES.get(kind, kind)
        if "type" in item and item["type"] not in PARAMETER_TYPES:
            problems.append(f"{label}: use type string, double, int or bool. Put a list in one string")
            item.pop("type")
        if item.get("unit") is not None and item["unit"] not in ("mm", "m", "feet"):
            problems.append(f"{label}: {UNIT_HELP.rstrip('.')}")
            item.pop("unit")
        if "description" in item and not isinstance(item["description"], str):
            problems.append(f"{label}: give description as English text")
        if client and isinstance(item.get("description"), str) and not _english(item["description"]):
            problems.append(f"Write the description of {label} in English (at least 90% of letters must be ASCII)")
        if "default" not in item or item["default"] is None:
            if not extending:
                problems.append(f"{label} needs a default: the first run uses the defaults")
            continue
        if item.get("type") in ("int", "integer"):
            item["default"] = integer_value(item["default"])
        if type(item["default"]) not in DEFAULT_TYPES:
            problems.append(f"{label}: use a string, number or boolean default. Put a list in one string")
            continue
        defaults.append((f"the default of {label}", item["default"]))
    problems.extend(value_size_problems(defaults))
    return parameters


def arguments(args, *, client=False, infer=False, probe=False, run_once=False, chat=False) -> dict:
    """The request with its shapes checked. ValueError names everything that is wrong at once,
    never a value, so one refusal is enough to fix the call."""
    if not isinstance(args, dict):
        raise ValueError("arguments must be a JSON object")
    problems = []
    replaces = args.get("replaces") if client else None
    extending = replaces is not None or infer or run_once
    unknown = [key for key in args if key not in FIELDS and not (client and key in ("replaces", "single_use"))
               and not (chat and key == "single_body")]
    required = ("task", "code") if probe else REQUIRED
    if chat:
        required = ("task", "code") if run_once or probe else ("task", "code", "name", "description")
    missing = [key for key in required if key not in args and not (key == "name" and extending)]
    if unknown or missing:
        tool = "harness_code" if client else "write_code"
        fields = (*FIELDS, "replaces", "single_use", "probe", "session_id", "context", "on_generalizing") if client else FIELDS
        problems.append(f"{tool} takes {', '.join(fields)} (parameters and expect are optional). "
                        f"Unknown: {', '.join(map(str, unknown[:8])) or 'none'}. Missing: {', '.join(missing) or 'none'}")
    task, code, name, description = (args.get(key) for key in ("task", "code", "name", "description"))
    if "task" in args and (not isinstance(task, str) or not one_line(task, TASK_LIMIT)):
        problems.append("task must be one sentence saying what the code does")
    if "code" in args:
        if not isinstance(code, str) or not code.strip():
            problems.append("code must be C# text")
    if "name" in args and (not isinstance(name, str) or not TOOL_NAME.fullmatch(name)):
        problems.append("name must be snake_case: a lowercase ASCII letter, then 2 to 63 lowercase letters, digits or _")
    if "description" in args and (not isinstance(description, str)
                                  or not 0 < len(" ".join(description.split())) <= DESCRIPTION_LIMIT):
        problems.append("description must say what the tool does, its inputs and what it returns, "
                        f"in at most {DESCRIPTION_LIMIT} characters")
    elif client and isinstance(description, str) and not _english(description):
        problems.append("Write description in English (at least 90% of letters must be ASCII). "
                        "Keep the designer's original words in task")
    parameters = _parameters(args.get("parameters"), problems, client=client, extending=extending and not run_once)
    expect = None
    if "expect" in args:
        try:
            expect = (_CHAT_EXPECT if chat else _EXPECT).validate_python(args["expect"], strict=True)
        except ValidationError:
            problems.append(EXPECT_HELP.rstrip("."))
    considered = args.get("considered", [])
    if "considered" in args:
        if (not isinstance(considered, list) or len(considered) > MAX_CONSIDERED
                or not all(isinstance(item, str) and len(item) <= CONSIDERED_CHARS for item in considered)):
            form = "" if chat else "'tool_name: why it does not fit' "
            problems.append(f"considered takes at most {MAX_CONSIDERED} {form}strings "
                            f"of at most {CONSIDERED_CHARS} characters each")
        elif not chat:
            bad = [number for number, item in enumerate(considered, 1)
                   if not item.partition(":")[1] or not item.partition(":")[0].strip()
                   or len(" ".join(item.partition(":")[2].split())) < MIN_REASON_CHARS]
            if bad:
                problems.append(f"considered entry {', '.join(map(str, bad))}: each must be 'tool_name: why it does "
                                f"not fit', with a reason of at least {MIN_REASON_CHARS} characters")
    if problems and isinstance(code, str) and (long := code_too_long(code, probe=probe, unattended=unattended_code.get())):
        # Alone, code that is too long is refused as code_too_long; with other problems it is listed here.
        problems.append(f"{_size_mode(probe)}: {long}" if probe or unattended_code.get() else
                        "code cannot be shown whole on a card: " + long)
    if problems and client and isinstance(code, str) and code.strip() and len(code) <= CODE_UNATTENDED_CHARS:
        # Retain independent template and pack diagnostics even when another field is invalid.
        problems.extend(pack_problems(code, parameters, probe=probe))
    if problems:
        if len(problems) == 1:
            raise ValueError(problems[0] + ".")
        raise ValueError(f"{len(problems)} problems. " + " ".join(f"({n}) {text}." for n, text in enumerate(problems, 1)))
    uses = args.get("uses", [])
    if not isinstance(uses, list):
        raise ValueError("uses must be a list of helper names.")
    request = {"task": one_line(task, TASK_LIMIT), "code": code, "parameters": parameters}
    calls = helpers.identifiers(code)[0] if client and len(code) <= CODE_UNATTENDED_CHARS else ()
    _complete_uses(request, uses, calls)
    if probe:
        request["probe"] = True
    else:
        request.update(name=name, description=" ".join(description.split()) if description else request["task"],
                       considered=considered, expect=expect)
        if chat:
            request["chat"] = True
        if run_once:
            request.update(run_once=True, name=name or "")
    return request


def _complete_uses(request, supplied, names):
    """Count direct calls against the limit before expanding transitive dependencies."""
    listed = {n.strip().casefold() for n in supplied if isinstance(n, str)}
    added = [name for name in names if name.casefold() not in listed]
    completed = [*supplied, *added]
    try:
        request["uses"] = {h.name: h.version for h in helpers.catalogue.resolve(completed)}
    except ValueError as exc:
        message = str(exc)
        if len(completed) > helpers.MAX_USES and added and all(isinstance(n, str) for n in supplied):
            message += ". Completed uses: " + ", ".join(completed)
        raise ApiError(422, "invalid_arguments", message) from None
    if added:
        request.setdefault("uses_added", []).extend(added)


def retry_helpers(request, supplied, failure):
    """Retry only compiler-identified missing names, once at the call site."""
    if not failure or not (missing := failure.result.get("missing_helpers")):
        return False
    _complete_uses(request, [*supplied, *request.get("uses_added", [])], missing)
    return True


def relation_matches(users, description, task):
    for field, query in (("description", description), ("source_query", task)):
        if query:
            yield from ranked_tools(users, query, field=field, exact=True).nearest


def from_user(store, tool):
    """Whether a listed tool is a user pack. The harness's row tools have no file and are not."""
    return tool.name not in HARNESS_TABLE_NAMES and pack_origin(store, tool.name)[0] == "user"


def similar_tools(store: ToolStore, tools, request: dict, *, alternatives=None) -> list:
    """Rank like fields independently, so a foreign-language task cannot dilute the description."""
    spaced = (request["name"] or "").replace("_", " ")
    found = {}
    users = [t for t in tools if from_user(store, t)]
    user_names = {t.name for t in users}
    builtins = [t for t in tools if t.name not in user_names]
    eligible = user_names if alternatives is not None else {t.name for t in tools}
    for tool in relation_matches(users, request["description"], request["task"]):
        found.setdefault(tool.name, tool)
    matched = store.match_tool(request["task"]) if request["task"] else None
    described = store.match_tool(request["description"]) if request["description"] else None
    for tool in (matched, described):
        if tool is not None and tool.name in eligible:
            found.setdefault(tool.name, tool)
    if alternatives is not None:
        # The task alone determines the advisory list. Never let it displace a user candidate.
        names = [matched.name] if matched and any(t.name == matched.name for t in builtins) else []
        names.extend(t.name for t in ranked_tools(builtins, request["task"]).matches)
        alternatives.extend(list(dict.fromkeys(names))[:3])
    else:
        # This refuses code, so it compares words as written: search may join plurals, a refusal may not.
        # Built-ins have no author query. Retain the bridge catalogue fallback for ambiguous names.
        wanted = set(tool_words(request["task"] + " " + spaced, exact=True))
        for tool in ranked_tools(builtins, request["task"] + " " + spaced, exact=True).matches:
            hits = wanted.intersection(tool_words(" ".join([tool.name, tool.display_name, tool.description, *tool.applies_when]), exact=True))
            if len(hits) >= max(2, .6 * len(wanted)):
                found.setdefault(tool.name, tool)
    for query in (request["name"], spaced) if request["name"] else ():
        for tool in store.search(query):
            if tool.name in eligible:
                found.setdefault(tool.name, tool)
    return list(found.values())[:MAX_CANDIDATES]


def _reusable(revit, tools):
    single = single_use_names(getattr(revit, "new_tools", None), revit.store, tools)
    return [tool for tool in tools if tool.name not in single and not getattr(tool, "helper_error", None)]


def nearest_tools(revit, request_text: str, reason: str, named) -> list[dict]:
    """The installed tools closest to a request no tool can do: the ones the planner named,
    then the ones the duplicate guard would raise. A calling agent lists them in ``considered``."""
    store = revit.store
    tools = _reusable(revit, listed_tools(store))
    by_name = {tool.name.casefold(): tool for tool in tools}
    found = {}
    for name in named:
        tool = by_name.get(name.strip().casefold())
        if tool is not None:
            found.setdefault(tool.name, tool)
    for tool in similar_tools(store, tools, {"task": request_text or "", "description": reason, "name": ""}):
        found.setdefault(tool.name, tool)
    search = ranked_tools(tools, (request_text or "") + " " + reason)
    for tool in search.matches or search.nearest:
        found.setdefault(tool.name, tool)
    return [{**tool_row(tool), **size_fields(tool)} for tool in list(found.values())[:MAX_CANDIDATES]]


def same_code(code: str) -> str:
    """Code for the exact-duplicate check: runs of whitespace collapsed, comments left as they are."""
    return " ".join(code.split())


# -- braces that are C#, not placeholders ----------------------------------------------------------
#
# The bridge's pack format reads every {identifier} in a template as a placeholder and refuses
# one that names no declared parameter, wherever it stands: `new List<CurveLoop>{outer}` is
# refused. The author never sees that rule. The harness rewrites such braces in the template it
# saves into C# that means the same and that the bridge does not read as a placeholder, and
# renders the first run from the code exactly as it was submitted.

_INTERPOLATED = ("interpolated string literal", "interpolated verbatim string literal")
_SPACED = (CODE, "line comment", "block comment")  # whitespace inside the braces changes nothing here


def plain_braces(code: str, declared) -> tuple[list, list[str]]:
    """The {identifier} sites of ``code`` that name no declared parameter and are not holes of an
    interpolated string, as ``(start, end, name, context)``; and why the code cannot be read."""
    try:
        lexer = Lexer(code)
        tokens = list(lexer.tokens())
    except ValueError as exc:
        return [], [str(exc)]
    starts = [token.start for token in tokens]
    sites = []
    for match in PLACEHOLDER_RE.finditer(code):
        if match[1] in declared or match.start() in lexer.native_holes:
            continue
        token = tokens[bisect.bisect_right(starts, match.start()) - 1]
        sites.append((match.start(), match.end(), match[1], token.context))
    return sites, []


def shielded(code: str, declared, *, offsets=None) -> tuple[str | None, list[str]]:
    """``code`` as a pack template: every brace pair that is plain C# is rewritten so the bridge
    leaves it alone. In code and comments ``{x}`` becomes ``{ x }``; in an ordinary string literal
    the opening brace becomes its unicode escape, which is the same character to the compiler; in
    the text of an interpolated string an empty hole is put after the doubled brace."""
    sites, problems = plain_braces(code, declared)
    if problems:
        return code, []  # unreadable for the lexer: the bridge reports why when it validates the pack
    parts, position, shift = [], 0, 0
    for start, end, name, context in sites:
        if context in _SPACED:
            text = "{ " + name + " }"
        elif context == STRING:
            text = "\\u007b" + name + "}"
        elif context in _INTERPOLATED and code[start - 1:start] == "{":
            # Text of an interpolated string, written {{x}}: an empty hole after the doubled brace
            # adds nothing to the string and keeps the bridge from reading {x} as a placeholder.
            text = '{{""}' + name + "}"
        else:
            problems.append(f"{{{name}}} inside {'an' if context[:1] in 'aeiou' else 'a'} {context} cannot be kept as text in a saved tool: build that "
                            "text with string concatenation in an ordinary string literal, or declare "
                            f"{name} as a parameter")
            continue
        if offsets is not None:
            offsets.append(start + shift)
            shift += len(text) - (end - start)
        parts.append(code[position:start] + text)
        position = end
    return (None, problems) if problems else ("".join(parts) + code[position:], [])


_SAVED_BRACES = {
    **dict.fromkeys(_SPACED, re.compile(r"\{ ([A-Za-z_]\w*) \}")),
    STRING: re.compile(r"\\u007b([A-Za-z_]\w*)\}"),
    **dict.fromkeys(_INTERPOLATED, re.compile(r'(?<=\{)\{\{""\}([A-Za-z_]\w*)\}')),
}


def brace_escapes(tool, original):
    """Save offsets only when the author also wrote something that looks like a bridge escape."""
    if review_template(tool) == (original or tool.code_template):
        return None
    offsets = []
    if original:
        shielded(original, {p["name"] for p in tool.parameters}, offsets=offsets)
    return offsets


def review_template(tool, offsets=None):
    """Older packs carry only the escaped template. New ones disambiguate literal spellings."""
    code = tool.code_template
    declared = {p["name"] for p in tool.parameters}
    if offsets is None:
        offsets = getattr(tool, "brace_escapes", None)
    if offsets is not None:
        if not isinstance(offsets, list) or not all(type(i) is int for i in offsets):
            return code
        offsets = set(offsets)
    parts, position = [], 0
    try:
        for token in Lexer(code).tokens():
            pattern = _SAVED_BRACES.get(token.context)
            if not pattern:
                continue
            for match in pattern.finditer(code, token.start, token.end):
                if match[1] in declared or offsets is not None and match.start() not in offsets:
                    continue
                if token.context == STRING:
                    # A literal backslash before u007b is not a unicode escape.
                    start = match.start()
                    while start > token.start and code[start - 1] == "\\":
                        start -= 1
                    if (match.start() - start) % 2:
                        continue
                parts.extend((code[position:match.start()], "{" + match[1] + "}"))
                position = match.end()
    except ValueError:
        return code
    if not parts:
        return code
    shown = "".join(parts) + code[position:]
    # Never show a reconstruction that would produce a different installed template.
    return shown if shielded(shown, declared) == (code, []) else code


def _marked(code: str, declared) -> tuple[str, dict[str, str]]:
    """``code`` with each plain brace pair replaced by a marker the bridge passes through, and
    the text each marker stands for. A marker starts with a digit, so it is never a placeholder."""
    sites, _ = plain_braces(code, declared)
    if not sites:
        return code, {}
    stem = "0rh" + secrets.token_hex(6)
    while stem in code:
        stem = "0rh" + secrets.token_hex(6)
    parts, position, markers = [], 0, {}
    for number, (start, end, name, _context) in enumerate(sites):
        marker = f"{stem}x{number}x"
        markers[marker] = code[start:end]
        parts.append(code[position:start] + marker)
        position = end
    return "".join(parts) + code[position:], markers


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


def _size_mode(probe):
    if probe:
        return "Read-only probe mode"
    return "Unattended mode" if unattended_code.get() else "Ask mode (complete code card)"


def _too_long(code: str, *, probe=False) -> ToolOutcome | None:
    if problem := code_too_long(code, probe=probe, unattended=unattended_code.get()):
        return refused("code_too_long", f"{_size_mode(probe)}: {problem}.")


def card_size(*bodies):
    """Measure author spelling and the first run, never the appended library."""
    for body in bodies:
        lines = csharp_lines(body)
        if len(body) > CODE_CARD_CHARS or len(lines) > CODE_CARD_LINES:
            return {"characters": len(body), "lines": len(lines), "longest_line": max(map(len, lines))}


def wrapped(code):
    if len(code) > CODE_CARD_CHARS:
        return code
    try:
        result = code_literals.wrap(code, CODE_LINE_CHARS)
        if not code_too_long(result):
            return result
    except (ValueError, RecursionError):
        pass  # Leave malformed input to validation.
    return code


def installed_size(tool):
    template = review_template(tool)
    if size := card_size(template):
        return size
    if tool.parameters and all("default" in p for p in tool.parameters):
        body, *_ = _render(dict(name=tool.name, code=tool.code_template, template=tool.code_template,
                                parameters=tool.parameters))
        if body:
            return card_size(body)


def size_fields(tool):
    if size := installed_size(tool):
        return {"oversize": True, "size": size}
    return {}


def _listed(request):
    return {item.partition(":")[0].strip().casefold() for item in request["considered"]
            if not request.get("chat") or item.partition(":")[2].strip()}


def _explained(revit, request, installed):
    if not request.get("chat"):
        return False
    # A reason explicitly scoped to one installed tool only explains that tool.
    names = {t.name.casefold() for t in [*installed, *getattr(revit.store, "row_tools", ())]}
    return any(item.strip() and (":" not in item or item.partition(":")[0].strip().casefold() not in names)
               for item in request["considered"])


def _installed(revit):
    installed = revit.store.list_tools()
    work = generalization.get()
    return work.host.saves.include(installed) if work else installed


def _candidates(revit, request):
    installed = _installed(revit)
    if _explained(revit, request, installed):
        return {}
    tools = _reusable(revit, installed)
    if work := generalization.get():
        tools.extend(t for t in installed if t not in tools and work.active(t.name))
    similar = similar_tools(revit.store, tools, request)
    candidates = [t for t in tools if t.name == request["name"]]
    return {t.name: t for t in [*candidates, *similar] if pack_origin(revit.store, t.name)[0] == "user"}


async def _relation(revit, request, session, budget, profile, label):
    candidates = await asyncio.to_thread(_candidates, revit, request)
    listed = _listed(request)
    candidates = {name: tool for name, tool in candidates.items() if name.casefold() not in listed}
    if not candidates:
        return None, set(), None
    submitted = {key: request[key] for key in ("name", "description", "task", "parameters", "code")}
    brief = {"submitted": {**submitted, **helpers.library(request["uses"])},
             "candidates": [{"name": t.name, "description": t.description, "parameters": t.parameters,
                             "code": t.code_template, **size_fields(t), **helpers.library(getattr(t, "uses", {}))}
                            for t in candidates.values()]}
    work = generalization.get()
    async with (work.host.monitor_slots.slot(save=True) if getattr(work, "prepare_check", None) else nullcontext()):
        answer, _ = await monitor.ask("relation", brief, session_id=session.session_id, turn=session.turns,
                                      budget=budget, profile=profile, label=label)
    if answer is not None:
        if answer.relation == "new" and answer.tool is None:
            return None, set(candidates), None
        if answer.relation == "extension":
            if answer.tool in candidates:
                return answer.tool, set(), None
            return None, set(), refused("not_an_extension", "The target is not one of the compared user tools. "
                                        "Pass replaces with the existing tool's name and omit name.")
        if answer.relation == "same" and answer.tool in candidates:
            if (work := generalization.get()) and work.active(answer.tool):
                return answer.tool, set(), None
            tool = candidates[answer.tool]
            if not unattended_code.get() and installed_size(tool):
                return None, {tool.name}, None
            return None, set(), refused("duplicate_code", _duplicate_message(tool, request, answer.why, client=True),
                                        candidates=[{**tool_row(tool), **size_fields(tool)}])
    return None, set(), None


def _duplicate_message(tool, request, why=None, *, client=False):
    installed, proposed = getattr(tool, "uses", {}) or {}, request.get("uses", {})
    if installed != proposed and (not why or same_code(tool.code_template or "") == same_code(request["template"])):
        return (f"The installed tool {tool.name} has identical caller code but different helper versions. "
                f"Installed: {installed}. Proposed: {proposed}. To change the pins, pass replaces with "
                f"{tool.name} and omit name.")
    run = "harness_call" if client else "run"
    if why:
        return f"Use {run} with the installed tool {tool.name}. {why}"
    return f"The installed tool {tool.name} has exactly this code. Use {run} with it. Nothing new is saved."


def _label_taken(name):
    return refused("name_taken", f"The name {name} is not available for a single_use write. Omit name or use another.")


def _name_taken(name, client):
    run, write = ("harness_call", "harness_code") if client else ("run", "write_code")
    extend = (f" To extend a user tool, pass replaces: {name} and expect, and omit name." if client else "")
    return refused("name_taken", f"A tool named {name} exists. Use {run} with it if it does the task, "
                                 f"or call {write} with another name." + extend)


def _guard(revit, request: dict, *, client=False, replacement=False, considered=(), lineage=None) -> ToolOutcome | None:
    """Refuse a name that exists, code an installed tool already has, and any likely duplicate
    the caller did not list in ``considered``."""
    run, write = ("harness_call", "harness_code") if client else ("run", "write_code")
    name = request["name"]
    store = revit.store
    tools = _installed(revit)
    if not replacement and name != lineage:
        reserved = {tool.name.casefold() for tool in tools}
        if request.get("run_once") and (registry := getattr(revit, "new_tools", None)):
            reserved.update(row["name"].casefold() for row in registry.pending())
        for candidate in (request.get("label"), name):
            if candidate and (candidate.casefold() in reserved or name_taken(store, candidate)):
                return _label_taken(candidate) if candidate == request.get("label") else _name_taken(candidate, client)
    tools = _reusable(revit, tools)
    if not unattended_code.get():
        tools = [tool for tool in tools if pack_origin(store, tool.name)[0] != "user" or not installed_size(tool)]
    wanted = same_code(request.get("template") or request["code"])
    for tool in tools:
        if replacement and tool.name == name:
            continue
        if same_code(tool.code_template or "") == wanted:
            return refused("duplicate_code", _duplicate_message(tool, request, client=client),
                           candidates=[{"name": tool.name, "description": one_line(tool.description, 300),
                                        **size_fields(tool)}])
    if replacement:
        return None
    listed = _listed(request)
    listed.update(name.casefold() for name in considered)
    alternatives = request.setdefault("builtin_alternatives", []) if request.get("run_once") else None
    similar = similar_tools(store, tools, request, alternatives=alternatives)
    unseen = [] if _explained(revit, request, tools) else [tool for tool in similar if tool.name.casefold() not in listed]
    if unseen:
        advice = ("Call it with harness_call" if request.get("run_once") else
                  f"These installed tools may already do this. Use {run} with one of them")
        explain = ("give a non-empty reason in considered" if request.get("chat") else
                   "list each of them in considered as 'tool_name: why it does not fit'")
        return refused(
            "similar_tools",
            f"{advice}, or call {write} again and {explain}.",
            candidates=[{"name": tool.name, "description": one_line(tool.description, 300),
                         **size_fields(tool)} for tool in unseen])
    return None


def _code_words(template, tokens):
    """Split only the lexer's code spans. Keep each opaque literal as a single token."""
    words, literals = [], {}
    for token in tokens:
        if token.context == CODE:
            words.extend(re.findall(r"[0-9][0-9_]*\.[0-9_]+(?:[eE][+-]?\d+)?[fFdDmM]?|@?\w+|::|=>|==|!=|\?\?|\?\.|\S",
                                    template[token.start:token.end]))
        elif token.context.endswith("literal"):
            literals[len(words)] = token
            words.append('""')
    return words, literals


def _literal_element_id(words, opening):
    """Return the literal's token index, including after a compound ById document expression."""
    method = words[opening - 1]
    if method == "ElementId":
        start = opening - 2
        while start >= 2 and words[start] in (".", "::"):
            start -= 2  # qualified name
        if start < 0 or words[start] != "new":
            return None
    elif method == "ById":
        depth = 0
        for pos in range(opening + 1, len(words)):
            token = words[pos]
            if token in ("(", "[", "{"):
                depth += 1
            elif token in (")", "]", "}"):
                if not depth:
                    return None
                depth -= 1
            elif token == "," and not depth:
                opening = pos
                break
        else:
            return None
    elif method != "GetElement":
        return None
    return opening + 1


def _id_value(words, literals, pos, declared, defaults, aliases, method=None):
    """Resolve a single simple expression. Never infer an id from an unrelated number in the statement."""
    depth = 0
    while pos < len(words):
        if words[pos] in ("+", "-"):
            pos += 1
        elif words[pos] == "(":
            if (pos + 2 < len(words) and words[pos + 1] in ("int", "long", "Int32", "Int64", "uint", "short")
                    and words[pos + 2] == ")"):
                pos += 3
            else:
                pos += 1
                depth += 1
        else:
            break
    if pos >= len(words):
        return None
    word = words[pos]
    end = pos + 1
    if word == "{" and words[pos + 2:pos + 3] == ["}"]:
        name = words[pos + 1]
        if type(defaults.get(name)) not in (int, float):
            return None
        end += 2
    elif pos in literals:
        if method not in (None, "GetElement") or literals[pos].context not in (
                STRING, "verbatim string literal", "raw string literal"):
            return None
        if any(m[1] in declared for m in PLACEHOLDER_RE.finditer(word)):
            return None
    elif not re.fullmatch(r"(?:\d[\d_]*|0[xX][0-9a-fA-F_]+|0[bB][01_]+)[uUlL]*", word):
        if word not in aliases:
            return None
        pos = aliases[word]
    if depth and words[end:end + depth] != [")"] * depth:
        return None
    end += depth
    if end < len(words) and words[end] in ((")",) if method else (";", ",")):
        return pos


def hard_coded_targets(code, parameters):
    return bool(_target_sites(code, {p["name"] for p in parameters}, parameters=parameters))


def _target_sites(code, declared=(), *, coordinates_only=False, parameters=()):
    """Include numeric id defaults only when classifying a save, never as literals in a rewrite template."""
    tokens = [t for t in code_literals.tokens(code) if t.context == CODE or t.context.endswith("literal")]
    words = [code[t.start:t.end] for t in tokens]
    literals = {i: token for i, token in enumerate(tokens) if token.context != CODE}
    defaults = {p["name"]: p.get("default") for p in parameters}
    aliases = {}
    groups = []
    targets, coordinates = set(), set()
    for i, word in enumerate(words):
        previous = words[i - 1] if i else ""
        if word == "=" and previous.isidentifier() and not coordinates_only:
            value = _id_value(words, literals, i + 1, declared, defaults, aliases)
            if value is None:
                aliases.pop(previous, None)
            else:
                aliases[previous] = value
        if word == "(":
            if not coordinates_only and i and (start := _literal_element_id(words, i)) is not None:
                arg = _id_value(words, literals, start, declared, defaults, aliases, previous)
                if arg is not None:
                    targets.add(tokens[arg].start)
            groups.append(previous in ("XYZ", "Pt", "LoopOf") or bool(groups and groups[-1]))
        elif word == "{":
            # new[] {...}, new double[,] {...}, double[] a = {...}, nested rows.
            groups.append(previous == "]" or (previous == "=" and i >= 3 and words[i - 3] == "]")
                          or bool(groups and groups[-1] and previous in ("{", ",")))
        elif word == "[":
            groups.append(False)
        elif word in (")", "]", "}"):
            if groups:
                groups.pop()
        elif groups and groups[-1] and previous != "." and re.fullmatch(
                r"\d{4,}(?:\.\d+)?(?:[eE][+-]?\d+)?[fFdDmMuUlL]*", word.replace("_", "")):
            coordinates.add(tokens[i].start)
    if len(coordinates) >= 3:
        targets.update(coordinates)
    return targets


def flagged_coordinates(template):
    """A hint must never change the result of checking an invalid or oversized submission."""
    if len(template) > CODE_PROBE_CHARS:
        return False
    try:
        return bool(_target_sites(template, coordinates_only=True))
    except (ValueError, RecursionError):
        return False


def scene_literals(code, declared=(), *, parameters=()):
    """Group the detector's exact tokens by one-based C# line, in source order."""
    sites = _target_sites(code, declared, parameters=parameters)
    if not sites:
        return {}
    starts = [0, *(m.end() for m in re.finditer(r"\r\n|[\r\n\x85\u2028\u2029]", code))]
    lines = {}
    for token in code_literals.tokens(code):
        if token.start in sites:
            number = bisect.bisect_right(starts, token.start)
            value = code[token.start:token.end]
            if value == "{" and (slot := PLACEHOLDER_RE.match(code, token.start)):
                value = slot[0]
            lines.setdefault(number, []).append(value)
    return lines


def scene_defaults(code, parameters):
    """Report checks on model measurements and exit guards on document identity."""
    names = {p["name"] for p in parameters if type(p.get("default")) in (int, float)
             and not re.search(r"toler|(?:^|_)(?:tol|eps|epsilon)(?:$|_)", p["name"], re.I)}
    strings = {p["name"] for p in parameters if isinstance(p.get("default"), str)}
    starts = [m.end() for m in re.finditer(r"\r\n|[\r\n\x85\u2028\u2029]", code)]
    used = scene_inputs.Caller(code).identity_defaults(strings, starts) if strings else {}
    if not names:
        return [{"name": name, "line": line} for name, line in used.items()]
    spans = [t for t in code_literals.tokens(code) if t.context == CODE]
    words = [code[t.start:t.end] for t in spans]
    aliases, other = {}, set()
    depth = guard = clause_start = 0
    for i, word in enumerate(words):
        if word == "(":
            depth += 1
            if i and words[i-1] == "if":
                guard, clause_start = depth, i + 1
        elif word == ")":
            if depth == guard:
                guard = 0
            depth -= 1
        if word in ("||", "&&"):
            clause_start = i + 1
        if word in names and i and words[i-1] == "{" and words[i+1:i+2] == ["}"]:
            if i >= 3 and words[i-2] == "=" and words[i+2:i+3] == [";"]:
                aliases[words[i-3]] = word
                continue
            name = word
        elif word in aliases and words[i-1] != ".":
            name = aliases[word]
        else:
            continue
        if not guard:
            other.add(name)
            continue
        left = clause_start
        right = i
        while right + 1 < len(words) and words[right+1] not in ("||", "&&", ";", "throw"):
            right += 1
        clause = words[left:right+1]
        if not any(w in ("==", "!=", "<", ">", "<=", ">=") for w in clause):
            other.add(name)
        elif any(re.search(r"count|length|area|width|height|volume|perimeter|distance|m2|m3|asdouble", w, re.I)
                 for j, w in enumerate(clause, left) if j != i):
            used.setdefault(name, bisect.bisect_right(starts, spans[i].start) + 1)
        # Range checks on the same input are still guards, not uses in the generated geometry.
    return [{"name": name, "line": line} for name, line in sorted(used.items(), key=lambda item: item[1])
            if name not in other]


def scene_pattern(code):
    sites = _target_sites(code)
    return tuple("#" if t.start in sites else code[t.start:t.end] for t in code_literals.tokens(code)
                 if t.context == CODE or t.context.endswith("literal"))


def lineage_match(work, args):
    """Exact name or the same operation with different fixed scene targets."""
    name = args.get("replaces") or args.get("name")
    if name and work.active(name):
        return name
    if args.get("replaces"):
        return None
    store = current().revit.store
    pattern = None
    for path in store.user_dir.glob("*.generalizing"):
        if not work.active(path.stem):
            continue
        tool = store.load(path.stem)
        if tool is None:
            continue
        if tool.source_query == args.get("task") and tool.description == args.get("description"):
            return tool.name
        pattern = pattern or scene_pattern(args["code"])
        if pattern == scene_pattern(tool.code_template):
            return tool.name


def _constant_literals(template, tokens):
    """Locate literals that cannot read the argument array. Ignore comment and literal contents."""
    words, literals = _code_words(template, tokens)

    # Matching groups let a delimiter inside a nested expression stay local to it.
    ends, parent = code_literals.groups(words)

    def until(start, delimiters):
        end = start
        while end < len(words) and words[end] not in delimiters and words[end] not in (")", "]", "}"):
            end = ends.get(end, end) + 1
        return end

    def conditional_assignment(start, end):
        # A colon after the RHS belongs to the '?' before the assigned name. A
        # nullable parameter can have a conditional default with its own '?'.
        nested = 0
        while start < end:
            if words[start] == "?":
                nested += 1
            elif words[start] == ":":
                if not nested:
                    return True
                nested -= 1
            start = ends.get(start, start) + 1
        return False

    def static_end(i):
        # Skip the signature (including parameter and type parameter lists). Both
        # local functions and anonymous functions can have a block or an expression.
        body = until(i + 1, {"=>", "{", ";"})
        if words[body:body + 1] == ["=>"]:
            body += 1
        if body in ends and words[body] == "{":
            return ends[body]
        ternaries = 0
        while body < len(words):
            word = words[body]
            if word in (",", ";", ")", "]", "}") or (word == ":" and not ternaries):
                break
            if word == "?":
                ternaries += 1
            elif word == ":":
                ternaries -= 1
            elif word == "<":
                # A generic invocation may have a comma before its arguments.
                close = body + 1
                depth = 1
                while close < len(words) and words[close] not in (";", "=>", "}", ":", '""'):
                    if words[close] == "?" and words[close + 1:close + 2] not in ([","], [">"], ["["]):
                        break  # a conditional expression, not a nullable type argument
                    depth += (words[close] == "<") - (words[close] == ">")
                    if not depth:
                        body = close
                        break
                    close = ends.get(close, close) + 1
            body = ends.get(body, body) + 1
        return body

    protected = set()
    stop = 0
    attribute_end = -2
    switch_bodies = set()
    for i, word in enumerate(words):
        before = words[i - 1] if i else ""
        if word == "static":
            stop = max(stop, static_end(i))
        elif word == "const":
            stop = max(stop, until(i + 1, {";"}))
        elif word == "case":
            stop = max(stop, until(i + 1, {":", ";", "when"}))
        elif word == "is":
            stop = max(stop, until(i + 1, {",", ";", "?", "??", ":", "&", "|", "^", "==", "!=", "=>", "when",
                                           "from", "in", "select", "group", "by", "into", "join", "on", "equals",
                                           "let", "orderby", "where"}))
        elif word == "{" and before == "switch":
            switch_bodies.add(i)
            stop = max(stop, until(i + 1, {"=>", "when"}))
        elif word == "," and parent.get(i) in switch_bodies:
            # A comma in a generic call in the previous arm's result is not an arm separator.
            end = until(i + 1, {"=>", "when", ","})
            if end < len(words) and words[end] in ("=>", "when"):
                stop = max(stop, end)
        elif word == "[" and i in ends and (before in ("", "{", "}", ";", "(", ",", "=", "=>", "return")
                                            or i - 1 == attribute_end):
            # Attribute sections precede a declaration, a lambda or another attribute.
            after = words[ends[i] + 1:ends[i] + 2]
            if after and (after[0] in ("(", "[") or re.match(r"@?\w", after[0])):
                attribute_end = ends[i]
                stop = max(stop, attribute_end)
        elif word == "=" and i >= 2 and (group := parent.get(i)) is not None and words[group] == "(":
            # A typed name in a parameter list. An assignment argument has no type;
            # for/using/fixed declarations initialize ordinary runtime variables.
            if (re.fullmatch(r"@?\w+", before) and words[i - 2] != "let" and
                    (re.fullmatch(r"@?\w+", words[i - 2]) or words[i - 2] in ("]", ">", "?", "*", ")"))
                    and (not group or words[group - 1] not in ("for", "using", "fixed"))):
                end = until(i + 1, {",", ";"})
                if words[i - 2] != "?" or not conditional_assignment(i + 1, end):
                    stop = max(stop, end)
        if i in literals:
            token = literals[i]
            if i < stop or _UTF8_SUFFIX.match(template, token.end):
                protected.add(token.start)
    return protected


def _bind_strings(template, parameters):
    """Use the add-in's argument array for string slots in a validated first-run template."""
    references = {}
    for index, param in enumerate(parameters):
        value = param["default"]
        reference = f"(string)parameters[{index}]"
        if isinstance(value, str) and len(escape_param_value(value)) > len(reference):
            references[param["name"]] = reference
    parts = []
    tokens = list(Lexer(template).tokens())
    constants = _constant_literals(template, tokens)
    for token in tokens:
        text = template[token.start:token.end]
        if token.context == STRING:
            terms = []
            start = 1
            for slot in PLACEHOLDER_RE.finditer(text):
                if slot[1] in references:
                    if token.start in constants:
                        raise ValueError(f"A long value cannot go into a constant or capture the argument array "
                                         f"inside a static function: parameter {slot[1]}. Use a shorter value "
                                         "or pass the value to the function.")
                    if start < slot.start():
                        terms.append('"' + text[start:slot.start()] + '"')
                    terms.append(references[slot[1]])
                    start = slot.end()
            if terms:
                if start < len(text) - 1:
                    terms.append('"' + text[start:-1] + '"')
                text = "(" + " + ".join(terms) + ")"
        parts.append(text)
    return "".join(parts)


class _RenderStore(ToolStore):
    """Use the bridge's parameter renderer without writing even a temporary tool."""
    def __init__(self, tool):
        self.tool = tool

    def load(self, name):
        return self.tool if name == self.tool.name else None


def _pack(name, template, parameters):
    return normalize_pack({"schema_version": PACK_SCHEMA_VERSION, "version": "1.0.0",
                           "name": name, "code_template": template, "parameters": parameters})


def wire_problems(code, parameters, *, probe=False):
    """Include independent parameter and template errors in a schema refusal."""
    problems = []
    rows = _parameters(parameters, problems, client=True, extending=False)
    return problems + pack_problems(code, rows, probe=probe)


def pack_problems(code, parameters, *, probe=False):
    """Run only the pure checks on usable fields of an otherwise malformed request."""
    if not isinstance(parameters, list):
        parameters = []
    rows = []
    for item in parameters[:MAX_PARAMETERS]:
        if not isinstance(item, dict):
            continue
        row = {k: v for k, v in item.items() if k in PARAMETER_KEYS}
        if not isinstance(row.get("name"), str) or not _IDENTIFIER.fullmatch(row["name"]):
            row["name"] = ""
        if not isinstance(row.get("unit"), str):
            row.pop("unit", None)
        rows.append(row)
    declared = {p["name"] for p in rows}
    template, problems = shielded(code, declared) if not probe else (None, [])
    if template is None:
        template, _ = _marked(code, declared)
    return problems + validate_pack(_pack("probe", template, rows))


def _render(request: dict):
    """Validate and render the defaults in memory. Preserve plain C# braces in the first run.
    Only a proposed tool also has a shielded template to check for later runs."""
    declared = {item.get("name") for item in request["parameters"] if isinstance(item.get("name"), str)}
    marked, markers = _marked(request["code"], declared)

    def rendered(template):
        data = _pack(request.get("name") or "probe", template, request["parameters"])
        if errors := validate_pack(data):
            return None, [], ["invalid capability pack: " + "; ".join(errors)]
        tool = SolidifiedTool(**data)
        code, problems = _RenderStore(tool).render(tool.name, {})
        return code, tool.parameters, problems

    def restore(body):
        if body is not None:
            for marker, text in markers.items():
                body = body.replace(marker, text)
        return body

    inline, parameters, problems = rendered(request.get("template", marked))
    code = inline
    if code is not None and not problems and markers:
        if "template" in request:
            code, _, problems = rendered(marked)
        else:
            inline = restore(inline)
        code = restore(code)
    values = []
    # Prefer the existing string argument binding for large expansions. A line
    # too long for display alone must never disqualify a probe or unattended run.
    if code is not None and not problems and parameters and code_too_long(code):
        try:
            bound = _bind_strings(marked, parameters)
        except ValueError as exc:
            if _too_long(code, probe=request.get("probe", False)):
                return None, inline, parameters, [], [str(exc)]
            bound = marked
        if bound != marked:
            code, _, problems = rendered(bound)
            code = restore(code)
            values = [p["default"] for p in parameters]
    return code, inline, parameters, values, problems


def _diagnostic(d):
    prefix = f"in_helper: {d['in_helper']}, " if d.get("in_helper") else ""
    return one_line(prefix + f"line {d.get('line')}, column {d.get('column')}: {d.get('id')} {d.get('message')}"
                    + (" (in the wrapper, not your code)" if d.get("in_wrapper") else ""), 240)


def _check_request(args, *, probe=False):
    if secret_in(args, current().known_secrets()):
        return refused("secret_in_code", "The request contains a configured key value. Nothing was proposed. "
                                         "Never put a key in code, a task, a name, a description, a default or a "
                                         "reason: saved tools and the ledger are kept on disk.")
    if problem := _too_long(args["code"], probe=probe):
        return problem
    _, taken = helpers.identifiers(args["code"])
    if taken:
        return refused("helper_name_taken", "Reserved base helper: " + ", ".join(sorted(taken))
                       + ". Rename your function or list it in uses instead of declaring it.")


@dataclass
class RenderedCode:
    source: helpers.Source
    parameters: list[dict]
    values: list
    uses_added: tuple[str, ...] = ()
    auto_fixed: tuple[str, ...] = ()

    @property
    def code(self):
        return self.source.code


_EXTERNAL_CALLS = frozenset("""
Save SaveAs SaveAsCloudModel SaveCloudModel OpenDocumentFile OpenAndActivateDocument Close Print SubmitPrint
PostCommand SynchronizeWithCentral ReloadLatest RelinquishOwnership NewProjectDocument NewFamilyDocument
NewConceptualMassDocument WriteJournalComment LoadAddIn SaveToCentral CopyModel WriteTransmissionData
CheckoutElements CheckoutWorksets LoadFamily LoadFamilySymbol LoadFrom
""".split())
_EXTERNAL_TYPES = frozenset("""
File FileInfo FileStream FileSystem Directory DirectoryInfo FileSystemInfo FileSystemWatcher StreamReader
StreamWriter DriveInfo BinaryReader BinaryWriter ZipFile Process ProcessStartInfo
""".split())
_APPLICATIONS = {"Application", "UIApplication"}
_ASSIGNMENTS = {"=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>=", ">>>=", "??=", "++", "--"}


def probe_careful(source):
    """Test the deletion rule in isolation, with the same pins as an agent probe."""
    return _probe_effect(source.code, source=source, deletion_only=True)


def room_cleanup(helper):
    key = (helper.name, helper.version)
    return (helper.name == "CircuitLoops" and helper.version in (1, 2)
            and helper is helpers.catalogue.versions.get(key)
            and helpers.SHIPPED_BODIES.get(key) == hashlib.sha256(helper.body.encode()).hexdigest())


def _probe_effect(code, *, source=None, deletion_only=False):
    """Inspect executable tokens, including interpolation expressions. Map diagnostics
    back to the caller or the helper that owns the physical line."""
    lexer = code_literals.ExpressionLexer(code)
    lines = [m.end() for m in re.finditer(r"\r\n|[\r\n\x85\u2028\u2029]", code)]
    words, locations = [], []
    try:
        spans = list(lexer.tokens())
        for offset, body, parts in [(0, code, spans), *((pos, expr, Lexer(expr).tokens())
                                                      for pos, expr in lexer.expressions)]:
            for part in parts:
                if part.context != CODE:
                    continue
                # Decode identifier escapes only after separating comments and literals.
                text = _readable(body[part.start:part.end])
                first = bisect.bisect_right(lines, offset + part.start) + 1
                breaks = [m.end() for m in re.finditer(r"\r\n|[\r\n\x85\u2028\u2029]", text)]
                for token in code_literals.tokens(text):
                    words.append(text[token.start:token.end].removeprefix("@"))
                    locations.append(first + bisect.bisect_right(breaks, token.start))
            words.append(";")
            locations.append(None)
    except (ValueError, RecursionError) as exc:
        pos = getattr(exc, "pos", 0)
        token = ascii(code[pos:pos + 1]) if pos < len(code) else "end of source"
        return f"unreadable code (token {token}, line {bisect.bisect_right(lines, pos) + 1}). Correct the C# syntax"

    def location(i):
        row = {"line": locations[i]}
        return source.diagnostic(row) if source else row

    def effect(why, i):
        row = location(i)
        helper = f" in helper {row['in_helper']}" if "in_helper" in row else ""
        return f"{why} (token {words[i]}{helper}, line {row['line']})"

    documents = {"document", "Document", "doc", "d"}
    aliases = _APPLICATIONS | {"app", "uiapp", "uiApp", "application", "uiApplication"}
    assigned = set()
    targets = []
    application = prefix = False
    for i, word in enumerate(words):
        if word == ";":
            assigned.clear()
            targets.clear()
            application = prefix = False
            continue
        previous = words[i - 1] if i else ""
        following = words[i + 1]
        if source:
            if word == "Document" and following.isidentifier():
                documents.add(following)
            if word == "=" and previous.isidentifier():
                # Direct copies and Revit's .Document property both yield a document.
                end = i + 1
                while end + 2 < len(words) and words[end + 1] in (".", "?.") and words[end + 2].isidentifier():
                    end += 2
                if (end == i + 1 and following in documents) or words[end] == "Document":
                    documents.add(previous)
            if word == "Delete" and previous in (".", "?."):
                receiver = i - 2
                while receiver >= 0 and words[receiver] in ("!", ")"):
                    receiver -= 1
                if receiver >= 0 and words[receiver] in documents:
                    helper = location(i).get("in_helper")
                    # Only the actual packaged objects may clean up temporary rooms.
                    if not (helper == "CircuitLoops" and any(room_cleanup(h) for h in source.functions)):
                        return effect("Revit document deletion", i)
        if deletion_only:
            continue
        if word in _EXTERNAL_TYPES or word == "GetTempFileName" or (word == "IO" and previous in (".", "::")):
            return effect("file or process APIs", i)
        if previous in (".", "?.", "::"):
            if (word in _EXTERNAL_CALLS or word.startswith(("Export", "Reload"))
                    or words[i - 2] == "ModelPathUtils" and word.startswith(
                        ("Write", "Save", "Copy", "Move", "Delete", "Create", "Set", "Rename", "Replace", "Upload"))):
                return effect("an operation outside the rollback transaction", i)
        # A parenthesized lvalue or tuple may contain the target at any depth.
        if word == "(":
            targets.append(False)
        elif word == ")" and targets and targets.pop():
            if following in _ASSIGNMENTS:
                return effect("an application setting change", i + 1)
            if targets:
                targets[-1] = True
        if word in _APPLICATIONS and following.isidentifier():
            aliases.add(following)  # typed locals and function arguments
        if word == "=" and previous.isidentifier():
            assigned.add(previous)
        if word in aliases:
            # Include inferred locals, copies, casts and constructor results.
            aliases.update(assigned)
            application = True
        if word in ("++", "--"):
            prefix = True
        if application and previous in (".", "?.", "{", ","):
            if targets and word.isidentifier():
                targets[-1] = True
            setter = following == "(" and word.startswith(("set_", "Set"))
            if following in _ASSIGNMENTS or setter or prefix:
                return effect("an application setting change", i)


def _probe_local(code):
    """The bridge reserves 'dynamic' even as a local name. Rename only a simple
    declared local and unambiguous references. Review and compile the same body."""
    if "dynamic" not in code or "_local0" in _readable(code):
        return code
    try:
        tokens = [t for t in code_literals.tokens(code) if t.context == CODE]
    except (ValueError, RecursionError):
        return code  # Keep malformed source intact for the sandbox and compiler.
    words = [code[t.start:t.end] for t in tokens]
    sites = [i for i, word in enumerate(words) if word in ("dynamic", "@dynamic")]
    if not sites:
        return code
    first = sites[0]
    if not (first and words[first - 1] in ("var", "bool", "int", "long", "float", "double", "string", "object")
            and words[first + 1:first + 2] == ["="]):
        return code
    for i in sites[1:]:
        if (words[i - 1] not in ("return", "=", "+", "-", "*", "/", "!", "&&", "||", "=>")
                or i + 1 == len(words) or words[i + 1].isidentifier()):
            return code  # ambiguous type, projected name or member
    for i in reversed(sites):
        t = tokens[i]
        code = code[:t.start] + "_local0" + code[t.end:]
    return code


async def _review(request, *, probe=False) -> RenderedCode | ToolOutcome:
    code, inline, parameters, values, problems = await asyncio.to_thread(_render, request)
    if problems or code is None:
        return refused("invalid_tool", one_line("; ".join(problems) or "the code could not be rendered", 1200)
                       + " Every parameter needs a default: the first run uses the defaults. {name} is a "
                         "placeholder only when name is a declared parameter: put it inside an ordinary string "
                         "literal, or bare for a number or boolean. Any other braces are plain C#.")
    # A rewrite also needs probe safety checks, but must still fit on a card.
    if long := _too_long(code, probe=request.get("probe", False)):
        return long
    is_probe = request.get("probe", False)
    if is_probe:
        code, inline = _probe_local(code), _probe_local(inline)
    source = helpers.Source(code, helpers.pinned(request.get("uses", {})))
    combined = source.code
    limit = combined_limit(probe=is_probe)
    if len(combined) > limit:
        largest = sorted(source.functions, key=lambda h: len(h.body), reverse=True)
        sizes = ", ".join(f"{h.name} {len(h.body)}" for h in largest)
        return refused("code_too_long", f"{_size_mode(is_probe)}: code with helpers has {len(combined)} characters, limit {limit}. "
                       f"Caller {len(code)}, helper bodies (plus one newline each) {sizes}. "
                       "Drop unused helpers or split the work.")
    if source.functions and secret_in(combined, current().known_secrets()):
        return refused("secret_in_code", "The combined source contains a configured key value.")
    for body in dict.fromkeys((inline, source.body)):
        candidate = helpers.Source(body, source.functions)
        safe, warnings = await asyncio.to_thread(sandbox.review, candidate.code)
        if not safe:
            return refused("blocked_code", "The sandbox review refused this code: " + one_line("; ".join(warnings), 600))
        if probe and (why := await asyncio.to_thread(_probe_effect, candidate.code, source=candidate)):
            return refused("probe_refused", f"A probe cannot run {why}. Remove this operation and retry.", reason=why)
    return RenderedCode(source, parameters, values, tuple(request.get("uses_added", ())))


async def _compile(rendered: RenderedCode, *, client=False, repair=None, regions=None) -> ToolOutcome | None:
    checker = code_checker(current().revit)
    if checker is None:
        return refused("unsupported_addin", CANNOT_COMPILE)
    check = await checker(rendered.code, rendered.values)
    if not isinstance(check, dict) or check.get("checked") is not True:
        reason = one_line((check.get("reason") if isinstance(check, dict) else None) or "no reason given", 300)
        return refused("not_compiled", f"The add-in did not compile-check this code ({reason}). " + CANNOT_COMPILE)
    if check.get("blocked"):
        return refused("blocked_code", "The sandbox review refused this code: "
                       + one_line("; ".join(map(str, check.get("warnings") or [])), 600))
    if check.get("compiled") is not True:
        hints = [one_line(h.get("text"), 300) for h in (check.get("hints") or [])[:3] if isinstance(h, dict)]
        source = rendered.source
        rows = [source.diagnostic(d) for d in check.get("diagnostics") or [] if isinstance(d, dict)]
        rows.sort(key=lambda d: d.get("severity") != "error")
        # A method group, for example, has no call parentheses in the caller.
        pins = source.pins
        missing = []
        for row in rows:
            if row.get("id") != "CS0103" or row.get("in_helper") or row.get("in_wrapper"):
                continue
            name = row.get("symbol")
            if isinstance(name, str) and name in helpers.catalogue.latest and name not in pins and name not in missing:
                missing.append(name)
        if missing:
            hints.insert(0, "Add these base helper names to uses: " + ", ".join(missing))
        defect = next((d["in_helper"] for d in rows if d.get("in_helper") and d.get("severity") == "error"), None)
        write = "harness_code" if client else "write_code"
        message = (f"Base helper {defect} failed to compile. This is a harness defect." if defect else
                   f"The code does not compile. Fix it and call {write} again.")
        diagnostics = []
        work = generalization.get()
        apply_hints = client and not (work and work.host.chat_opt_out)
        show_hints = apply_hints and not ablation.skipped("no-context", "compile_hints")
        if apply_hints and not show_hints:
            hints = []
        for row in rows[:MAX_DIAGNOSTICS]:
            hint = api_hints.action(row) if show_hints else None
            if isinstance(hint, api_hints.Replace):
                hint = hint.hint or None
            if isinstance(hint, str):
                diagnostics.append(dict(id=row["id"], line=row.get("line"), column=row.get("column"),
                                        message=_diagnostic(row), hint=hint))
            else:
                diagnostics.append(_diagnostic(row))
        if repair and apply_hints:
            await asyncio.to_thread(repair.locate, source.body, rows, regions)
        return refused("compile_failed", message, diagnostics=diagnostics,
                       hints=hints, **({"in_helper": defect} if defect else {}),
                       **({"missing_helpers": missing} if missing else {}))


async def prepare_probe(args) -> RenderedCode | ToolOutcome:
    """Check a read without consulting installed tools or constructing an executable card."""
    request = await asyncio.to_thread(arguments, {k: v for k, v in args.items() if k not in PROBE_IGNORED},
                                      client=True, probe=True)
    if problem := _check_request(args, probe=True):
        return problem
    repair = api_hints.Repair(args)
    for attempt in range(2):
        rendered = await _review(request, probe=True)
        failure = rendered if isinstance(rendered, ToolOutcome) else await _compile(rendered, client=True, repair=repair)
        retry = repair.retry(request, failure)
        if attempt or not (retry_helpers(request, args.get("uses", []), failure) or retry):
            if failure and request.get("uses_added"):
                failure.result["uses_added"] = request["uses_added"]
            if not failure:
                rendered.auto_fixed = tuple(repair.changes)
            return failure or rendered


def _required_brief(request, rendered, lineage, context, designer_request):
    saved = SavedTool(name=request["name"] or lineage or "", description=request["description"],
                      code_template=request["template"], parameters=rendered.parameters, uses=rendered.source.pins)
    brief = {"task": request["task"], "tool": saved.name, "why": careful_code(rendered.source.code) or "written code",
             "expect": [item.model_dump() for item in request["expect"] or ()],
             **monitor.written_facts(saved, rendered.source, request["code"], lineage, run_once=request.get("run_once"))}
    if context:
        brief[monitor.ACCOUNT] = context
    if designer_request:
        brief["designer_request"] = designer_request
    return monitor.required_size(brief)


async def propose(args, session, *, fingerprint=None, document_id=None, stamp=None, client_options=None,
                  context=None, profile=None, label=None) -> ToolOutcome:
    """Run the guard and the checks. A refusal is a tool result; success carries the card's event."""
    client = client_options is not None
    infer = client and getattr(current().models, "monitor_configured", False)
    work = generalization.get()
    run_once = bool(client and work and work.host.runs_once(args, getattr(work, "prepare_check", None)))
    if run_once and isinstance(name := args.get("name"), str):
        # Base helper names may also be invalid snake_case. Report the reservation first.
        if any(name.casefold() == helper.casefold() for helper in helpers.catalogue.latest):
            return _label_taken(name)
    request = await asyncio.to_thread(arguments, args, client=client, infer=infer, run_once=run_once,
                                      chat=bool(client and work and work.host.chat_approval))
    if problem := _check_request(args):
        return problem
    repair = api_hints.Repair(args) if client else None
    for attempt in range(2):
        result = await _proposal(args, session, request.copy(), client_options=client_options, infer=infer,
                                 fingerprint=fingerprint, document_id=document_id, stamp=stamp,
                                 context=context, profile=profile, label=label, repair=repair)
        retry = repair and not result.spec_event and repair.retry(request, result)
        if attempt or not client or not (retry_helpers(request, args.get("uses", []), result) or retry):
            if not result.spec_event and request.get("uses_added"):
                result.result["uses_added"] = request["uses_added"]
            return result


async def _proposal(args, session, request, *, client_options, infer, fingerprint, document_id, stamp,
                    context, profile, label, repair=None):
    client = client_options is not None
    declared = {item.get("name") for item in request["parameters"] if isinstance(item.get("name"), str)}
    original = request["code"]
    if unattended_code.get():
        request["code"] = await asyncio.to_thread(wrapped, original)
    request["template"], unkept = shielded(request["code"], declared)
    if unkept:
        return refused("invalid_tool", one_line("; ".join(pack_problems(request["code"], request["parameters"])), 1200))
    if client and args.get("replaces") and any(p.get("default") is None for p in request["parameters"]):
        return refused("not_an_extension", evolution.MISSING_DEFAULT)
    # Validate the submitted pack before even a monitor-assisted duplicate comparison.
    rendered = await _review(request, probe=bool(getattr(generalization.get(), "prepare_check", None)))
    if isinstance(rendered, ToolOutcome):
        return rendered
    revit = current().revit
    target = args.get("replaces") if client else None
    if not target and request["name"] and request["name"].casefold() in getattr(revit.store, "hidden_names", ()):
        # A relation verdict could otherwise redirect a reserved name to a visible tool.
        return refused("name_taken", f"The name {request['name']} is not available. Call harness_code with another name.")
    work = generalization.get()
    run_once = request.get("run_once", False)
    if run_once:
        request["label"] = request["name"] or None
        request["name"] = "run_once_" + code_digest(rendered.source.body)[:12]
    lineage = work.lineage if work and client and not target and not run_once else None
    if unattended_code.get():
        limit = monitor.MONITOR_BRIEF_CHARS * 3 // 4
        measured = await asyncio.to_thread(_required_brief, request, rendered, lineage, context,
                                           session.request_text if not client else None)
        if measured > limit:
            return refused("code_too_long", f"The required monitor brief has {measured} characters, "
                           f"limit {limit} of {monitor.MONITOR_BRIEF_CHARS}. Shorten the code or split the work.")
    if not lineage and not run_once:
        sites = await asyncio.to_thread(scene_literals, original, declared)
        if sites:
            where = "; ".join(f"line {n} ({', '.join(values)})" for n, values in sites.items())
            return refused("scene_literal", f"Fixed scene targets on {where}. Use LevelByName, TypeByName, "
                           "MaterialByName, a declared parameter or read the element in this code.")
    active_replacement = bool(target and work and work.active(target))
    replacement, considered = None, set()
    if target is None and infer and not lineage and not run_once:
        target, considered, refusal = await _relation(revit, request, session, client_options.monitor_budget, profile, label)
        if refusal:
            return refusal
        if target and work and (active := work.active(target)):
            if choice := work.choice(target, active):
                return refused("tool_generalizing", choice["text"], choice=choice)
            lineage, target = target, None
            work.lineage_token = active["token"]
    if lineage:
        request["name"] = request["name"] or lineage
    if target is not None:
        if work:
            await work.host.saves.wait(work, {target.casefold()})
        try:
            replacement, _, _ = await asyncio.to_thread(evolution.extension_target, revit, target, request["name"],
                                                        request["parameters"], allow_single=active_replacement)
        except (ValueError, OSError) as exc:
            if not args.get("replaces") and request["name"] and request["name"] != target and isinstance(exc, ValueError):
                considered.add(target)
                request["considered"] = [*request["considered"], f"{target}: {one_line(exc, 300)}"]
            else:
                return refused("not_an_extension", one_line(exc, 400) if isinstance(exc, ValueError) else
                               "Cannot read the installed tool. Check its file and retry when readable.")
        if replacement:
            request["name"] = target
            if not request["expect"]:
                return refused("expect_required", "Every replaces requires expect. " + EXPECT_HELP)
    if not request["name"]:
        raise ValueError("Give name for a new tool or replaces for an extension.")
    if any(p.get("default") is None for p in request["parameters"]):
        raise ValueError("Every parameter needs a default: the first run uses the defaults.")
    revit.require_tool_name(request["name"])
    if not await writes_code(revit):
        return refused("unsupported_addin", CANNOT_COMPILE)
    if duplicate := await asyncio.to_thread(_guard, revit, request, client=client, replacement=bool(replacement),
                                           considered=considered, lineage=lineage):
        return duplicate
    alternatives = request.get("builtin_alternatives", [])
    if alternatives and ablation.skipped("no-context", "builtin_alternatives"):
        alternatives = []  # Advice on which built-in to use instead, not a check.
    spec = CodeSpec(task=request["task"], parameters=[], card_hint=session.entry.card_hint, replacement=replacement,
                    uses_added=list(rendered.uses_added), run_once=run_once, label=request.get("label"),
                    single_body=args.get("single_body") is True,
                    auto_fixed=repair.changes if repair else [],
                    builtin_alternatives=alternatives,
                    generalizing=lineage, active_replacement=active_replacement,
                    lineage_token=work.lineage_token if lineage else None,
                    action={"kind": "execute_code", "code": rendered.source.body, "code_parameters": rendered.values},
                    save={"name": request["name"], "description": request["description"],
                          "code_template": request["template"], "parameters": rendered.parameters,
                          "uses": rendered.source.pins},
                    snapshot_fingerprint=fingerprint, snapshot_document_id=document_id, snapshot_document_state=stamp,
                    language=session.language or "en", expect=request["expect"])
    try:
        check_prompt_size(spec, None, current().known_secrets())
        event = single_card(spec, {"errors": [], "reconcile": {"ready": True},
                                   "run": "confirm", "run_reason": "lean_needs_person"})
    except ApiError as exc:
        return refused(exc.payload["error"], str(exc))
    if failure := await _compile(rendered, client=client, repair=repair):
        return failure
    if fingerprint is None:
        entry = await project_snapshot(fresh=True)
        spec.snapshot_fingerprint = entry.value.fingerprint
        spec.snapshot_document_id = entry.value.document.get("document_id")
        spec.snapshot_document_state = entry.observed
        try:
            event = single_card(spec, event)
        except ApiError as exc:
            return refused(exc.payload["error"], str(exc))
    if not spec.snapshot_fingerprint or not spec.snapshot_document_id:
        return refused("revit_unreachable", "Could not identify the project for the code card.")
    errors = spec.validation_errors()
    if errors:
        return refused("invalid_spec", one_line("; ".join(e.message for e in errors), 600))
    session.author_template = request["code"] if request["template"] != request["code"] else None
    if run_once:
        session.author_template = original
        return ToolOutcome({"accepted": True, "note": "Run once without saving a tool."}, spec_event=event)
    note = f"A successful run is saved as tool {request['name']}."
    if unattended_code.get() and not lineage:
        if warning := size_warning(request["code"], spec.action.code):
            note += " " + warning
    return ToolOutcome({"accepted": True, "note": note}, spec_event=event)


def size_warning(*bodies):
    for body in bodies:
        if problem := code_too_long(body):
            return f"Over ask-mode limits ({problem}). Callable only unattended until condensed."


def _failure(exc: Exception) -> str:
    detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
    return one_line(f"{type(exc).__name__}: {detail}", 240)


def _substitute(saved, sites, answer, offsets, grounds, dropped, targets):
    """Validate the whole partition before editing. Only lexer offsets and original values enter the template."""
    parameters = list(saved.parameters)
    names = {p["name"] for p in parameters}
    if not answer.parameters or len(parameters) + len(answer.parameters) > MAX_PARAMETERS:
        raise ValueError("No additions or too many parameters")
    indices = [*answer.leave, *(i for p in answer.parameters for i in p.candidates)]
    if sorted(indices) != list(range(1, len(sites) + 1)):
        raise ValueError("Missing, repeated or unknown literal")
    template = saved.code_template
    fixed = targets.copy()
    replacements = {}
    added = []
    for param in answer.parameters:
        name = param.name
        if (not _IDENTIFIER.fullmatch(name) or name in names or name in code_literals.KEYWORDS
                or not _english(param.description)):
            raise ValueError("Invalid parameter name or description")
        names.add(name)
        value = sites[param.candidates[0] - 1].value
        if any(sites[i-1].kind != param.type or sites[i-1].value != value for i in param.candidates):
            raise ValueError("Incompatible literals")
        if ground := next((grounds[i] for i in param.candidates if grounds[i]), None):
            if len(dropped) < 5:
                dropped.append({"name": name, "ground": ground})
            continue
        added.append(name)
        declaration = {"name": name, "type": param.type, "description": param.description, "default": value}
        # Token equality proves the literal value, never the unit a future caller should supply.
        parameters.append(declaration)
        for index in param.candidates:
            site = sites[index - 1]
            slot = "{" + name + "}"
            if param.type == "string":
                slot = '"' + slot + '"'
            elif template[site.start] == "+":
                slot = "+" + slot  # The bridge omits explicit unary plus on a positive default.
            replacements[index] = slot
            fixed.difference_update(range(site.start, site.end))
    if not added:
        return None
    if value_size_problems((p["name"], p["default"]) for p in parameters):
        raise ValueError("Parameter defaults exceed the limit")
    parts = []
    cursor = 0
    shift = 0
    for index, site in enumerate(sites, 1):
        if index in replacements:
            parts.extend((template[cursor:site.start], replacements[index]))
            if offsets:
                # Drop escapes inside a replaced literal and rebase later ones.
                delta = len(replacements[index]) - (site.end - site.start)
                offsets = [i if i < site.start + shift else i + delta for i in offsets
                           if not site.start + shift <= i < site.end + shift]
                shift += delta
            cursor = site.end
    details = {"added": added, "left": len(sites) - len(replacements)}
    return "".join(parts) + template[cursor:], parameters, bool(fixed), offsets, details


async def _parameterize(revit, spec, *, dropped, author_template=None, offsets=None, **options):
    saved = spec.save
    remaining = MAX_PARAMETERS - len(saved.parameters)
    if remaining <= 0 or not getattr(current().models, "monitor_configured", False):
        return None
    sites = await asyncio.to_thread(code_literals.candidates, saved.code_template, saved.parameters)
    if not sites:
        return None
    targets = _target_sites(saved.code_template, {p["name"] for p in saved.parameters})
    grounds = await asyncio.to_thread(scene_inputs.grounds, saved.code_template, sites, spec.task,
                                      helpers.pinned(saved.uses), targets)
    if not targets and not any(code_literals.scene_input(site) for site in sites) and all(grounds.values()):
        return None
    brief = {"task": spec.task, "description": saved.description,
             **monitor.code_facts(saved, spec.source(), template=author_template),
             "declared": [p["name"] for p in saved.parameters], "remaining": remaining,
             "candidates": [site.brief for site in sites], **helpers.library(saved.uses)}
    work = generalization.get()
    async with (work.host.monitor_slots.slot(save=True) if work else nullcontext()):
        answer, _ = await monitor.ask("parameterize", brief, **options)
    if answer is None:
        raise ValueError("No mapping proved")
    if not answer.parameters:
        return None
    reduced = _substitute(saved, sites, answer, offsets, grounds, dropped, targets)
    if not reduced:
        return None
    template, parameters, single_use, offsets, details = reduced
    request = {"name": saved.name, "code": template, "template": template, "parameters": parameters, "uses": saved.uses}
    if secret_in(request, current().known_secrets()):
        raise ValueError("Invalid mapping")
    rendered = await _review(request)
    if isinstance(rendered, ToolOutcome) or not code_literals.same_tokens(spec.action.code, rendered.source.body):
        raise ValueError("Unequal mapping")
    if await _compile(rendered):
        raise ValueError("Uncompiled mapping")
    # Never mutate the approved card, its hash or the recorded execution.
    updated = saved.model_copy(update={"code_template": template, "parameters": rendered.parameters})
    candidate = spec.model_copy(update={"save": updated})
    if candidate.replacement:
        await asyncio.to_thread(evolution.recheck, revit, candidate)
    return candidate, single_use, details, offsets


def unit_note(units):
    return (f"This tool fixes the number of {units} units. "
            "For a model with another number it cannot be used; a tool for one unit, called once per unit, can.")


def install(store, registry, saved, task, result, *, fixed, offsets, size, defaults, units, document_id,
            job=None, prepare_check=None, extracted_from=None, verified=True):
    """Publish one new pack and its pending review under the registry and pack locks."""
    if name_taken(store, saved.name):
        raise ValueError(f"a tool named {saved.name} exists now")
    if extracted_from:
        if any(r["name"].casefold() == saved.name.casefold() for r in registry.pending(strict=True)):
            raise ValueError("Tool name is pending")
    if job:
        job.commit()
    if registry is not None:
        registry.untrust(saved.name)  # a fresh pack must not inherit an old keep of the same template
        registry.mark_single_use(saved.name, saved.code_template if fixed else None, uses=saved.uses)
    extra = {"uses": saved.uses} if saved.uses else {}
    if offsets is not None and isinstance(store, LocalToolStore):
        extra["brace_escapes"] = offsets
    store.solidify(name=saved.name, code=saved.code_template, description=saved.description,
                   parameters=deepcopy(saved.parameters), source_query=task, **extra)
    if fixed:
        result["single_use"] = True
    if registry is not None:
        fields = dict(name=saved.name, description=saved.description, task=task,
                      code=saved.code_template, uses=saved.uses, single_use=fixed, locked=True, size=size,
                      scene_default=defaults, fixed_units=units,
                      document_id=None if prepare_check else document_id)
        if extracted_from:
            fields.update(extracted_from=extracted_from, verified=verified)
        if prepare_check:
            fields["prepared"] = True
        try:
            registry.add(**fields)
        except Exception:
            try:
                registry.add(**fields)
            except Exception:
                # Roll back only this fresh user file under the same review and pack locks.
                origin, path = pack_origin(store, saved.name)
                if (origin == "user" and path and not path.is_symlink()
                        and path.resolve().parent == store.user_dir.resolve()
                        and (installed := store.load(saved.name))
                        and installed.code_template == saved.code_template
                        and getattr(installed, "uses", {}) == saved.uses):
                    path.unlink()
                    if fixed:
                        registry.mark_single_use(saved.name, None)
                raise
        result["saved"] = True
        result["review"] = "pending"
        if fixed or size or job and job.evidence_id:
            return evolution.file_stamp(store.path_of(saved.name), "1.0.0")
    result["saved"] = True


async def save(revit, spec: CodeSpec, *, execution=None, probes=(), author_template=None, job=None,
               document_id=None, **options) -> dict:
    """Save code that ran as a user tool and list it for the designer's review. Never raises:
    the execution report stands whatever happens here."""
    original = author_template or review_template(spec.save)
    folded = await asyncio.to_thread(wrapped, original)
    if folded != original:
        declared = {p["name"] for p in spec.save.parameters}
        template, problems = shielded(folded, declared)
        if not problems:
            body, _, _, _, errors = _render(dict(code=folded, template=template, name=spec.save.name,
                                                 parameters=spec.save.parameters))
            if not errors and body and not code_too_long(body) and code_literals.same_tokens(spec.action.code, body):
                spec = spec.model_copy(update={"save": spec.save.model_copy(update={"code_template": template})})
                author_template = folded
    offsets = brace_escapes(spec.save, author_template)
    outcome = "nothing_to_add"
    dropped = []
    try:
        mapped = await _parameterize(revit, spec, dropped=dropped, author_template=author_template, offsets=offsets,
                                     **options)
    except Exception:
        # Optional enrichment must never lose the already checked tool or the execution receipt.
        mapped = None
        outcome = "not_proven_equal"
    if mapped:
        outcome = "applied"
        spec, single_use, details, offsets = mapped
    saved = spec.save
    registry = getattr(revit, "new_tools", None)
    if job:
        job.params = [p["name"] for p in saved.parameters]
    result = {"name": saved.name, "description": saved.description, "saved": False}
    template = review_template(saved, offsets) if mapped else author_template or saved.code_template
    size = card_size(template, spec.action.code) if unattended_code.get() else None
    defaults = scene_defaults(template, saved.parameters)
    prepare_check = getattr(job, "prepare_check", None)
    units = fixed_units(saved.parameters)

    def write():
        store = revit.store
        fixed = (mapped and single_use) or hard_coded_targets(template, saved.parameters)
        if spec.replacement:
            return evolution.replace_tool(revit, spec, result, single_use=fixed, brace_escapes=offsets, size=size,
                                          scene_default=defaults, before_publish=job.commit if job else None,
                                          document_id=document_id)
        with (registry.file.locked(required=True) if registry else nullcontext()), pack_lock(store, saved.name):
            return install(store, registry, saved, spec.task, result, fixed=fixed, offsets=offsets, size=size,
                           defaults=defaults, units=units, document_id=document_id, job=job, prepare_check=prepare_check)

    stamp = None
    try:
        if prepare_check:
            await prepare_check()
        stamp = await asyncio.to_thread(write)
    except Exception as exc:
        if not result["saved"]:
            return {**result, "error": _failure(exc)}
        result["review_error"] = _failure(exc)
    if mapped:
        result["parameterized"] = details
    if size:
        result.update(oversize=True, size=size)
    if defaults:
        result["scene_default"] = defaults
    if units:
        result.update(fixed_units=units, note=unit_note(units))
    if job and stamp and job.evidence_id and outcome in ("applied", "nothing_to_add"):
        if await job.remember(spec, stamp):
            result["approval_carried"] = True
    elif job and stamp and job.after:
        job.after.published(stamp, False)
    if registry is not None:
        event = "replaced" if spec.replacement else "single_use" if result.get("single_use") else "saved"
        registry.changes.append({"event": event, "name": saved.name, "state": "stored",
                                 "parameterization": outcome,
                                 **({"parameterization_dropped": dropped} if dropped else {}),
                                 **{k: result[k] for k in ("version", "changed_from", "keep_ended", "single_use",
                                                          "fixed_units", "note", "approval_carried")
                                    if k in result}})
        if mapped:
            registry.changes.append({"event": "parameterized", "name": saved.name, "state": "stored", **details})
        if not prepare_check and (size or result.get("single_use")) and execution and (work := generalization.get()):
            try:
                # Pass the original spelling to the rewrite, keeping any save-time parameters.
                options["author_template"] = template
                if await work.submit(spec, stamp, execution, probes, options) and not unattended_code.get():
                    from revit_harness.generalize import SAVED
                    result.update(state="generalizing", message=SAVED)
            except Exception:
                if unattended_code.get() and stamp:
                    from revit_harness import generalize_store
                    try:
                        await asyncio.to_thread(generalize_store.unavailable, revit, saved.name, stamp, "queue")
                    except Exception as exc:
                        result["review_error"] = _failure(exc)
                else:
                    registry.changes.append({"event": "generalize_failed", "name": saved.name,
                                             "state": "stored", "check": "queue"})
    return result
