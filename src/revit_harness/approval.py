"""Render the complete designer prompt for proposal sizing and approval."""
import json

from revit_harness.cards import (
    TASK_LIMIT, CodeSpec, OpenViewSpec, bound_prompt, checked_lines, defaults_line, escape_controls, escaped_prefix,
    wrapped_field,
)
from revit_harness.driver import binding_label, selection_preview
from revit_harness.errors import ApiError
from revit_harness.trace import Redactor


def check_prompt_size(spec, pack, keys, *, structured=False):
    prompt = approval_prompt(spec, pack, Redactor(*keys), structured=structured)
    if prompt is not None:
        bound_prompt(prompt, code=isinstance(spec, CodeSpec))


def _prompt_redact(value, redactor):
    # Redactor.clean also replaces lone surrogates. Keep them distinct until escaping.
    if isinstance(value, str):
        for key in sorted(redactor.keys, key=len, reverse=True):
            value = value.replace(key, "[redacted]")
        value = redactor.spelled(value)
    elif isinstance(value, list):
        return [_prompt_redact(item, redactor) for item in value]
    elif isinstance(value, dict):
        return {_prompt_redact(k, redactor): _prompt_redact(v, redactor) for k, v in value.items()}
    return value


def _prompt_field(value, redactor, *, label=False):
    value = _prompt_redact(value, redactor)
    if isinstance(value, str):
        text, _ = escaped_prefix(value, escape="=" if label else '"')
        return text if label else '"' + text + '"'
    return escaped_prefix(json.dumps(value, ensure_ascii=False), json_spaces=True)[0]


def approval_prompt(spec, pack, redactor, *, structured=False):
    if isinstance(spec, CodeSpec):
        # Redact full fields before inserting any display line breaks.
        fields = spec.card_fields(clean=lambda text: _prompt_redact(text, redactor), wrap=True)
        return checked_lines(fields[:-1] if spec.card_hint else fields)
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
        if binding and binding.display and (at := binding.display.find(" (asked: ")) >= 0:
            shown += escape_controls(_prompt_redact(binding.display[at:], redactor))  # task book 32 N1
        if binding and binding.source == "agent":
            shown += " (source: agent, agent:derived)"
        elif not structured and binding and (label := binding_label(binding, spec.language == "zh")):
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
    if getattr(spec, "expect", None):
        lines.extend(spec.expect_lines(lambda text: _prompt_redact(text, redactor)))
    if selection:
        lines.extend(_prompt_redact(line, redactor) for line in spec.selection_lines())
    return checked_lines([part for line in lines for part in wrapped_field(line)])
