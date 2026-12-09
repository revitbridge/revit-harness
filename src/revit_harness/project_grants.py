"""Project identities declared by an MCP client and the designer's per-user grants."""
import hashlib
import json
import ntpath
import posixpath
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import unquote, urlsplit

from revit_bridge.jsonfile import LockedJsonFile
from revit_bridge.paths import data_root


@dataclass(frozen=True)
class Project:
    digest: str
    label: str


def project_from_roots(uris, clean):
    """Hash the complete set. A malformed or unnamed root cannot identify a project."""
    roots = {}
    for uri in uris:
        try:
            url = urlsplit(uri)
            path = unquote(url.path, errors="strict")
        except (ValueError, UnicodeError):
            return None
        if (url.scheme != "file" or url.query or url.fragment or not path.startswith("/")
                or not path.isprintable() or "\\" in path or re.search("%(?:2f|5c)", url.path, re.I)):
            return None
        authority = url.netloc.lower()
        if authority == "localhost":
            authority = ""
        if authority and not re.fullmatch(r"[\w.-]+", authority):
            return None
        if path.startswith("//"):
            return None
        normalized = posixpath.normpath(path)
        label = posixpath.basename(normalized)
        if not label or re.fullmatch(r"[A-Za-z]:", label):
            return None
        if authority or re.match(r"^/[A-Za-z]:/", normalized):
            normalized = ntpath.normcase(normalized).replace("\\", "/")
        roots[(authority, normalized)] = clean(label)
    if not roots:
        return None
    keys = sorted(roots)
    encoded = json.dumps(keys, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return Project(hashlib.sha256(encoded).hexdigest(), ", ".join(roots[key] for key in keys))


class ProjectGrants:
    def __init__(self):
        self.file = LockedJsonFile(data_root() / "harness" / "project_grants.json")

    def _user_file(self):
        # A replace writes in the parent directory, even when the old file is a symlink.
        file = self.file.path
        parent = file.parent.resolve()
        directories = {parent, *parent.parents, *file.resolve().parents}
        return not any((directory / ".git").exists() for directory in directories)

    @staticmethod
    def _validated(rows):
        for digest, row in rows.items():
            if (not re.fullmatch(r"[0-9a-f]{64}", digest) or not isinstance(row, dict)
                    or row.keys() != {"label", "client", "created"}
                    or not all(isinstance(s, str) and s and s.isprintable() and "/" not in s and "\\" not in s
                               for s in row.values())):
                return {}
            try:
                if datetime.fromisoformat(row["created"]).tzinfo is None:
                    return {}
            except ValueError:
                return {}
        return rows

    def entries(self):
        try:
            return self._validated(self.file.read()) if self._user_file() else {}
        except (OSError, RuntimeError):
            return {}

    def _check_location(self):
        if not self._user_file():
            raise ValueError("Project grants need a user data directory outside a Git checkout.")

    def allow(self, project, client):
        self._check_location()
        row = {"created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "client": client, "label": project.label}
        with self.file.locked(required=True):
            rows = self._validated(self.file.read_for_update())
            self.file.write({**rows, project.digest: row})

    def revoke(self, prefix):
        self._check_location()
        with self.file.locked(required=True):
            rows = self._validated(self.file.read_for_update())
            if prefix == "all":
                matches = list(rows)
            else:
                matches = [key for key in rows if prefix and key.startswith(prefix.lower())]
                if len(matches) != 1:
                    raise ValueError("Supply a hash prefix matching exactly one stored project grant.")
            for key in matches:
                del rows[key]
            self.file.write(rows)
        return len(matches)
