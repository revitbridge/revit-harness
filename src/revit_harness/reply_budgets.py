"""Task book 32 P1: with chat approval in unattended mode, a reply carries what the next step needs.

Budgets in characters of the reply's wire text, all in one place:
- a successful write reply (harness_call, harness_code, harness_confirm, harness_result) for a table:
  900 without failures, plus 300 per failed row for up to five rows (more are counted in `failed_more`);
- an error reply: 900;
- a plain harness_tools list after the start pack (names only): 4,000;
- a harness_tools `names` call: 4,000 per name;
- harness_status with report: 'full': 12,000, and each section in it at most 2,000;
- the open repairs in harness_state, in every mode: 1,500 for the groups and 3,000 for one page of a lookup.

Failed rows with the same check and error text are one entry of failed, with count and the row indexes.
Ask mode and the 0.2.0 protocol are never shaped. The moved fields stay in the ledger, the histories, the
trace and the unattended report."""
from collections import deque
from dataclasses import dataclass, field

from revit_harness import ablation
from revit_harness.cards import line_json, one_line

WRITE = 900
PER_FAILED = 300
FAILED_SHOWN = 5
ERROR = 900
TOOLS_LIST = 4000
TOOLS_PER_NAME = 4000
STATUS_FULL = 12000
SECTION = 2000
REPAIRS = 1500
REPAIRS_PAGE = 3000
EXAMPLE_ROW = 120

WRITE_TOOLS = ("harness_call", "harness_code", "harness_confirm", "harness_result")
WRITTEN = ("done", "partial", "check")
CHECKS = ("rows_ok", "count_ok", "nothing_removed", "nothing_moved", "verified")
# Kept in the ledger, the autonomy and review histories, the trace and the unattended report.
MOVED = ("autonomy_policy", "mode_by", "autonomous", "monitor_reason", "seconds", "review_waited_s")
SAMPLES = ("first", "last", "first_two", "last_two")
IDS_SHOWN = 4
NOTE_CHARS = 160
ENABLED = True  # tests measure the same run without shaping


@dataclass
class Memory:
    """Per connection: the previous write tool reply's next and the advice already shown."""
    last_next: str | None = None
    last_stage: str | None = None
    shown: deque = field(default_factory=lambda: deque(maxlen=32))
    typed: deque = field(default_factory=lambda: deque(maxlen=64))  # sessions and call IDs of typed tables


def budget(kind, result):
    """The budget of one reply kind of the representative run in tests/test_reply_budgets.py."""
    if kind.startswith("error"):
        return ERROR
    if kind == "tools list":
        return TOOLS_LIST
    if kind == "tools names":
        return TOOLS_PER_NAME * max(1, len(result.get("tools", ())))
    if kind == "status full":
        return STATUS_FULL
    return WRITE + PER_FAILED * min(sum(row.get("count", 1) for row in result.get("failed") or ()), FAILED_SHOWN)


def page(head, name, rows, offset, limit):
    """As many rows as fit one reply. total counts them all."""
    reply = dict(head, total=len(rows), **{name: []})
    size = len(line_json(reply)) + 60  # next_offset and the reply's own fields
    for row in rows[offset:]:
        size += len(line_json(row)) + 2
        if size > limit and reply[name]:
            reply["next_offset"] = offset + len(reply[name])
            break
        reply[name].append(row)
    return reply


def spans(indexes):
    """0-3, 7 for the row positions 0, 1, 2, 3 and 7."""
    found = []
    for index in sorted(indexes):
        if found and index == found[-1][1] + 1:
            found[-1][1] = index
        else:
            found.append([index, index])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in found)


def group_failed(reply):
    """One entry per distinct check and error: the first such row, how many there are and their indexes."""
    failed = reply.get("failed")
    if not isinstance(failed, list) or not all(isinstance(row, dict) and type(row.get("index")) is int for row in failed):
        return
    found = {}
    for row in failed:
        found.setdefault((row.get("check"), row.get("error")), []).append(row)
    groups = list(found.values())
    reply["failed"] = [dict(rows[0], count=len(rows), indexes=spans(r["index"] for r in rows)) if len(rows) > 1 else rows[0]
                       for rows in groups[:FAILED_SHOWN]]
    if left := sum(map(len, groups[FAILED_SHOWN:])):
        reply["failed_more"] = left


def shape(tool, result, memory, arguments):
    """The reply an unattended chat connection sends. Never mutates the stored result."""
    if isinstance(result, dict) and "stage_next" in result:
        result = dict(result)
        stage = result.pop("stage_next")
        if stage and stage != memory.last_stage:
            result["stage_next"] = stage
        memory.last_stage = stage
    if not ENABLED or not isinstance(result, dict) or ablation.skipped("no-context", "reply_trimming"):
        return result
    written = False
    typed = tool == "harness_call" and ("rows" in arguments or bool(arguments.get("rows_ticket")))
    if typed:
        # A typed table's card or accepted call: its rows are the caller's own when they come back.
        memory.typed.extend(result[key] for key in ("session_id", "id") if isinstance(result.get(key), str))
    seen = (typed or arguments.get("session_id") in memory.typed
            or arguments.get("id") in memory.typed)
    if result.get("state") == "error":
        result = error_reply(result)
    elif tool in WRITE_TOOLS and result.get("state") in WRITTEN and (
            result.get("evidence_id") or result.get("existing")):
        result, written = write_reply(result, memory, seen=seen), True
    elif tool in WRITE_TOOLS and result.get("partial") and isinstance(execution := result.get("execution"), dict):
        # A TryEach run gives its failed rows three times.
        result = dict(result, execution={k: v for k, v in execution.items() if k != "failed"})
        if isinstance(value := execution.get("result"), dict) and value.get("failed") == result.get("failed"):
            result["execution"]["result"] = {k: v for k, v in value.items() if k != "failed"}
        group_failed(result)
    if tool in WRITE_TOOLS:
        current = result.get("next")
        if written and current is not None and current == memory.last_next:
            result.pop("next")
        if not (written and fit(result)):
            memory.last_next = current
    return result


