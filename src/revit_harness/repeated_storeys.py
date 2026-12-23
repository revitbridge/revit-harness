"""Task book 32 N3: typed rows that repeat on several storeys are sent once, as a table crossed with levels.

A fixed function, no model. Group the typed rows by their level fields. Two or more groups that are equal
after removing the level fields (same count, same values in any order, numbers within 1 mm) give one
`table` source in CSV text, `cross` with the `levels` source naming those levels and a `map`.

A field that differs between the groups only through its level is equal when exactly one of two patterns
reproduces it in every row:
- concat: text that is the same rest after or before the level's name or its `level_number` (the last number
  in the name): marks F2-01 / F3-01, room numbers "201" / "301" (text, as Revit keeps them);
- add: a number equal to the level's `level_number` plus one constant.
No other pattern is tried."""
from collections import Counter
import csv
from io import StringIO
from itertools import pairwise
import json
import math

from revit_harness import row_mapping, row_table
from revit_harness.lean_spec import same_json
from revit_harness.row_sources import level_number

LEVELS = {"level", "base", "baselevel", "bottomlevel", "fromlevel", "startlevel", "level1"}
TOP = {"top", "toplevel", "nextlevel", "tolevel", "endlevel", "level2"}
SCALARS = (str, int, float, bool)
CROSS = {"level", "elevation", "next_level", "height", "level_number"}  # the levels source's own fields
SET = "set."


def level_fields(rows):
    """The typed rows' base and top level fields, by the names the typed matcher recognises."""
    fields = {}
    for key in rows[0]:
        role = key.replace("_", "").lower().removesuffix("name")
        if role in LEVELS | TOP and all(isinstance(row.get(key), str) for row in rows):
            fields[key] = "level" if role in LEVELS else "next_level"
    return fields


def text(value):
    """Only text takes the concat pattern: a concat gives text, which a number field refuses."""
    return value if isinstance(value, str) else None


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def pattern(field, groups, bases):
    """The one pattern that reproduces this field from each group's level, else None."""
    for token in ("level", "level_number"):
        tokens = [base if token == "level" else level_number(base) for base in bases]
        if any(t is None for t in tokens) or len(set(tokens)) < 2:
            continue
        tokens = [str(t) for t in tokens]
        for position in ("start", "end"):
            ok = True
            for rows, t in zip(groups, tokens):
                for row in rows:
                    value = text(row.get(field))
                    if value is None or not (value.startswith(t) if position == "start" else value.endswith(t)):
                        ok = False
                        break
                if not ok:
                    break
            if ok:
                return "concat", token, position
    numbers = [level_number(base) for base in bases]
    if all(n is not None for n in numbers) and len(set(numbers)) > 1:
        constants = {row.get(field) - n if number(row.get(field)) else None for rows, n in zip(groups, numbers)
                     for row in rows}
        if len(constants) == 1 and None not in constants:
            return "add", constants.pop()
    return None


def residual(row, fields, patterns, base):
    """The row without its level fields, a concat field reduced to its rest and an add field removed."""
    out = {}
    for key, value in row.items():
        if key in fields or key in patterns and patterns[key][0] == "add":
            continue
        if key in patterns:
            _, token, position = patterns[key]
            t = base if token == "level" else str(level_number(base))
            value = text(value)
            value = value[len(t):] if position == "start" else value[:len(value) - len(t)]
        out[key] = value
    return out


def canonical(row):
    return tuple((k, round(v) if number(v) and not isinstance(v, bool) else json.dumps(v, sort_keys=True))
                 for k, v in sorted(row.items()))


def same_rows(a, b):
    """Same count and values in any order, numbers within 1 mm."""
    if len(a) != len(b):
        return False
    for x, y in zip(sorted(a, key=canonical), sorted(b, key=canonical)):
        if x.keys() != y.keys():
            return False
        for key, value in x.items():
            other = y[key]
            if number(value) and number(other) and not isinstance(value, bool) and not isinstance(other, bool):
                if abs(value - other) > 1:
                    return False
            elif not same_json(value, other):
                return False
    return True


