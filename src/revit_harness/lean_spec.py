"""Bind plain planner arguments to bridge specs and host-owned evidence."""
import re
from decimal import Decimal, InvalidOperation

from revit_bridge.capabilities.scalars import BOOLEAN_TYPES, NUMERIC_TYPES, bare_literal
from revit_bridge.spec.models import Interpretation, ParamBinding, Source, TaskSpec
from revit_bridge.spec.rules import reconcile, validate_spec

from revit_harness import auto
from revit_harness.direct_reads import selection_for_card, try_read
from revit_harness.lean_context import choice_source, compact
from revit_harness.mention_check import looks_like_a_pick, mention_errors
from revit_harness.plans import same_json
from revit_harness.ports import current
from revit_harness.selection import uses_current_selection
from revit_harness.tools import ToolOutcome


def _check_params(pack, params):
    declared = {p["name"]: p for p in pack.parameters}
    problems = []
    for name in params.keys() - declared.keys():
        problems.append(f"undeclared parameter {name}")
    for name, p in declared.items():
        if name not in params:
            if p.get("required", "default" not in p):
                problems.append(f"missing required parameter {name}")
            continue
        value, kind = params[name], p["type"]
        if kind in NUMERIC_TYPES:
            valid = type(value) in (int, float)
            if valid:
                try:
                    bare_literal(value, kind)
                except ValueError:
                    valid = False
        elif kind in BOOLEAN_TYPES:
            valid = type(value) is bool
        else:
            valid = isinstance(value, str)
        if not valid:
            problems.append(f"{name} expects {kind}, got {compact(value)}")
    if problems:
        raise ValueError(", ".join(problems) + ". Declared parameters: " + ", ".join(declared))


def _form_values(session, name):
    return [item["value"] for entry in session.request_answers if isinstance(entry.get("answers"), list)
            for item in entry["answers"] if item["id"] == name]


_DECIMAL = r"[+-]?(?:{}(?:[.．]\d+)?|[.．]\d+)(?:[eE][+-]?\d+)?"
_NUMBER = _DECIMAL.format(r"\d+")
_GROUPED = _DECIMAL.format(r"(?:\d{1,3}(?:[,，]\d{3})+|\d+)")
_LENGTH_POWER = {"m": 0, "cm": -2, "mm": -3}
_UNITS = r"mm|cm|m|毫米|厘米|公分|公尺|米"
_SEPARATORS = str.maketrans({"，": "", ",": "", "．": "."})
_QUOTED = r'''"(?:\\.|[^"\\\n])*"|(?<![a-zA-Z])'(?:\\.|[^'\\\n])*'|\u201c[^\u201d\n]*\u201d|\u2018[^\u2019\n]*\u2019'''
_PREFIX = re.compile(r"(?:^|[^\w\s]|[的且并]|\b(?:a|an|the|with|and|at|on|in|to|of)\s+)\s*$", re.I)
_MODIFIER = re.compile(r"(?:\b(?:not|no|without|about|around|approx\.?|at most|at least|up to)\s+|"
                       r"(?:不要|不|非|别|大约|约|最高|最多|至少|~)\s*)$", re.I)
_SEPARATOR = re.compile(r"\s*[=:：为]\s*|\s+(?:is|of)\s+", re.I)
_CONTINUED = re.compile(r"\s*(?:(?:[x\u00d7~/]|to|or|and|plus|minus|less|by|至|到|或|加|减|和)\s*)?(?:[+\-\d]|[.．]\d)", re.I)
_LIST_TAIL = re.compile(r"\s*(?:[,;，；]|and|和|及)\s*[+\-.\d]", re.I)
_FIELD_WORDS = {"height": "high|tall|高", "length": "long|长", "width": "wide|宽"}


def _field_pattern(name):
    aliases = [re.escape(name).replace("_", "[ _]"), *auto._FIELD_NAMES.get(name, ())]
    aliases.extend({"elevation": ["标高"], "name": ["名称"]}.get(name, ()))
    return "(?:" + "|".join(alias.removeprefix(r"(?<!\w)") for alias in aliases) + ")"


