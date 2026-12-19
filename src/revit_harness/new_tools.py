"""Pending reviews and explicit trust in a particular user pack template."""
from __future__ import annotations

import hashlib
import json
import re
import tempfile
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from revit_bridge.capabilities.schema import SEMVER_RE
from revit_bridge.jsonfile import LockedJsonFile
from revit_bridge.paths import data_root

from revit_harness.build import build_identity
from revit_harness.packs import pack_origin, tool_name_problem

FILE_NAME = "new_tools.json"
FIELDS = ("name", "description", "task", "created", "code_sha256", "single_use", "changed_from", "build")


def default_path() -> Path:
    """``<bridge data root>/harness/new_tools.json`` (``REVIT_BRIDGE_DATA_DIR`` moves the root)."""
    return data_root() / "harness" / FILE_NAME


def visible_rows(store, rows):
    """Filter the reviewer's view while retaining every row for registry writes."""
    if hidden := getattr(store, "hidden_names", ()):
        return [row for row in rows if (row.get("name") or row.get("tool") or "").casefold() not in hidden]
    return rows


def code_digest(code: str, uses=None) -> str:
    if uses:
        code = json.dumps([code, uses], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(code.encode("utf-8", errors="surrogatepass")).hexdigest()


def fixed_units(parameters):
    """Vary exactly one digit run. Other digits in the same name stay literal."""
    groups = {}
    for param in parameters:
        name = param["name"]
        for match in re.finditer(r"[0-9]+", name):
            head, tail = name[:match.start()], name[match.end():]
            values = groups.setdefault((head, tail), set())
            values.add(match[0])
            if len(values) == 3:
                return head + "N" + tail


def publish_bytes(path, data):
    out = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(out.name)
    try:
        with out:
            out.write(data)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def discard_action(row):
    if restore := row.get("restore"):
        return f"Discard restores kept version {restore['version']}."
    return "Discard deletes the tool."


def review_summary(row, *, review=False):
    result = {key: row[key] for key in ("name", "description", "single_use", "changed_from",
                                        "oversize", "size", "generalized", "limits", "scene_default") if key in row}
    if row.get("extracted_from"):
        result.update(state="stored", extracted_from=row["extracted_from"])
        if row.get("verified") is False:
            result["verified"] = False
    if row.get("state") == "saving":
        result["state"] = "saving"
    if review and "rewrite" in row:
        result["rewrite"] = row["rewrite"]
    if row.get("changed_from"):
        result["discard_action"] = discard_action(row)
    if (review or "rewrite" not in row) and (proposal := row.get("proposal")):
        result["proposal"] = {"description": proposal["save"]["description"], "limits": proposal["limits"],
                              "generalized": True, "status": "needs_designer"}
    return result


def pack_lock(store, name):
    if problem := tool_name_problem(name):
        raise ValueError(problem)
    return LockedJsonFile(store.user_dir / f"{name}.yaml").locked(required=True)


def single_use_names(registry, store, tools):
    """A keep removes the pending row. Only the same user template stays single-use."""
    if registry is None:
        return set()
    try:
        marked = registry.single_use()
    except (ValueError, OSError, RecursionError):
        marked = {r["name"].casefold(): r.get("code_sha256") for r in registry.pending() if r.get("single_use")}
    return {tool.name for tool in tools if tool.name.casefold() in marked
            and marked[tool.name.casefold()] == code_digest(tool.code_template, getattr(tool, "uses", None))
            and pack_origin(store, tool.name)[0] == "user"}


NOT_DELETED = "changed since it was saved; not deleted"


class ReviewChanged(Exception):
    """The displayed set changed before a late choice could be applied."""


def discard(store, row: dict, *, registry=None, relayed=False) -> str | None:
    """Discard the pack a pending row names, only when it is still the tool that was saved: a user
    pack whose code has the recorded digest. Restore a kept predecessor when recorded.
    A built-in pack is never deleted or hidden: next to one, only the user file is removed."""
    name = row["name"]
    if tool_name_problem(name):
        return NOT_DELETED
    with pack_lock(store, name):
        refused = _discard_locked(store, row, registry, relayed)
    if refused is None and registry is not None:
        registry.approved.revoke(name)  # the designer's discard ends a monitor approval too
    return refused


def _discard_locked(store, row, registry, relayed):
    name = row["name"]
    origin, path = pack_origin(store, name)
    if origin != "user" or path is None:
        return NOT_DELETED
    tool = store.load(name)
    if tool is None or code_digest(tool.code_template or "", getattr(tool, "uses", None)) != row.get("code_sha256"):
        return NOT_DELETED
    if row.get("file_sha256") and (path.is_symlink() or path.resolve().parent != store.user_dir.resolve()
                                   or hashlib.sha256(path.read_bytes()).hexdigest() != row["file_sha256"]):
        return NOT_DELETED
    if restore := row.get("restore"):
        # The archive name alone conveys no trust. Require the exact bytes recorded at replacement.
        version = restore.get("version")
        if not registry or not isinstance(version, str) or not SEMVER_RE.fullmatch(version):
            return NOT_DELETED
        archive = registry.file.path.parent / "tool_versions" / f"{name}@{version}.yaml"
        try:
            original = archive.read_bytes()
        except OSError:
            return "Kept version unavailable. Nothing was discarded."
        if archive.is_symlink() or hashlib.sha256(original).hexdigest() != restore.get("file_sha256"):
            return "Kept version changed. Nothing was discarded."
        publish_bytes(path, original)
        store.usage.forget(name)
        restored = store.load(name)
        registry.mark_single_use(name, restored.code_template if restore["single_use"] else None,
                                 uses=getattr(restored, "uses", None))
        if relayed:
            # Replace the pending row under both locks. The replacement's proposal and lineage end here.
            row.clear()
            row.update(name=name, description=restored.description, task=restored.source_query or "",
                       build=build_identity()["label"],
                       created=datetime.now(timezone.utc).isoformat(timespec="seconds"), state="stored",
                       code_sha256=restore["code_sha256"], file_sha256=restore["file_sha256"])
            if restore["single_use"]:
                row["single_use"] = True
        else:
            registry._update_kept(name, restore["code_sha256"])
        return None
    if tool_name_problem(name) is None and (Path(store.builtin_dir) / f"{name}.yaml").exists():
        path.unlink()  # ToolStore.delete would leave a .disabled marker that hides the built-in
        store.usage.forget(name)  # the written tool's failures must not count against the built-in
    else:
        store.delete(name)
    return None


class NewTools:
    def __init__(self, path: Path | str | None = None):
        self.changes = deque(maxlen=20)
        self.history_size = (0, 0)  # Bytes and rows, accessed under the registry lock.
        self.file = LockedJsonFile(path if path is not None else default_path())
        self.kept_file = LockedJsonFile(self.file.path.with_name("kept_tools.json"))
        self.single_use_file = LockedJsonFile(self.file.path.with_name("single_use_tools.json"))
        from revit_harness.approved_tools import FILE_NAME, ApprovedTools
        self.approved = ApprovedTools(self.file.path.with_name(FILE_NAME))

    @staticmethod
    def _rows(document: dict) -> list[dict]:
        rows = document.get("tools")
        return [row for row in rows if isinstance(row, dict) and isinstance(row.get("name"), str)
                and isinstance(row.get("description"), str)] if isinstance(rows, list) else []

    @staticmethod
    def _read(file, missing):
        try:
            return json.loads(file.path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return missing

    def pending(self, *, strict=False) -> list[dict]:
        """The unreviewed tools, oldest first. Grant checks require a readable list."""
        try:
            document = self._read(self.file, {"tools": []})
            if not isinstance(document, dict) or not isinstance(document.get("tools"), list):
                raise ValueError("Invalid pending tool list.")
            rows = self._rows(document)
            if len(rows) != len(document["tools"]):
                raise ValueError("Invalid pending tool row.")
            return rows
        except (ValueError, OSError, RecursionError):
            if strict:
                raise
            return []

    @staticmethod
    def _digests(document):
        if not isinstance(document, dict) or any(
            tool_name_problem(name) or name != name.casefold() or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest) for name, digest in document.items()
        ):
            raise ValueError("Invalid kept tool record.")
        return document

    def kept(self):
        return self._digests(self._read(self.kept_file, {}))

    def single_use(self):
        return self._digests(self._read(self.single_use_file, {}))

    def mark_single_use(self, name, code, *, uses=None):
        if code is not None or self.single_use_file.path.exists():
            self._update_digest(self.single_use_file, name, code_digest(code, uses) if code is not None else None)

    def _update_kept(self, name, digest):
        return self._update_digest(self.kept_file, name, digest)

    def _update_digest(self, file, name, digest):
        with file.locked(required=True):
            try:
                rows = self._digests(file.read_for_update())
            except ValueError:
                rows = {}  # no entry from a malformed document carries forward
            name = name.casefold()
            if digest is None:
                if name not in rows:
                    return False
                del rows[name]
            else:
                rows[name] = digest
            file.write(rows)
            return True

    def _template_digest(self, store, name):
        if problem := tool_name_problem(name):
            raise ValueError(problem)
        origin, path = pack_origin(store, name)
        tool = store.load(name) if origin == "user" and path is not None else None
        if not tool or not isinstance(tool.code_template, str) or not tool.code_template.strip():
            raise ValueError("Trust requires an installed user tool with a readable template.")
        if issue := getattr(tool, "helper_error", None):
            raise ValueError("Unhealthy tool: " + issue)
        return code_digest(tool.code_template, getattr(tool, "uses", None))

    def trust(self, store, name, *, pending=None):
        if pending is None:
            self._update_kept(name, self._template_digest(store, name))
            return
        if pending.get("name") != name:
            raise ValueError("Review row changed since the tool was saved.")
        _, refused = self.review_selection(store, [pending], [name], late=False, limit=1)
        if refused:
            raise ValueError(refused[name])

    def review_selection(self, store, shown, keep, *, late, limit, relayed=False, expected=None):
        not_deleted, not_kept = {}, {}
        with self.file.locked(required=True):
            rows = self.pending(strict=True)
            visible = visible_rows(store, rows)
            if (expected is not None and visible != expected) or (late and visible[:limit] != shown):
                raise ReviewChanged
            for row in shown:
                name = row["name"]
                if row not in visible:
                    (not_kept if name in keep else not_deleted)[name] = "Review row changed since the tool was saved."
                    continue
                if name in keep:
                    try:
                        if relayed:
                            self.untrust(name)
                            rows.remove(row)
                            continue
                        digest = self._template_digest(store, name)
                        if digest != row.get("code_sha256"):
                            raise ValueError("Template changed since the tool was saved.")
                        self._update_kept(name, digest)
                    except ValueError as exc:
                        not_kept[name] = str(exc)
                        continue
                else:
                    restore_pending = relayed and row.get("restore")
                    if not restore_pending:
                        self.untrust(name)
                    current = rows[rows.index(row)]
                    if why := discard(store, current, registry=self, relayed=relayed):
                        not_deleted[name] = why
                        if row.get("restore"):
                            continue
                    elif restore_pending:
                        continue
                rows.remove(row)
            self.file.write({"tools": rows})
        return not_deleted, not_kept

    def untrust(self, name):
        if problem := tool_name_problem(name):
            raise ValueError(problem)
        return self._update_kept(name, None)

    def first_run(self, pack, document_id):
        """A rollback-only preparation has no execution document until its first call."""
        def prepared(rows):
            return next((r for r in rows if r["name"] == pack.name and r.get("prepared")
                         and not r.get("document_id")), None)

        if not prepared(self.pending()):
            return
        with self.file.locked(required=True):
            rows = self.pending(strict=True)
            row = prepared(rows)
            if row and row.get("code_sha256") == code_digest(pack.code_template, getattr(pack, "uses", None)):
                row["document_id"] = document_id
                self.file.write({"tools": rows})

    def add(self, *, locked=False, **fields) -> dict:
        if locked:
            return self.add_locked(**fields)
        with self.file.locked():
            return self.add_locked(**fields)

    def add_locked(self, *, name: str, description: str, task: str, code: str, single_use=False, changed_from=None,
                   limits=None, file_sha256=None, restore=None, uses=None, size=None, scene_default=None, rewrite=None,
                   prepared=False, fixed_units=None, document_id=None, extracted_from=None, verified=True):
        """Replace the pending row while holding the same lock as a designer's keep or discard."""
        row = {"name": name, "description": description, "task": task,
               "build": build_identity()["label"],
               "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "code_sha256": code_digest(code, uses), "state": "stored"}
        if prepared:
            row["prepared"] = True
        if extracted_from:
            row["extracted_from"] = extracted_from
            if not verified:
                row["verified"] = False
        if fixed_units:
            row["fixed_units"] = fixed_units
        if document_id:
            row["document_id"] = document_id
        if scene_default:
            row["scene_default"] = scene_default
        if rewrite:
            row["rewrite"] = rewrite
        if limits is not None:
            row.update(generalized=True, limits=limits)
        if single_use:
            row["single_use"] = True
        if size:
            row.update(oversize=True, size=size)
        if changed_from:
            row["changed_from"] = changed_from
            row["file_sha256"] = file_sha256
            if restore:
                row["restore"] = restore
        rows = [r for r in self._rows(self.file.read_for_update()) if r["name"].casefold() != name.casefold()]
        self.file.write({"tools": [*rows, row]})
        return row

    def remove(self, names) -> None:
        gone = {name.casefold() for name in names}
        if not gone:
            return
        with self.file.locked():
            rows = self._rows(self.file.read_for_update())
            self.file.write({"tools": [r for r in rows if r["name"].casefold() not in gone]})
