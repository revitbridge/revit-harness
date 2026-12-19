"""Task book 30 L2: a refusal about one row field shows the accepted shape and one filled example."""
from copy import deepcopy
import hashlib
import json
import re

from revit_harness.typed_sources import LEVELS as BASE_NAMES, TOP as TOP_NAMES

LEVELS = {"source": "levels", "pairs": True}
WALLS = {"level_name": "level", "top_level_name": "next_level", "start_x": "start_x", "start_y": "start_y",
         "end_x": "end_x", "end_y": "end_y"}
FORMS = {
    "rows": ("rows: 1 to 500 objects keyed by the tool's row fields, each with an optional set: {parameter: value}.",
             {"tool": "create_wall", "rows": [{"level_name": "L1", "start_x": 0, "start_y": 0, "end_x": 6000,
                                               "end_y": 0, "set": {"Comments": "A"}}]}),
    "rows_from": ("rows_from: {source and its arguments, map, optional cross, join, where, set, skip, plus}.",
                  {"tool": "create_wall", "rows_from": {"source": "grid_segments", "cross": LEVELS, "map": WALLS}}),
    "map": ("map: {tool field: source field name, or {value: constant}, {add: [field, number]}, {mid: [field, field]}, "
            "{concat: [field, text, ...]} or {lookup: {key: field, table: {text: value}}}}.",
            {"tool": "create_wall", "rows_from": {"source": "grid_segments", "cross": LEVELS,
                                                  "map": {**WALLS, "type_name": {"value": "Generic - 200mm"}}}}),
    "where": ("where: {source field: {eq, in, not_in, gte, lte or contains: value}}.",
              {"tool": "create_wall", "rows_from": {"source": "grid_segments", "where": {"grid": {"in": ["A", "B"]}},
                                                    "cross": LEVELS, "map": WALLS}}),
    "set": ("set next to map: {parameter: source field or {value: constant}}. On typed rows: set: {parameter: value}.",
            {"tool": "create_wall", "rows_from": {"source": "grid_segments", "cross": LEVELS, "map": WALLS,
                                                  "set": {"Comments": {"value": "Grid wall"}}}}),
    "cross": ("cross: a second source, usually {source: levels, pairs: true} for level, next_level and height, "
              "or {each: {field: [values]}}.",
              {"tool": "create_wall", "rows_from": {"source": "grid_segments", "cross": LEVELS, "map": WALLS}}),
    "join": ("join: {source: {...}, on: {left_field: right_field}} with exactly one match per row.",
             {"tool": "create_room", "rows_from": {
                 "source": "regions", "level": "L1",
                 "join": {"source": {"source": "table", "text": "| region | room |\n|---|---|\n| 1000,2000 | Office |"},
                          "on": {"region": "region"}},
                 "map": {"x": "x", "y": "y", "level_name": {"value": "L1"}, "room_name": "room"}}}),
    "calls": ("calls: 1 to 50 objects {tool, params, derived, expect}. Put task and context at the top level.",
              {"calls": [{"tool": "create_level", "params": {"name": "L3", "elevation": 7200}}],
               "task": "Add level L3"}),
}
# Untagged refusals that still concern one field, by their fixed openings.
OPENINGS = [("rows", r"^(Row \d+\b|Give 1 to 500 rows|rows(\.\d+)?(\.\w+)?: )"),
            ("calls", r"^(Entry \d+\b|Entries take|calls(\.\d+)?(\.\w+)?: )"),
            ("rows_from", r"^(rows_from\b|Unknown rows_from source|Give exactly one of rows and rows_from)")]
ROW_KEYS = ("rows", "rows_from", "calls")
VALUE_ALIASES = ("const", "literal", "constant", "fixed")


def payload(exc):
    """The field a tagged rows_from refusal concerns and what would fix it."""
    from revit_harness.row_mapping import FieldError
    return dict(field=exc.field, **exc.details) if isinstance(exc, FieldError) else {}


def field_of(message):
    for name, pattern in OPENINGS:
        if re.search(pattern, message or ""):
            return name
    return None


def attach(result, supplied):
    """Give an invalid_args reply about one row, rows_from or calls field its expected shape and a filled example."""
    errors = result.get("errors") or [{}]
    error = errors[0]
    if not isinstance(supplied, dict) or not any(k in supplied for k in ROW_KEYS) or "expected" in error:
        return
    name = error.get("field") or field_of(error.get("message") or result.get("text", ""))
    if name not in FORMS or name in ROW_KEYS and name not in supplied:
        return
    expected, example = FORMS[name]
    error.update(field=name, expected=expected, example=deepcopy(example))
    result["errors"] = [error, *errors[1:]]


def normalize(args, normalized):
    """Accept common spellings of a constant in rows_from map and set. Returns a changed copy."""
    spec = args.get("rows_from")
    if not isinstance(spec, dict):
        return args
    changed = {}
    for section in ("map", "set"):
        forms = spec.get(section)
        if not isinstance(forms, dict):
            continue
        for key, form in forms.items():
            if isinstance(form, dict) and len(form) == 1 and (alias := next(iter(form))) in VALUE_ALIASES:
                changed.setdefault(section, dict(forms))[key] = {"value": form[alias]}
                normalized.append(f"rows_from.{section}.{key}: {alias} -> value")
    return {**args, "rows_from": {**spec, **changed}} if changed else args


# -- Task book 30 L4: the same table on one storey after another -----------------------------------

PER_STOREY = ('For the same rows on every storey, add cross: {"source": "levels", "pairs": true} and map '
              "level_name to level and top_level_name to next_level in this one call.")
PER_LEVEL_KEYS = 200


def level_role(field):
    key = field.replace("_", "").lower().removesuffix("mm").removesuffix("name")
    return "base" if key in BASE_NAMES else "top" if key in TOP_NAMES else None


def storey(args):
    """(key, source, base level) of a table written for one named storey, or None.
    The key is the call without its level values, so a second storey with the same rows matches it."""
    tool, spec, rows = args.get("tool"), args.get("rows_from"), args.get("rows")
    if not isinstance(tool, str):
        return None
    if isinstance(spec, dict) and isinstance(spec.get("source"), str):
        forms = spec.get("map")
        if "cross" in spec or spec["source"] == "levels" or not isinstance(forms, dict):
            return None
        base = {form.get("value") for field, form in forms.items()
                if level_role(field) == "base" and isinstance(form, dict) and set(form) == {"value"}}
        rest = {**spec, "map": {k: v for k, v in forms.items() if not level_role(k)}}
        source = spec["source"]
    elif isinstance(rows, list) and rows and all(isinstance(row, dict) for row in rows):
        base = {row.get(field) for row in rows for field in row if level_role(field) == "base"}
        rest = [{k: v for k, v in row.items() if not level_role(k)} for row in rows]
        source = "rows"
    else:
        return None
    if len(base) != 1 or not isinstance(level := next(iter(base)), str):
        return None
    digest = hashlib.sha256(json.dumps([tool, rest], sort_keys=True, default=str).encode()).hexdigest()
    return (tool, source, digest), source, level


def per_level_advice(seen, advised, args):
    """Advice once per tool and source when a second storey repeats the same table. Never a refusal."""
    found = storey(args)
    if not found:
        return None
    key, source, level = found
    if key not in seen and len(seen) >= PER_LEVEL_KEYS:
        return None
    levels = seen.setdefault(key, set())
    levels.add(level)
    if len(levels) < 2 or key[:2] in advised:
        return None
    advised.add(key[:2])
    return (f"This is a second storey of the same {key[0]} table over {source}. One call with cross over "
            "levels covers every storey. " + PER_STOREY)
