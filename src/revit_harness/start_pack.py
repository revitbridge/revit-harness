"""Task book 30 L1: what the first settled harness_mode answer gives the calling agent to start from.

Only local data: pack files, review records and the packaged guides. Revit is not contacted."""
from revit_harness import builtin_rows, row_sources
from revit_harness.cards import compact

LIMIT = 6000
RULE_CHARS = 100
DESCRIPTION_CHARS = 80
SHORT_GUIDES = ("planning", "defaults")
# Cut the longest-varying lists first. Examples and guide rules always stay.
CUT_ORDER = ("tools", "sources", "creating")
PAGES = {"tools": "harness_tools with kind tools and detail brief",
         "sources": "harness_tools with kind sources",
         "creating": "harness_tools with kind tools"}
LEVEL_PAIRS = {"source": "levels", "pairs": True}
EXAMPLES = [
    {"use": "Columns at every grid crossing on every storey, in one call.",
     "harness_call": {"tool": "create_structural_column", "rows_from": {
         "source": "grid_intersections", "cross": LEVEL_PAIRS,
         "map": {"x": "x", "y": "y", "level_name": "level", "top_level_name": "next_level",
                 "type_name": {"value": "C 600x600"}}}}},
    {"use": "A few elements no source describes.",
     "harness_call": {"tool": "create_wall", "rows": [
         {"level_name": "L1", "start_x": 0, "start_y": 0, "end_x": 6000, "end_y": 0, "height": 3000},
         {"level_name": "L1", "start_x": 6000, "start_y": 0, "end_x": 6000, "end_y": 4500, "height": 3000,
          "set": {"Comments": "Core"}}]}},
    {"use": "Reads first, in one call.",
     "harness_call": {"calls": [{"tool": "query_levels", "params": {}},
                                {"tool": "list_types", "params": {"category": "OST_Walls"}},
                                {"tool": "list_types", "params": {"category": "OST_StructuralColumns"}}]}},
]
TEXT = ("creating: tool: row fields (? optional); each also takes set. sources: name(arguments): fields. "
        "approved: true runs without review. Cross levels for anything per storey. "
        # Task book 31 M5: each step a slow model service waits for costs seconds.
        "Unattended synchronous writes need no harness_state polling: each write reply carries repairs_open, "
        "grant_left, builtin_left and pending_tools.")


def creating_line(tool):
    """One creating tool and the fields its rows take."""
    fields = " ".join(field for field in builtin_rows.row_fields(tool) if field != "set?")
    return f"{tool.name}: {fields}{builtin_rows.placed(tool)}"


def source_lines():
    return [f"{name}({' '.join(info[0].split())}): {' '.join(info[2].split())}"
            for name, info in row_sources.SOURCES.items()]


def short(rule, limit=RULE_CHARS):
    """A rule cut at a sentence end within the limit, else at a word."""
    rule = " ".join(rule.split())
    if len(rule) <= limit:
        return rule
    cut = rule[:limit]
    end = max(cut.rfind(". "), cut.rfind("; "))
    if end >= limit // 2:
        return cut[:end + 1]
    return cut[:cut.rfind(" ")].rstrip(",;:") + "..."


def guide_rules(catalogue):
    """The planning and defaults rules in short form and the names of the other guides."""
    rules = {name: list(catalogue[name].short) or [short(rule) for rule in catalogue[name].rules]
             for name in SHORT_GUIDES if name in catalogue}
    others = sorted(name for name in catalogue if name not in SHORT_GUIDES)
    return dict(rules, other=others) if others else rules


def tool_line(tool, approved):
    description = " ".join((tool.description or "").split())
    if len(description) > DESCRIPTION_CHARS:
        description = description[:DESCRIPTION_CHARS - 3].rstrip() + "..."
    row = dict(name=tool.name, description=description, params=[p["name"] for p in tool.parameters or ()])
    if approved:
        row["approved"] = True
    return row


def build(creating, sources, tools, catalogue, limit=None):
    """Fit the pack within the limit. A cut list says how many were left out and where to page them."""
    limit = limit or LIMIT
    pack = dict(text=TEXT, creating=list(creating), sources=list(sources), tools=list(tools),
                guides=guide_rules(catalogue), examples=EXAMPLES)
    for key in CUT_ORDER:
        while len(compact(pack)) > limit and pack[key]:
            pack[key].pop()
            pack[f"{key}_more"] = pack.get(f"{key}_more", 0) + 1
            pack[f"{key}_page"] = PAGES[key]
    return pack


def read_guides(pack):
    """Guides whose rules the pack carries."""
    return [name for name in SHORT_GUIDES if name in pack["guides"]]
