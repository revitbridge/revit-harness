"""Pack lookups, snapshot validation and execution results shared by Revit ports."""
import math
import re
import tempfile
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import yaml
from revit_bridge.capabilities import ToolStore
from revit_bridge.capabilities.store import PACK_FIELDS, normalize_pack
from revit_bridge.execution import ExecutionResult
from revit_bridge.snapshot.project import ProjectSnapshot, take_snapshot
from revit_bridge.spec.models import TaskSpec

from revit_harness import guides, helpers
from revit_harness.cards import combined_limit
from revit_harness.errors import ApiError, revit_unreachable
from revit_harness.call_timing import timed
from revit_harness.read_client import StampedClient


# The name becomes a filename in ToolStore.
TOOL_NAME_MAX = 100
# Row tools the harness owns (builtin_rows.py). They have no pack file.
HARNESS_TABLE_NAMES = frozenset({"ensure_material", "ensure_family_type", "ensure_layered_type"})
INVALID_TOOL_NAME = "invalid_tool_name"
_TOOL_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# CON, PRN, AUX, NUL, COM0-9 and LPT0-9, in any case (no extension can occur: no dot).
_DEVICE_NAMES = frozenset({"con", "prn", "aux", "nul"} | {
    f"{port}{digit}" for port in ("com", "lpt") for digit in "0123456789"})


@lru_cache(maxsize=64)
def _parsed_builtin(name, text):
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        raise ValueError("Invalid pack")
    return normalize_pack(data, fallback_name=name)


class ApprovedPackStore(ToolStore):
    """Render placeholders only in the checked pack's template, then attach its exact library."""

    def __init__(self, store, pack):
        super().__init__(user_dir=store.user_dir, builtin_dir=store.builtin_dir)
        self.pack = pack

    def load(self, name):
        return self.pack if self.pack and self.pack.name == name else None

    def render_body(self, name, params=None):
        return super().render(name, params)

    def render(self, name, params=None):
        body, errors = self.render_body(name, params)
        pins = getattr(self.pack, "uses", {})
        if body is None or errors or not pins:
            return body, errors
        code = helpers.Source(body, helpers.pinned(pins)).code
        if len(code) > combined_limit():
            return None, [f"Code with helpers exceeds {combined_limit()} characters."]
        return code, []