def write_reply(result, memory, *, seen):
    reply = {k: v for k, v in result.items() if k not in MOVED}
    if "usage" in reply:
        reply["usage"] = []  # the schema requires the key; the trace and harness_status keep the totals
    notes = reply.pop("monitor_notes", None) or []
    if notes:
        first = notes[0] if isinstance(notes[0], str) else line_json(notes[0])
        reply.update(monitor_notes_count=len(notes), monitor_note=first[:NOTE_CHARS])
    classes = reply.get("classes")
    if isinstance(classes, dict) and not classes.get("moved") and not classes.get("removed"):
        reply.pop("classes")
        for key in ("moved", "removed"):
            if not reply.get(key):
                reply.pop(key, None)
    if isinstance(execution := reply.get("execution"), dict):
        validation = execution.get("validation")
        if isinstance(validation, dict) and validation.get("passed") is True:
            reply["execution"] = {k: v for k, v in execution.items() if k != "validation"}
    if any(key in reply for key in CHECKS):
        checks = {key: reply.pop(key) for key in CHECKS if key in reply}
        if reply.pop("verifier", None) is False:
            checks["verifier"] = False
        reply["row_checks"] = checks
    ids = reply.get("ids")
    if isinstance(ids, list) and len(ids) > 2 * IDS_SHOWN:
        reply.update(ids=ids[:IDS_SHOWN] + ids[-IDS_SHOWN:], ids_total=len(ids))
    group_failed(reply)
    existing = reply.get("existing")
    if isinstance(existing, list) and len(existing) > FAILED_SHOWN and all("id" in row for row in existing):
        # Rows this session wrote earlier. The text counts them and harness_state lists them.
        reply.update(existing=existing[:FAILED_SHOWN], existing_more=len(existing) - FAILED_SHOWN)
    # The preview's samples repeat rows_sample's first and last row; empty groups say nothing.
    for key in SAMPLES:
        reply.pop(key, None)
    for key in ("by", "skipped"):
        if key in reply and not reply[key]:
            reply.pop(key)
    if seen:
        reply.pop("rows_sample", None)  # the caller typed or previewed these rows
    if (typed := reply.get("rows_typed")) is not None:
        if typed in memory.shown:
            reply.pop("rows_typed")
        else:
            memory.shown.append(typed)
    return reply


def fit(reply):
    """Make room for a notice beside the rows that were left out. The text keeps their number. True when the
    reminder for the end of the task waits for a later reply."""
    if not reply.get("notices") or not all("id" in row for row in reply.get("existing") or [{}]):
        return False
    waits = len(line_json(reply)) > WRITE and str(reply.get("next")).startswith("At task end ")
    if waits:
        reply.pop("next")
    while reply["existing"] and len(line_json(reply)) > WRITE:
        reply.update(existing=reply["existing"][:-1], existing_more=reply.get("existing_more", 0) + 1)
    return waits


def error_reply(result):
    """One text and one errors[0] with field, expected and example. No message said three times."""
    from revit_harness.row_forms import FORMS
    reply = dict(result)
    errors = reply.get("errors") or []
    if not errors or not isinstance(errors[0], dict):
        return reply
    text = reply.get("text") or ""
    first = dict(errors[0])
    message = first.get("message")
    if isinstance(message, str) and message and message in text:
        first.pop("message")
    if first.get("field") in FORMS and "expected" not in first:
        first["expected"], first["example"] = FORMS[first["field"]]
    reply["errors"] = [first]
    if len(errors) > 1:
        reply["errors_more"] = len(errors) - 1
    nxt = reply.get("next")
    if isinstance(nxt, str):
        for said in (text, message):
            if isinstance(said, str) and said and said in nxt:
                nxt = " ".join(nxt.replace(said, "").split())
        if nxt:  # a next that is only the text stays: every refusal says what to do
            reply["next"] = nxt
    return reply


def names_reply(result):
    """A harness_tools names call: one example in the whole reply and no tool_changes."""
    if not ENABLED or ablation.skipped("no-context", "names_trimming"):
        return result
    reply = {k: v for k, v in result.items() if k != "tool_changes"}
    seen = False
    rows = []
    for row in reply.get("tools") or []:
        if isinstance(row, dict) and "example" in row:
            if seen:
                row = {k: v for k, v in row.items() if k not in ("example", "from")}
            seen = True
        rows.append(row)
    if "tools" in reply:
        reply["tools"] = rows
    return reply


def cut_sections(places):
    """Each list over 2,000 characters becomes its count, its five newest one-line rows and the page name."""
    from revit_harness.status_report import summary
    for container, key, page, total in places if ENABLED else ():
        rows = container.get(key) if isinstance(container, dict) else None
        if not isinstance(rows, list) or len(line_json(rows, separators=(",", ":"))) <= SECTION:
            continue
        container[key] = []
        newest = [summary(page, row) if isinstance(row, dict) else one_line(str(row), 120) for row in rows[-5:][::-1]]
        container[key + "_section"] = {"count": total if isinstance(total, int) else len(rows), "newest": newest,
                                       "page": page}
