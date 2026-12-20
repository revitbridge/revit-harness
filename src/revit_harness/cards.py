"""Render approval fields without letting their contents create card lines."""
import hashlib
import json
import re
import unicodedata
from contextvars import ContextVar
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer, model_validator
from revit_bridge.capabilities.template import CODE, Lexer
from revit_bridge.snapshot.selection import MAX_SELECTION
from revit_bridge.spec.models import ParamBinding, Source, TaskSpec
from revit_bridge.spec.rules import validate_spec
from revit_bridge.validators.builtin import CATEGORY_RE

from revit_harness import helpers
from revit_harness.document_changes import DocumentStamp
from revit_harness.errors import ApiError
from revit_harness.questions import MAX_OPTION_INTEGER


TASK_LIMIT = 300
VIEW_NAME_PREVIEW = 200
DESCRIPTION_LIMIT = 500      # characters of a written tool's description
# A code card shows the caller's whole body and names the library versions.
CODE_CARD_LINES = 120
CODE_CARD_CHARS = 8000
CODE_PROBE_CHARS = 24_000
# 75% of the monitor's 160k brief, less 40k for verified helper metadata
# and 16k for numbering, instructions and other facts. Check the actual brief too.
CODE_UNATTENDED_CHARS = 64_000
# Bound by the host for this invocation only. Never take the mode from a spec.
unattended_code = ContextVar("unattended_code", default=False)
COMBINED_CHARS = CODE_CARD_CHARS + helpers.EXTRA_CHARS
CODE_LINE_CHARS = 400
VALUE_CHARS = 4000
CALL_VALUE_CHARS = 16000
PROMPT_CHARS = 30_000
CARD_CHARS = 60_000
VALUE_LIMITS = (f"Parameter defaults and supplied values take up to {VALUE_CHARS} JSON characters each "
                f"and {CALL_VALUE_CHARS} in total per call.")
CODE_LIMITS = (f"Written C# allows up to {CODE_CARD_LINES} lines, {CODE_CARD_CHARS} characters "
               f"and {CODE_LINE_CHARS} characters per line.")
UNATTENDED_LIMITS = (f"Unattended mode allows up to {CODE_UNATTENDED_CHARS} characters of written C# "
                     "without line limits. Above 120 lines or 8000 characters after wrapping, a saved tool "
                     "is callable only unattended until condensed.")
WRITTEN_BY_MODEL = "Written by the model"
CODE_DELETES = "This code deletes"
CODE_OPAQUE = "This code calls by name at run time: the harness cannot read through it"
_UNICODE_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})|\\U([0-9a-fA-F]{8})")
CODE_LINGERS = "This code keeps running after this run"
_DELETES = re.compile(r"delete|purge|remove|erase|ungroup|disassemble", re.I)
# Late binding: a call whose target is a string, a number or a value built at run time (reflection,
# a Revit command looked up by id, an enum parsed from text), so the words above need not appear.
_OPAQUE = re.compile(
    r"\b(?:Get(?:Runtime)?(?:Method|Member|Field|Propert(?:y|ie)|Constructor|Event)s?|GetTypeInfo|InvokeMember"
    r"|Invoke|DynamicInvoke|CreateDelegate|CreateInstance|MethodInfo|MethodBase|MemberInfo|Expressions?|dynamic"
    r"|Activator|Reflection|Assembly|Type\s*\.\s*GetType"
    r"|PostCommand|RevitCommandId|PostableCommand|LookupCommandId|LookupPostableCommandId"
    r"|Enum\s*\.\s*(?:Parse|TryParse|ToObject))\b",
    re.I)
# Code that outlives the approved run: an event subscription, an external event or an updater
# runs again later, with nobody approving that run.
_LINGERS = re.compile(
    r"\b(?:EventHandler|ExternalEvent|IExternalEventHandler|IUpdater|UpdaterRegistry|AddTrigger|Idling"
    r"|Document(?:Changed|Opened|Opening|Created|Creating|Saving|Saved|SavingAs|SavedAs|Closing|Closed"
    r"|Printing|Printed|Synchronizing\w*|Synchronized\w*)|ViewActivat(?:ed|ing)|DialogBoxShowing"
    r"|FailuresProcessing|ControlledApplication)\b",
    re.I)
