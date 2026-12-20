"""Bind plain planner arguments to bridge specs and host-owned evidence."""
import hashlib
import json
import re
from dataclasses import dataclass
from decimal import Decimal

from revit_bridge.capabilities.scalars import BOOLEAN_TYPES, NUMERIC_TYPES, bare_literal
from revit_bridge.capabilities.schema import optional_element_pick
from revit_bridge.spec.models import ParamBinding, Source
from revit_bridge.spec.rules import reconcile

from revit_harness.approval import check_prompt_size
from revit_harness.evolution import file_stamp
from revit_harness.cards import (
    TASK_LIMIT, AgentBinding, CardSpec, SelectionSpec, one_line, single_card, stored_spec, validate_pack_spec,
    value_size_problems,
)
from revit_harness.call_timing import timed
from revit_harness.direct_reads import try_read
from revit_harness.driver import binding_label, selection_preview
from revit_harness.errors import ApiError
from revit_harness.lean_context import Reads, choice_source, compact, current_selection, remember_execution
from revit_harness.ports import current
from revit_harness.snapshots import SnapshotEntry, readable_snapshot
from revit_harness.read_client import element_guard, inline_reader


ASKED = " (asked: "


def asked_value(binding):
    """The value the caller asked for when the harness sent another (task book 32 N1), else None."""
    display = getattr(binding, "display", None) or ""
    at = display.find(ASKED)
    if at < 0 or not display.endswith(")"):
        return None
    try:
        return json.loads(display[at + len(ASKED):-1])
    except ValueError:
        return None


def asked_names(spec):
    return {b.name: value for b in getattr(spec, "parameters", ()) if (value := asked_value(b)) is not None}


async def common_parameter_name(pack, params, reads):
    """Task book 32 N1: set_parameter by a common English name sends the member every named element uses."""
    from revit_harness import parameter_names
    from revit_harness.written_code import generalization
    work = generalization.get()
    asked = params.get("parameter_name")
    if (pack.name != "set_parameter" or work is None or not work.host.chat_approval
            or re.search(r"\benglish\s+(?:parameter\s+)?names?\b", pack.description, re.I)
            or not parameter_names.candidates(asked) or not parameter_names.explicit_ids(params)):
        return params, reads, None
    if reads is None:
        reads = Reads(await readable_snapshot())
    try:
        client = await current().revit.client()
    except (ApiError, OSError):
        return params, reads, None
    member = await parameter_names.resolve(params, client, reads.snapshot.document.get("document_id"), reads.stamp,
                                           work.state.parameter_categories)
    if not member or member == asked:
        return params, reads, None
    normalized = work.host.asking.get().get("normalized")
    note = f"parameter_name: {asked} -> {member}"
    if normalized is not None and note not in normalized:
        normalized.append(note)
    return {**params, "parameter_name": member}, reads, asked


@dataclass
class ToolOutcome:
    result: object
    spec_event: dict | None = None
    questions_event: dict | None = None
    read_tool: str | None = None
    no_tool_event: dict | None = None  # the planner found no tool that fits: ends the turn
    repeat: dict | None = None  # the earlier execution this call repeats; no card was issued
    observation: SnapshotEntry | None = None


async def bind_card(data, session, *, model=False):
    given = data["spec"]
    if data.get("selection_target"):
        selection = await current_selection(session)
        if given.get("snapshot_document_id") and selection["document_id"] != given["snapshot_document_id"]:
            raise ApiError(409, "card_changed", "The active project changed. Request a new card.")
        if remembered := session.assistant_selection:
            selection["set_by"] = {"tool": remembered.tool, "count": remembered.count}
        given["selection"] = selection
    spec = stored_spec(given)
    if isinstance(spec, SelectionSpec):
        ids = spec.selection.element_ids
        data["selection_count"] = len(ids)
        param = data.pop("selection_param", None)
        # A scalar picker cannot represent a multi-element selection.
        if param and (len(ids) == 1 or (param["name"], param["type"]) == ("element_ids", "string")):
            value = ",".join(map(str, ids)) if param["type"] == "string" else ids[0]
            binding = ParamBinding(name=param["name"], value=value, source=Source.tool, evidence="tool:current_selection")
            chinese = spec.language == "zh"
            binding.display = selection_preview(ids, chinese) or f"{compact(value)} ({binding_label(binding, chinese)})"
            spec.parameters.append(binding)
            spec.omitted_defaults.pop(binding.name)
        check_prompt_size(spec, current().revit.pack_for(spec), current().known_secrets(), structured=not model)
    if model:
        data.update(run="confirm", run_reason="lean_needs_person")
    data.update(single_card(spec, data))


