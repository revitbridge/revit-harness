"""The one source of the sentences the chat routes send: instructions, the planning guide, tool descriptions and
the ``next`` texts of the refusals that propose another form. The 0.2.0 protocol keeps its own frozen texts in
``mcp_server`` and never reads this table."""
from dataclasses import dataclass, field

ASK, UNATTENDED = "ask", "unattended"
# hint: the call runs and the reply may advise. reason: refused until the caller gives a reason.
# refuse: refused with the better form filled in. A typed table still runs with a reason; use_rows takes none.
LEVELS = ("hint", "reason", "refuse")
KEEP_REASON = (30, 500)  # keep_reason, in characters after trimming


@dataclass(frozen=True)
class Rule:
    id: str
    text: str
    short: str | None = None  # the form for the start pack
    tags: frozenset = frozenset()
    level: dict | None = field(default=None, hash=False)  # only for a rule that code enforces


def _kept(switches, short):
    """Tag -> whether rules with it are shown under these experiment switches (ablation.py)."""
    tables, context, checks = (name not in switches for name in ("no-tables", "no-context", "no-row-checks"))
    return {
        "source": tables and context, "loop": tables and context, "table": tables and context,
        "context": context,
        # The short closing form names nothing that no-context leaves out.
        "closing": context or short,
        "skips_review": checks,
        "spare_rows": tables and context and checks,
        # Stand-ins, shown only under a switch.
        "single": not tables,
        "facts": tables and not context,
        "no_context": not context,
        "reviewed": not checks,
        "spare_single": not tables or not context and checks,
        "spare_none": tables and not checks,
    }


def _rule(id, text, short=None, *tags, level=None):
    unknown = set(tags) - _kept((), False).keys()
    if unknown or level and (set(level) != {ASK, UNATTENDED} or not set(level.values()) <= set(LEVELS)):
        raise ValueError(f"Invalid rule {id}")
    return Rule(id, text, short, frozenset(tags), level)


# Built-in tables first: a calling agent that believes built-ins take one element per call writes its own functions.
_ONE_TABLE = ("Five or more of one kind go as one table: a built-in creating tool takes rows (1 to 500) or rows_from "
              "(up to 5,000) with per-row set: {parameter: value} in one harness_call")
_OWN = " Only if none creates the kind, use harness_code for a row function."
_NO_LOOP = " Code creating them in its own loop is refused."
_FIVE_SHORT = "Five or more of one kind: one built-in table (rows to 500, rows_from to 5,000), "
_ASYNC = "Async saves little at a second per entry. "
_POLL = "Poll harness_state (since, wait_s) only after wait: false; keep IDs for harness_result."
_SPARE = "Built-in rows spare builtin_left. "
_SPARE_SINGLE = "Built-in creating calls spare builtin_left. "
_CARRIES = "Every write reply carries it, grant_left and repairs_open."