# The shape of a subscription or of work handed to later, whatever the event is called: a member
# that gets a handler added (a lambda, a delegate, a new handler, a method group), any event
# arguments type, any Register...( call, a failures processor, a timer, a continuation or a thread.
# An ordinary `label.Text += suffix;` matches too: that only makes the card one a person or the
# reviewing agent reads.
_LINGERS_SHAPE = re.compile(
    r"\.\s*@?\w+\s*\+=\s*(?:\(|async\b|delegate\b|new\b|\w+\s*=>|@?[A-Za-z_][\w.\s]*;)"
    r"|\b\w*EventArgs\b|\bRegister\w*\s*\(|\bI\w*Failures\w*Processor\b"
    r"|(?-i:\b(?:Timer|Thread)\b)|ContinueWith|ThreadPool|\b(?:BeginInvoke|Threading|IProgress|GetAwaiter"
    r"|OnCompleted|SynchronizationContext|PeriodicTimer|await)\b|\bProgress\s*<|\bTask\s*\.\s*(?:Run|Factory)\b",
    re.I)
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_COMMENTS_AND_DIRECTIVES = re.compile(r"/\*.*?\*/|//[^\r\n]*|^[^\S\r\n]*\#[^\r\n]*", re.S | re.M)


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def value_size_problems(items):
    """Count each effective value's JSON spelling once, including string quotes and escapes."""
    problems = []
    total = 0
    advice = "Split the data across several parameters or several calls"
    for label, value in items:
        try:
            size = len(json.dumps(value, ensure_ascii=False, allow_nan=False))
        except (TypeError, ValueError, RecursionError):
            problems.append(f"{label} must be a JSON value")
            continue
        total += size
        if size > VALUE_CHARS:
            problems.append(f"{label} has {size} characters as JSON; the limit is {VALUE_CHARS}. {advice}")
    if total > CALL_VALUE_CHARS:
        problems.append(f"the parameter values total {total} characters as JSON; the limit is {CALL_VALUE_CHARS}. "
                        "Split the data across several calls")
    return problems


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


def positive_zeros(value):
    """Copy a wire result for clients that reject negative zero in JSON numbers."""
    if isinstance(value, dict):
        return {key: positive_zeros(item) for key, item in value.items()}
    if isinstance(value, list):
        return [positive_zeros(item) for item in value]
    return 0.0 if isinstance(value, float) and value == 0.0 else value


def line_json(value, *, normalize_zeros=False, **options):
    # Wire JSON must round-trip spaces and existing JSON escapes as well.
    if normalize_zeros:
        value = positive_zeros(value)
    text = json.dumps(value, ensure_ascii=False, **options)
    if text.isprintable():
        return text
    return "".join(ch if ch.isprintable() else json.dumps(ch)[1:-1] for ch in text)


def _check_display_size(label, size, limit):
    if size > limit:
        raise ApiError(422, "invalid_args", f"The displayed {label} has {size} characters; the limit is {limit}. "
                       "Use shorter values or fewer values per call. For a batch, split it across calls "
                       "(send fewer writes per batch).")


def bound_card(card, *, clean=None):
    # Measure stable proposal data. Confirmation availability belongs to the current host/status.
    measured = {key: value for key, value in card.items() if key != "confirm"}
    spec = measured.get("spec", {})
    action = spec.get("action", {})
    if action.get("kind") == "execute_code":
        if unattended_code.get():
            return card
        # A pending unattended proposal can be revisited after a mode change.
        if problem := code_too_long(action["code"]):
            raise ApiError(422, "code_too_long", f"Ask mode requires a complete code card: {problem}.")
    if spec.get("elements"):
        measured["spec"] = {key: value for key, value in spec.items() if key != "elements"}
    if selection := spec.get("selection"):
        # bind_card records provenance when it copies Revit's selection into a picker.
        # Keep all other fields, including the preview, evidence and any caller-supplied IDs.
        parameters = []
        for binding in spec["parameters"]:
            if (binding["name"] in ("element_id", "element_ids") and binding["source"] == "tool"
                    and binding["evidence"] == "tool:current_selection"):
                binding = {**binding, "value": ""}
            parameters.append(binding)
        measured["spec"] = {**spec, "selection": {**selection, "element_ids": []}, "parameters": parameters}
    if clean:
        measured = clean(measured)
    _check_display_size("card as JSON", len(line_json(measured)), CARD_CHARS)
    return card


