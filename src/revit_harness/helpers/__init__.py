"""The packaged local functions, their pinned dependency graph and C# source map."""
from __future__ import annotations

import difflib
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from revit_bridge.capabilities.template import CODE
from revit_bridge.revit import sandbox

from revit_harness import code_literals
from revit_harness.helpers.manifest import REVIEWED, SHIPPED_BODIES


MAX_USES = 12
# test_writer_and_twelve_helper_monitor measures a 12-name closure with all source separators.
EXTRA_CHARS = 112_000
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
_EOL = re.compile(r"\r\n|[\r\n\x85\u2028\u2029]")


def _model_effects(words):
    """Identify direct model edits in the reviewed catalogue. Exclude detached geometry."""
    writes = {"CopyElements", "Duplicate", "MoveElement", "NewRoom", "SetCompoundStructure", "SetLayers", "Commit"}
    effects = set()
    for prefix, member, after in zip(words, words[1:], words[2:]):
        if prefix not in (".", "?."):
            continue
        if (member in writes and after == "(") or (member == "Curve" and after == "="):
            effects.add("write")
        if member == "Delete" and after == "(":
            effects.add("delete")
    return tuple(sorted(effects))


def _function_body(text):
    """Exclude unbalanced functions and trailing statements outside the local function."""
    words = [text[t.start:t.end] for t in code_literals.tokens(text) if t.context == CODE]
    if not words or words[0] not in ("{", "=>"):
        return False
    closing = {"(": ")", "[": "]", "{": "}"}
    stack = []
    for i, word in enumerate(words):
        if word in closing:
            stack.append(closing[word])
        elif word in closing.values() and (not stack or stack.pop() != word):
            return False
        if not stack and (words[0] == "{" or word == ";"):
            return i == len(words) - 1
    return False


class Helper(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    name: str = Field(pattern=r"^[A-Za-z_][A-Za-z_0-9]*$")
    version: int = Field(ge=1)
    group: Literal["basic", "loops", "regions", "3d", "view"] = "basic"
    status: Literal["experimental"] | None = None
    signature: Text
    summary: Text
    returns: Text
    units: Text
    tags: list[Text]
    applies_when: list[Text]
    not_for: list[Text]
    needs: list[Text]
    revit: int = Field(default=2024, ge=2024, le=9999)
    body: Text
    example: Text

    @model_validator(mode="after")
    def check(self):
        if self.summary.startswith("Experimental: ") != (self.status == "experimental"):
            raise ValueError("Experimental status and summary prefix must agree")
        if self.name in code_literals.KEYWORDS or len(set(self.needs)) != len(self.needs):
            raise ValueError("Reserved identifier or repeated dependency")
        if (_EOL.search(self.signature) or any(ch in self.signature for ch in "{};")
                or not re.search(r"\s" + self.name + r"(?:<\w+>)?\s*\(", self.signature)
                or not self.body.startswith(self.signature)):
            raise ValueError("Expected one signature matching the helper and body")
        rest = self.body[len(self.signature):].strip()
        if not _function_body(rest):
            raise ValueError("Expected a complete local function")
        sentence = r"[A-Za-z][^.!?\r\n]*\."
        summary_pattern = f"{sentence} {sentence}" if self.name == "IsCreated" else sentence
        if (not self.summary.isascii() or not re.fullmatch(summary_pattern, self.summary)
                or len(self.example.splitlines()) not in (2, 3)
                or not re.search(r"\b" + self.name + r"(?:<\w+>)?\s*\(", self.example)):
            raise ValueError("Expected an English summary and a two or three line call example")
        safe, warnings = sandbox.review(self.body)
        if not safe:
            raise ValueError("Sandbox refused helper: " + ", ".join(warnings))
        return self

    def brief(self):
        return dict(kind="helper", name=self.name, group=self.group, summary=self.summary)

    def row(self, full=False):
        row = dict(kind="helper", name=self.name, signature=self.signature, summary=self.summary,
                   units=self.units, version=self.version)
        if self.status:
            row["status"] = self.status
        if full:
            row.update(body=self.body, example=self.example)
        return row


class _Loader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep)
        if len(mapping) != len(node.value):
            raise ValueError("Duplicate YAML key")
        return mapping


