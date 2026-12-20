"""Redacted code examples local to the harness data directory."""
import json
import secrets
from collections import deque
from datetime import datetime, timezone

from revit_bridge.snapshot.query import CATEGORY_RE
from revit_harness.build import build_identity
from revit_harness.code_checks import change_counts
from revit_harness.new_tools import publish_bytes
from revit_harness.trace import Redactor


LIMIT = 200
COMPACT_AFTER = 260
MAX_CHARS = 80_000
FILE = "run_history.jsonl"
PENDING = b',"rejected": null}'


def invalid_number(value):
    raise ValueError(value)


def read(registry, *, limit=LIMIT):
    rows = deque(maxlen=limit)
    try:
        stream = registry.file.path.with_name(FILE).open("rb")
    except FileNotFoundError:
        return []
    with stream:
        for line in stream:
            if len(line.rstrip(b"\r\n")) > MAX_CHARS:
                continue
            try:
                row = json.loads(line, parse_constant=invalid_number)
                if (isinstance(row, dict) and all(isinstance(row.get(k), str) and row[k]
                        for k in ("id", "time", "task", "description", "code"))
                        and isinstance(row.get("parameters"), list) and isinstance(row.get("uses"), dict)
                        and isinstance(row.get("expect"), list) and isinstance(row.get("changes"), dict)):
                    rows.append(row)
            except (ValueError, RecursionError):
                continue
    return list(rows)


def eligible(row):
    # Older writes have no flag. A deferred review starts with null and only approval clears it.
    return row.get("rejected", False) is False and not row.get("extracted_as")


def encode(row, redactor):
    clean = redactor.clean(row)
    pending = clean.get("rejected", False) is None
    if pending:
        del clean["rejected"]
    data = json.dumps(clean, separators=(",", ":"), allow_nan=False).encode()
    # Reserve five bytes for false so the verdict fits in place, even after compaction.
    return data[:-1] + PENDING if pending else data


def write_locked(registry, rows, redactor):
    lines = []
    for row in rows:
        try:
            data = encode(row, redactor)
        except (TypeError, ValueError, RecursionError):
            continue
        if len(data) <= MAX_CHARS:
            lines.append(data + b"\n")
    path = registry.file.path.with_name(FILE)
    publish_bytes(path, b"".join(lines))
    registry.history_size = (path.stat().st_size, len(lines))


def append(registry, row, keys):
    redactor = Redactor(*keys)
    # Compaction and extraction rewrite existing rows without changing their provenance.
    data = encode(dict(row, build=build_identity()["label"]), redactor)
    if len(data) > MAX_CHARS:
        return False
    path = registry.file.path.with_name(FILE)
    with registry.file.locked(required=True):
        with path.open("a+b") as stream:
            size, count = registry.history_size
            if stream.tell() != size:
                # First use or another writer. Count physical lines without decoding examples.
                stream.seek(0)
                count = sum(1 for _ in stream)
                if stream.tell():
                    stream.seek(-1, 2)
                    if stream.read(1) != b"\n":
                        stream.write(b"\n")
            stream.write(data + b"\n")
            size = stream.tell()
        registry.history_size = (size, count + 1)
        if count + 1 > COMPACT_AFTER:
            write_locked(registry, read(registry), redactor)
    return True


def reviewed(registry, ident, approved):
    """Only the pending flag can change. A lost or interrupted review cannot grant approval."""
    prefix = b'{"id":' + json.dumps(ident).encode() + b','
    with registry.file.locked(required=True):
        with registry.file.path.with_name(FILE).open("r+b") as stream:
            for line in stream:
                if line.startswith(prefix) and line.endswith(PENDING + b"\n"):
                    stream.seek(-len(b" null}\n"), 1)
                    stream.write(b"false" if approved else b" true")
                    return True
    return False  # No longer in the retained history.


def example(spec, source, receipt, document, counts, categories):
    changes = change_counts(receipt.get("changes"))
    if counts:
        changes.update(counts)
    checks = receipt.get("checks", [])
    made = {c["category"] for c in checks if (c.get("actual") or 0) > 0}
    raw = receipt.get("changes")
    raw = raw if isinstance(raw, dict) else {}
    added = raw.get("added")
    measured = raw.get("added_by_category")
    if isinstance(added, dict):
        measured = added.get("by_category", added.get("categories", measured))
    if isinstance(measured, dict):
        made.update(k for k, n in measured.items() if type(n) is int and n > 0
                    and isinstance(k, str) and CATEGORY_RE.fullmatch(k))
    return dict(id=secrets.token_hex(16), time=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                document_id=document, task=spec.task, description=spec.save.description, label=spec.label,
                code=source, parameters=[dict(p, value=p["default"]) for p in spec.save.parameters],
                uses=spec.save.uses, expect=[item.model_dump() for item in spec.expect or ()],
                changes=changes, checks=checks, created_categories=sorted(made.union(categories)),
                evidence_id=receipt.get("evidence_id"), **({"partial": True} if receipt.get("partial") else {}))