class LocalToolStore(ToolStore):
    """Reuse only parsing. Visibility, file contents, defaults and usage are live on every load."""

    hidden_names: frozenset[str] = frozenset()
    row_tools: tuple = ()  # builtin_rows.HARNESS while this host takes tables. They have no pack file.

    def path_of(self, name):
        # ToolStore.load, pack origin and replacement checks all use this lookup.
        if self.hidden_names and name.casefold() in self.hidden_names:
            return None
        return super().path_of(name)

    def list_tools(self):
        # The bridge enumerates files independently of path_of, including for search and match_tool.
        tools = super().list_tools()
        if not self.hidden_names:
            return tools
        tools = [t for t in tools if t.name.casefold() not in self.hidden_names]
        # Some shipped descriptions recommend another pack. Only edit the catalogue copies,
        # never the loaded pack, defaults, code or guide text.
        references = {"list_types": "the project type list", "list_mep_types": "the MEP type list",
                      "change_type": "a type change"}
        for name in self.hidden_names.intersection(references):
            pattern = re.compile(rf"\b{name}\b", re.IGNORECASE)
            for tool in tools:
                tool.description = pattern.sub(references[name], tool.description)
                for param in tool.parameters:
                    if isinstance(param.get("description"), str):
                        param["description"] = pattern.sub(references[name], param["description"])
        return tools

    @timed("usage")
    def record_usage(self, name, success=True):
        return super().record_usage(name, success=success)

    def _to_tool(self, data, usage=None):
        tool = super()._to_tool(data, usage)
        if "brace_escapes" in data:
            tool.brace_escapes = data["brace_escapes"]
        if "uses" in data:
            try:
                tool.uses = {h.name: h.version for h in helpers.pinned(data["uses"])}
            except ValueError as exc:
                tool.helper_error = str(exc)
                tool.validation_errors.append(tool.helper_error)
        return tool

    def render(self, name, params=None):
        return ApprovedPackStore(self, self.load(name)).render(name, params)

    def _write_user_pack(self, name, data):
        if "uses" not in data and "brace_escapes" not in data:
            return super()._write_user_pack(name, data)
        # Preserve pins across ordinary metadata edits, even when a version is missing.
        from revit_harness.new_tools import publish_bytes
        pack = {k: data[k] for k in (*PACK_FIELDS, "uses", "brace_escapes") if k in data}
        path = self._tool_path(name)
        publish_bytes(path, yaml.safe_dump(pack, allow_unicode=True, sort_keys=False).encode())
        self.enable(name)
        return path

    def solidify(self, name, *args, uses=None, brace_escapes=None, **kwargs):
        # The bridge writes the YAML directly. Expose only the complete, validated file.
        self.user_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.user_dir) as staging:
            temporary = ToolStore(user_dir=Path(staging), builtin_dir=self.builtin_dir)
            tool = temporary.solidify(name, *args, **kwargs)
            path = temporary.path_of(name)
            extra = {}
            if uses:
                tool.uses = {h.name: h.version for h in helpers.pinned(uses)}
                extra["uses"] = tool.uses
            if brace_escapes is not None:
                tool.brace_escapes = brace_escapes
                extra["brace_escapes"] = brace_escapes
            if extra:
                with path.open("a", encoding="utf-8") as out:
                    yaml.safe_dump(extra, out, sort_keys=False)
            path.replace(self.user_dir / path.name)
        self.enable(name)
        return tool

    def _read_pack(self, path):
        if path.parent == self.builtin_dir:
            try:
                return deepcopy(_parsed_builtin(path.stem, path.read_text(encoding="utf-8")))
            except Exception:
                pass  # Let the bridge handle a malformed or disappearing installation.
        return super()._read_pack(path)


def tool_name_problem(name: object) -> str | None:
    """Why ``name`` cannot be a tool name, or None when it can."""
    if not isinstance(name, str) or not name:
        return "a tool name is required"
    if len(name) > TOOL_NAME_MAX:
        return f"a tool name has at most {TOOL_NAME_MAX} characters"
    if not _TOOL_NAME.fullmatch(name):
        return "a tool name starts with an ASCII letter or _ and has only ASCII letters, digits and _"
    if name.lower() in _DEVICE_NAMES:
        return f"'{name}' is a Windows device name"
    return None


def invalid_tool_name(name: object, problem: str) -> ApiError:
    return ApiError(422, INVALID_TOOL_NAME, f"Not a tool name: {problem}", tool=str(name)[:TOOL_NAME_MAX])


def require_tool_name(name: object) -> str:
    """``name`` when it is a tool name; 422 ``invalid_tool_name`` before any file is touched."""
    problem = tool_name_problem(name)
    if problem is not None:
        raise invalid_tool_name(name, problem)
    return name  # type: ignore[return-value]