_RULES = (
    # Shared by the instructions, the planning guide and the tool descriptions.
    _rule("source", "Do not type element data. Name the source: grids, levels, lines, CAD layers and blocks, regions, "
          "room edges, existing elements, or a table copied as text or given as a file.",
          "Do not type element data: name a source or table.", "source"),
    _rule("loop", "Split the task by kind of element. Send one kind per call: the tool and a rows table with "
          "what varies (type, position, levels).", "One kind per call, in one table.", "loop"),
    _rule("single", "Create one element per harness_call with params. Use harness_code only if no built-in creates "
          "the kind.", None, "single"),
    _rule("table", _ONE_TABLE + ", no review." + _OWN + _NO_LOOP, None, "table", "skips_review"),
    _rule("table_reviewed", _ONE_TABLE + ", monitor review." + _OWN + _NO_LOOP, None, "table", "reviewed"),
    # The instructions leave the review out to stay under 2500 characters.
    _rule("table_brief", _ONE_TABLE + "." + _OWN + _NO_LOOP, None, "table", "reviewed"),
    _rule("table_facts", "Built-in creating tools and harness_code take rows (1 to 500) or rows_from (up to 5,000). "
          "Code creating five or more of one kind in its own loop is refused.", None, "facts"),
    _rule("closing", "After the last write returns, call harness_status once and report from built and summary. "
          "Read back once only tools whose built checks are [] or [created]; else do not read, count, list or look "
          "up docs.",
          "Last: one harness_status, report full; read back only unchecked tools.",
          "closing"),
    _rule("write_results", "Report the write results.", None, "no_context"),
    _rule("geometry_guide", 'Before geometry edits or creation, call harness_tools with names: ["reference-geometry"].'),

    # The planning guide.
    _rule("needs", "Send up to 12 needs together in harness_tools. Prepare with prepare: true and expect; await "
          "publication.", "Send up to 12 needs in one harness_tools call. Prepare with prepare: true and expect."),
    _rule("map", "Map its fields to the tool's fields with rows_from. The write returns the count. Type rows by hand "
          "only for the few elements no source describes.", "Map its fields with rows_from.", "source"),
    _rule("five", _ONE_TABLE + ", no review." + _NO_LOOP, _FIVE_SHORT + "no review.", "table", "skips_review"),
    _rule("five_reviewed", _ONE_TABLE + ", monitor review." + _NO_LOOP, _FIVE_SHORT + "monitor review.",
          "table", "reviewed"),
    _rule("own_function", "No tool for a kind: write harness_code for ONE element with parameters and pass rows. It "
          "becomes a tool. Write a larger body only when one element cannot express the work, and say why in context.",
          "No tool for a kind: harness_code for ONE element with parameters, then rows.", "table"),
    _rule("storeys", "Add defaults or overload. Repeat storeys: LevelElements, CopyToLevel, then TopsNotAtALevel.",
          "Add defaults or overload. Repeat storeys: LevelElements, CopyToLevel, TopsNotAtALevel."),
    _rule("order", "Send dependent work synchronously in order. Use after. Waiting holds write order.",
          "Send dependent work in order with after."),
    _rule("parallel", "Compare review_s and write_s_per_entry. Use wait: false only for two or more independent "
          "reviews.", "Use wait: false only for two or more independent reviews."),
    _rule("async", _ASYNC + _SPARE + _POLL, _SPARE + _CARRIES, "spare_rows"),
    _rule("async_single", _ASYNC + _SPARE_SINGLE + _POLL, _SPARE_SINGLE + _CARRIES, "spare_single"),
    _rule("async_reviewed", _ASYNC + _POLL, _CARRIES.replace(" it,", " builtin_left,"), "spare_none"),

    # The rest of the chat instructions.
    _rule("mode_first", "Read mode_notice on first tool call. Answer once via harness_mode (mode, mode_ticket), retry."),
    _rule("inputs", "harness_tools lists inputs. Use harness_call. Mark inferences derived."),
    _rule("read_batch", "Batch 1-50 built-in reads in calls."),
    _rule("request", "Use harness_request only for unmapped sentences."),
    _rule("see_planning", "See planning guide.", None, "context"),
    _rule("no_resend", "Never send a request again if told not to."),
    _rule("no_bypass", "Do not read the package's source, import revit_harness or connect to Revit yourself."),
    _rule("autonomy", "Confirm autonomy_ready with designer_decision autonomy."),
    _rule("builtin_skip", "Unattended built-in creating tools may skip review and grant charges for 500 writes.",
          None, "skips_review"),
    # Every table goes to the monitor. Only single built-in creating calls still skip review.
    _rule("single_skip", "Unattended single built-in creating calls may skip review and grant charges for 500 writes.",
          None, "reviewed"),
    _rule("unattended", "Unattended: ask nothing, use defaults, report every assumption."),
    _rule("ask_in_chat", "In ask, show ask_in_chat and ask_options. Wait, never answer for the designer."),
    _rule("confirm", "Send harness_confirm: session_id, card_id, verbatim designer_reply, designer_decision."),
    _rule("decline", "Decline via harness_decline. Forms use harness_answer."),
    _rule("agent_review", 'agent_review_required: harness_confirm review "approve" and a review_reason '
          "if tool, values and targets match, else harness_decline."),
    _rule("code_body", "C# method body in transaction (document, parameters). End with return. considered is optional."),
    _rule("repairs", "Read harness_state.repairs only when a reply shows repairs_open above 0; repair or abandon each item."),
    _rule("review_tools", "In ask, for new_tools call harness_review_tools once. "
          "Leave tools pending unattended or without designer reply."),
    _rule("approvals", "List approvals and reasons."),
    _rule("full_report", "Use report: 'full'; show the designer unattended_report."),
    _rule("text_only", "Report the harness's results and checks in text and do not write scripts or render images, "
          "plots or files to illustrate or re-check them unless the designer asks."),
    _rule("results", "Report element ids, use declared units, do not invent. Follow next."),

    # Tool descriptions, hints and the start pack.
    _rule("start_stages", "harness_state.stages: next calls from a plan [{stage|kind, count?}], else built and closing."),
    _rule("call_tables", "Use tool with rows or rows_from to create one kind. Built-in creating tools take tables too, "
          'for example {"tool": "create_structural_column", "rows_from": {"source": "grid_intersections", '
          '"cross": {"source": "levels", "pairs": true}, "map": {"x": "x", "y": "y", "level_name": "level", '
          '"top_level_name": "next_level", "type_name": {"value": "C 600x600"}}, "set": '
          '{"STRUCTURAL_MATERIAL_PARAM": {"value": {"material": "C30"}}}}}.', None, "table"),
    # Task book 32 N4: once per connection, on a read-only probe of categories built by checked tables.
    _rule("built_hint", "These elements passed their row checks; harness_status built lists which."),

    # Refusals that propose another form. ``text`` is the reply's next, ``level`` says how hard each mode insists.
    _rule("use_source", "Replace rows with rows_from, or explain the exception in keep_reason (30+ characters).",
          level={ASK: "refuse", UNATTENDED: "hint"}),
    _rule("use_levels", "Replace rows with rows_from: one storey's rows as a table crossed with levels. "
          "Or explain in keep_reason (30+ characters) why each storey is typed.",
          level={ASK: "refuse", UNATTENDED: "hint"}),
    _rule("use_rows", "rows: 1 to 500; rows_from: up to 5,000 generated rows.",
          level={ASK: "refuse", UNATTENDED: "refuse"}),
    _rule("use_builtin_call", "Send call with harness_call: one call for all rows, no review.", None, "skips_review"),
    _rule("use_builtin_call_reviewed", "Send call with harness_call: one call for all rows.", None, "reviewed"),
    _rule("use_builtin", "Only if {tool} cannot do this work, send harness_code again with keep_reason (30+ characters).",
          level={ASK: "reason", UNATTENDED: "reason"}),
)
RULES = {rule.id: rule for rule in _RULES}
if len(RULES) != len(_RULES):
    raise ValueError("Repeated rule id")

