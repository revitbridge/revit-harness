"""Bind plain planner arguments to bridge specs and host-owned evidence."""
import re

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


def _designer(binding, p, session):
    # Cite the literal as written, including its stated unit. The support check
    # examines the original line (e.g. which coordinate a zero belongs to).
    words = session.request_text
    for line in words.splitlines():
        numeric = p["type"] in NUMERIC_TYPES
        pattern = None if numeric else auto._value_pattern(binding.value)
        matches = auto._numeric_matches(line, binding.value) if numeric else (pattern.finditer(line) if pattern else ())
        for match in matches:
            unit = auto._UNIT.match(line[match.end():]) if numeric else None
            end = match.end() + (unit.end() if unit else 0)
            # Include an adjacent field name so identical numbers are distinguishable on the card.
            prefix = re.search(re.escape(binding.name).replace("_", "[ _]") + r"\s*[=:]?\s*$",
                               line[:match.start()], re.I)
            binding.evidence = line[prefix.start() if prefix else match.start():end]
            if auto._supported(binding, session, line, [], p["type"], p.get("unit")):
                binding.source = Source.designer
                return True
    return False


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
    bindings, assumptions, defaults = [], [], []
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
        if choice_source(p):
            binding.value, evidence = _match(value, await reads.choices(p), key)
            if binding.value != value:
                binding.display = f"{compact(binding.value)} (from {compact(value)})"
            if not _answer(binding, p, session):
                binding.evidence = evidence
        elif not (_answer(binding, p, session) or _designer(binding, p, session)):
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
    if direct_reader:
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
    card = "\n".join([*lines, session.entry.confirm_step])
    event = {"spec": normalized, "card": card, "errors": [e.model_dump() for e in errors],
             "reconcile": report.model_dump(mode="json")}
    if assumptions:
        event["confirm_interpretations"] = [i.param for i in assumptions]
    session.proposed_in_request = True
    session.spec = normalized
    _, reference = session.selection_messages.get(revit.scope, (None, None))
    session.card_selection = None
    if reference and uses_current_selection(spec, pack):
        session.card_selection = (revit.scope, reference)
        event["selection_reference"] = reference.model_dump(exclude_defaults=True)
    if selection := selection_for_card(spec, pack, session):
        event["assistant_selection"] = selection
    return ToolOutcome({"accepted": report.ready}, spec_event=event)
