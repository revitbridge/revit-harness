"""Code the model writes when no tool fits: the duplicate guard, the checks, the card and the save.

The planner's ``write_code`` and MCP's ``harness_code`` share the checks. A probe stops
at checked code, before any card, approval or save. Nothing here executes code.
"""
from __future__ import annotations

import asyncio
import bisect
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

from revit_harness import code_literals, evolution, helpers, monitor
from revit_harness.approval import check_prompt_size
from revit_harness.cards import (
    CODE_PROBE_CHARS, DESCRIPTION_LIMIT, EXPECT_HELP, TASK_LIMIT, CodeSpec,
    Expectations, _readable, careful_code, code_too_long, combined_limit, csharp_lines, one_line, single_card,
    unattended_code, value_size_problems,
)
from revit_harness.errors import ApiError
from revit_harness.lean_spec import ToolOutcome
from revit_harness.new_tools import pack_lock, single_use_names
from revit_harness.packs import STOP_WORDS, LocalToolStore, pack_origin, ranked_tools, tool_row
from revit_harness.ports import code_checker, current, writes_code
from revit_harness.snapshots import project_snapshot
from revit_harness.trace import readings


MIN_REASON_CHARS = 20             # of a considered entry's reason
MAX_PARAMETERS = 20
MAX_CONSIDERED = 20
MAX_CANDIDATES = 5
MAX_DIAGNOSTICS = 8
generalization = ContextVar("generalization", default=None)
# The host supplies this hint only for a planner turn under a wide grant. Confirmation checks scope again.
planner_expect = ContextVar("planner_expect", default=False)
_EXPECT = TypeAdapter(Expectations)
FIELDS = ("task", "code", "parameters", "name", "description", "considered", "expect", "uses")
REQUIRED = ("task", "code", "name", "description", "considered")
PROBE_IGNORED = ("name", "description", "considered", "expect", "replaces", "context")
TOOL_NAME = re.compile(r"[a-z][a-z0-9_]{2,63}")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_UTF8_SUFFIX = re.compile(r"[uU]8\b")
CANNOT_COMPILE = ("This Revit add-in cannot compile code without running it, so written code cannot be checked. "
                  "Nothing was proposed. Use an installed tool, or tell the designer the add-in needs an update.")
_STOP_WORDS = STOP_WORDS


def refused(code: str, message: str, **extra) -> ToolOutcome:
    return ToolOutcome({"error": code, "message": message, **extra})


def _english(text):
    letters = sum(ch.isalpha() for ch in text)
    return 10 * sum(ch.isascii() and ch.isalpha() for ch in text) >= 9 * letters