# The numbered paragraphs of the chat instructions. Alternatives stand side by side and tags select one.
INSTRUCTIONS = (
    ("mode_first",),
    ("inputs", "read_batch", "source", "loop", "single", "table", "table_brief", "table_facts", "request",
     "see_planning", "no_resend", "no_bypass"),
    ("autonomy", "builtin_skip", "single_skip", "unattended", "ask_in_chat", "confirm", "decline"),
    ("agent_review",),
    ("geometry_guide", "code_body"),
    ("repairs", "review_tools", "approvals", "closing", "write_results", "full_report", "text_only"),
    ("results",),
)
# Groups a guide can name in rules_from. Every rule of a group has a short form.
GROUPS = {"planning": ("needs", "source", "map", "loop", "five", "five_reviewed", "own_function", "storeys", "order",
                       "parallel", "async", "async_single", "async_reviewed", "closing")}
CODE_TABLES = ("table", "table_reviewed", "table_facts")


def text(id):
    return RULES[id].text


def select(ids, switches=(), short=False):
    """The rules of ``ids`` that these experiment switches leave, in order."""
    kept = _kept(switches, short)
    return [RULES[id] for id in ids if all(kept[tag] for tag in RULES[id].tags)]


def join(ids, switches=()):
    return " ".join(rule.text for rule in select(ids, switches))


def lines(group, switches=(), short=False):
    """A guide's rules, or their short forms."""
    return [rule.short if short else rule.text for rule in select(GROUPS[group], switches, short)]


def instructions(switches=()):
    first, *numbered = (join(ids, switches) for ids in INSTRUCTIONS)
    return "\n".join([first, *(f"{n}. {paragraph}" for n, paragraph in enumerate(numbered, 1))])


def refuses(id, unattended):
    """Whether this mode refuses the call instead of only advising."""
    return RULES[id].level[UNATTENDED if unattended else ASK] != "hint"