class Catalogue:
    def __init__(self, directory: Path):
        self.latest = {}
        self.versions = {}
        self.effects = {}
        for path in sorted(directory.glob("*.yaml")):
            try:
                item = Helper.model_validate(yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader))
                key = item.name, item.version
                if key in self.versions or ("@" not in path.stem and item.name in self.latest):
                    raise ValueError(f"Duplicate helper {item.name}")
                if path.stem == item.name:
                    self.latest[item.name] = item
                elif path.stem != f"{item.name}@{item.version}":
                    raise ValueError("Filename does not match name and version")
                self.versions[key] = item
            except (ValueError, yaml.YAMLError) as exc:
                raise ValueError(f"Invalid helper {path.name}: {exc}") from exc
        if not self.latest:
            raise ValueError("Empty base helper catalogue")
        for item in self.versions.values():
            current = self.latest.get(item.name)
            if not current or item.version > current.version:
                raise ValueError(f"Missing current helper for {item.name} v{item.version}")
            self.resolve([item.name], root=item)
            text = item.body[len(item.signature):]
            words = [text[t.start:t.end] for t in code_literals.tokens(text) if t.context == CODE]
            self.effects[item.name, item.version] = _model_effects(words)
            for i, word in enumerate(words[:-1]):
                if (word in self.latest and word not in item.needs and words[i + 1] in ("(", "<")
                        and words[i - 1] not in (".", "?.", "::")):
                    raise ValueError(f"{item.name} calls {word} without declaring it in needs")
        self.latest = dict(sorted(self.latest.items()))
        names = list(self.latest)
        for name in names:
            for i in range(1, len(name)):
                prefix = name[:i]
                # Only the published offset family shares prefixes. Match whole identifiers.
                if prefix in self.latest and (prefix, name) not in {
                    ("OffsetLoop", "OffsetLoopEach"), ("OffsetLoop", "OffsetLoopOn"),
                    ("OffsetLoop", "OffsetLoopEachOn"), ("OffsetLoopEach", "OffsetLoopEachOn"),
                }:
                    raise ValueError(f"Helper name {prefix} is a prefix of {name}")
        pairs = "\n".join(f"{h.name}@{h.version}" for h in self.latest.values())
        self.status = {"count": len(names), "set": hashlib.sha256(pairs.encode()).hexdigest()}

    def group(self, query):
        key = query.strip().casefold()
        return [h for h in self.latest.values() if h.group == key]

    def resolve(self, uses, *, root=None) -> tuple[Helper, ...]:
        """Unpinned requests are lists. Stored mappings pin even transitive dependencies."""
        pinned = isinstance(uses, dict)
        if pinned:
            if any(type(v) is not int or not isinstance(k, str) for k, v in uses.items()):
                raise ValueError("Expected helper names mapped to integer versions")
        elif not isinstance(uses, list) or len(uses) > MAX_USES or not all(isinstance(n, str) for n in uses):
            raise ValueError(f"uses must list at most {MAX_USES} helper names")
        ordered, visiting = {}, set()

        def visit(name):
            if name in ordered:
                return
            if name in visiting:
                raise ValueError(f"Cyclic helper dependency at {name}")
            if pinned:
                if name not in uses:
                    raise ValueError(f"Missing pinned dependency {name}")
                item = self.versions.get((name, uses[name]))
                if not item:
                    raise ValueError(f"Missing pinned helper {name} v{uses[name]}")
            else:
                item = root if root and name == root.name else self.latest.get(name)
                if not item:
                    nearest = difflib.get_close_matches(name[:100], self.latest, cutoff=0)
                    raise ValueError(f"Unknown helper {name[:100]}. Nearest: {', '.join(nearest)}")
            visiting.add(name)
            for dep in item.needs:
                visit(dep)
            visiting.remove(name)
            ordered[name] = item

        # Only caller-supplied lists are forgiving. Stored pins and library
        # dependencies must still match the exact C# names and versions.
        names = {} if pinned or root else {name.casefold(): name for name in self.latest}
        for name in uses:
            visit(names.get(name.strip().casefold(), name))
        return tuple(ordered.values())