def _same_dir(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return a == b


def pack_origin(store: ToolStore, name: str) -> tuple[str, Path | None]:
    """``("builtin" | "user", file)`` of a listed pack: the file ``load`` reads. A listed
    name that is not a tool name is never looked up (it can only be a user file: the
    wheel's packs are named like their files)."""
    if tool_name_problem(name) is not None:
        return "user", None
    path = store.path_of(name)
    if path is not None and _same_dir(path.parent, store.builtin_dir):
        return "builtin", path
    return "user", path


def name_taken(store: ToolStore, name: str) -> bool:
    """A hidden name stays reserved even if its pack disappears during the run. The harness's own
    row tools reserve their names too."""
    folded = name.casefold()
    return folded in HARNESS_TABLE_NAMES or folded in getattr(store, "hidden_names", ()) or store.path_of(name) is not None


def pack_for(spec: TaskSpec, store: ToolStore):
    """The pack a ``run_tool`` spec names (422 ``invalid_tool_name`` before the store is asked)."""
    if spec.action.kind == "run_tool" and spec.action.tool:
        return store.load(require_tool_name(spec.action.tool))
    return None


async def snapshot_now(client, categories: list[str] | None = None) -> ProjectSnapshot:
    """A fresh snapshot for a route that was not given one (same mapping as the MCP tool)."""
    try:
        stamped = StampedClient(client)
        snapshot = await take_snapshot(stamped, categories)
        if hasattr(client, "dialogs") and snapshot.document.get("title"):
            client.dialogs.document = snapshot.document["title"]
        if stamped.document_id:
            snapshot.document["document_id"] = stamped.document_id
        return snapshot
    except OSError as exc:                     # refused, timed out, reset: no add-in
        raise revit_unreachable(exc) from None
    except Exception as exc:                   # a bug in the snapshot itself
        raise ApiError(500, "snapshot_failed", f"{type(exc).__name__}: {exc}") from None


def _execution_payload(result: ExecutionResult) -> dict:
    """The MCP reply shape: a refusal payload as is, otherwise the ExecutionResult fields."""
    if result.refusal is not None:
        return result.refusal
    payload = result.model_dump(mode="json", exclude={"refusal"})
    if payload["hint"] is None:
        del payload["hint"]
    return payload


def tool_listing(tool, store: ToolStore, *, catalog: bool = False) -> dict:
    """Pack metadata for the lean tool index."""
    origin, _ = pack_origin(store, tool.name)
    item = {
        "name": tool.name,
        "description": tool.description,
        "parameters": [
            {k: p[k] for k in ("name", "type", "source", "required", "unit", "choices_from", "default") if k in p}
            for p in tool.parameters
        ],
        "origin": origin,
        "read_only": origin == "builtin" and tool.read_only,
    }
    if catalog:
        item.update(display_name=tool.display_name, applies_when=tool.applies_when)
    if tool.ui_only:
        item["ui_only"] = True
    return item


DESCRIPTION_CHARS = 300
_WORD = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]+")


