"""Project identities declared by an MCP client and the designer's per-user grants."""
import hashlib
import json
import ntpath
import os
import posixpath
import re
import secrets
import socket
import stat
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import cache
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import unquote, urlsplit

from revit_bridge.jsonfile import LockedJsonFile
from revit_bridge.paths import data_root

PROJECT_GRANT_DAYS = 30
DRIVE_PATH = re.compile(r"/([A-Za-z])([:$])(?:/(.*))?")


def _check_writable_file(path):
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISREG(mode) or not mode & 0o222:
        raise PermissionError(path.name)
    with path.open("r+b"):
        pass


@dataclass(frozen=True)
class Project:
    digest: str
    label: str
    folders: tuple[str, ...]


def _loopback(authority, local_fqdn):
    if not authority:
        return False
    authority = authority.removesuffix(".").casefold()
    if authority in ("localhost", socket.gethostname().removesuffix(".").casefold()):
        return True
    if authority.startswith("[") and authority.endswith("]"):
        authority = authority[1:-1]
    elif ":" in authority:
        return False
    try:
        address = ip_address(authority)
    except ValueError:
        # Numeric-only conversion also accepts short, octal and hexadecimal IPv4.
        if re.fullmatch(r"[0-9a-fx.]+", authority):
            try:
                return ip_address(socket.inet_aton(authority)).is_loopback
            except OSError:
                pass
        return authority == local_fqdn().removesuffix(".").casefold()
    return (getattr(address, "ipv4_mapped", None) or address).is_loopback


def _normalized_root(authority, path, local_fqdn):
    local = _loopback(authority, local_fqdn)
    normalized = posixpath.normpath(path)
    # Anchor parents at the drive even if the first component below it is "..".
    drive = DRIVE_PATH.fullmatch(path) or DRIVE_PATH.fullmatch(normalized)
    if drive:
        letter, marker, tail = drive.groups()
        if marker == ":" or local:
            normalized = "/" + letter + ":" + posixpath.normpath("/" + (tail or "").lstrip("/"))
    return ("" if local else authority), normalized


