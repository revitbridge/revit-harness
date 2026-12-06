"""Bind plain planner arguments to bridge specs and host-owned evidence."""
import re
from decimal import Decimal, InvalidOperation

from revit_bridge.capabilities.scalars import BOOLEAN_TYPES, NUMERIC_TYPES, bare_literal
from revit_bridge.spec.models import Interpretation, ParamBinding, Source, TaskSpec
from revit_bridge.spec.rules import reconcile, validate_spec

from revit_harness import auto
from revit_harness.direct_reads import selection_for_card, try_read
from revit_harness.lean_context import choice_source, compact
from revit_harness.mention_check import mention_errors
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


def _answer(binding, p, session):
    for entry in session.request_answers:
        items = entry.get("answers")
        if not isinstance(items, list):
            continue
        for item in items:
            if item["id"] != binding.name or not same_json(item["value"], binding.value):
                continue
            binding.evidence = item["id"]
            if auto._supported(binding, session, "", [{"answers": [item]}], p["type"], p.get("unit")):
                binding.source = Source.answer
                return True
    return False


_NUMBER = re.compile(r"(?<![a-zA-Z0-9_.+-])[+-]?(?:(?:\d{1,3}(?:[,，]\d{3})+|\d+)"
                     r"(?:[.．]\d+)?|[.．]\d+)(?:[eE][+-]?\d+)?(?![\d_])")
_LENGTH_POWER = {"m": 0, "cm": -2, "mm": -3}
_SEPARATORS = str.maketrans({"，": "", ",": "", "．": "."})
_ASSIGNMENT = re.compile(r"""([a-zA-Z_]\w*)\s*[=:：]\s*['"]?$""")


def _field_name(name):
    names = [r"(?<!\w)" + re.escape(name).replace("_", "[ _]"), *auto._FIELD_NAMES.get(name, ())]
    if name == "elevation":
        names.append("标高")
    return "(?:" + "|".join(names) + ")"


def _field_prefix(names):
    return re.compile("(?:" + "|".join(_field_name(name) for name in names)
                      + r""")\s*(?:[=:：]|is\b|of\b|为)?\s*['"]?$""", re.I)


_DIMENSION = _field_prefix((*auto._FIELD_NAMES, "elevation"))


def _number_evidence(line, field, value, unit, named, fields):
    if type(value) not in (int, float):
        return None  # Some packs use an empty string as the omitted numeric default.
    wanted = Decimal(str(value))
    for match in _NUMBER.finditer(line):
        before, after = line[:match.start()], line[match.end():]
        if re.search(r"\d[.,，．]$", before) or re.match(r"[.,，．]\d", after):
            continue
        prefix = field.search(before)
        stated = auto._UNIT.match(after)
        end = match.end()
        symbol = unit
        if stated:
            symbol = stated[1].casefold()
            symbol = auto._UNIT_NAMES.get(symbol, symbol)
            end += stated.end()
        if not prefix:
            # A length can stand alone in prose or a tuple, unless a field owns it.
            if named or not stated or _ASSIGNMENT.search(before):
                continue
            if _DIMENSION.search(before) or (fields and fields.search(before)):
                continue
            if before.strip() and symbol not in _LENGTH_POWER:
                continue
        tail = line[end:]
        if tail.strip() and not (stated and tail[0].isspace() or re.match(r"[,，。;；.!?、)\]]", tail.lstrip())):
            continue
        try:
            number = Decimal(match[0].translate(_SEPARATORS))
            if unit != symbol:
                if unit not in _LENGTH_POWER or symbol not in _LENGTH_POWER:
                    continue
                # Shifting the exponent preserves every digit, independent of Decimal's precision.
                sign, digits, exponent = number.as_tuple()
                shift = _LENGTH_POWER[symbol] - _LENGTH_POWER[unit]
                number = Decimal((sign, digits, exponent + shift))
        except InvalidOperation:
            continue
        if number == wanted:
            return line[prefix.start() if prefix else match.start():end]


