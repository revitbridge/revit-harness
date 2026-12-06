"""Bind plain planner arguments to bridge specs and host-owned evidence."""
import re
from decimal import Decimal

from revit_bridge.capabilities.scalars import BOOLEAN_TYPES, NUMERIC_TYPES, bare_literal
from revit_bridge.spec.models import ParamBinding, Source, TaskSpec
from revit_bridge.spec.rules import reconcile, validate_spec

from revit_harness.direct_reads import selection_for_card, try_read
from revit_harness.errors import ApiError
from revit_harness.lean_context import Reads, choice_source, compact
from revit_harness.mention_check import mention_errors
from revit_harness.plans import same_json
from revit_harness.ports import current
from revit_harness.selection import targets_current_selection
from revit_harness.tools import ToolOutcome


def _check_params(pack, params):
    declared = {p["name"]: p for p in pack.parameters}
    problems = [f"undeclared parameter {name}" for name in params if name not in declared]
    for name, p in declared.items():
        value, kind = params.get(name), p["type"]
        if p.get("required", "default" not in p) and (name not in params or isinstance(value, str) and not value.strip()):
            problems.append(f"missing required parameter {name}")
        if name not in params:
            continue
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


def load_pack(tool):
    revit = current().revit
    name = revit.require_tool_name(tool)
    pack = revit.store.load(name)
    if pack is None or pack.name != name:
        raise ValueError(f"unknown tool {name}. Declared parameters: none")
    return pack


def _literal(value):
    return value if isinstance(value, str) else compact(value)


def request_label(source, chinese):
    if source == Source.designer:
        return "来自你的请求" if chinese else "from your request"
    return "模型选择" if chinese else "chosen by the model"


def _request_span(text, value, unit):
    """A display hint only. Compare values without assigning words to parameters."""
    if type(value) in (int, float):
        powers = {"m": 0, "cm": -2, "mm": -3}
        for m in re.finditer(r"([+-]?(?:\d+(?:\.\d+)?|\.\d+))(?:\s*(mm|cm|m)\b)?", text):
            delta = (powers[m[2]] - powers[unit]) if m[2] in powers and unit in powers else 0
            if Decimal(f"{m[1]}e{delta}") == Decimal(str(value)):
                return m[0]
    else:
        literal = _literal(value)
        if literal and literal in text:
            return literal


def _match(value, options, name):
    matches = [(v, ref) for v, ref in options if same_json(v, value)]
    if not matches and isinstance(value, str):
        folded = "".join(value.casefold().split())
        matches = [(v, ref) for v, ref in options if isinstance(v, str) and "".join(v.casefold().split()) == folded]
    if len(matches) == 1:
        return matches[0]
    problem = "ambiguous" if matches else "unknown"
    available = compact([v for v, _ in options[:20]])
    raise ApiError(422, "invalid_choice", f"{name}: {problem} choice {compact(value)}. Valid values: {available}")


async def run_pack(tool, params, task, session, *, reads=None, direct=False):
    """Build and validate the same pack spec for model proposals and structured calls."""
    revit = current().revit
    pack = load_pack(tool)
    if not isinstance(params, dict) or not isinstance(task, str) or not task.strip():
        raise ValueError("run requires a params object and nonempty task text")
    _check_params(pack, params)
    name = pack.name
    selection_target = targets_current_selection(name, pack.parameters, params)
    if direct and selection_target:
        raise ApiError(422, "selection_target", "This call targets the current selection. Supply explicit element IDs.")
    if reads is None:
        reads = Reads(session, await revit.snapshot_now(await revit.client(), []))
    texts = [session.request_text]
    if not direct:
        for entry in session.request_answers:
            answers = entry.get("answers", entry.get("answer", ""))
            if isinstance(answers, list):
                for answer in answers:
                    texts.extend((answer["label"], _literal(answer["value"])))
            else:
                texts.append(answers)
    bindings, defaults, inputs = [], [], {}
    for p in pack.parameters:
        key = p["name"]
        if key not in params:
            if "default" not in p:
                continue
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
        if direct:
            inputs[key] = {"value": value, "source": "designer", "evidence": f"call:{key}={_literal(value)}"}
        if choice_source(p):
            choices = await reads.choices(p, supplied=value if direct else None)
            binding.value, binding.evidence = _match(value, choices, key)
            if direct:
                binding.display = f"{compact(binding.value)} (designer: {inputs[key]['evidence']})"
            elif binding.value != value:
                binding.display = f"{compact(binding.value)} (from {compact(value)})"
        elif direct:
            binding.source, binding.evidence = Source.designer, inputs[key]["evidence"]
        else:
            span = next((span for text in texts if (span := _request_span(text, value, binding.unit))), None)
            if span:
                binding.source, binding.evidence = Source.designer, "literal:" + span
            else:
                binding.source, binding.evidence = Source.preference, "preference:model_choice"
            label = request_label(binding.source, session.chinese)
            binding.display = f"{compact(value)}{(' ' + binding.unit) if binding.unit else ''} ({label})"
        bindings.append(binding)
    spec = TaskSpec(task=task, action={"kind": "run_tool", "tool": name}, parameters=bindings,
                    snapshot_fingerprint=reads.snapshot.fingerprint,
                    language=session.language or "en")
    valid, problems, _ = revit.store.validate_params(name, spec.execution_projection()["params"])
    if not valid:
        raise ApiError(422, "invalid_spec", ", ".join(problems))
    errors = validate_spec(spec, pack) + mention_errors(spec, pack, session.picks_for(revit.scope))
    report = reconcile(spec, reads.snapshot, pack)
    if errors or not report.ready:
        return ToolOutcome({"error": "invalid_spec", "errors": [e.model_dump() for e in errors],
                            "reconcile": report.model_dump()})
    if pack.read_only and revit.pack_origin(name)[0] == "builtin" and not selection_target:
        result = await try_read(spec, session)
        if result is None:
            raise ValueError(f"{name} is unavailable for direct read on this device")
        if result.get("success") and result.get("evidence_id"):
            reads.record_reader(name, result)
        return ToolOutcome(result, read_tool=name)

    lines = spec.card().splitlines()[:-1]  # The entry supplies the last (confirmation) line.
    if defaults:
        lines.append(("工具默认值: " if session.chinese else "Pack defaults: ") + ", ".join(defaults))
    if session.entry.card_hint and not direct:
        lines.append(session.entry.card_hint)
    event = {"spec": spec.model_dump(mode="json"), "card": "\n".join(lines), "errors": [e.model_dump() for e in errors],
             "reconcile": report.model_dump(mode="json")}
    if direct:
        event["inputs"] = inputs
    if selection_target:
        _, reference = session.selection_messages.get(revit.scope, (None, None))
        event["selection_target"] = True
        if reference:
            event["selection_reference"] = reference.model_dump(exclude_defaults=True)
    if selection := selection_for_card(spec, pack, session):
        event["assistant_selection"] = selection
    return ToolOutcome({"accepted": report.ready}, spec_event=event)
