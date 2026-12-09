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

FILE_NAME = "new_tools.json"
FIELDS = ("name", "description", "task", "created", "code_sha256")


def default_path() -> Path:
    """``<bridge data root>/harness/new_tools.json`` (``REVIT_BRIDGE_DATA_DIR`` moves the root)."""
    return data_root() / "harness" / FILE_NAME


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
               "code_sha256": hashlib.sha256(code.encode("utf-8", errors="surrogatepass")).hexdigest()}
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