def selection_parameter(name, parameters, params, *, builtin):
    # Empty box reference IDs use the supplied corners.
    if not builtin or name not in ("select_in_box", "set_section_box"):
        return next((p for p in parameters if p["name"] in ("element_id", "element_ids")
                     and p.get("default") == "" and params.get(p["name"]) in (None, "")), None)


def targets_current_selection(name, parameters, params):
    # The planner uses this lookup for its built-in readers.
    return name == "delete_selected" or selection_parameter(name, parameters, params, builtin=True) is not None


def same_json(left, right):
    """Compare JSON values by type and value. JSON booleans and numbers are distinct."""
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, dict):
        return isinstance(right, dict) and left.keys() == right.keys() and all(same_json(v, right[k]) for k, v in left.items())
    if isinstance(left, list):
        return isinstance(right, list) and len(left) == len(right) and all(same_json(a, b) for a, b in zip(left, right))
    return left == right


def omitted_defaults(pack, bindings):
    bound = {binding.name for binding in bindings}
    return {p["name"]: p["default"] for p in pack.parameters if "default" in p and p["name"] not in bound}


def check_params(pack, params):
    declared = {p["name"]: p for p in pack.parameters}
    effective = {name: p["default"] for name, p in declared.items() if "default" in p}
    effective.update(params)
    if sizes := value_size_problems((f"parameter {name}", value) for name, value in effective.items()):
        raise ValueError(". ".join(sizes) + ".")
    problems = [f"undeclared parameter {name}" for name in params if name not in declared]
    for name, p in declared.items():
        value, kind = params.get(name), p["type"]
        if p.get("required", "default" not in p) and (name not in params or isinstance(value, str) and not value.strip()):
            problems.append(f"missing required parameter {name}")
        if name not in params:
            continue
        if kind in ("int", "integer") and type(value) is not int:
            valid = False
        elif kind in NUMERIC_TYPES:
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


def not_a_tool(name):
    """What an unknown tool name is instead, when it names a helper, a row source or a guide."""
    from revit_harness import guides, helpers, row_sources
    key = name.casefold().replace("_", "")
    helper = next((h for h in helpers.catalogue.latest if h.casefold() == key), None)
    if helper:
        return f" {helper} is a helper for code: list it in uses of harness_code."
    if name in row_sources.SOURCES:
        return f" {name} is a row source: use it in rows_from."
    if name in guides.catalogue:
        return f" {name} is a guide: read it with harness_tools kind guides."
    return ""


def load_pack(tool):
    revit = current().revit
    name = revit.require_tool_name(tool)
    pack = revit.store.load(name)
    if pack is None or pack.name != name:
        raise ValueError(f"unknown tool {name}.{not_a_tool(name)} Declared parameters: none")
    if issue := getattr(pack, "helper_error", None):
        raise ValueError(f"Unhealthy tool {name}: {issue}")
    return pack


def _literal(value):
    return value if isinstance(value, str) else compact(value)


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


def _sketch_matches(pack, params, points):
    if not points or pack.name in ("move_elements", "copy_elements"):
        return set()
    units = {p["name"]: p.get("unit") for p in pack.parameters}
    matches = set()
    # Exact prefixes exclude displacements, offsets and angles even when measured in mm.
    for prefix in ("", "start_", "end_", "axis_start_", "axis_end_", "center_", "origin_"):
        axes = "xyz" if prefix + "z" in units else "xy"
        names = [prefix + axis for axis in axes]
        if all(units.get(n) == "mm" and type(params.get(n)) in (int, float) for n in names):
            position = tuple(params[n] for n in names)
            if any(point[:len(position)] == position for point in points):
                matches.update(names)
    return matches


def supplies(params, name):
    """Whether a call or row supplies a derived name. Task book 31 M2: set names all its values and set.<name> one."""
    if name in params:
        return True
    head, dot, key = name.partition(".")
    values = params.get("set")
    return head == "set" and bool(dot) and isinstance(values, dict) and key in values


def check_derived(params, derived):
    unknown = sorted(name for name in set(derived) if not supplies(params, name))
    if unknown:
        raise ValueError("derived must name supplied parameters: " + ", ".join(unknown))


def check_derived_rows(rows, derived):
    """A row table: each derived name is supplied by at least one row (fields and set names are often optional)."""
    unknown = sorted(name for name in set(derived) if not any(supplies(row, name) for row in rows))
    if unknown:
        raise ValueError("derived must name supplied parameters: " + ", ".join(unknown))


def require_stated_write(derived, *, builtin_read):
    if derived and not builtin_read:
        raise ApiError(422, "lean_needs_person", "A structured write with agent-derived values requires review.")


def direct_reader(pack, builtin, target):
    return builtin and pack.read_only and pack.name != "delete_selected" and target is None


