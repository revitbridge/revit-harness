"""Bound the caller's batch receipts and retain shortened entries with their ledger evidence."""
import re
import stat

from revit_bridge.jsonfile import LockedJsonFile
from revit_bridge.evidence.ledger import new_id

from revit_harness.cards import line_json
from revit_harness.call_timing import timed
from revit_harness.context import image_metadata
from revit_harness.lean_context import bounded_result


BATCH_ENTRY_CHARS = 20_000
BATCH_RESULT_CHARS = 200_000
BATCH_FILES = 200
BATCH_BYTES = 50_000_000
EVIDENCE_ID = re.compile(r"[A-Za-z0-9_-]{1,120}")
BATCH_FILENAME = re.compile(rf"batch-{EVIDENCE_ID.pattern}\.json")


def _prune(directory):
    # Serialize sweeps so concurrent batches do not both evict the same budget.
    with LockedJsonFile(directory / "batch-retention").locked(required=True):
        files = []
        for path in directory.iterdir():
            if BATCH_FILENAME.fullmatch(path.name):
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    files.append((info.st_mtime_ns, path, info.st_size))
        count, size = len(files), sum(row[2] for row in files)
        for _, path, length in sorted(files):
            if count <= BATCH_FILES and size <= BATCH_BYTES:
                break
            try:
                path.unlink(missing_ok=True)
            except OSError:
                continue
            count -= 1
            size -= length


def _image_result(media, encoded):
    try:
        return image_metadata({"media_type": media, "data": encoded})
    except ValueError:
        return "[image omitted]"


def batch_data(value):
    """Project image fields to metadata before a batch entry can become durable evidence."""
    if isinstance(value, list):
        return [batch_data(item) for item in value]
    if isinstance(value, dict):
        clean = {}
        for key, item in value.items():
            if key == "png_base64":
                clean[key] = _image_result("image/png", item)
            elif key == "data" and value.get("type") == "image":
                clean[key] = _image_result(value.get("media_type"), item)
            else:
                clean[key] = batch_data(item)
        return clean
    if isinstance(value, str):
        if value.startswith("data:image/"):
            media, _, encoded = value.partition(",")
            media = media[5:].partition(";")[0]
        elif value.startswith(("iVBORw0KGgo", "/9j/")):
            media = "image/png" if value.startswith("iVBOR") else "image/jpeg"
            encoded = value
        else:
            return value
        return _image_result(media, encoded)
    return value


def json_preview(text, room):
    """Fit both the marker and JSON string escaping in the available space inside the quotes."""
    low, high = 0, min(len(text) - 1, room)
    while low < high:
        middle = (low + high + 1) // 2
        if len(line_json(bounded_result(text, middle))) - 2 <= room:
            low = middle
        else:
            high = middle - 1
    return bounded_result(text, low)


def _cut_batch_entry(row, limit):
    key = next((k for k in ("execution", "error") if k in row), None)
    receipt = row[key] if key else {}
    if "result" in receipt:
        text = line_json(receipt["result"])
        cut = {**row, key: {**receipt, "result": ""}, "cut": True}
        room = limit - len(line_json(cut))
        if room >= len(bounded_result(text, 0)):
            cut[key]["result"] = json_preview(text, room)
            return cut
    # Params, diagnostics or other receipt fields can themselves exceed the budget.
    text = line_json(row)
    summary = {k: receipt[k] for k in ("evidence_id", "success", "monitor", "monitor_evidence_id") if k in receipt}
    cut = {**row, "cut": True, "preview": ""}
    if key:
        cut[key] = summary
    room = limit - len(line_json(cut))
    if room < len(bounded_result(text, 0)):
        del cut["params"]
        room = limit - len(line_json(cut))
    cut["preview"] = json_preview(text, room)
    return cut


@timed("response_build")
def batch_response(session_id, rows, ledger, *, summary=None):
    response = {"session_id": session_id, "state": "answered", "text": f"Processed {len(rows)} reads.", "results": []}
    if summary:
        response.update(summary)
    # MCP adds an empty usage array to a structured batch. Count its envelope and the list separators.
    remaining = BATCH_RESULT_CHARS - len(line_json({**response, "usage": []})) - 2 * (len(rows) - 1)
    sizes = sorted((len(line_json(row)), i) for i, row in enumerate(rows))
    saved = False
    # Keep small rows whole before sharing the remaining space among the larger receipts.
    for n, (size, i) in enumerate(sizes):
        limit = min(BATCH_ENTRY_CHARS, remaining // (len(rows) - n))
        if size > limit:
            row = rows[i]
            if row.get("status") == "not_run":
                # Large unsent parameters still get a full copy, without inventing a ledger run.
                evidence_id = new_id()
                row = {**row, "evidence_id": evidence_id}
            else:
                receipt = row["execution"] if "execution" in row else row["error"]
                evidence_id = receipt.get("evidence_id")
            try:
                if not isinstance(evidence_id, str) or not EVIDENCE_ID.fullmatch(evidence_id):
                    raise ValueError("No usable evidence ID")
                file = LockedJsonFile(ledger.directory / f"batch-{evidence_id}.json")
                file.write(row)
                saved = True
            except (OSError, ValueError):
                row = {**row, "evidence_warning": "Full batch entry could not be saved."}
            rows[i] = _cut_batch_entry(row, limit)
            size = len(line_json(rows[i]))
        remaining -= size
    if saved:
        try:
            _prune(ledger.directory)
        except Exception:
            pass  # Evidence retention is best effort; a completed read keeps its receipt.
    response["results"] = rows
    return response
