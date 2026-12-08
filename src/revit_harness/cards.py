"""Render approval fields without letting their contents create card lines."""
import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from revit_bridge.spec.models import Source, TaskSpec

from revit_harness.errors import ApiError
from revit_harness.questions import MAX_OPTION_INTEGER


TASK_LIMIT = 300
VIEW_NAME_PREVIEW = 200


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def one_line(value, limit):
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in str(value)).split())
    return text if len(text) <= limit else text[:limit - 3] + "..."


def escaped_prefix(text, max_length=None, *, escape=None, json_spaces=False, edge_spaces=False):
    """Render a field without splitting an escape at the preview limit.

    With a delimiter, quote backslashes and the delimiter in raw text.
    Already formatted displays and JSON retain their existing escapes.
    """
    parts = []
    for match in re.finditer(r" {2,}|.", text, re.DOTALL):
        ch = match[0]
        if len(ch) > 1 or (edge_spaces and ch == " " and (match.start() == 0 or match.end() == len(text))):
            if json_spaces and max_length is not None and len(ch) * 6 > max_length:
                parts.append(r"\u0020" * (max_length // 6))
                return "".join(parts), False
            ch = r"\u0020" * len(ch) if json_spaces else rf"\s{{{len(ch)}}}"
        elif escape is not None and ch in ("\\", escape):
            ch = "\\" + ch
        elif not ch.isprintable():
            ch = json.dumps(ch)[1:-1]
        if max_length is not None:
            max_length -= len(ch)
            if max_length < 0:
                return "".join(parts), False
        parts.append(ch)
    return "".join(parts), True


def escape_controls(text, *, max_length=None):
    return escaped_prefix(text, max_length, escape="")[0]


def card_json(value, **options):
    return escaped_prefix(json.dumps(value, ensure_ascii=False, **options))[0]


def line_json(value, **options):
    # Wire JSON must round-trip spaces and existing JSON escapes as well.
    text = json.dumps(value, ensure_ascii=False, **options)
    if text.isprintable():
        return text
    return "".join(ch if ch.isprintable() else json.dumps(ch)[1:-1] for ch in text)


def checked_lines(fields):
    text = "\n".join(fields)
    # Comparing the fields also catches a trailing separator and CR followed by LF.
    rendered = text.splitlines()
    if rendered != fields or any(not line.isprintable() for line in rendered):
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
            binding.display = escaped_prefix(binding.display)[0]
        return bindings

    def applied_defaults(self):
        bound = {p.name: p.value for p in self.parameters if p.source == Source.default}
        return bound | self.omitted_defaults

    def selection_lines(self):
        return []

    def card_fields(self):
        fields = [f"Task: {escape_controls(self.task)}"]
        if self.action.kind == "run_tool":
            fields.append(f"Tool: {escape_controls(self.action.tool or '')} (run_tool)")
        else:
            fields.append(f"Code: execute_code ({len((self.action.code or '').splitlines())} lines)")
        fields.append("Parameters:" if self.parameters else "Parameters: none")
        names = [escape_controls(p.name) for p in self.parameters]
        width = max(map(len, names), default=0)
        for name, p in zip(names, self.parameters):
            shown = p.display or card_json(p.value)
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
            items = [f"{escape_controls(k)}={card_json(v, separators=(',', ':'))}" for k, v in defaults.items()]
            fields.append(defaults_line(items, self.language == "zh"))
        if self.card_hint:
            fields.append(escape_controls(self.card_hint))
        return fields

    def card(self, *, confirmation=True):
        fields = self.card_fields()
        if confirmation:  # The gate keeps the bridge footer. Clients supply their own approval step.
            fields.append("Confirm? (yes / change something)")
        return checked_lines(fields)


class OpenViewAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["open_view"]
    name: str

    @field_validator("name")
    @classmethod
    def require_name(cls, value):
        if not value.strip():
            raise ValueError("open_view requires a nonempty view name")
        return value


class OpenViewByIdAction(OpenViewAction):
    view_id: int = Field(strict=True, gt=0, le=MAX_OPTION_INTEGER)
    view_type: str
    document_id: str = Field(min_length=1)


def view_preview(value):
    shown, complete = escaped_prefix(value, VIEW_NAME_PREVIEW, escape="", edge_spaces=True)
    return shown if complete else shown + f" ... ({len(value)} characters)"


class OpenViewSpec(CardSpec):
    action: OpenViewByIdAction | OpenViewAction

    def execution_projection(self):
        # A native command and a pack of the same name have distinct gate tokens.
        return self.action.model_dump()

    def card_fields(self):
        shown = view_preview(self.action.name)
        if isinstance(self.action, OpenViewByIdAction):
            shown = f"id {self.action.view_id}, {view_preview(self.action.view_type)} - {shown}"
        fields = ["Activate view: " + shown]
        if self.card_hint:
            fields.append(escape_controls(self.card_hint))
        return fields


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
    action = data.get("action")
    if isinstance(action, dict) and action.get("kind") == "open_view":
        return OpenViewSpec.model_validate(data)
    model = SelectionSpec if "selection" in data else CardSpec
    return model.model_validate(data)