def cell(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    return value if isinstance(value, str) else json.dumps(value)


def csv_text(rows, columns):
    """columns: {row field: table header}."""
    buffer = StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(list(columns.values()))
    for row in rows:
        writer.writerow([cell(row[c]) for c in columns])
    return buffer.getvalue().rstrip("\n")


def matches(generated, typed):
    """The replay gives exactly the typed rows. Only a table cell, which binding turns into a number or a
    boolean, may stand for a typed number or boolean (numbers within 1 mm); computed text never does."""
    def close(a, b):
        if same_json(a, b) and not (isinstance(a, row_table.Cell) and not isinstance(b, str)):
            return True
        if not isinstance(a, row_table.Cell):
            return isinstance(b, str) and a == b or number(a) and number(b) and not isinstance(a, bool) \
                and not isinstance(b, bool) and abs(a - b) <= 1
        if isinstance(b, bool):
            return str(a).strip().casefold() in (("true", "1", "yes") if b else ("false", "0", "no"))
        if isinstance(b, str):
            return str(a) == b
        value = row_table.numeric(a)
        return number(value) and number(b) and abs(value - b) <= 1

    left = list(generated)
    for row in typed:
        for i, candidate in enumerate(left):
            if candidate.keys() == row.keys() and all(close(candidate[k], row[k]) for k in row):
                del left[i]
                break
        else:
            return False
    return not left


def flat(row):
    """A row's set values as fields named set.<parameter>, so a mark can come from a table column."""
    out = {k: v for k, v in row.items() if k != "set"}
    for name, value in (row.get("set") or {}).items():
        out[SET + name] = value
    return out


def propose(rows, levels):
    """rows_from and the count when two or more storeys repeat the same rows, else None.

    levels: the levels source rows (level, elevation, level_number) in level order."""
    if any("set" in row and not isinstance(row["set"], dict) for row in rows):
        return None
    flats = [flat(row) for row in rows]
    fields = level_fields(flats)
    bases = [k for k, role in fields.items() if role == "level"]
    tops = [k for k, role in fields.items() if role == "next_level"]
    if not bases or len({tuple(sorted(row)) for row in flats}) != 1:
        return None
    # A set value every row shares is one constant. Every other value must fit a table cell.
    constants = {k: flats[0][k] for k in flats[0] if k.startswith(SET) and all(same_json(r[k], flats[0][k])
                                                                               for r in flats)}
    flats = [{k: v for k, v in row.items() if k not in constants} for row in flats]
    if any(not isinstance(v, SCALARS) for row in flats for v in row.values()):
        return None
    index = {key: n for n, key in enumerate(fields)}

    def level_key(row):
        return tuple(row[k] for k in fields)

    keyed = {}
    for row in flats:
        keyed.setdefault(level_key(row), []).append(row)
    if len(keyed) < 2:
        return None
    keys = list(keyed)
    order = {item["level"]: n for n, item in enumerate(levels)}
    base_of = {key: key[index[bases[0]]] for key in keys}
    if any(key[index[b]] != base_of[key] for key in keys for b in bases):
        return None  # two base fields that disagree
    others_fields = [k for k in flats[0] if k not in fields]

    def patterns_of(groups, names):
        return {field: found for field in others_fields if (found := pattern(field, groups, names)) is not None}

    def equal(groups, names, patterns):
        first = [residual(r, fields, patterns, names[0]) for r in groups[0]]
        return all(same_rows(first, [residual(r, fields, patterns, n) for r in g])
                   for g, n in zip(groups[1:], names[1:]))

    # The largest family of equal groups, the first in level order on a tie.
    best = []
    for key in sorted(keys, key=lambda k: order.get(base_of[k], len(order))):
        family = [key]
        for other in keys:
            pair, names = [keyed[key], keyed[other]], [base_of[key], base_of[other]]
            if other not in family and equal(pair, names, patterns_of(pair, names)):
                family.append(other)
        if len(family) > len(best):
            best = family
    if len(best) < 2:
        return None
    names = [base_of[key] for key in best]
    groups = [keyed[key] for key in best]
    patterns = patterns_of(groups, names)
    if any(name not in order for name in names) or not equal(groups, names, patterns):
        return None
    first = [residual(r, fields, patterns, names[0]) for r in groups[0]]
    # A table header never repeats a levels field: height becomes row_height.
    columns = {k: "row_" + k if k in CROSS else k for k in first[0]}
    if not columns:
        return None
    # Keep one column for the row count even when every value is constant.
    forms = dict(columns)
    for key in forms:
        if len(columns) > 1 and key not in patterns and all(same_json(row[key], first[0][key]) for row in first):
            forms[key] = {"value": first[0][key]}
            del columns[key]
    for field, found in patterns.items():
        if found[0] == "add":
            forms[field] = {"add": ["level_number", found[1]]}
        else:
            _, token, position = found
            forms[field] = {"concat": [token, columns[field]] if position == "start" else [columns[field], token]}
    mapping = {k: v for k, v in forms.items() if not k.startswith(SET)}
    settings = {k[len(SET):]: v for k, v in forms.items() if k.startswith(SET)}
    settings.update({k[len(SET):]: {"value": v} for k, v in constants.items()})
    for key in bases:
        mapping[key] = "level"
    selected = sorted(names, key=order.get)
    cross = {"source": "levels", "names": selected}
    if tops:
        top_of = {base_of[key]: key[index[tops[0]]] for key in best}
        if any(key[index[t]] != top_of[base_of[key]] for key in best for t in tops):
            return None
        tops_used = set(top_of.values())
        above = {a["level"]: b["level"] for a, b in pairwise(levels)}
        if all(above.get(base) == top for base, top in top_of.items()):
            cross = {"source": "levels", "storeys": selected, "pairs": True}
            for key in tops:
                mapping[key] = "next_level"
        elif len(tops_used) == 1:
            for key in tops:
                mapping[key] = {"value": next(iter(tops_used))}
        else:
            for key in tops:
                mapping[key] = {"lookup": {"key": "level", "table": dict(top_of)}}
    query = {"source": "table", "text": csv_text(first, columns), "cross": cross, "map": mapping}
    if settings:
        query["set"] = settings
    family = [i for i, row in enumerate(flats) if level_key(row) in best]
    others = [row for i, row in enumerate(rows) if i not in set(family)]
    if others:
        query["plus"] = others
    # Replay the actual grammar on the table and the named levels.
    if cross.get("pairs"):
        right = [dict(level=a["level"], next_level=b["level"], height=b["elevation"] - a["elevation"],
                      level_number=a.get("level_number")) for a, b in pairwise(levels) if a["level"] in selected]
    else:
        right = [item for item in levels if item["level"] in selected]
    try:
        table = row_table.parse({"text": query["text"]}, [])
        generated = row_mapping.combine({k: v for k, v in query.items() if k != "plus"}, table, right, [], Counter())
    except (ValueError, KeyError, TypeError):
        return None
    if not matches([flat(row) for row in generated], [flat(rows[i]) for i in family]):
        return None
    return query, len(generated) + len(others)