def _trimmed(text: object, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


def declared_parameters(tool) -> list[dict]:
    """What a caller must know to fill a tool's parameters: name, type, unit, whether a value is
    required, the default and the description."""
    rows = []
    for p in tool.parameters:
        row = {"name": p.get("name"), "type": str(p.get("type", "string")),
               "required": bool(p["required"]) if "required" in p else "default" not in p}
        if p.get("unit"):
            row["unit"] = p["unit"]
        if "default" in p:
            row["default"] = p["default"]
        if p.get("description"):
            row["description"] = _trimmed(p["description"], 200)
        rows.append(row)
    return rows


def tool_row(tool) -> dict:
    """A tool as a calling program is shown it."""
    return {"name": tool.name, "description": _trimmed(tool.description, DESCRIPTION_CHARS),
            "parameters": declared_parameters(tool)}


STOP_WORDS = frozenset("a an the of on in to with and or for by at from into between all every each one this that "
                       "is are be it its as given new revit model element elements".split())


def singular(word):
    """The least normalisation that makes columns and column one word. Queries and packs both pass through it."""
    if len(word) < 4 or not word.isalpha() or not word.endswith("s") or word.endswith(("ss", "us", "is")):
        return word
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    return word[:-2] if word.endswith(("sses", "shes", "ches", "xes", "zzes")) else word[:-1]


def tool_words(text: str, *, exact=False):
    """Keep repetitions for BM25. Bigrams never span punctuation or field boundaries. ``exact`` keeps plurals apart."""
    for word in _WORD.findall(text.casefold()):
        if not word.isascii():
            yield from word
            for left, right in zip(word, word[1:]):
                yield left + right
        elif word not in STOP_WORDS and (word := word if exact else singular(word)) not in STOP_WORDS:
            yield word


def _frequencies(tool, exact=False):
    if isinstance(tool, guides.Guide):
        return Counter(tool_words(" ".join([tool.name, tool.summary, *tool.when]), exact=exact))
    double = " ".join([tool.name, *(tool.applies_when or ())])
    if isinstance(tool, helpers.Helper):
        normal = " ".join([tool.signature, tool.summary, tool.returns, tool.units, *tool.tags])
    else:
        normal = " ".join([tool.display_name or "", tool.description or "", *(tool.tags or ()), tool.source_query or ""])
    return Counter(tool_words(f"{double} {double} {normal}", exact=exact))


def _measured(word):
    """A count, a size or a level mark (72, 500x500, f1)."""
    return any(c.isdigit() for c in word)


def plain_hits(tool, query):
    """How many distinct query words without a digit the pack contains."""
    return sum(not _measured(word) for word in set(tool_words(query)).intersection(_frequencies(tool)))


@dataclass
class ToolSearch:
    matches: list
    nearest: list
    hidden_unhealthy: int
    ranked: list


def healthy(tool):
    return isinstance(tool, (helpers.Helper, guides.Guide)) or tool.failure_count < 2 and not tool.validation_errors


def ranked_tools(tools, query: str, *, triggers_only=False, field=None, exact=False) -> ToolSearch:
    """BM25 over the eligible packs, breaking ties by name. Only positive scores are suggestions.
    ``exact`` keeps plurals apart and counts every term, as for the duplicate guard and all guide matching."""
    exact = exact or triggers_only
    wanted = set(tool_words(query, exact=exact))
    # A measure adds score. In a search it is no term that a tool must cover.
    required = len(wanted) if exact else sum(not _measured(word) for word in wanted)
    folded = query.casefold()
    documents = []
    frequency = Counter()
    hidden = 0
    for tool in tools:
        if (not healthy(tool)
                or any(phrase.casefold() in folded for phrase in getattr(tool, "not_for", ()) or () if phrase.strip())):
            hidden += 1
            continue
        if field:
            counts = Counter(tool_words(getattr(tool, field, None) or "", exact=exact))
            # One common word is weak evidence even in a short description.
            if len(wanted.intersection(counts)) < 2 and len(wanted) > 1:
                continue
        else:
            counts = Counter(tool_words(" ".join(tool.when), exact=True)) if triggers_only else _frequencies(tool, exact)
        frequency.update(counts.keys())
        documents.append((tool, counts))
    n = len(documents)
    if not n:
        return ToolSearch([], [], hidden, [])
    average = sum(counts.total() for _, counts in documents) / n or 1
    idf = {term: math.log1p((n - frequency[term] + 0.5) / (frequency[term] + 0.5)) for term in sorted(wanted)}
    k1, b = 1.5, 0.75
    scores = []
    for tool, counts in documents:
        hits = len(wanted.intersection(counts))
        norm = k1 * (1 - b + b * counts.total() / average)
        score = sum(weight * (k1 + 1) * tf / (tf + norm)
                    for term, weight in idf.items() if (tf := counts[term]))
        scores.append((score, tool, hits))
    scores.sort(key=lambda row: (-row[0], row[1].name))
    return ToolSearch([tool for _, tool, hits in scores if hits and 2 * hits >= required],
                      [tool for _, tool, hits in scores[:3] if hits], hidden, [tool for _, tool, _ in scores])


def listed_tools(store: ToolStore) -> list:
    """What a caller can choose from: the installed packs and the row tools the MCP host offers (``row_tools``)."""
    return [*store.list_tools(), *getattr(store, "row_tools", ())]


def list_packs(store: ToolStore, *, catalog: bool = False) -> list[dict]:
    """Every pack, read from disk now (no cache: a pack another process just wrote is in it)."""
    return [tool_listing(t, store, catalog=catalog) for t in store.list_tools()]