catalogue = Catalogue(Path(__file__).parent)


def pinned(uses):
    if not isinstance(uses, dict):
        raise ValueError("Saved uses must pin helper versions")
    return catalogue.resolve(uses)


def _library_row(item, full):
    row = item.row()
    key = item.name, item.version
    digest = hashlib.sha256(item.body.encode()).hexdigest()
    if full or SHIPPED_BODIES.get(key) != digest:
        return dict(row, body=item.body)
    effects = REVIEWED[key][1]
    if effects:
        # Includes the scope of temporary room cleanup and type-wide changes.
        row["returns"] = item.returns
    return dict(row, sha256=digest, effects=list(effects))


def library(*groups, full=False):
    """Monitor evidence by default. The rewrite writer needs the original source."""
    functions = {(h.name, h.version): h for uses in groups for h in catalogue.resolve(uses)}
    if not functions:
        return {}
    return {"trusted library source": [_library_row(h, full) for h in functions.values()]}


def label(uses, added=()):
    line = "Uses helpers: " + ", ".join(f"{name} v{version}" for name, version in uses.items())
    return line + (" (added by the harness: " + ", ".join(added) + ")" if added else "")


@dataclass(frozen=True)
class Source:
    body: str
    functions: tuple[Helper, ...]

    @property
    def pins(self):
        return {h.name: h.version for h in self.functions}

    @property
    def code(self):
        return "".join(h.body + "\n" for h in self.functions) + self.body

    def diagnostic(self, row):
        line = row.get("line")
        if row.get("in_wrapper") or type(line) is not int or line < 1:
            return row
        for item in self.functions:
            count = len(_EOL.findall(item.body)) + 1
            if line <= count:
                return dict(row, line=line, in_helper=item.name)
            line -= count
        return dict(row, line=line)


def _code_words(code):
    """Keep interpolation expressions in source order. Do not decode escapes in string data."""
    from revit_harness.cards import _readable

    lexer = code_literals.ExpressionLexer(code)
    for span in lexer.tokens():
        if span.context == CODE:
            part = _readable(code[span.start:span.end])
            yield from (part[t.start:t.end] for t in code_literals.tokens(part) if t.context == CODE)
        elif span.context.endswith("literal"):
            yield '""'
            end = span.start
            for start, expression in sorted(lexer.expressions):
                if start >= end:  # Nested holes belong to the recursive scan.
                    yield from _code_words(expression)
                    yield '""'
                    end = start + len(expression)
            lexer.expressions.clear()


def identifiers(code):
    """Unqualified calls in first-use order and caller declarations, even after a call."""
    try:
        words = list(_code_words(code))
    except (ValueError, RecursionError):
        return {}.keys(), set()  # Template validation and compilation own malformed C#.
    calls, declarations = {}, set()
    ends, parent = code_literals.groups(words)
    for i, word in enumerate(words):
        name = word.removeprefix("@")
        if name not in catalogue.latest:
            continue
        prev = words[i - 1] if i else ""
        if prev in (".", "?.", "::", "new"):
            continue
        after = words[i + 1] if i + 1 < len(words) else ""
        opening = code_literals.call_open(words, i)
        typed = prev.isidentifier() and prev not in (
            "return", "throw", "new", "await", "ref", "out", "in", "case", "yield", "else", "is", "as",
            "select", "where", "by", "on", "equals", "orderby", "group", "when", "do")
        # A greater-than sign before a call is also common in length comparisons.
        if prev in (">", ">>", ">>>", "]", "?", ")"):
            typed = (words[ends[opening] + 1:ends[opening] + 2] in (["=>"], ["{"], ["where"])
                     if opening in ends else after in ("=", ";", ",", ")", "in"))
        group = parent.get(i)
        lambda_arg = (prev in ("(", ",") and after in (",", ")") and group in ends
                      and words[ends[group] + 1:ends[group] + 2] == ["=>"])
        if after == "=>" or lambda_arg or typed and (opening or after in ("=", ";", ",", ")", "in")):
            declarations.add(name)
        elif opening:
            calls[name] = None
    for name in declarations:
        calls.pop(name, None)
    return calls.keys(), declarations