def _separator(field, after):
    return _SEPARATOR.match(after) or (len(field) >= 3 and re.match(r"\s+", after))


def _names(text, name):
    pattern = _field_pattern(name)
    # Skip quoted literals, which can themselves contain assignment-looking text.
    for line in text.splitlines():
        for m in re.finditer(rf"{_QUOTED}|(?P<field>{pattern})(?=为|\W|$)", line, re.I):
            before = line[:m.start()]
            if m["field"] and (_PREFIX.search(before) or _MODIFIER.search(before)):
                yield line, m


def _quantity(unit):
    units = _UNITS + ("|" + re.escape(unit) if unit else "")
    return re.compile(rf"(?<![a-zA-Z0-9_.+-])({_GROUPED})(?:[ \t]*({units})(?![a-zA-Z]))?", re.I)


def _equals_number(match, value, unit):
    if type(value) not in (int, float):
        return False
    unit = auto._UNIT_NAMES.get(unit, unit)
    symbol = match[2].casefold() if match[2] else unit
    symbol = auto._UNIT_NAMES.get(symbol, symbol)
    try:
        number = Decimal(match[1].translate(_SEPARATORS))
        if symbol != unit:
            if symbol not in _LENGTH_POWER or unit not in _LENGTH_POWER:
                return False
            sign, digits, exponent = number.as_tuple()
            number = Decimal((sign, digits, exponent + _LENGTH_POWER[symbol] - _LENGTH_POWER[unit]))
        return number == Decimal(str(value))
    except InvalidOperation:
        return False


def _value_end(p, value, rhs, fields):
    if p["type"] in NUMERIC_TYPES:
        unit = p.get("unit")
        m = _quantity(unit).match(rhs)
        if not m or not _equals_number(m, value, unit):
            return None
        tail = rhs[m.end():]
        if _CONTINUED.match(tail) or re.match(r"[.,，．]\d", tail):
            return None
        if tail.strip() and not (re.match(r"\s*[,，。;；.!?、)\]]", tail) or
                                 (m[2] and tail[0].isspace()) or re.match(r"\s+(?:and|with)\b", tail, re.I)):
            return None
        return m.end()
    if p["type"] in BOOLEAN_TYPES:
        value, rhs = str(value).lower(), rhs.lower()
    elif quoted := re.match(_QUOTED, rhs):
        tail = rhs[quoted.end():]
        inner = re.sub(r"""\\(["'\\])""", r"\1", quoted[0][1:-1])
        if inner == value and not (re.match(r"[\w-]", tail) or _LIST_TAIL.match(tail) or _CONTINUED.match(tail)):
            return quoted.end()
        return None
    if value and rhs.startswith(value):
        tail = rhs[len(value):].strip()
        if not tail or re.match(r"[。!?]|\.(?!\w)|[,;，；]$", tail):
            return len(value)
        if delimiter := re.match(r"(?:[,;，；]|\band\b|\bwith\b)\s*", tail, re.I):
            rest = tail[delimiter.end():]
            for name in fields:
                field = re.match(_field_pattern(name), rest, re.I)
                if field and _separator(field[0], rest[field.end():]):
                    return len(value)


def _stated(p, value, text, fields, answers=()):
    quote = None
    for line, field in _names(text, p["name"]):
        before, after = line[:field.start()], line[field.end():]
        sep = _separator(field[0], after)
        if not sep:
            continue
        # A comma between two parameter names introduces a tuple, not a digit group.
        previous = re.search(r"(?:^|[\s,，])(\w+)\s*[,，]\s*$", before)
        if previous and previous[1].casefold() in fields:
            continue
        if _MODIFIER.search(before):
            return None
        start = field.end() + sep.end()
        end = _value_end(p, value, line[start:], fields)
        if end is None:
            return None  # Every assignment of this parameter must agree.
        quote = quote or line[field.start():start + end]
    if answers:
        return p["name"] if all(same_json(v, value) for v in answers) else None
    return quote


