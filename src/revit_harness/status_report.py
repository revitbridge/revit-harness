"""Bounded chat status and newest-first pages of the same retained records."""
from revit_harness import ablation, model_summary
from revit_harness.cards import line_json, one_line
from revit_harness.packs import pack_origin


SECTIONS = ("tools", "pending_reviews", "repairs", "journal", "history", "built")
HOST_HISTORIES = ("agent_reviewed", "chat_approved", "monitor_reviewed")
REVIEW_HISTORIES = (*HOST_HISTORIES, "autonomy_runs")
HISTORY = (*REVIEW_HISTORIES, "tool_changes", "tool_reviews", "declines", "ran_before_review")
NEXT = ("Call harness_status with report: 'full' for totals and recent entries. "
        "Use section and next_offset for complete entries.")
FULL_CHARS = 12_000
PAGE_CHARS = 16_000
RECENT = 5


def user_tools(store):
    """Visible user pack metadata in creation order. Keep code and local paths private."""
    rows = [dict(name=t.name, description=t.description, version=t.version, created=t.created_at,
                 parameters=t.parameters, runs=t.execution_count, failures=t.failure_count)
            for t in store.list_tools() if pack_origin(store, t.name)[0] == "user"]
    return sorted(rows, key=lambda row: (row["created"] or "", row["name"]))


def select(result, args, tools):
    """Work on the report projection, never shorten a row in the underlying histories."""
    if args.section in model_summary.SECTIONS:
        # Summary lists page in their own order, not newest first.
        rows = model_summary.rows(result.get("summary"), args.section)
        return dict(section=args.section, offset=args.offset, total=len(rows),
                    entries=rows[args.offset:args.offset + args.limit])
    if "summary" in result:
        result["summary"] = model_summary.cut(result["summary"])
    report = result["unattended_report"]
    document = result.get("document", {})
    histories = {key: result.get(key, []) for key in HISTORY}
    histories.update(earlier_actions=report.get("earlier_actions", []), runs=report["runs"])
    history = []
    if args.section in (None, "history"):
        # Keep append order within a stream even if several records share a timestamp.
        history = [dict(row, history_kind=kind) for kind, rows in histories.items() for row in rows]
        history.sort(key=lambda row: row.get("time") or "")
    groups = dict(tools=tools, pending_reviews=result.get("tools_to_review", []),
                  repairs=report.get("repairs", []), journal=document.get("recent_changes", []), history=history,
                  built=result.get("built", {}).get("rows", []))
    if args.section:
        rows = groups[args.section]
        end = max(0, len(rows) - args.offset)
        return dict(section=args.section, offset=args.offset, total=len(rows),
                    entries=rows[max(0, end-args.limit):end][::-1])

    result["totals"] = {key: len(rows) for key, rows in histories.items()}
    result["totals"]["runs"] += report["older"]
    result["sections"] = {key: dict(count=len(rows), newest=rows[-RECENT:][::-1]) for key, rows in groups.items()}
    # Bound the old structured views independently of how many entries are available to page.
    if not ablation.on("no-context"):
        recent(result, RECENT)
    return result


def recent(result, limit):
    """Limit structured detail before redaction, then reduce it further only if needed."""
    report = result["unattended_report"]
    document = result.get("document", {})
    for container, keys in ((result, (*HISTORY, "tools_to_review")),
                            (report, ("runs", "earlier_actions", "ran_before_review", "tools_to_review", "repairs")),
                            (document, ("recent_changes",))):
        for key in keys:
            if key in container:
                container[key] = container[key][-limit:] if limit else []
    recount(result)


def recount(result):
    """The omitted counts of the structured lists as they are now."""
    report = result["unattended_report"]
    document = result.get("document", {})
    totals = result["totals"]
    report["older"] = totals["runs"] - len(report["runs"])
    for key in (*REVIEW_HISTORIES, "tool_changes"):
        if omitted := totals[key] - len(result.get(key, ())):
            result[key + "_older"] = omitted
    if document and (older := result["sections"]["journal"]["count"] - len(document["recent_changes"])):
        document["recent_changes_older"] = older


def wire(result):
    return line_json(result, separators=(",", ":"))


def page(result):
    """Measure after redaction, escaping and state_seq. Only remove whole trailing records."""
    rows, result["entries"] = result["entries"], []
    offset, total = result["offset"], result["total"]
    size = 0
    end = offset
    for row in rows:
        size += len(wire(row)) + (end != offset)  # Comma between consecutive entries.
        result["next_offset"] = end + 1 if end + 1 < total else None
        if size + len(wire(result)) > PAGE_CHARS:
            break
        end += 1
    result.update(entries=rows[:end-offset], next_offset=end if end < total else None)
    if rows and end == offset:
        result.update(state="error", code="entry_too_large",
                      text=f"Entry {offset} exceeds the page budget. Use offset {offset+1} to skip it.")
    return wire(result)