def arguments(args, *, client=False, infer=False, probe=False) -> dict:
    """The request with its shapes checked. ValueError names everything that is wrong at once,
    never a value, so one refusal is enough to fix the call."""
    if not isinstance(args, dict):
        raise ValueError("arguments must be a JSON object")
    problems = []
    replaces = args.get("replaces") if client else None
    extending = replaces is not None or infer
    unknown = [key for key in args if key not in FIELDS and not (client and key == "replaces")]
    required = ("task", "code") if probe else REQUIRED
    missing = [key for key in required if key not in args and not (key == "name" and extending)]
    if unknown or missing:
        problems.append(f"write_code takes {', '.join(FIELDS)} (parameters and expect are optional). "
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
    parameters = args.get("parameters")
    parameters = [] if parameters is None else parameters
    if (not isinstance(parameters, list) or len(parameters) > MAX_PARAMETERS
            or not all(isinstance(item, dict) for item in parameters)):
        problems.append(f"parameters must be a list of at most {MAX_PARAMETERS} parameter objects")
    else:
        parameters = [item.copy() for item in parameters]
        defaults = []
        for number, item in enumerate(parameters, 1):
            if isinstance(item.get("unit"), str) and not item["unit"].strip():
                del item["unit"]
            # A name is echoed only when it is a plain identifier; anything else is named by position.
            label = item.get("name") if isinstance(item.get("name"), str) and _IDENTIFIER.fullmatch(item["name"]) else None
            label = f"parameter {label}" if label else f"parameter {number}"
            if client and isinstance(item.get("description"), str) and not _english(item["description"]):
                problems.append(f"Write the description of {label} in English (at least 90% of letters must be ASCII)")
            if "default" not in item or item["default"] is None:
                if not extending:
                    problems.append(f"{label} needs a default: the first run uses the defaults")
                continue
            defaults.append((f"the default of {label}", item["default"]))
        problems.extend(value_size_problems(defaults))
    expect = None
    if "expect" in args:
        try:
            expect = _EXPECT.validate_python(args["expect"], strict=True)
        except ValidationError:
            problems.append(EXPECT_HELP.rstrip("."))
    considered = args.get("considered")
    if "considered" in args:
        if (not isinstance(considered, list) or len(considered) > MAX_CONSIDERED
                or not all(isinstance(item, str) and len(item) <= 400 for item in considered)):
            problems.append("considered must be a list of 'tool_name: why it does not fit' strings")
        else:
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
    if problems:
        if len(problems) == 1:
            raise ValueError(problems[0] + ".")
        raise ValueError(f"{len(problems)} problems. " + " ".join(f"({n}) {text}." for n, text in enumerate(problems, 1)))
    uses = args.get("uses", [])
    if not isinstance(uses, list):
        raise ValueError("uses must be a list of helper names.")
    try:
        pins = {h.name: h.version for h in helpers.catalogue.resolve(uses)}
    except ValueError as exc:
        raise ApiError(422, "invalid_arguments", str(exc)) from None
    request = {"task": one_line(task, TASK_LIMIT), "code": code, "parameters": parameters, "uses": pins}
    if probe:
        request["probe"] = True
    else:
        request.update(name=name, description=" ".join(description.split()), considered=considered, expect=expect)
    return request


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+|[\u3400-\u9fff]", text.casefold())) - _STOP_WORDS


def similar_tools(store: ToolStore, tools, request: dict) -> list:
    """Tools that may already do the task, best first, at most ``MAX_CANDIDATES``.

    The bridge's ``match_tool`` gives its one best match for the task and for the description,
    and nothing when two tools score alike. ``search`` matches only a whole phrase, so it is
    asked for the name. The word overlap below covers the cases both leave out: a tool that
    shares at least two words and most of the task's words is a candidate."""
    spaced = (request["name"] or "").replace("_", " ")
    eligible = {tool.name for tool in tools}
    found = {}
    for text in (request["task"], request["description"]):
        tool = store.match_tool(text) if text else None
        if tool is not None and tool.name in eligible:
            found.setdefault(tool.name, tool)
    wanted = _words(request["task"] + " " + spaced)
    ranked = []
    for tool in tools:
        hits = len(wanted & _words(" ".join([tool.name, tool.display_name, tool.description, *tool.applies_when])))
        if hits >= 2 and hits >= 0.6 * len(wanted):
            ranked.append((-hits, tool.name, tool))
    for _, _, tool in sorted(ranked)[:3]:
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
    tools = _reusable(revit, store.list_tools())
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
    return [tool_row(tool) for tool in list(found.values())[:MAX_CANDIDATES]]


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
        if code_too_long(body):
            lines = csharp_lines(body)
            return {"characters": len(body), "lines": len(lines), "longest_line": max(map(len, lines))}


def _candidates(revit, request):
    installed = revit.store.list_tools()
    tools = _reusable(revit, installed)
    if work := generalization.get():
        tools.extend(t for t in installed if t not in tools and work.active(t.name))
    similar = similar_tools(revit.store, tools, request)
    candidates = [t for t in tools if t.name == request["name"]]
    return {t.name: t for t in [*candidates, *similar] if pack_origin(revit.store, t.name)[0] == "user"}


async def _relation(revit, request, session, budget, profile, label):
    candidates = await asyncio.to_thread(_candidates, revit, request)
    if not candidates:
        return None, set(), None
    submitted = {key: request[key] for key in ("name", "description", "task", "parameters", "code")}
    brief = {"submitted": {**submitted, **helpers.library(request["uses"])},
             "candidates": [{"name": t.name, "description": t.description, "parameters": t.parameters,
                             "code": t.code_template, **helpers.library(getattr(t, "uses", {}))}
                            for t in candidates.values()]}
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
            return None, set(), refused("duplicate_code", _duplicate_message(tool, request, answer.why),
                                        candidates=[tool_row(tool)])
    return None, set(), None


def _duplicate_message(tool, request, why=None):
    installed, proposed = getattr(tool, "uses", {}) or {}, request.get("uses", {})
    if installed != proposed and (not why or same_code(tool.code_template or "") == same_code(request["template"])):
        return (f"The installed tool {tool.name} has identical caller code but different helper versions. "
                f"Installed: {installed}. Proposed: {proposed}. To change the pins, pass replaces with "
                f"{tool.name} and omit name.")
    if why:
        return f"Use the installed tool {tool.name}. {why}"
    return f"The installed tool {tool.name} has exactly this code. Use run with it; nothing new is saved."


def _guard(revit, request: dict, *, replacement=False, considered=(), lineage=None) -> ToolOutcome | None:
    """Refuse a name that exists, code an installed tool already has, and any likely duplicate
    the caller did not list in ``considered``."""
    name = request["name"]
    store = revit.store
    tools = store.list_tools()
    if not replacement and name != lineage and (store.path_of(name) is not None or
                            any(tool.name.casefold() == name.casefold() for tool in tools)):
        return refused("name_taken", f"A tool named {name} exists. Use run with it if it does the task, "
                                     "or call write_code again with another name.")
    tools = _reusable(revit, tools)
    wanted = same_code(request.get("template") or request["code"])
    for tool in tools:
        if replacement and tool.name == name:
            continue
        if same_code(tool.code_template or "") == wanted:
            return refused("duplicate_code", _duplicate_message(tool, request),
                           candidates=[{"name": tool.name, "description": one_line(tool.description, 300)}])
    if replacement:
        return None
    listed = {item.partition(":")[0].strip().casefold() for item in request["considered"]}
    listed.update(name.casefold() for name in considered)
    unseen = [tool for tool in similar_tools(store, tools, request) if tool.name.casefold() not in listed]
    if unseen:
        return refused(
            "similar_tools",
            "These installed tools may already do this. Use run with one of them, or call write_code again "
            "and list each of them in considered as 'tool_name: why it does not fit'.",
            candidates=[{"name": tool.name, "description": one_line(tool.description, 300)} for tool in unseen])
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


def _literal_element_id(words, literals, opening):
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
    arg = opening + 1
    if arg < len(words) and words[arg] in ("+", "-"):
        arg += 1
    if arg + 1 >= len(words) or words[arg + 1] != ")":
        return None
    if arg in literals:
        # GetElement also accepts a unique ID string. Interpolation may contain a variable.
        if method == "GetElement" and literals[arg].context in (STRING, "verbatim string literal", "raw string literal"):
            return arg
    elif re.fullmatch(r"(?:\d[\d_]*|0[xX][0-9a-fA-F_]+|0[bB][01_]+)[uUlL]*", words[arg]):
        return arg


def hard_coded_targets(code, parameters):
    """Identify fixed IDs or groups of large coordinates in an unparameterized body."""
    return not parameters and bool(_target_sites(code))


def _target_sites(code, declared=(), *, coordinates_only=False):
    """Remember all originally flagged positions so a partially mapped group stays single-use."""
    tokens = [t for t in code_literals.tokens(code) if t.context == CODE or t.context.endswith("literal")]
    words = [code[t.start:t.end] for t in tokens]
    literals = {i: token for i, token in enumerate(tokens) if token.context != CODE}
    groups = []
    targets, coordinates = set(), set()
    for i, word in enumerate(words):
        previous = words[i - 1] if i else ""
        if word == "(":
            if not coordinates_only and i and (arg := _literal_element_id(words, literals, i)) is not None:
                if arg not in literals or not any(m[1] in declared for m in PLACEHOLDER_RE.finditer(words[arg])):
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


def scene_literals(code, declared=()):
    """Group the detector's exact tokens by one-based C# line, in source order."""
    sites = _target_sites(code, declared)
    if not sites:
        return {}
    starts = [0, *(m.end() for m in re.finditer(r"\r\n|[\r\n\x85\u2028\u2029]", code))]
    lines = {}
    for token in code_literals.tokens(code):
        if token.start in sites:
            number = bisect.bisect_right(starts, token.start)
            lines.setdefault(number, []).append(code[token.start:token.end])
    return lines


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
    stack, ends, parent = [], {}, {}
    for i, word in enumerate(words):
        if stack:
            parent[i] = stack[-1]
        if word in ("(", "[", "{"):
            stack.append(i)
        elif word in (")", "]", "}") and stack:
            ends[stack.pop()] = i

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


def _render(request: dict):
    """Validate and render the defaults in memory. Preserve plain C# braces in the first run.
    Only a proposed tool also has a shielded template to check for later runs."""
    declared = {item.get("name") for item in request["parameters"] if isinstance(item.get("name"), str)}
    marked, markers = _marked(request["code"], declared)

    def rendered(template):
        data = normalize_pack({"schema_version": PACK_SCHEMA_VERSION, "version": "1.0.0",
                               "name": request.get("name", "probe"), "code_template": template,
                               "parameters": request["parameters"]})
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
        return refused("helper_name_taken", "Rename this declaration. Reserved base helper: " + ", ".join(sorted(taken)))


@dataclass
class RenderedCode:
    source: helpers.Source
    parameters: list[dict]
    values: list

    @property
    def code(self):
        return self.source.code


class _ProbeLexer(Lexer):
    """The bridge normally treats a whole interpolated literal as opaque. Also visit its expressions."""

    def __init__(self, code):
        super().__init__(code)
        self.expressions = []

    def _hole_end(self, pos, dollars, verbatim, quotes):
        end = super()._hole_end(pos, dollars, verbatim, quotes)
        self.expressions.append(self.code[pos:end - dollars])
        return end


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
    """Only a resolved package pin can account for temporary room cleanup.

    Keep caller text (including pasted library source) and all dependencies under
    the usual check. The sandbox and external-effect lexer still see every line.
    """
    rest = tuple(h for h in source.functions if not (
        h.name == "CircuitLoops" and h.version in (1, 2)
        and h is helpers.catalogue.versions.get(("CircuitLoops", h.version))))
    return careful_code(helpers.Source(source.body, rest).code)


def _probe_effect(code):
    # Tokenize only executable spans, preserving separators and skipping comments, strings and directives.
    # Decode identifier escapes after lexing so escaped quotes in string data cannot create code.
    lexer = _ProbeLexer(code)
    try:
        spans = list(lexer.tokens())
        words = []
        for body, parts in [(code, spans), *((expr, Lexer(expr).tokens()) for expr in lexer.expressions)]:
            for part in parts:
                if part.context != CODE:
                    continue
                text = _readable(body[part.start:part.end])
                words.extend(text[t.start:t.end].removeprefix("@") for t in code_literals.tokens(text))
            words.append(";")
    except (ValueError, RecursionError):
        return "code whose effects cannot be checked"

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
        if word in _EXTERNAL_TYPES or word == "GetTempFileName" or (word == "IO" and previous in (".", "::")):
            return "file or process APIs"
        if previous in (".", "?.", "::"):
            if (word in _EXTERNAL_CALLS or word.startswith(("Export", "Reload"))
                    or words[i - 2] == "ModelPathUtils" and word.startswith(
                        ("Write", "Save", "Copy", "Move", "Delete", "Create", "Set", "Rename", "Replace", "Upload"))):
                return "an operation outside the rollback transaction"
        # A parenthesized lvalue or tuple may contain the target at any depth.
        if word == "(":
            targets.append(False)
        elif word == ")" and targets and targets.pop():
            if following in _ASSIGNMENTS:
                return "an application setting change"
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
                return "an application setting change"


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
    source = helpers.Source(code, helpers.pinned(request.get("uses", {})))
    combined = source.code
    is_probe = request.get("probe", False)
    limit = combined_limit(probe=is_probe)
    if len(combined) > limit:
        largest = sorted(source.functions, key=lambda h: len(h.body), reverse=True)
        sizes = ", ".join(f"{h.name} {len(h.body)}" for h in largest)
        return refused("code_too_long", f"{_size_mode(is_probe)}: code with helpers has {len(combined)} characters, limit {limit}. "
                       f"Caller {len(code)}, helper bodies (plus one newline each) {sizes}. "
                       "Drop unused helpers or split the work.")
    if source.functions and secret_in(combined, current().known_secrets()):
        return refused("secret_in_code", "The combined source contains a configured key value.")
    if probe and (why := probe_careful(source)):
        return refused("probe_refused", f"A probe is for reading. It cannot run {why}.", reason=why)
    for body in dict.fromkeys((helpers.Source(inline, source.functions).code, combined)):
        safe, warnings = await asyncio.to_thread(sandbox.review, body)
        if not safe:
            return refused("blocked_code", "The sandbox review refused this code: " + one_line("; ".join(warnings), 600))
        if probe and (why := _probe_effect(body)):
            return refused("probe_refused", f"A probe is for reading. It cannot run {why}.", reason=why)
    return RenderedCode(source, parameters, values)


async def _compile(rendered: RenderedCode) -> ToolOutcome | None:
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
        calls, _ = helpers.identifiers(source.body)
        # The compiler can also identify a method group or a call inside an interpolation.
        calls.update(d["symbol"] for d in rows if d.get("id") == "CS0103" and isinstance(d.get("symbol"), str)
                     and d["symbol"] in helpers.catalogue.latest and not d.get("in_helper") and not d.get("in_wrapper"))
        missing = sorted(calls - source.pins.keys())
        if missing:
            hints.insert(0, "Add these base helper names to uses: " + ", ".join(missing))
        defect = next((d["in_helper"] for d in rows if d.get("in_helper") and d.get("severity") == "error"), None)
        message = (f"Base helper {defect} failed to compile. This is a harness defect." if defect else
                   "The code does not compile. Fix it and call write_code again.")
        return refused("compile_failed", message, diagnostics=[_diagnostic(d) for d in rows[:MAX_DIAGNOSTICS]],
                       hints=hints, **({"in_helper": defect} if defect else {}),
                       **({"missing_helpers": missing} if missing else {}))


async def prepare_probe(args) -> RenderedCode | ToolOutcome:
    """Check a read without consulting installed tools or constructing an executable card."""
    request = arguments({k: v for k, v in args.items() if k not in PROBE_IGNORED}, client=True, probe=True)
    if problem := _check_request(args, probe=True):
        return problem
    rendered = await _review(request, probe=True)
    if isinstance(rendered, ToolOutcome):
        return rendered
    return await _compile(rendered) or rendered


async def propose(args, session, *, fingerprint=None, document_id=None, stamp=None, client_options=None,
                  profile=None, label=None) -> ToolOutcome:
    """Run the guard and the checks. A refusal is a tool result; success carries the card's event."""
    client = client_options is not None
    infer = client and getattr(current().models, "monitor_configured", False)
    request = arguments(args, client=client, infer=infer)
    if problem := _check_request(args):
        return problem
    declared = {item.get("name") for item in request["parameters"] if isinstance(item.get("name"), str)}
    request["template"], unkept = shielded(request["code"], declared)
    if unkept:
        return refused("invalid_tool", one_line("; ".join(unkept), 1200))
    revit = current().revit
    target = args.get("replaces") if client else None
    work = generalization.get()
    lineage = work.lineage if work and client and not target else None
    active_replacement = bool(target and work and work.active(target))
    replacement, considered = None, set()
    if target is None and infer and not lineage:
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
        try:
            replacement, _, _ = await asyncio.to_thread(evolution.extension_target, revit, target, request["name"],
                                                        request["parameters"], allow_single=active_replacement)
        except (ValueError, OSError) as exc:
            return refused("not_an_extension", one_line(exc, 300) + " Pass replaces with the existing tool's name and omit name.")
        request["name"] = target
        if not request["expect"]:
            return refused("expect_required", "Replacing a tool requires an expected count change.")
    if not request["name"]:
        raise ValueError("Give name for a new tool or replaces for an extension.")
    if any(p.get("default") is None for p in request["parameters"]):
        raise ValueError("Every parameter needs a default: the first run uses the defaults.")
    revit.require_tool_name(request["name"])
    if not await writes_code(revit):
        return refused("unsupported_addin", CANNOT_COMPILE)
    if duplicate := await asyncio.to_thread(_guard, revit, request, replacement=bool(replacement), considered=considered,
                                           lineage=lineage):
        return duplicate
    rendered = await _review(request)
    if isinstance(rendered, ToolOutcome):
        return rendered
    spec = CodeSpec(task=request["task"], parameters=[], card_hint=session.entry.card_hint, replacement=replacement,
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
    if failure := await _compile(rendered):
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
    return ToolOutcome({"accepted": True, "note": f"The designer sees a code card. A successful run is saved "
                                                  f"as tool {request['name']}."}, spec_event=event)


def _failure(exc: Exception) -> str:
    detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
    return one_line(f"{type(exc).__name__}: {detail}", 240)


def _substitute(saved, sites, answer, offsets):
    """Validate the whole partition before editing. Only lexer offsets and original values enter the template."""
    parameters = list(saved.parameters)
    names = {p["name"] for p in parameters}
    if not answer.parameters or len(parameters) + len(answer.parameters) > MAX_PARAMETERS:
        raise ValueError("No additions or too many parameters")
    indices = [*answer.leave, *(i for p in answer.parameters for i in p.candidates)]
    if sorted(indices) != list(range(1, len(sites) + 1)):
        raise ValueError("Missing, repeated or unknown literal")
    template = saved.code_template
    fixed = _target_sites(template, names)
    replacements = {}
    for param in answer.parameters:
        name = param.name
        if (not _IDENTIFIER.fullmatch(name) or name in names or name in code_literals.KEYWORDS
                or not _english(param.description)):
            raise ValueError("Invalid parameter name or description")
        names.add(name)
        value = sites[param.candidates[0] - 1].value
        declaration = {"name": name, "type": param.type, "description": param.description, "default": value}
        # Token equality proves the literal value, never the unit a future caller should supply.
        parameters.append(declaration)
        for index in param.candidates:
            site = sites[index - 1]
            if site.kind != param.type or site.value != value:
                raise ValueError("Incompatible literals")
            slot = "{" + name + "}"
            if param.type == "string":
                slot = '"' + slot + '"'
            elif template[site.start] == "+":
                slot = "+" + slot  # The bridge omits explicit unary plus on a positive default.
            replacements[index] = slot
            fixed.difference_update(range(site.start, site.end))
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
    return "".join(parts) + template[cursor:], parameters, bool(fixed), offsets


async def _parameterize(revit, spec, *, author_template=None, offsets=None, **options):
    saved = spec.save
    remaining = MAX_PARAMETERS - len(saved.parameters)
    if remaining <= 0 or not getattr(current().models, "monitor_configured", False):
        return None
    sites = await asyncio.to_thread(code_literals.candidates, saved.code_template, saved.parameters)
    if not sites:
        return None
    brief = {"task": spec.task, "description": saved.description,
             **monitor.code_facts(saved, spec.source(), template=author_template),
             "declared": [p["name"] for p in saved.parameters], "remaining": remaining,
             "candidates": [site.brief for site in sites], **helpers.library(saved.uses)}
    answer, _ = await monitor.ask("parameterize", brief, **options)
    if answer is None:
        return None
    template, parameters, single_use, offsets = _substitute(saved, sites, answer, offsets)
    request = {"name": saved.name, "code": template, "template": template, "parameters": parameters, "uses": saved.uses}
    if secret_in(request, current().known_secrets()):
        return None
    rendered = await _review(request)
    if isinstance(rendered, ToolOutcome) or not code_literals.same_tokens(spec.action.code, rendered.source.body):
        return None
    if await _compile(rendered):
        return None
    # Never mutate the approved card, its hash or the recorded execution.
    updated = saved.model_copy(update={"code_template": template, "parameters": rendered.parameters})
    candidate = spec.model_copy(update={"save": updated})
    if candidate.replacement:
        await asyncio.to_thread(evolution.recheck, revit, candidate)
    return candidate, single_use, {"added": [p.name for p in answer.parameters], "left": len(answer.leave)}, offsets


async def save(revit, spec: CodeSpec, *, execution=None, probes=(), author_template=None, **options) -> dict:
    """Save code that ran as a user tool and list it for the designer's review. Never raises:
    the execution report stands whatever happens here."""
    offsets = brace_escapes(spec.save, author_template)
    try:
        mapped = await _parameterize(revit, spec, author_template=author_template, offsets=offsets, **options)
    except Exception:
        # Optional enrichment must never lose the already checked tool or the execution receipt.
        mapped = None
    if mapped:
        spec, single_use, details, offsets = mapped
    saved = spec.save
    registry = getattr(revit, "new_tools", None)
    result = {"name": saved.name, "description": saved.description, "saved": False}
    template = review_template(saved, offsets) if mapped else author_template or saved.code_template
    size = card_size(template, spec.action.code) if unattended_code.get() else None

    def write():
        store = revit.store
        fixed = single_use if mapped else hard_coded_targets(spec.action.code, saved.parameters)
        if spec.replacement:
            return evolution.replace_tool(revit, spec, result, single_use=fixed, brace_escapes=offsets, size=size)
        with (registry.file.locked(required=True) if registry else nullcontext()), pack_lock(store, saved.name):
            return install(store, fixed)

    def install(store, fixed):
        if store.path_of(saved.name) is not None:
            raise ValueError(f"a tool named {saved.name} exists now")
        if registry is not None:
            registry.untrust(saved.name)  # a fresh pack must not inherit an old keep of the same template
            registry.mark_single_use(saved.name, saved.code_template if fixed else None, uses=saved.uses)
        extra = {"uses": saved.uses} if saved.uses else {}
        if offsets is not None and isinstance(store, LocalToolStore):
            extra["brace_escapes"] = offsets
        store.solidify(name=saved.name, code=saved.code_template, description=saved.description,
                       parameters=deepcopy(saved.parameters), source_query=spec.task, **extra)
        if fixed:
            result["single_use"] = True
        result["saved"] = True
        if registry is not None:
            registry.add(name=saved.name, description=saved.description, task=spec.task,
                         code=saved.code_template, uses=saved.uses, single_use=fixed, locked=True, size=size)
            result["review"] = "pending"
            if fixed or size:
                return evolution.file_stamp(store.path_of(saved.name), "1.0.0")

    stamp = None
    try:
        stamp = await asyncio.to_thread(write)
    except Exception as exc:
        if not result["saved"]:
            return {**result, "error": _failure(exc)}
        result["review_error"] = _failure(exc)
    if mapped:
        result["parameterized"] = details
    if size:
        result.update(oversize=True, size=size)
    if registry is not None:
        event = "replaced" if spec.replacement else "single_use" if result.get("single_use") else "saved"
        registry.changes.append({"event": event, "name": saved.name, "state": "stored",
                                 **{k: result[k] for k in ("version", "changed_from", "keep_ended", "single_use")
                                    if k in result}})
        if mapped:
            registry.changes.append({"event": "parameterized", "name": saved.name, "state": "stored", **details})
        if (size or result.get("single_use")) and execution and (work := generalization.get()):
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
