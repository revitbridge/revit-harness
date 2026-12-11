"""Pack lookups, snapshot validation and execution results shared by Revit ports."""
import re
from copy import deepcopy
from functools import lru_cache
from pathlib import Path

import yaml
from revit_bridge.capabilities import ToolStore
from revit_bridge.capabilities.store import normalize_pack
from revit_bridge.execution import ExecutionResult
from revit_bridge.snapshot.project import ProjectSnapshot, take_snapshot
from revit_bridge.spec.models import TaskSpec

from revit_harness.errors import ApiError, revit_unreachable
from revit_harness.call_timing import timed
from revit_harness.read_client import StampedClient


# The name becomes a filename in ToolStore.
TOOL_NAME_MAX = 100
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


class LocalToolStore(ToolStore):
    """Reuse only parsing. Visibility, file contents, defaults and usage are live on every load."""

    @timed("usage")
    def record_usage(self, name, success=True):
        return super().record_usage(name, success=success)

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
_WORD = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]")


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


def tool_words(text: str) -> set[str]:
    return set(_WORD.findall(str(text).casefold())) - STOP_WORDS


def ranked_tools(tools, query: str) -> list:
    """The tools that share a word with ``query``, most shared words first, then by name. A tool
    whose name contains the whole query comes before the rest."""
    wanted = tool_words(query)
    whole = "_".join(str(query).casefold().split())
    scored = []
    for tool in tools:
        hits = len(wanted & tool_words(" ".join([tool.name, tool.display_name or "", tool.description or "",
                                                 *(tool.applies_when or ())])))
        named = bool(whole) and whole in tool.name.casefold()
        if hits or named:
            scored.append((not named, -hits, tool.name, tool))
    return [row[-1] for row in sorted(scored, key=lambda row: row[:3])]


def list_packs(store: ToolStore, *, catalog: bool = False) -> list[dict]:
    """Every pack, read from disk now (no cache: a pack another process just wrote is in it)."""
    return [tool_listing(t, store, catalog=catalog) for t in store.list_tools()]