def summary(name, row):
    if name == "built":
        checks = ",".join(row.get("checks") or ()) or "none"
        # The name is cut first, so the checks always stay.
        return one_line(f'{one_line(row["name"], 60)} {row["ok"]}/{row["rows"]} present {row["present"]} checks {checks}', 120)
    if name == "journal":
        counts = row["counts"]
        return one_line(f'#{row["seq"]} +{counts["added"]} ~{counts["modified"]} -{counts["deleted"]} '
                        + " ".join(row["transactions"]), 120)
    parts = [row.get(k) for k in ("history_kind", "tool", "name", "id", "outcome", "decision", "state", "event")]
    if "success" in row:
        parts.append("ok" if row["success"] else "failed")
    detail = next((row[k] for k in ("error", "task", "description", "reason", "monitor_reason", "reply", "session_id")
                   if row.get(k)), "")
    return one_line(" ".join(str(v) for v in [*parts, detail] if v) or wire(row), 120)


def beside(fit, result, budget):
    """The model summary, already cut to its own 8,000 characters, comes on top of the budget."""
    model = result.pop("summary", None)
    text = fit(result, budget)
    if model is None:
        return text
    result["summary"] = model
    return wire(result)


def full(result):
    return beside(fit_full, result, FULL_CHARS)


def fit_full(result, budget):
    """Keep the five summaries even when the corresponding structured rows do not fit."""
    for name, section in result["sections"].items():
        section["newest"] = [summary(name, row) for row in section["newest"]]
    if result.get("mode") == "unattended":
        # Task book 32 P1: a section over 2,000 characters becomes its count, five newest lines and its page.
        from revit_harness.reply_budgets import cut_sections
        report, document, built = (result.get(k) or {} for k in ("unattended_report", "document", "built"))
        totals, counts = result["totals"], {k: v["count"] for k, v in result["sections"].items()}
        cut_sections([*((result, key, "history", totals.get(key)) for key in HISTORY),
                      *((report, key, "history", totals.get(key)) for key in ("runs", "earlier_actions")),
                      (report, "ran_before_review", "history", totals.get("ran_before_review")),
                      (report, "repairs", "repairs", counts["repairs"]),
                      (report, "tools_to_review", "pending_reviews", counts["pending_reviews"]),
                      (result, "tools_to_review", "pending_reviews", counts["pending_reviews"]),
                      (document, "recent_changes", "journal", counts["journal"]),
                      (built, "rows", "built", counts["built"])])
        recount(result)
    for limit in (2, 1, 0):
        if len(text := wire(result)) <= budget:
            return text
        recent(result, limit)
    text = bounded(result, budget)
    if result.get("review_tools_included") and "tool_review" not in result:
        # The rows did not fit: harness_review_tools still lists them.
        result["review_tools_included"] = False
        if len(text := wire(result)) > budget:
            result.pop("review_tools_included")
            text = wire(result)
    return text


def fit_built(result, budget):
    """Keep the newest whole tool rows and a pointer to the unabridged section."""
    built = result.get("built")
    text = wire(result)
    if not built or len(text) <= budget:
        return text
    rows, built["rows"] = built["rows"], []
    built["next"] = "Page section built for all tools."
    available = budget - len(wire(result))
    if available < 0:
        built.pop("totals", None)
        available = budget - len(wire(result))
    for row in reversed(rows):
        available -= len(wire(row)) + bool(built["rows"])
        if available < 0:
            break
        built["rows"].append(row)
    built["rows"].reverse()
    return wire(result)


def bounded(result, budget):
    """A card, role configuration or invalid session ID can exceed the budget by itself."""
    if len(text := wire(result)) <= budget:
        return text
    result["cut"] = True
    if result.get("state") == "error":
        result["session_id"] = None
        if len(text := wire(result)) <= budget:
            return text
    # Drop whole optional fields, never a fragment of a proposal.
    required = {"sections", "totals", "unattended_report", "build", "built", "state_seq", "mode", "mode_ticket", "code",
                "profile", "roles", "revit_reachable", "confirm_mode", "session_id", "state", "text", "usage"}
    if len(wire(result.get("roles"))) > budget // 2:
        result["roles"] = {}
    if len(wire(result.get("text"))) + len(wire(result.get("usage"))) > budget // 2:
        result.update(text="Use brief status for this session's details.", usage=[])
    if len(text := wire(result)) <= budget:
        return text
    for key in sorted(result.keys() - required, key=lambda k: len(wire(result[k])), reverse=True):
        result.pop(key)
        if len(text := wire(result)) <= budget:
            return text
    if "roles" in result:
        result.update(roles={}, profile=one_line(result["profile"], 100))
    else:
        result.update(text="Use brief status for this session's pending details.", usage=[])
    return fit_built(result, budget)