def bound_prompt(prompt, *, code=False):
    if not (code and unattended_code.get()):
        _check_display_size("approval prompt", len(prompt), PROMPT_CHARS)
    return prompt


def bounded_result(text, shown):
    if len(text) <= shown:
        return text
    return text[:shown] + f" ... [cut by the host: {len(text)} characters in total, the first {shown} shown]"


def single_card(spec, data):
    return bound_card({**data, "spec": spec.model_dump(mode="json"), "card": spec.card(confirmation=False),
                       "card_id": spec.spec_hash()})


def checked_lines(fields):
    text = "\n".join(fields)
    # Comparing the fields also catches a trailing separator and CR followed by LF.
    rendered = text.splitlines()
    if rendered != fields or any(not line.isprintable() for line in rendered):
        raise ApiError(422, "invalid_spec", "An approval field contains a line break or control character.")
    return text


def wrapped_field(field):
    """Wrap one escaped approval field. Only the renderer can start a continuation line."""
    width = 400
    continued = "    | "
    if len(field) <= width:
        yield field
        return
    prefix, start = "", 0
    # A real space count fits in a string length. Arbitrarily long digit strings are ordinary text.
    for token in re.finditer(r"\\(?:u[0-9a-fA-F]{4}|s\{[0-9]{1,19}\}|.)|.", field, re.DOTALL):
        if len(prefix) + token.end() - start > width:
            yield prefix + field[start:token.start()]
            prefix, start = continued, token.start()
    yield prefix + field[start:]


def defaults_line(items, chinese):
    return ("工具默认值: " if chinese else "Pack defaults: ") + ", ".join(items)


class AgentBinding(ParamBinding):
    source: Literal["agent"]
    evidence: Literal["agent:derived"]
    choice_evidence: str | None = None

    def bridge_binding(self):
        # The bridge checks Revit choices and accepts explicit non-designer values as preferences.
        return ParamBinding(name=self.name, value=self.value, unit=self.unit, display=self.display,
                            source=Source.tool if self.choice_evidence else Source.preference,
                            evidence=self.choice_evidence or "preference:agent_derived")


def validate_pack_spec(spec, pack):
    if any(isinstance(p, AgentBinding) for p in spec.parameters):
        bindings = [p.bridge_binding() if isinstance(p, AgentBinding) else p for p in spec.parameters]
        spec = spec.model_copy(update={"parameters": bindings})
    return validate_spec(spec, pack)


class Replacement(BaseModel):
    version: str
    file_sha256: str


