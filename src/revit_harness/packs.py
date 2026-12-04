"""Pack lookups, snapshot validation and execution results shared by Revit ports."""
import re
from pathlib import Path

from pydantic import ValidationError
from revit_bridge.capabilities import ToolStore
from revit_bridge.execution import ExecutionResult
from revit_bridge.snapshot.project import ProjectSnapshot, take_snapshot
from revit_bridge.spec.models import TaskSpec

from revit_harness.errors import ApiError, revit_unreachable


# The name becomes a filename in ToolStore.
TOOL_NAME_MAX = 100
INVALID_TOOL_NAME = "invalid_tool_name"
_TOOL_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# CON, PRN, AUX, NUL, COM0-9 and LPT0-9, in any case (no extension can occur: no dot).
_DEVICE_NAMES = frozenset({"con", "prn", "aux", "nul"} | {
    f"{port}{digit}" for port in ("com", "lpt") for digit in "0123456789"})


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


def parse_snapshot(data: dict | None) -> ProjectSnapshot | None:
    if data is None:
        return None
    try:
        return ProjectSnapshot.model_validate(data)
    except ValidationError as exc:
        raise ApiError(422, "invalid_snapshot", str(exc)) from None


def pack_for(spec: TaskSpec, store: ToolStore):
    """The pack a ``run_tool`` spec names (422 ``invalid_tool_name`` before the store is asked)."""
    if spec.action.kind == "run_tool" and spec.action.tool:
        return store.load(require_tool_name(spec.action.tool))
    return None


async def snapshot_now(client, categories: list[str] | None = None) -> ProjectSnapshot:
    """A fresh snapshot for a route that was not given one (same mapping as the MCP tool)."""
    try:
        return await take_snapshot(client, categories)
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


def tool_listing(tool, store: ToolStore, *, directory: bool = False, catalog: bool = False) -> dict:
    """One item of ``GET /tools`` and of the model's ``list_tools``: the MCP ``list_tools``
    shape plus ``builtin`` and ``origin`` (``"builtin"``: the wheel's read-only pack;
    ``"user"``: a file in the user capabilities directory). ``directory`` adds the
    absolute directory the pack was read from (a local host's page only)."""
    origin, path = pack_origin(store, tool.name)
    item = {
        "name": tool.name,
        "description": tool.description,
        "version": tool.version,
        "parameters": [
            {k: p[k] for k in ("name", "type", "source", "required", "unit", "choices_from", "default") if k in p}
            for p in tool.parameters
        ],
        "preconditions": tool.preconditions,
        "validator": (tool.validator or {}).get("kind"),
        "used": tool.execution_count,
        "builtin": origin == "builtin",
        "origin": origin,
        "read_only": tool.read_only,
    }
    if catalog:
        item.update(display_name=tool.display_name, applies_when=tool.applies_when,
                    not_for=tool.not_for, revit_versions=tool.revit_versions)
    if tool.ui_only:
        item["ui_only"] = True
    if directory:
        item["directory"] = str(path.parent if path is not None else store.user_dir)
    return item


def list_packs(store: ToolStore, *, directory: bool = False, catalog: bool = False) -> list[dict]:
    """Every pack, read from disk now (no cache: a pack another process just wrote is in it)."""
    return [tool_listing(t, store, directory=directory, catalog=catalog) for t in store.list_tools()]
