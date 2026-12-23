"""The closed rows_from grammar. Never interpolate a source value into a query."""
import asyncio
from collections import ChainMap, Counter, defaultdict
import json
import math

from revit_harness import lean_spec, row_sources, row_table
from revit_harness.errors import FieldError


OPERATIONS = {"map", "cross", "join", "where", "set", "skip", "plus"}
FIELDS_SHOWN = 40


class UnknownField(ValueError):
    pass


def tagged(field, function, *args, **details):
    """Run one step and name the field its refusal concerns."""
    try:
        return function(*args)
    except FieldError:
        raise
    except ValueError as exc:
        raise FieldError(str(exc), field, **details) from None


def fields(rows):
    return set().union(*(row.keys() for row in rows))


def field(row, key):
    if not isinstance(key, str) or key not in row:
        raise ValueError(f"Unknown source field {key}.")
    return row[key]


def number(row, key):
    value = row_table.numeric(field(row, key))
    if type(value) not in (float, int) or not math.isfinite(value):
        raise ValueError(f"Expected a number in {key}.")
    return value


def operation(form, names):
    """Validate even if every row is later filtered out. Only fixed functions can be selected."""
    def reference(key):
        if not isinstance(key, str) or key not in names:
            raise UnknownField(f"Unknown source field {key}.")
        return key

    if isinstance(form, str):
        reference(form)
        return lambda row: field(row, form)
    if not isinstance(form, dict) or len(form) != 1:
        raise ValueError(f"Invalid field mapping {form}.")
    op, args = next(iter(form.items()))
    if op == "value":
        return lambda row: args
    if op == "lookup" and isinstance(args, dict) and set(args) == {"key", "table"} and isinstance(args["table"], dict):
        key = reference(args["key"])

        def lookup(row):
            raw = field(row, key)
            label = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
            if label not in args["table"]:
                raise ValueError(f"No lookup match for {key}={label}.")
            return args["table"][label]
        return lookup
    if op == "concat" and isinstance(args, list) and args and all(isinstance(v, str) for v in args):
        # Bare identifiers denote fields. Punctuation (e.g. "-") is literal.
        parts = [(v, v in names or v.isidentifier()) for v in args]
        for v, is_field in parts:
            if is_field:
                reference(v)
        return lambda row: "".join(str(field(row, v)) if is_field else v for v, is_field in parts)
    if isinstance(args, list) and len(args) == 2:
        a, b = args
        if op == "mid":
            reference(a)
            reference(b)
            return lambda row: (number(row, a) + number(row, b)) / 2
        if op == "add" and type(b) in (int, float) and math.isfinite(b):
            reference(a)
            return lambda row: number(row, a) + b
    if op in ("material", "type", "level") and isinstance(args, str):
        # A named reference is a constant here. On typed rows it stands alone.
        raise ValueError(f"Invalid mapping operation {op}. Send {json.dumps({'value': form}, ensure_ascii=False)}.")
    raise ValueError(f"Invalid mapping operation {op}.")


def operations(forms, names, section="map"):
    result = {}
    for key, form in forms.items():
        try:
            result[key] = operation(form, names)
        except ValueError as exc:
            details = {}
            if isinstance(exc, UnknownField):
                details["fields"] = sorted(names)[:FIELDS_SHOWN]
                if isinstance(form, str):
                    # A bare word that is no source field was most likely meant as a constant.
                    details["did_you_mean"] = {key: {"value": form}}
            raise FieldError(f"{section}.{key}: {exc}", section, **details) from None
    return result


def mapped(row, functions):
    result = {}
    for key, function in functions.items():
        try:
            item = function(row)
            result[key] = item.as_text() if isinstance(item, row_sources.Outline) else item
        except ValueError as exc:
            raise ValueError(f"{key}: {exc}") from None
    return result


def matches(row, where):
    holds = True
    for key, tests in where.items():
        item = field(row, key)
        if not isinstance(tests, dict) or not tests:
            raise ValueError(f"Give where operators for {key}.")
        for op, target in tests.items():
            if op == "eq":
                holds &= item is not None and lean_spec.same_json(item, target)
            elif op in ("in", "not_in") and isinstance(target, list):
                found = item is not None and any(lean_spec.same_json(item, v) for v in target)
                holds &= (op == "in") == found
            elif op in ("gte", "lte") and type(target) in (int, float):
                value = number(row, key) if item is not None else None
                holds &= value is not None and (value >= target if op == "gte" else value <= target)
            elif op == "contains" and isinstance(target, str) and (item is None or isinstance(item, str)):
                holds &= item is not None and target in item
            else:
                raise ValueError(f"Invalid where condition {op} on {key}.")
    return holds


def join_key(row, keys):
    parts = []
    for k in keys:
        v = field(row, k)
        if isinstance(v, (list, dict)):
            raise ValueError(f"join field {k} must be scalar.")
        parts.append((isinstance(v, bool), v))
    return tuple(parts)


class CountSource:
    """Keep source values for the surviving rows separate from the bound tool arguments."""
    def __init__(self):
        self.names = set()
        self.rows = []