def _designer_evidence(name, value, p, text, fields=None):
    field = _field_prefix([name])
    if p["type"] in NUMERIC_TYPES:
        named = _mentions_parameter(text, name)
        for line in text.splitlines():
            if quote := _number_evidence(line, field, value, p.get("unit"), named, fields):
                return quote
        return None
    list_value = isinstance(value, str) and any(c in value for c in ",;，；")
    if list_value:
        pattern = re.compile(r"(?<![\d.+\-．])" + re.escape(value) + r"(?!\d|[.．]\d)")
    else:
        pattern = auto._value_pattern(value)
    if pattern is None:
        return None
    for line in text.splitlines():
        for match in pattern.finditer(line):
            before, after = line[:match.start()], line[match.end():]
            if list_value and (re.search(r"\d\s*[,;，；]\s*$", before) or
                               re.match(r"\s*[,;，；]\s*[+\-\d]|\s+\d", after)):
                continue
            if isinstance(value, str) and not list_value and (match[0] != value or re.match(r"-[a-zA-Z0-9]", after)):
                continue
            assigned = _ASSIGNMENT.search(before)
            if assigned and assigned[1].casefold() != name.casefold():
                continue
            prefix = field.search(before)
            return line[prefix.start() if prefix else match.start():match.end()]


def _designer(binding, p, session, fields=None):
    if evidence := _designer_evidence(binding.name, binding.value, p, session.request_text, fields):
        binding.source = Source.designer
        binding.evidence = evidence
        return True
    return False


def _mentions_parameter(text, name):
    return re.search(_field_name(name) + r"(?:\s*[=:：为]\s*|\s+|(?=[+\-\d]))"
                     r"(?!\s*(?:(?:as|is|of|the)\s+)*default\b|\s*默认)"
                     r"[^\s=:：,;，；]", text, re.I)


def inspect_card(card, session, message, policy):
    """Recheck literal evidence and give the shared policy each value in its declared units."""
    spec = card["spec"]
    pack = current().revit.store.load(spec["action"]["tool"])
    if pack is None:
        return "excluded_tool"
    parameters = {p["name"]: p for p in pack.parameters}
    fields = _field_prefix(parameters)
    bindings = []
    equivalents = []
    for binding in spec["parameters"]:
        name, value = binding["name"], binding["value"]
        numeric = type(value) in (int, float)
        coordinate_list = isinstance(value, str) and any(c in value for c in ",;，；")
        if binding["source"] == "designer" and (numeric or coordinate_list):
            parameter = parameters.get(name)
            if not parameter:
                return "unverified_evidence"
            quote = _designer_evidence(name, value, parameter, session.request_text, fields)
            if quote != binding["evidence"]:
                return "unverified_evidence"
            literal = f"{name}={value}"
            if numeric and parameter.get("unit"):
                literal += " " + parameter["unit"]
            equivalents.append(literal)
            binding = {**binding, "evidence": literal}
        bindings.append(binding)
    # Only the inspection copy uses the declared units. The pending card, its
    # execution projection and the evidence displayed to the designer stay intact.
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
    fields = _field_prefix(p["name"] for p in pack.parameters)
    bindings, assumptions, defaults = [], [], []
    for p in pack.parameters:
        key = p["name"]
        if key not in params:
            if "default" not in p:
                continue
            if (_mentions_parameter(session.request_text, key)
                    and not _designer_evidence(key, p["default"], p, session.request_text, fields)):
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
            if not _answer(binding, p, session):
                binding.evidence = evidence
        elif not (_answer(binding, p, session) or _designer(binding, p, session, fields)):
            binding.source = Source.preference
            binding.evidence = "preference:model_choice"
            if not direct_reader:
                label = "模型选择" if session.chinese else "chosen by the model"
                assumptions.append(Interpretation(param=key, text=f"{key}: {label}: {compact(value)}"))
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