class _Category(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    category: str = Field(pattern=CATEGORY_RE.pattern)


class Added(_Category):
    added: int = Field(ge=0)


class Deleted(_Category):
    deleted: int = Field(ge=0)


class Unchanged(_Category):
    unchanged: Literal[True]

    @field_validator("unchanged", mode="before")
    @classmethod
    def only_true(cls, value):
        if value is not True:
            raise ValueError("unchanged must be true")
        return value


Expectations = Annotated[list[Added | Deleted | Unchanged], Field(min_length=1, max_length=5)]
CodeExpectations = Annotated[list[Added | Deleted | Unchanged], Field(min_length=1, max_length=12)]
EXPECT_HELP = ('Give expect 1-5 entries such as [{"category":"OST_Walls","added":2}]. '
               'Use exactly one of added, deleted (nonnegative integers), or unchanged (true) per entry.')


class CardSpec(TaskSpec):
    context: str | None = Field(None, max_length=1500)
    expect: Expectations | None = None
    published: Replacement | None = None
    snapshot_document_id: str | None = None
    snapshot_document_state: DocumentStamp | None = None
    parameters: list[ParamBinding | AgentBinding]
    # Defaults absent from the execution projection still belong to the approved card.
    omitted_defaults: dict[str, Any] = Field(default_factory=dict)
    card_hint: str = ""

    @model_serializer(mode="wrap")
    def serialize_card(self, handler):
        fields = handler(self)
        if self.snapshot_document_id is None:
            fields.pop("snapshot_document_id", None)  # Preserve historical card hashes.
        if self.snapshot_document_state is None:
            fields.pop("snapshot_document_state", None)
        if fields.get("expect") is None:
            fields.pop("expect", None)
        if fields.get("replacement") is None:
            fields.pop("replacement", None)
        for key in ("published", "generalizing", "lineage_token", "active_replacement", "context"):
            if not fields.get(key):
                fields.pop(key, None)
        return fields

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

    def expect_lines(self, clean=lambda text: text):
        for entry in self.expect or ():
            yield from wrapped_field("Expect: " + clean(card_json(entry.model_dump())))

    def card_fields(self, *, align=True):
        fields = [f"Task: {escape_controls(self.task)}"]
        if self.action.kind == "run_tool":
            fields.append(f"Tool: {escape_controls(self.action.tool or '')} (run_tool)")
        else:
            fields.append(f"Code: execute_code ({len(csharp_lines(self.action.code or ''))} lines)")
        fields.extend(self.expect_lines())
        fields.append("Parameters:" if self.parameters else "Parameters: none")
        names = [escape_controls(p.name) for p in self.parameters]
        width = max(map(len, names), default=0)
        for name, p in zip(names, self.parameters):
            shown = p.display or card_json(p.value)
            if p.unit and (unit := escape_controls(p.unit)) not in shown:
                shown += " " + unit
            source = p.source if isinstance(p, AgentBinding) else p.source.value
            if p.evidence != source:
                source += f" ({escape_controls(p.evidence)})"
            if align:
                name, shown = name.ljust(width), shown.ljust(28)
            fields.append(f"  {name} = {shown} source: {source}")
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


def _readable(code):
    """The text as the C# compiler reads it: a unicode escape names its character and format
    characters drop out."""
    def decoded(match):
        point = int(match[1] or match[2], 16)
        return chr(point) if point < 0x110000 and not 0xD800 <= point <= 0xDFFF else match[0]

    return "".join(ch for ch in _UNICODE_ESCAPE.sub(decoded, code) if unicodedata.category(ch) != "Cf")


def careful_code(code):
    """Conservative classification for grant review and background rewrites."""
    return ("code that deletes" if code_deletes(code) else
            "code the harness cannot read through" if code_opaque(code) else
            "code that keeps running after this run" if code_lingers(code) else None)


def code_deletes(code):
    """Whether written code may delete: a textual check that errs on the side of yes. It looks for
    delete, purge, remove, erase, ungroup or disassemble anywhere, a comment or a string included, in the text
    as typed and as the compiler reads it."""
    return bool(_DELETES.search(code) or _DELETES.search(_readable(code)))


def code_opaque(code):
    """Whether written code calls something the text does not name: reflection, a delegate made
    from a name, an expression tree, ``dynamic``, a Revit command looked up by id or an enum
    parsed from text. Such code can delete without saying so."""
    return bool(_OPAQUE.search(code) or _OPAQUE.search(_readable(code)))


def code_lingers(code):
    """Whether written code may leave something running after the approved run: an event
    subscription (to any event, recognised by its shape), an external event, an updater, a
    registration, a timer, a continuation or a thread. It reads the text as typed and as the
    compiler reads it, including shapes split by comments and preprocessor lines."""
    for text in (code, _readable(code)):
        if (_LINGERS.search(text) or _LINGERS_SHAPE.search(text)
                or _LINGERS_SHAPE.search(_BLOCK_COMMENT.sub(" ", text))
                or _LINGERS_SHAPE.search(_COMMENTS_AND_DIRECTIVES.sub(" ", text))):
            return True
    return False


_NUMBER = r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?[fFdDmMuUlL]*"
_NUMBER_LIST = re.compile(rf"(?<![\w.]){_NUMBER}(?:\s*,\s*{_NUMBER})+(?!\w)")


def _mostly_literal(line):
    literal = 0
    try:
        for token in Lexer(line).tokens():
            if token.context.endswith("string literal"):
                literal += token.end - token.start
            elif token.context == CODE:
                literal += sum(m.end() - m.start() for m in _NUMBER_LIST.finditer(line, token.start, token.end))
    except ValueError:
        return False
    return literal * 2 > len(line.strip())


def csharp_lines(code: str) -> list[str]:
    """Split physical C# lines. A final newline terminates the last displayed line."""
    lines = re.split(r"\r\n|[\r\n\x85\u2028\u2029]", code)
    if lines[-1] == "":
        lines.pop()
    return lines


def combined_limit(*, probe=False):
    if unattended_code.get() and not probe:
        return CODE_UNATTENDED_CHARS + helpers.EXTRA_CHARS
    return COMBINED_CHARS


def code_too_long(code, *, probe=False, unattended=False):
    """Check the caller's body before adding any library source."""
    max_chars = CODE_PROBE_CHARS if probe else CODE_UNATTENDED_CHARS if unattended else CODE_CARD_CHARS
    lines = [] if probe or unattended else csharp_lines(code)
    if len(lines) > CODE_CARD_LINES:
        return f"it has {len(lines)} lines; the limit is {CODE_CARD_LINES}. Split the work into smaller tools"
    if len(code) > max_chars:
        return f"it has {len(code)} characters; the limit is {max_chars}. Split the work into smaller tools"
    for number, line in enumerate(lines, 1):
        if len(line) > CODE_LINE_CHARS:
            advice = (f"move the data into a parameter (up to {VALUE_CHARS} characters each) or wrap the line"
                      if _mostly_literal(line) else "wrap the line")
            return f"line {number} has {len(line)} characters; the limit is {CODE_LINE_CHARS}; {advice}"
    return None


class SavedTool(BaseModel):
    """What a successful run of written code is saved as: the bridge's pack fields."""
    model_config = ConfigDict(extra="forbid")
    name: str
    description: str = Field(min_length=1, max_length=DESCRIPTION_LIMIT)
    code_template: str
    parameters: list[dict] = Field(default_factory=list)
    uses: dict[str, int] = Field(default_factory=dict, strict=True, exclude_if=lambda v: not v)

    @field_validator("uses", mode="before")
    @classmethod
    def pinned_library(cls, value):
        return {item.name: item.version for item in helpers.pinned(value)}


def numbered_code(code, clean=None):
    shown = clean(code) if clean else code
    lines = csharp_lines(shown)
    width = len(str(len(lines)))
    numbered = []
    for number, line in enumerate(lines, 1):
        body = "".join(ch if ch.isprintable() else json.dumps(ch)[1:-1] for ch in line.expandtabs(4))
        numbered.append(f"  {number:>{width}}: {body}")
    return numbered


class CodeSpec(CardSpec):
    """A card for code the model wrote: the bridge's ``execute_code`` action plus the tool it is
    saved as. The action's code is the template rendered with the declared defaults."""
    elements: dict | None = Field(None, exclude_if=lambda v: v is None)
    save: SavedTool
    expect: CodeExpectations | None = None
    run_once: bool = Field(False, exclude_if=lambda v: not v)
    single_body: bool = Field(False, exclude_if=lambda v: not v)
    auto_fixed: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    builtin_alternatives: list[str] = Field(default_factory=list, max_length=3, exclude_if=lambda v: not v)
    label: str | None = Field(None, exclude_if=lambda v: v is None)
    uses_added: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    replacement: Replacement | None = None
    generalizing: str | None = None
    lineage_token: str | None = None
    active_replacement: bool = False

    def source(self):
        return helpers.Source(self.action.code, helpers.pinned(self.save.uses))

    def execution_projection(self):
        if self.elements:
            return {**super().execution_projection(), "code": self.elements["programs"][0][0]}
        return {**super().execution_projection(), "code": self.source().code}

    def validation_errors(self):
        action = self.action.model_copy(update={"code": self.source().code})
        return validate_spec(self.model_copy(update={"action": action}), None)

    @model_validator(mode="after")
    def check_defaults(self):
        if len(self.source().code) > combined_limit():
            raise ValueError("Combined source exceeds the code limit.")
        defaults = [p.get("default") for p in self.save.parameters]
        problems = value_size_problems((f"the default of parameter {p.get('name')}", p.get("default"))
                                       for p in self.save.parameters)
        if problems:
            raise ValueError(". ".join(problems))
        if self.action.code_parameters and compact(self.action.code_parameters) != compact(defaults):
            raise ValueError("The code arguments must match the displayed defaults in declaration order.")
        return self

    @field_validator("action")
    @classmethod
    def require_code(cls, action):
        if action.kind != "execute_code" or not (action.code or "").strip():
            raise ValueError("a code card needs execute_code with code")
        if problem := code_too_long(action.code, unattended=unattended_code.get()):
            raise ValueError("a code card shows the whole code: " + problem)
        return action

    def deletes(self):
        return code_deletes(self.source().code)

    def opaque(self):
        return code_opaque(self.source().code)

    def lingers(self):
        return code_lingers(self.source().code)

    def code_lines(self, clean=None):
        """The whole code as card lines. Nothing is cut: longer code gets no card (code_too_long)."""
        return numbered_code(self.action.code, clean)

    def card_fields(self, clean=None, *, wrap=False):
        """Number and wrap code on both surfaces. In a form, redact fields first and wrap values too."""
        tidy = clean or (lambda text: text)
        fields = [f"Task: {escape_controls(tidy(self.task))}", WRITTEN_BY_MODEL]
        if self.elements:
            plan = self.elements
            if plan["builtin"]:
                fields.pop()
            tables = {plan["name"]: plan}
            tables.update((name, sibling["elements"]) for name, sibling in plan.get("siblings", {}).items())
            for name in dict.fromkeys(e["tool"] for e in plan["calls"]) or tables:
                if name not in tables:
                    fields.append("Read: " + escape_controls(tidy(name)))
                    continue
                table = tables[name]
                data = table["rows"]
                fields.append(f"Tool: {escape_controls(tidy(name))} ({len(data)} rows)")
                if table["derived"]:
                    fields.append("agent:derived " + ", ".join(table["derived"]))
                if len(data) > 10:
                    fields.append("First and last rows shown. All rows are bound to this card.")
                    data = [data[0], data[-1]]
                fields.extend(escape_controls(tidy(compact(row))) for row in data)
        if self.deletes():
            fields.append(CODE_DELETES)
        if self.opaque():
            fields.append(CODE_OPAQUE)
        if self.lingers():
            fields.append(CODE_LINGERS)
        if self.elements and not self.elements["publish"]:
            pass
        elif self.run_once:
            fields.append("Run once without saving a tool.")
            if self.label:
                fields.append(f"Label: {escape_controls(tidy(self.label))}")
        elif self.generalizing:
            fields.append(f"Run once while {escape_controls(tidy(self.generalizing))} is being generalized.")
        else:
            fields.append(f"Save as tool: {escape_controls(tidy(self.save.name))}")
        if self.replacement:
            fields.append(f"Replace version {self.replacement.version}. A previous keep ends with this change.")
        fields.append(f"Description: {escape_controls(tidy(self.save.description))}")
        fields.extend(self.expect_lines(tidy))
        code = self.action.code
        digest = hashlib.sha256(code.encode("utf-8", errors="surrogatepass")).hexdigest()[:16]
        fields.append(f"Code sha256: {digest}")
        numbered = self.code_lines(clean)
        fields.append(f"Code ({len(numbered)} lines):")
        for line in numbered:
            fields.extend(wrapped_field(line))
        if self.save.uses:
            fields.append(tidy(helpers.label(self.save.uses, self.uses_added)))
        if self.save.parameters and not self.elements:
            items = [f"{escape_controls(tidy(str(p.get('name'))))}="
                     + escaped_prefix(tidy(json.dumps(p.get("default"), ensure_ascii=False)), json_spaces=True)[0]
                     + (" " + escape_controls(tidy(str(p["unit"]))) if p.get("unit") else "")
                     for p in self.save.parameters]
            values = ([f"  parameters[{i}] = {item}" for i, item in enumerate(items)] if self.action.code_parameters
                      else ["Parameters (this run uses the defaults): " + ", ".join(items)])
            for value in values:
                fields.extend(wrapped_field(value) if wrap else [value])
        if self.card_hint:
            fields.append(escape_controls(self.card_hint))
        return fields


class Selection(BaseModel):
    document_id: str
    element_ids: list[int] = Field(max_length=MAX_SELECTION)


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
    if isinstance(action, dict) and action.get("kind") == "execute_code":
        return CodeSpec.model_validate(data)
    model = SelectionSpec if "selection" in data else CardSpec
    return model.model_validate(data)