def project_from_roots(uris, clean):
    """Hash the complete set. A malformed or unnamed root cannot identify a project."""
    roots = {}
    local_fqdn = cache(socket.getfqdn)
    for uri in uris:
        try:
            url = urlsplit(uri)
            path = unquote(url.path, errors="strict")
        except (ValueError, UnicodeError):
            return None
        if (url.scheme != "file" or url.query or url.fragment or not path.startswith("/")
                or not path.isprintable() or "\\" in path or re.search("%(?:2f|5c)", url.path, re.I)):
            return None
        if path.startswith("//"):
            return None
        authority, normalized = _normalized_root(url.netloc.lower(), path, local_fqdn)
        if authority and not re.fullmatch(r"[\w.-]+", authority):
            return None
        if not authority and re.fullmatch(r"/(?:mnt/[^/]+|Volumes/[^/]+|media/[^/]+/[^/]+)", normalized):
            return None
        drive = re.match(r"^/[A-Za-z]:(?:/|$)", normalized)
        below_root = normalized[3:] if drive else normalized
        if len(below_root.strip("/").split("/")) < 2:
            return None
        label = posixpath.basename(normalized)
        folder = normalized[1:] if drive else normalized
        if authority:
            folder = "//" + authority + normalized
        home = Path.home().as_posix()
        if authority or drive:
            if ntpath.normcase(folder) == ntpath.normcase(home):
                return None
            normalized = ntpath.normcase(normalized).replace("\\", "/")
        elif folder == home:
            return None
        roots[(authority, normalized)] = (clean(label), clean(folder))
    if not roots:
        return None
    keys = sorted(roots)
    encoded = json.dumps(keys, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return Project(hashlib.sha256(encoded).hexdigest(), ", ".join(roots[key][0] for key in keys),
                   tuple(roots[key][1] for key in keys))


def expires_at(row):
    return datetime.fromisoformat(row["created"]) + timedelta(days=PROJECT_GRANT_DAYS)


class GrantChanged(Exception):
    """The owner changed the project grant while a mode form was open."""


class GrantUpdateIncomplete(OSError):
    """The rows were replaced, but their revision update did not finish."""


class ProjectGrants:
    def __init__(self):
        self.file = LockedJsonFile(data_root() / "harness" / "project_grants.json")
        self.revisions = LockedJsonFile(self.file.path.with_name("project_grant_revisions.json"))
        self.pending = LockedJsonFile(self.file.path.with_suffix(".pending"))

    def _user_file(self, *, check_revisions=True):
        # A replace writes in the parent directory, even when the old file is a symlink.
        file = self.file.path
        parent = file.parent.resolve()
        directories = {parent, *parent.parents, *file.resolve().parents, *self.pending.path.resolve().parents}
        if check_revisions:
            directories.update(self.revisions.path.resolve().parents)
        return not any((directory / ".git").exists() for directory in directories)

    def writable(self):
        try:
            self._check_location()
            # Taking the real writer lock probes creation and deletion in the store directory.
            with self.file.locked(required=True):
                for path in (self.file.path, self.revisions.path, self.pending.path):
                    _check_writable_file(path)
                self._pending()
                return True
        except (OSError, RuntimeError, ValueError):
            return False

    @staticmethod
    def _valid(digest, row, now):
        if (not re.fullmatch(r"[0-9a-f]{64}", digest) or not isinstance(row, dict)
                or row.keys() != {"label", "client", "created"}
                or not all(isinstance(s, str) and s and s.isprintable() and "/" not in s and "\\" not in s
                           for s in row.values())):
            return False
        try:
            created = datetime.fromisoformat(row["created"])
            return created.tzinfo is not None and created <= now + timedelta(days=1)
        except (ValueError, OverflowError):
            return False

    def entries(self):
        try:
            if not self._user_file():
                return {}
            # Hold the file open across the marker read. A concurrent atomic replace
            # cannot reuse this file's identity while we are checking its rows.
            with self.file.path.open(encoding="utf-8-sig") as handle:
                rows = json.load(handle)
                pending = self._pending() or {}
                if not os.path.samestat(os.fstat(handle.fileno()), self.file.path.stat()):
                    return {}
            now = datetime.now(timezone.utc)
            if not isinstance(rows, dict) or not all(self._valid(key, row, now) for key, row in rows.items()):
                return {}
            return {key: row for key, row in rows.items() if key not in pending and expires_at(row) > now}
        except (OSError, RuntimeError, ValueError):
            return {}

    def _pending(self):
        try:
            pending = json.loads(self.pending.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (ValueError, RecursionError) as exc:
            raise ValueError(f"Invalid pending project grant update in {self.pending.path.name}.") from exc
        if not isinstance(pending, dict) or not all(re.fullmatch(r"[0-9a-f]{64}", key) and value is True
                                                    for key, value in pending.items()):
            raise ValueError(f"Invalid pending project grant update in {self.pending.path.name}.")
        return pending

    def _check_location(self, *, check_revisions=True):
        if not self._user_file(check_revisions=check_revisions):
            raise ValueError("Project grants need a user data directory outside a Git checkout.")

    def state(self, project):
        """Include revocations even when the project had no row at display or retry."""
        try:
            self._check_location()
            with self.file.locked(required=True):
                return self._state(project)
        except (OSError, ValueError, RuntimeError):
            return None

    def _state(self, project):
        try:
            if self.pending.path.exists():
                return None
            revisions = json.loads(self.revisions.path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return None if self.file.path.exists() else (None, None, None)
        except (OSError, ValueError, RuntimeError):
            return None
        if isinstance(revisions, dict):
            return (revisions.get("all"), revisions.get(project.digest), self.entries().get(project.digest))
        return None

    def _write(self, rows, changed, pending, *, grant=None):
        # The marker survives a crash between the two replaces. While it exists,
        # late answers cannot match and no provisional grant can authorize a write.
        had_rows = self.file.path.exists()
        provisional = dict(pending or {})
        if grant:
            provisional[grant] = True
        self.pending.write(provisional)
        try:
            self.file.write(rows)
        except OSError:
            if pending is None:
                self.pending.path.unlink()
            else:
                self.pending.write(pending)
            raise
        try:
            revision = secrets.token_hex(16)
            if grant is None:
                self._check_location()
            _check_writable_file(self.revisions.path)
            revisions = {} if "all" in changed else self.revisions.read_for_update()
            if pending is not None or (had_rows and not revisions):
                revisions["all"] = revision
            revisions.update(dict.fromkeys(changed, revision))
            self.revisions.write(revisions)
        except (OSError, ValueError, RuntimeError) as exc:
            raise GrantUpdateIncomplete(f"{self.revisions.path.name} could not be updated.") from exc
        try:
            self.pending.path.unlink()
        except OSError as exc:
            raise GrantUpdateIncomplete(f"{self.pending.path.name} could not be removed.") from exc

    def _rows_for_update(self, *, revoke_all=False):
        rows = self.file.read_for_update()
        now = datetime.now(timezone.utc)
        valid = {key: row for key, row in rows.items() if self._valid(key, row, now)}
        if len(valid) != len(rows):
            self.file._keep_bad(self.file.path.read_bytes())
        active = {key: row for key, row in valid.items() if expires_at(row) > now}
        try:
            pending = self._pending()
        except (ValueError, OSError):
            if not revoke_all:
                raise
            # The old marker may have withheld any row. Cover them all until the
            # empty row file replaces them, including if that replace fails.
            pending = dict.fromkeys(valid, True)
        else:
            active = {key: row for key, row in active.items() if key not in (pending or {})}
        return active, valid.keys() - active.keys(), pending

    def allow(self, project, client, *, expected=None):
        self._check_location()
        row = {"created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "client": client, "label": project.label}
        with self.file.locked(required=True):
            if expected is not None and self._state(project) != expected:
                raise GrantChanged
            rows, pruned, pending = self._rows_for_update()
            try:
                self._write({**rows, project.digest: row}, pruned | {project.digest}, pending, grant=project.digest)
            except GrantUpdateIncomplete:
                self.file.write(rows)
                self.pending.write(pending or {})
                raise

    def revoke(self, prefix):
        self._check_location(check_revisions=False)
        with self.file.locked(required=True):
            rows, pruned, pending = self._rows_for_update(revoke_all=prefix == "all")
            if prefix == "all":
                matches = list(rows)
            else:
                matches = [key for key in rows if prefix and key.startswith(prefix.lower())]
                if len(matches) != 1:
                    raise ValueError("Supply a hash prefix matching exactly one stored project grant.")
            for key in matches:
                del rows[key]
            self._write(rows, {"all"} if prefix == "all" else pruned.union(matches), pending)
        return len(matches)