def _mentioned(p, value, text):
    if p["type"] in NUMERIC_TYPES:
        unit = p.get("unit")
        for m in _quantity(unit).finditer(text):
            if _equals_number(m, value, unit):
                return m[0]
    elif value or isinstance(value, bool):
        literal = str(value) if isinstance(value, str) else str(value).lower()
        match = re.search(re.escape(literal), text, 0 if isinstance(value, str) else re.I)
        return match[0] if match else None


def _mentions_parameter(text, name):
    if next(_names(text, name), None):
        return True
    if words := _FIELD_WORDS.get(name):
        quantity = rf"{_NUMBER}(?:\s*(?:{_UNITS}))?"
        return re.search(rf"(?<![a-z])(?:{words})\s*-?\s*{quantity}|{quantity}\s*-?\s*(?:{words})(?![a-z])", text, re.I)


def _literal_citation(quote):
    return "literal:" + quote if looks_like_a_pick(quote) else quote


def _disputed_default(p, text, fields, answers):
    return (answers or _mentions_parameter(text, p["name"])) and not _stated(p, p["default"], text, fields, answers)


def inspect_card(card, session, message, policy):
    """Recheck each stated value before giving the shared policy its declared-unit equivalent."""
    spec = card["spec"]
    if spec.get("interpretations"):
        return auto.inspect(card, session, message, policy)
    pack = current().revit.store.load(spec["action"]["tool"])
    if pack is None:
        return "excluded_tool"
    parameters = {p["name"]: p for p in pack.parameters}
    supplied = {b["name"] for b in spec["parameters"] if b["source"] != "default"}
    disputed = [name for name, p in parameters.items() if name not in supplied and "default" in p
                and _disputed_default(p, session.request_text, parameters, _form_values(session, name))]
    if disputed:
        return "unconfirmed_interpretation: " + ", ".join(disputed)
    bindings, equivalents = [], []
    for binding in spec["parameters"]:
        name, value = binding["name"], binding["value"]
        p = parameters.get(name)
        if not p or (binding["source"] == "default" and not same_json(value, p.get("default"))):
            return "unverified_evidence"
        if not choice_source(p) and binding["source"] != "default":
            quote = _stated(p, value, session.request_text, parameters, _form_values(session, name))
            if not quote or _literal_citation(quote) != binding["evidence"]:
                return "unverified_evidence"
            literal = f"{name}={value}" + (" " + p["unit"] if p.get("unit") and p["type"] in NUMERIC_TYPES else "")
            equivalents.append(literal)
            binding = {**binding, "evidence": literal}
        bindings.append(binding)
    inspection = {**card, "spec": {**spec, "parameters": bindings}}
    return auto.inspect(inspection, session, "\n".join([message or "", *equivalents]), policy)


def _match(value, options, name):
    exact = [(v, ref) for v, ref in options if same_json(v, value)]
    matches = exact
    if not exact and isinstance(value, str):
        folded = "".join(value.casefold().split())
        matches = [(v, ref) for v, ref in options if isinstance(v, str) and "".join(v.casefold().split()) == folded]
    if len(matches) == 1:
        return matches[0]
    problem = "ambiguous" if matches else "unknown"
    raise ValueError(f"{name}: {problem} choice {compact(value)}. Valid values: " +
                     compact([v for v, ref in options[:20]]))


