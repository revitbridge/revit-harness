"""Render approval fields without letting their contents create card lines."""
import json
import re
from typing import Any

from pydantic import BaseModel, Field, field_validator
from revit_bridge.spec.models import Source, TaskSpec

from revit_harness.errors import ApiError


_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
TASK_LIMIT = 300


def one_line(value, limit):
    text = " ".join(_CONTROLS.sub(" ", str(value)).split())
    return text if len(text) <= limit else text[:limit - 3] + "..."


def escape_controls(text):
    return _CONTROLS.sub(lambda match: json.dumps(match[0])[1:-1], text)


def line_json(value, **options):
    # Keep human-readable Unicode, including Revit names. Escape NEL, LS and PS
    # (and other C1 controls) that json.dumps leaves literal with ensure_ascii=False.
    return escape_controls(json.dumps(value, ensure_ascii=False, **options))


def checked_lines(fields):
    text = "\n".join(fields)
    # Comparing the fields also catches a trailing separator and CR followed by LF.
    rendered = text.splitlines()
    if rendered != fields or any(_CONTROLS.search(line) for line in rendered):
        raise ApiError(422, "invalid_spec", "An approval field contains a line break or control character.")
    return text


def defaults_line(items, chinese):
    return ("工具默认值: " if chinese else "Pack defaults: ") + ", ".join(items)


class CardSpec(TaskSpec):
    # Defaults absent from the execution projection still belong to the approved card.
    omitted_defaults: dict[str, Any] = Field(default_factory=dict)
    card_hint: str = ""

    @field_validator("task")
    @classmethod
    def normalize_task(cls, value):
        task = one_line(value, TASK_LIMIT)
        if not task:
            raise ValueError("run requires nonempty task text")
        return task

    @field_validator("parameters")
    @classmethod
    def single_line_displays(cls, bindings):
        for binding in bindings:
            binding.display = escape_controls(binding.display)
        return bindings

    def applied_defaults(self):
        bound = {p.name: p.value for p in self.parameters if p.source == Source.default}
        return bound | self.omitted_defaults

    def selection_lines(self):
        return []

    def card_fields(self):
        fields = [f"Task: {self.task}"]
        if self.action.kind == "run_tool":
            fields.append(f"Tool: {escape_controls(self.action.tool or '')} (run_tool)")
        else:
            fields.append(f"Code: execute_code ({len((self.action.code or '').splitlines())} lines)")
        fields.append("Parameters:" if self.parameters else "Parameters: none")
        names = [escape_controls(p.name) for p in self.parameters]
        width = max(map(len, names), default=0)
        for name, p in zip(names, self.parameters):
            shown = p.display or line_json(p.value)
            if p.unit and (unit := escape_controls(p.unit)) not in shown:
                shown += " " + unit
            source = p.source.value
            if p.evidence != source:
                source += f" ({escape_controls(p.evidence)})"
            fields.append(f"  {name.ljust(width)} = {shown.ljust(28)} source: {source}")
        if self.interpretations:
            fields.append("Interpretations:")
            for item in self.interpretations:
                mark = "[x]" if item.confirmed else "[ ]"
                fields.append(f"  {mark} {escape_controls(item.text)}")
        if self.steps:
            fields.append("Steps: " + "  ".join(f"{i} {escape_controls(s)}" for i, s in enumerate(self.steps, 1)))
        fields.extend(self.selection_lines())
        if defaults := self.applied_defaults():
            items = [f"{escape_controls(k)}={line_json(v, separators=(',', ':'))}" for k, v in defaults.items()]
            fields.append(defaults_line(items, self.language == "zh"))
        if self.card_hint:
            fields.append(escape_controls(self.card_hint))
        return fields

    def card(self, *, confirmation=True):
        fields = self.card_fields()
        if confirmation:  # The gate keeps the bridge footer. Clients supply their own approval step.
            fields.append("Confirm? (yes / change something)")
        return checked_lines(fields)


class Selection(BaseModel):
    document_id: str
    element_ids: list[int]


class SelectionSetter(BaseModel):
    tool: str
    count: int


class AssistantSelection(Selection):
    set_by: SelectionSetter


class SelectionSpec(CardSpec):
    selection: AssistantSelection | Selection

    def selection_lines(self):
        count = len(self.selection.element_ids)
        zh = self.language == "zh"
        lines = [f"已选构件数量: {count}" if zh else f"Selected elements: {count}"]
        if isinstance(self.selection, AssistantSelection):
            tool = escape_controls(self.selection.set_by.tool)
            lines.append(f"与助手在本次对话中使用 {tool} 设置的选择一致" if zh else
                         f"Matches the selection the assistant set with {tool} in this conversation")
        return lines


def stored_spec(data):
    model = SelectionSpec if "selection" in data else CardSpec
    return model.model_validate(data)
