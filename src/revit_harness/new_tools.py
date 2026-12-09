"""Tools the model wrote that the designer has not reviewed yet: one JSON file per user.

The tool itself is a pack in the bridge's tool store. This file only remembers which saved
tools still await the designer's keep-or-discard choice, so the list survives a restart.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path

from revit_bridge.jsonfile import LockedJsonFile
from revit_bridge.paths import data_root

from revit_harness.packs import pack_origin, tool_name_problem

FILE_NAME = "new_tools.json"
FIELDS = ("name", "description", "task", "created", "code_sha256")


def default_path() -> Path:
    """``<bridge data root>/harness/new_tools.json`` (``REVIT_BRIDGE_DATA_DIR`` moves the root)."""
    return data_root() / "harness" / FILE_NAME


def code_digest(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8", errors="surrogatepass")).hexdigest()


NOT_DELETED = "changed since it was saved; not deleted"


def discard(store, row: dict) -> str | None:
    """Delete the pack a pending row names, only when it is still the tool that was saved: a user
    pack whose code has the recorded digest. Returns None when it was deleted, else why not.
    A built-in pack is never deleted or hidden: next to one, only the user file is removed."""
    name = row["name"]
    origin, path = pack_origin(store, name)
    if origin != "user" or path is None:
        return NOT_DELETED
    tool = store.load(name)
    if tool is None or code_digest(tool.code_template or "") != row.get("code_sha256"):
        return NOT_DELETED
    if tool_name_problem(name) is None and (Path(store.builtin_dir) / f"{name}.yaml").exists():
        path.unlink()  # ToolStore.delete would leave a .disabled marker that hides the built-in
        store.usage.forget(name)  # the written tool's failures must not count against the built-in
    else:
        store.delete(name)
    return None


class NewTools:
    def __init__(self, path: Path | str | None = None):
        self.file = LockedJsonFile(path if path is not None else default_path())

    @staticmethod
    def _rows(document: dict) -> list[dict]:
        rows = document.get("tools")
        return [row for row in rows if isinstance(row, dict) and isinstance(row.get("name"), str)
                and isinstance(row.get("description"), str)] if isinstance(rows, list) else []

    def pending(self) -> list[dict]:
        """The unreviewed tools, oldest first. An unreadable file reads as none."""
        return self._rows(self.file.read())

    def add(self, *, name: str, description: str, task: str, code: str) -> dict:
        row = {"name": name, "description": description, "task": task,
               "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "code_sha256": code_digest(code)}
        with self.file.locked():
            rows = [r for r in self._rows(self.file.read_for_update()) if r["name"] != name]
            self.file.write({"tools": [*rows, row]})
        return row

    def remove(self, names) -> None:
        gone = set(names)
        if not gone:
            return
        with self.file.locked():
            rows = self._rows(self.file.read_for_update())
            self.file.write({"tools": [r for r in rows if r["name"] not in gone]})