def combine(data, left, right, lookup, skipped, counts=None):
    source = {k: v for k, v in data.items() if k not in OPERATIONS}
    mapping, settings, where = (data.get(k, {}) for k in ("map", "set", "where"))
    for key, value in (("map", mapping), ("set", settings), ("where", where)):
        if "map" not in data or not isinstance(value, dict):
            raise FieldError("Specify map and use objects for set and where.", "map" if "map" not in data else key)
    if "set" in mapping:
        raise FieldError("Give set next to map.", "set")
    skip, plus = data.get("skip", []), data.get("plus", [])
    for key, items in (("skip", skip), ("plus", plus)):
        if not isinstance(items, list) or len(items) > 5000 or not all(isinstance(r, dict) for r in items):
            raise FieldError(f"{key} needs at most 5000 objects.", "rows_from")
    if len(left)*len(right) > 5000:
        raise FieldError("rows_from exceeds 5000 rows.", "cross" if len(right) > 1 else "rows_from")
    names, extra = fields(left), fields(right)
    if conflict := names & extra:
        raise FieldError(f"Duplicate cross field {sorted(conflict)[0]}.", "cross")
    names.update(extra)
    on = data.get("join", {}).get("on", {})
    index = defaultdict(list)
    if on:
        if conflict := (fields(lookup) & names) - {k for k, v in on.items() if k == v}:
            raise FieldError(f"Duplicate join field {sorted(conflict)[0]}.", "join")
        names.update(fields(lookup))
        for item in lookup:
            index[tagged("join", join_key, item, on.values())].append(item)
    for match in skip:
        if unknown := match.keys() - names - mapping.keys():
            raise FieldError(f"Unknown skip field {sorted(unknown)[0]}.", "rows_from", fields=sorted(names)[:FIELDS_SHOWN])
    mapping, settings = operations(mapping, names), operations(settings, names, "set")
    if unknown := where.keys() - names:
        raise FieldError(f"Unknown where field {sorted(unknown)[0]}.", "where", fields=sorted(names)[:FIELDS_SHOWN])
    result = []
    for a in left:
        for b in right:
            row = a | b
            if on:
                hits = index.get(tagged("join", join_key, row, on), ())
                if len(hits) != 1:
                    skipped["join_many" if hits else "join_none"] += 1
                    continue
                row.update(hits[0])
            if not tagged("where", matches, row, where):
                skipped["where"] += 1
                continue
            tool = tagged("map", mapped, row, mapping)
            if settings:
                tool["set"] = tagged("set", mapped, row, settings)
            if skip:
                candidate = row | tool
                if any(all(lean_spec.same_json(field(candidate, k), v) or
                           isinstance(candidate[k], row_table.Cell) and type(v) in (int, float)
                           and row_table.numeric(candidate[k]) == v for k, v in match.items()) for match in skip):
                    skipped["skip"] += 1
                    continue
            result.append(tool)
            if counts is not None:
                # Share the original columns across the cross product and the preview ticket.
                counts.rows.append(ChainMap(hits[0], a, b) if on else ChainMap(a, b))
    if len(result) + len(plus) > 5000:
        raise FieldError("rows_from exceeds 5000 rows.", "rows_from")
    if not result and not plus:
        raise row_sources.empty(source, skipped)
    if counts is not None:
        counts.names = names
        counts.rows.extend({} for _ in plus)
    return result + plus


async def generate(data, stamp, roots, cache=None, counts=None):
    from revit_harness.element_rows import expand
    if not isinstance(data, dict):
        raise FieldError("rows_from must be an object.", "rows_from")
    skipped = Counter()
    if "source" not in data:
        rows = await asyncio.to_thread(expand, data)
        n = len(rows) - len(data.get("plus", []))
        size = math.prod(map(len, data.get("each", {}).values())) * (len(data.get("pairs", {}).get("along", [0, 1])) - 1)
        if n < size:
            skipped["skip"] = size - n
        return rows, dict(skipped)
    source = {k: v for k, v in data.items() if k not in OPERATIONS}
    left = await read(source, stamp, roots, skipped, cache, "rows_from")
    right, lookup = [{}], []
    if "cross" in data:
        cross = data["cross"]
        if isinstance(cross, dict) and "source" not in cross and cross.keys() & {"each", "pairs"}:
            right = await asyncio.to_thread(tagged, "cross", expand, cross)
        else:
            right = await read(cross, stamp, roots, skipped, cache, "cross")
    if "join" in data:
        join = data["join"]
        if (not isinstance(join, dict) or set(join) != {"source", "on"} or not isinstance(join["on"], dict)
                or not join["on"] or not all(isinstance(v, str) for v in join["on"].values())):
            raise FieldError("join requires a source and on: {left_field: right_field}.", "join")
        lookup = await read(join["source"], stamp, roots, skipped, cache, "join")
    rows = await asyncio.to_thread(combine, data, left, right, lookup, skipped, counts)
    return rows, dict(skipped)


async def read(spec, stamp, roots, skipped, cache, field):
    try:
        return await row_sources.read(spec, stamp, roots, skipped, cache)
    except FieldError:
        raise
    except ValueError as exc:
        raise FieldError(str(exc), field) from None


def summary(rows, keys, skipped, source):
    by = {}
    tools = fields(rows) if keys else set()
    for key in keys:
        if key not in tools and key not in source.names:
            raise ValueError(f"Unknown count_by field {key}. Source fields: {sorted(source.names)}. "
                             f"Tool fields: {sorted(tools)}.")
        counts = Counter()
        group_rows = rows if key in tools else source.rows
        for row in group_rows:
            item = row.get(key)
            label = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False, sort_keys=True)
            counts[label] += 1
        by[key] = dict(counts)
    return dict(rows=len(rows), first=rows[:2], last=rows[-2:], by=by, skipped=skipped)
