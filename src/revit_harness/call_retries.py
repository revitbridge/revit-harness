"""Task book 32 P2: the harness retries what is not the model's to fix, and marks a repeated failure.

Infrastructure failures, classed by `infrastructure`:
- `revit_unreachable`: a refused or dropped connection, a reply that never came within the harness's own
  read timeout (both arrive as OSError or TimeoutError) and an unverified document read;
- `source_read_failed` and `execution_failed`, and a read's failed receipt, only when the message says the
  add-in timed out (the bridge's `error_kind`) or is busy, or that the connection closed or was reset.
MCPHost.dispatch_retrying runs the whole call again: a read after 250 ms and again after 1 s, a write after
250 ms only while its confirmation token was never consumed (the bridge sends a write only after consuming it)."""
from collections import deque
from copy import deepcopy
import hashlib
import json
import re

from revit_bridge.revit.capabilities import error_kind

from revit_harness import row_forms


PAUSES = (.25, 1.)
INFRASTRUCTURE = ("revit_unreachable",)
ADDIN_REPLIES = ("source_read_failed", "execution_failed")
# The add-in's busy reply, and a connection the bridge saw close or reset while a read waited.
BUSY = re.compile(r"\bbusy\b|\u5fd9|closed (?:the )?connection|connection (?:was )?(?:reset|closed|aborted)", re.I)
KEPT = 20
REPEAT_NEXT = ("The same call failed three times with the same error. Change the approach or skip this step "
               "and list it in the final report.")


def message(result):
    error = (result.get("errors") or [{}])[0]
    receipt = result.get("execution") or {}
    return " ".join(str(x) for x in (result.get("text"), error.get("message"), receipt.get("error")) if x)


def infrastructure(result, read):
    """True for a failure that is not the calling agent's to fix."""
    error = result.get("state") == "error"
    if error and result.get("code") in INFRASTRUCTURE:
        return True
    addin = (error and result.get("code") in ADDIN_REPLIES
             or read and (result.get("execution") or {}).get("success") is False)
    text = message(result)
    return bool(addin and (error_kind(text) == "timeout" or BUSY.search(text)))


def failure(result):
    """(error code, first error field) of a failed reply, else None."""
    if result.get("state") == "error" and result.get("code"):
        return result["code"], (result.get("errors") or [{}])[0].get("field")
    if (result.get("execution") or {}).get("success") is False:
        return "execution_failed", None
    if result.get("rows") and result.get("ok") == 0 and result.get("failed"):
        return "rows_failed", result["failed"][0].get("check")
    return None


def digest(arguments):
    """The normalised arguments without their free text (task, context)."""
    text = json.dumps({k: v for k, v in arguments.items() if k not in ("task", "context", "session_id")},
                      sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class Failures:
    """The connection's last 20 failed calls as (tool, digest, code, field, repeat count)."""

    def __init__(self):
        self.rows = deque(maxlen=KEPT)

    def note(self, tool, key, found):
        """How many times in a row this tool failed with the same four. A success of the tool ends the run."""
        if found is None:
            self.rows = deque((row for row in self.rows if row[0] != tool), maxlen=KEPT)
            return 0
        previous = next((row for row in reversed(self.rows) if row[0] == tool), None)
        four = (tool, key, *found)
        count = previous[4] + 1 if previous and previous[:4] == four else 1
        self.rows.append((*four, count))
        return count


def form(result, found, tool, parameters, rows=False):
    """What the failed field or call expects and one filled example: the reply's own row form, else the
    field's, else the code's, else the tool's declared parameters."""
    error = (result.get("errors") or [{}])[0]
    if "expected" in error and "example" in error:
        return error["expected"], deepcopy(error["example"])
    code, field = found
    for table, name in ((row_forms.FORMS, field), (row_forms.CODES, code)):
        if name in table:
            return table[name][0], deepcopy(table[name][1])
    return row_forms.tool_form(tool, parameters, rows)
