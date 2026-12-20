"""Monitor approvals of user tools that outlive the connection and the process (task book 29 K6).

A row holds the case-folded name, the template digest (helper pins included), the version, the exact
pins, the digest of the whole pack file (parameters, defaults and validators live there too), the saving
build, the approving evidence and the time. A call to a user tool runs like a built-in creating tool only
while its installed bytes, version and pins equal a row. An unreadable or malformed
file approves nothing and is set aside as ``approved_tools.json.bad`` on the next write."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re

from revit_bridge.jsonfile import LockedJsonFile

from revit_harness.build import build_identity
from revit_harness.packs import tool_name_problem

FILE_NAME = "approved_tools.json"
FIELDS = {"code_sha256", "file_sha256", "version", "uses", "build", "monitor_evidence_id", "time"}
DIGEST = re.compile(r"[0-9a-f]{64}")


class ApprovedTools:
    def __init__(self, path):
        self.file = LockedJsonFile(path)

    @staticmethod
    def _valid(document):
        if not isinstance(document, dict):
            raise ValueError("Invalid approved tool record.")
        for name, row in document.items():
            if (tool_name_problem(name) or name != name.casefold() or not isinstance(row, dict)
                    or set(row) != FIELDS
                    or not all(isinstance(row[k], str) and DIGEST.fullmatch(row[k]) for k in ("code_sha256", "file_sha256"))
                    or not isinstance(row["version"], str) or not isinstance(row["uses"], dict)
                    or not isinstance(row["monitor_evidence_id"], str) or not row["monitor_evidence_id"]):
                raise ValueError("Invalid approved tool row.")
        return document

    def read(self):
        """Raise ValueError or OSError when the file cannot be trusted."""
        try:
            text = self.file.path.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            return {}
        return self._valid(json.loads(text) if text.strip() else {})

    def find(self, name, digest, version, uses, file_sha256):
        """The approving evidence ID, or None. Any doubt approves nothing."""
        try:
            row = self.read().get(name.casefold())
        except (ValueError, OSError, RecursionError):
            return None
        if (row and row["code_sha256"] == digest and row["file_sha256"] == file_sha256
                and row["version"] == version and row["uses"] == (uses or {})):
            return row["monitor_evidence_id"]
        return None

    def _update(self, change):
        with self.file.locked(required=True):
            reset = False
            try:
                rows = self._valid(self.file.read_for_update())
            except ValueError:
                self._set_aside()
                rows, reset = {}, True  # no row from a malformed document carries forward
            if change(rows) or reset:
                self.file.write(rows)

    def _set_aside(self):
        path = self.file.path
        try:
            data = path.read_bytes()
        except OSError:
            return
        target, n = path.with_name(path.name + ".bad"), 1
        while target.exists():
            n += 1
            target = path.with_name(f"{path.name}.bad.{n}")
        target.write_bytes(data)

    def record(self, name, digest, version, uses, file_sha256, evidence_id):
        row = dict(code_sha256=digest, file_sha256=file_sha256, version=version, uses=dict(uses or {}),
                   build=build_identity()["label"],
                   monitor_evidence_id=evidence_id, time=datetime.now(timezone.utc).isoformat(timespec="seconds"))

        def change(rows):
            rows[name.casefold()] = row
            return True
        self._update(change)

    def revoke(self, name):
        def change(rows):
            return rows.pop(name.casefold(), None) is not None
        if self.file.path.exists():
            self._update(change)