async def run_pack(args, session, reads):
    revit = current().revit
    name = revit.require_tool_name(args.get("tool"))
    pack = revit.store.load(name)
    if pack is None or pack.name != name:
        raise ValueError(f"unknown tool {name}")
    direct_reader = pack.read_only and revit.pack_origin(name)[0] == "builtin"
    params, task = args.get("params"), args.get("task")
    if not isinstance(params, dict) or not isinstance(task, str) or not task.strip():
        raise ValueError("run requires a params object and nonempty task text")
    _check_params(pack, params)
    fields = {p["name"] for p in pack.parameters}
    text = session.request_text
    bindings, assumptions, defaults = [], [], []
    for p in pack.parameters:
        key = p["name"]
        answers = _form_values(session, key)
        if key not in params:
            if "default" not in p:
                continue
            if _disputed_default(p, text, fields, answers):
                assumptions.append(Interpretation(param=key, text=f"default {compact(p['default'])} used "
                                                   f"although the request mentions {key}"))
            if (p.get("source") == "designer" or choice_source(p)
                    or (p["type"] in NUMERIC_TYPES and isinstance(p["default"], str))):
                # An omitted optional choice (often "") is a sentinel, not a Revit name.
                # The renderer supplies this exact default when the binding is absent.
                defaults.append(f"{key}={compact(p['default'])}")
                continue
            bindings.append(ParamBinding(name=key, value=p["default"], unit=p.get("unit"),
                                         source=Source.default, evidence="default:" + name))
            continue
        value = params[key]
        binding = ParamBinding(name=key, value=value, unit=p.get("unit"), source=Source.tool, evidence="")
        if choice_source(p):
            binding.value, evidence = _match(value, await reads.choices(p), key)
            if binding.value != value:
                binding.display = f"{compact(binding.value)} (from {compact(value)})"
            binding.evidence = evidence
            if any(same_json(v, binding.value) for v in answers) and auto._supported(
                    binding, session, "", session.request_answers, p["type"], p.get("unit")):
                binding.source, binding.evidence = Source.answer, key
        else:
            stated = _stated(p, value, text, fields, answers)
            span = stated or _mentioned(p, value, text)
            if span:
                binding.source = Source.answer if stated and answers else Source.designer
                binding.evidence = _literal_citation(span)
                label = "来自你的请求" if session.chinese else "read from your request"
            else:
                binding.source, binding.evidence = Source.preference, "preference:model_choice"
                label = "模型选择" if session.chinese else "chosen by the model"
            if not stated:
                assumptions.append(Interpretation(param=key, text=f"{key}: {label}: {span or compact(value)}"))
        bindings.append(binding)
    spec = TaskSpec(task=task, action={"kind": "run_tool", "tool": name}, parameters=bindings,
                    snapshot_fingerprint=reads.snapshot.fingerprint, interpretations=assumptions,
                    language=session.language or "en")
    valid, problems, _ = revit.store.validate_params(name, spec.execution_projection()["params"])
    if not valid:
        raise ValueError(", ".join(problems) + ". Declared parameters: " + ", ".join(p["name"] for p in pack.parameters))
    errors = validate_spec(spec, pack) + mention_errors(spec, pack, session.picks_for(revit.scope))
    report = reconcile(spec, reads.snapshot, pack)
    if (any(e.code != "unconfirmed_interpretation" for e in errors) or report.conflicts
            or report.questions or report.interpretations_required):
        return ToolOutcome({"error": "invalid_spec", "errors": [e.model_dump() for e in errors],
                            "reconcile": report.model_dump()})
    selection_target = uses_current_selection(spec, pack)
    if direct_reader and not selection_target and not assumptions:
        result = await try_read(spec, session)
        if result is None:
            raise ValueError(f"{name} is unavailable for direct read on this device")
        if result.get("success") and result.get("evidence_id"):
            reads.record_reader(name, result)
        return ToolOutcome(result, read_tool=name)

    normalized = spec.model_dump(mode="json")
    lines = spec.card().splitlines()[:-1]  # The entry supplies the last (confirmation) line.
    if defaults:
        lines.append(("工具默认值: " if session.chinese else "Pack defaults: ") + ", ".join(defaults))
    if session.entry.card_hint:
        lines.append(session.entry.card_hint)
    card = "\n".join(lines)
    event = {"spec": normalized, "card": card, "errors": [e.model_dump() for e in errors],
             "reconcile": report.model_dump(mode="json")}
    if assumptions:
        event["confirm_interpretations"] = [i.param for i in assumptions]
    _, reference = session.selection_messages.get(revit.scope, (None, None))
    if selection_target:
        event["selection_target"] = True
        if reference:
            event["selection_reference"] = reference.model_dump(exclude_defaults=True)
    if selection := selection_for_card(spec, pack, session):
        event["assistant_selection"] = selection
    return ToolOutcome({"accepted": report.ready}, spec_event=event)