@timed("prepare")
def check_batch_entry(tool, params, derived):
    revit = current().revit
    pack = load_pack(tool)
    builtin = revit.pack_origin(pack.name)[0] == "builtin"
    target = selection_parameter(pack.name, pack.parameters, params, builtin=builtin)
    if not direct_reader(pack, builtin, target):
        raise ValueError("requires a built-in read with explicit targets")
    check_params(pack, params)
    check_derived(params, derived)
    valid, problems, _ = revit.store.validate_params(pack.name, params)
    if not valid:
        raise ValueError(", ".join(problems))


async def prepare_pack(tool, params, task, session, *, reads=None, direct=False, derived=(), read_only=False,
                       unattended=False, allow_selection=False, expect=None, require_expect=False):
    """Build and validate the same pack spec for model proposals and structured calls."""
    revit = current().revit
    origin, path = revit.pack_origin(revit.require_tool_name(tool))
    try:
        before = hashlib.sha256(path.read_bytes()).hexdigest() if origin == "user" and path else None
        pack = load_pack(tool)
        stamp = file_stamp(path, pack.version) if before is not None else None
        if revit.pack_origin(pack.name) != (origin, path) or stamp and stamp.file_sha256 != before:
            raise ApiError(409, "tool_changed", "The published tool changed. Call the tool again.")
    except OSError:
        raise ApiError(409, "tool_changed", "The published tool changed. Call the tool again.") from None
    if not isinstance(params, dict) or not isinstance(task, str) or not one_line(task, TASK_LIMIT):
        raise ValueError("run requires a params object and nonempty task text")
    name = pack.name
    builtin = origin == "builtin"
    if expect and builtin:
        raise ValueError("expect applies only to a single writing user tool.")
    if not builtin and require_expect and not expect:
        raise ApiError(422, "expect_required", "The grant requires expected count changes for a user tool.")
    target = selection_parameter(name, pack.parameters, params, builtin=builtin)
    reader = name if direct_reader(pack, builtin, target) else None
    if read_only and reader is None:
        raise ValueError("no longer a direct built-in read")
    check_derived(params, derived)
    if unattended:
        require_stated_write(derived, builtin_read=builtin and pack.read_only)
    selection_target = name == "delete_selected" or target is not None
    # Keep the selection recheck for user packs, but let them interpret their own defaults.
    selection_param = target if builtin and target and optional_element_pick(target) else None
    if selection_param and params.get(selection_param["name"]) == "":
        params = {k: v for k, v in params.items() if k != selection_param["name"]}
    check_params(pack, params)
    if direct and selection_target and (unattended or not allow_selection or not selection_param
                                        or (selection_param["name"], selection_param["type"]) != ("element_ids", "string")):
        raise ApiError(422, "selection_target", "This call targets the current selection. Supply explicit element IDs.")
    asked = None
    if direct and builtin:
        params, reads, asked = await common_parameter_name(pack, params, reads)
    live_params = [p for p in pack.parameters if p["name"] in params and choice_source(p)]
    if reads is None and (not direct or live_params):
        # Check a card's exact spelling live before resolving a cache miss as a fuzzy match.
        levels = [params[p["name"]] for p in live_params if not reader and choice_source(p) == "levels"]
        reads = Reads(await readable_snapshot(level_names=levels))
    texts = [session.request_text]
    if not direct:
        for entry in session.request_answers:
            answers = entry.get("answers", entry.get("answer", ""))
            if isinstance(answers, list):
                for answer in answers:
                    texts.extend((answer["label"], _literal(answer["value"])))
            else:
                texts.append(answers)
    sketch_matches = _sketch_matches(pack, params, reads.sketch_points) if not direct else set()
    bindings, inputs = [], {}
    for p in pack.parameters:
        key = p["name"]
        if p == selection_param:
            continue  # Bound from the live read when the proposal is released.
        if key not in params:
            if "default" not in p:
                continue
            if (p.get("source") == "designer" or choice_source(p)
                    or (p["type"] in NUMERIC_TYPES and isinstance(p["default"], str))):
                # An omitted optional choice (often "") is a sentinel, not a Revit name.
                # The renderer supplies this exact default when the binding is absent.
                continue
            bindings.append(ParamBinding(name=key, value=p["default"], unit=p.get("unit"),
                                         source=Source.default, evidence="default:" + name))
            continue
        value = params[key]
        binding = ParamBinding(name=key, value=value, unit=p.get("unit"), source=Source.tool, evidence="")
        if direct and key not in derived:
            inputs[key] = {"value": value, "source": "designer", "evidence": f"call:{key}={_literal(value)}"}
        selected = reads.selection_choices(p, value) if not direct and reads.selection else []
        if selected or choice_source(p):
            if (direct and reader and getattr(revit, "inline_reads", False) and inline_reader(reads.snapshot, pack)
                    and element_guard(p, value, reads.snapshot)):
                binding.evidence = "tool:element_at_dispatch"
            else:
                choices = selected or await reads.choices(p, supplied=value if direct else None)
                binding.value, binding.evidence = _match(value, choices, key)
            if direct and key not in derived:
                binding.display = f"{compact(binding.value)} (designer: {inputs[key]['evidence']})"
            elif selected and not choice_source(p) and p.get("source") == "designer":
                binding.source = Source.designer
            elif binding.value != value:
                binding.display = f"{compact(binding.value)} (from {compact(value)})"
        elif direct:
            if key not in derived:
                binding.source, binding.evidence = Source.designer, inputs[key]["evidence"]
        else:
            span = next((span for text in texts if (span := _request_span(text, value, binding.unit))), None)
            if span:
                binding.source, binding.evidence = Source.designer, "literal:" + span
            elif key in sketch_matches:
                binding.source, binding.evidence = Source.preference, "preference:sketch_match"
            else:
                binding.source, binding.evidence = Source.preference, "preference:model_choice"
        if key in derived:
            binding = AgentBinding(name=key, value=binding.value, display=binding.display, unit=binding.unit,
                                   source="agent", evidence="agent:derived", choice_evidence=binding.evidence or None)
            inputs[key] = {"value": value, "source": binding.source, "evidence": binding.evidence}
        elif not direct and (label := binding_label(binding, session.chinese)):
            binding.display = f"{compact(binding.value)}{(' ' + binding.unit) if binding.unit else ''} ({label})"
        if asked is not None and key == "parameter_name":
            # The card, the prompt and the ledger show the name sent and the name asked.
            binding.display = f"{compact(binding.value)}{ASKED}{compact(asked)})"
            if binding.evidence.startswith("call:"):
                binding.evidence = f"call:{key}={_literal(asked)}"
        bindings.append(binding)
    spec = CardSpec(task=task, action={"kind": "run_tool", "tool": name}, parameters=bindings, published=stamp, expect=expect,
                    omitted_defaults=omitted_defaults(pack, bindings), card_hint="" if direct else session.entry.card_hint,
                    language=session.language or "en")
    if not reader:
        check_prompt_size(spec, pack, current().known_secrets(), structured=direct)
    if reads is None:
        # Static structured parameters can be bound and measured before reading the project.
        reads = Reads(await readable_snapshot())
    spec.snapshot_fingerprint = reads.snapshot.fingerprint
    spec.snapshot_document_id = reads.snapshot.document.get("document_id")
    spec.snapshot_document_state = reads.stamp
    valid, problems, _ = revit.store.validate_params(name, spec.execution_projection()["params"])
    if not valid:
        raise ApiError(422, "invalid_spec", ", ".join(problems))
    errors = validate_pack_spec(spec, pack)
    report = reconcile(spec, reads.snapshot, pack)
    if errors or not report.ready:
        return ToolOutcome({"error": "invalid_spec", "errors": [e.model_dump() for e in errors],
                            "reconcile": report.model_dump()})
    event = {"spec": spec.model_dump(mode="json"), "errors": [e.model_dump() for e in errors],
             "reconcile": report.model_dump(mode="json")}
    if direct:
        event["inputs"] = inputs
    if selection_target:
        event["selection_target"] = True
        event["selection_param"] = selection_param
    return ToolOutcome({"accepted": report.ready}, spec_event=event, read_tool=reader, observation=reads.entry)


async def read_prepared(outcome, session, reads):
    name = outcome.read_tool
    spec = outcome.spec_event["spec"]
    version = current().writes.read_version()
    result = await try_read(stored_spec(spec), session, outcome.observation)
    if result is None:
        raise ValueError(f"{name} is unavailable for direct read on this device")
    if result.get("success"):
        remember_execution(session, result, version, spec=spec, direct_read=True)
        if reads is not None and result.get("evidence_id"):
            reads.record_reader(name, result)
    return ToolOutcome(result, read_tool=name)


@timed("prepare")
async def run_pack(tool, params, task, session, *, reads=None, direct=False, derived=(), read_only=False,
                   unattended=False, allow_selection=False, expect=None, require_expect=False):
    outcome = await prepare_pack(tool, params, task, session, reads=reads, direct=direct, derived=derived,
                                 read_only=read_only, unattended=unattended, allow_selection=allow_selection,
                                 expect=expect, require_expect=require_expect)
    return await read_prepared(outcome, session, reads) if outcome.read_tool else outcome
