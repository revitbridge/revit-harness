"""Process-local provenance from installed metadata and the checkout's Git files."""
import os
import re
import zlib
from pathlib import Path
from threading import Lock

from revit_harness import __version__


_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_TEST = "refs/tags/test/"
_lock = Lock()
_cached = None


def _read(path):
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""


def _directory(base, path):
    # Do not follow a Git pointer to a network share.
    if path.replace("\\", "/").startswith("//"):
        raise ValueError("Non-local git directory")
    return base / path


def _packed(common, branch):
    refs, peeled = {}, {}
    previous = None
    try:
        stream = (common / "packed-refs").open(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return refs, peeled
    with stream:
        for line in stream:
            oid, _, name = line.strip().partition(" ")
            if previous and oid.startswith("^"):
                peeled[previous] = oid[1:]
            previous = None
            if (name == branch or name.startswith(_TEST)) and _OID.fullmatch(oid):
                refs[name] = previous = oid
    return refs, peeled


def _points_at(common, oid, commit, peeled):
    # A newly created annotated tag can still be a loose, zlib-compressed Git object.
    for _ in range(8):
        if oid == commit:
            return True
        if oid in peeled:
            return peeled[oid] == commit
        if not _OID.fullmatch(oid):
            break
        try:
            with (common / "objects" / oid[:2] / oid[2:]).open("rb") as stream:
                header = zlib.decompressobj().decompress(stream.read(1024), 128)
            match = re.match(rb"tag \d+\0object ([0-9a-f]+)\n", header)
            if not match:
                break
            oid = match[1].decode("ascii")
        except (OSError, zlib.error):
            break
    return False


def _checkout(entry, override):
    git = entry
    if entry.is_file():
        prefix, _, directory = _read(entry).partition(": ")
        if prefix != "gitdir" or not directory:
            return None, override
        git = _directory(entry.parent, directory)
    common = _directory(git, _read(git / "commondir"))
    head = _read(git / "HEAD")
    branch, commit = None, head
    if head.startswith("ref: "):
        branch = head[5:]
        if not branch.startswith("refs/") or ".." in branch or "\\" in branch or ":" in branch:
            return None, override
        commit = _read(common / branch)
    if override and _OID.fullmatch(commit):
        return commit[:7], override
    refs, peeled = _packed(common, branch)
    commit = commit or refs.get(branch, "")
    if not _OID.fullmatch(commit):
        return None, override
    short = commit[:7]
    if override:
        return short, override
    # Loose refs supersede older packed values. Compare full IDs before abbreviating.
    for path in (common / _TEST).rglob("*"):
        if not path.is_symlink() and path.is_file() and not path.name.endswith(".lock"):
            refs[path.relative_to(common).as_posix()] = _read(path)
    for name in sorted(refs, reverse=True):
        if name.startswith(_TEST) and _points_at(common, refs[name], commit, peeled):
            return short, name.removeprefix("refs/tags/")
    return short, None


def build_identity():
    """Read the build once, even across concurrent writers. Give callers their own copy."""
    global _cached
    with _lock:
        if _cached is None:
            tag = os.environ.get("REVIT_HARNESS_BUILD_TAG", "")
            if not re.fullmatch(r"[A-Za-z0-9._/-]{1,40}", tag):
                tag = None
            commit = None
            try:
                for parent in Path(__file__).resolve().parents:
                    if parent.name in ("site-packages", "dist-packages"):
                        break
                    entry = parent / ".git"
                    if entry.exists():
                        commit, tag = _checkout(entry, tag)
                        break
            except (OSError, ValueError, RuntimeError):
                pass
            label = tag or (f"{__version__}+{commit}" if commit else __version__)
            _cached = dict(package=__version__, commit=commit, tag=tag, label=label)
        return _cached.copy()
