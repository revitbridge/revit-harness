"""Deterministic projections of copied Revit facts and owner-supplied tables."""
import asyncio
from collections import defaultdict
from itertools import combinations, pairwise
import json
import math
import re

from revit_harness import ablation, row_table, source_reads
from revit_harness.errors import ApiError


XY = "x y"
ENDS = "start_x start_y end_x end_y"
IMPORT = "import_id or import_name (linked or imported CAD)"
WALL = dict(level_name={"value": "L1"}, **{k: k for k in ENDS.split()})
COLUMN = dict(x="x", y="y", level_name={"value": "L1"}, type_name={"value": "Column Type A"})
# Argument names also form the allowlist, independent of the example.
SOURCES = {
    "grid_intersections": ("grids", "Optional grids (names)", XY + " grid_a grid_b",
                           "create_column", {}, COLUMN),
    "grid_segments": ("grids", "Optional grids (names)", ENDS + " grid length",
                      "create_wall", {}, WALL),
    "grid_outline": ("", "None", "points min_x min_y max_x max_y", "create_floor_by_points", {},
                     dict(level_name={"value": "L1"}, type_name={"value": "150mm"}, points="points")),
    "levels": ("names pairs storeys", "Optional names and pairs (true for level, next_level, height). names filters "
               "before pairing. With pairs, storeys (instead of names) pairs each listed level with the project's "
               "next level. level_number is the last number in the name",
               "level elevation next_level height level_number", "create_level",
               dict(names=["L1"]),
               dict(name={"concat": ["level", "-copy"]}, elevation={"add": ["elevation", 1000]})),
    "lines": ("kind level style layer import_id import_name",
              f"kind (model, detail, room_separation or cad), optional layer or style and level. For cad, {IMPORT}",
              ENDS + " length layer", "create_wall", dict(kind="cad", import_name="plan.dwg", layer="WALL"), WALL),
    "cad_blocks": ("import_id import_name block", IMPORT + ", optional block. Rotation in degrees.",
                   XY + " rotation block layer", "create_column", dict(import_id=51, block="KZ"),
                   dict(COLUMN, rotation="rotation")),
    "regions": ("level phase without_room", "level (name), optional phase (last by default) and without_room "
                "(true by default, false includes occupied circuits). Interior points in mm.",
                XY + " area_m2 has_room side_count region", "create_room", dict(level="L1"),
                dict(x="x", y="y", level_name={"value": "L1"})),
    "room_edges": ("level on", "Optional level (else all, in level order) and on (wall). mid_x/y lie on the "
                   "boundary. wall_x/y lie on the location curve. offset_along_wall is in mm from its start.",
                   "level room_number room_name wall_id mid_x mid_y wall_x wall_y offset_along_wall "
                   "length exterior neighbour_number neighbour_name",
                   "create_door_on_wall", dict(level="L1", where={"neighbour_name": {"eq": "Room A"}}),
                   dict(type_name={"value": "D900"}, level_name={"value": "L1"}, x="wall_x", y="wall_y")),
    "elements": ("category parameters level", "category, parameters (names become fields), optional level",
                 "id type_name level " + XY + " " + ENDS, "create_column",
                 dict(category="OST_Columns", parameters=["Mark"]), dict(COLUMN, type_name="type_name",
                 level_name={"value": "L2"})),
    "table": ("text path", "text (Markdown or CSV) or path (CSV, TSV or JSON under --data-dir, absolute or relative to it)",
              "headers <header>_from <header>_to", "create_level", dict(text="Floor,Height\nL3,7200"),
              dict(name="Floor", elevation="Height")),
}


def catalogue(names, query, limit):
    selected = names or [name for name in SOURCES if (query or "").casefold() in name]
    rows, unknown = [], []
    for name in selected:
        if name not in SOURCES:
            unknown.append(name)
            continue
        _, arguments, fields, tool, args, mapping = SOURCES[name]
        if name == "grid_intersections" and not ablation.on("no-context"):
            arguments += ". L-plan columns on 1-3 and A-C omit corner 3/C with skip."
            args = dict(grids=["1", "2", "3", "A", "B", "C"], skip=[dict(grid_a="3", grid_b="C")])
        item = dict(name=name, kind="source", arguments=arguments, fields=fields.split())
        if names:
            item["example"] = dict(tool=tool, preview=True, rows_from=dict(source=name, **args, map=mapping))
        rows.append(item)
    return dict(tools=rows[:limit], matched=len(rows), total=len(SOURCES), unknown=unknown, picked_by="lexical",
                text="Use rows_from with source, its arguments and map. Preview before writing.")


TYPED_SHORT = "20+ rows: use rows_from source table."


def typed_notice(rows, tool, *, brief=False):
    # reply_budgets.write_reply drops a notice whose text was already sent, so the text names the tool.
    table = 'rows_from with source table: text (CSV), map, constants as {"value": ...}'
    if brief:
        return f"20+ {tool} rows: use {table}."
    fields = set().union(*(row.keys() for row in rows))
    scores = {name: len(fields.intersection(info[2].split())) for name, info in SOURCES.items() if name != "table"}
    best = max(scores, key=scores.get)
    choice = f" Or try {best} if it fits." if scores[best] else ""
    return f"20+ rows were typed. Use {table}.{choice}"


def validate(spec):
    if not isinstance(spec, dict) or not isinstance(spec.get("source"), str) or spec["source"] not in SOURCES:
        raise ValueError("Unknown rows_from source. See harness_tools with kind sources.")
    name = spec["source"]
    allowed = SOURCES[name][0].split()
    if extra := spec.keys() - {"source", *allowed}:
        raise ValueError(f"Unknown {name} argument {sorted(extra)[0]}.")
    for key, value in spec.items():
        if key in ("grids", "names", "parameters", "storeys"):
            if not isinstance(value, list) or not all(isinstance(k, str) and k.strip() for k in value):
                raise ValueError(f"Give a list of names for {key}.")
            if len(set(value)) != len(value):
                raise ValueError(f"Duplicate name in {key}.")
        elif key in ("pairs", "without_room"):
            if type(value) is not bool:
                raise ValueError(f"{name}.{key} must be a boolean.")
        elif key == "import_id":
            if type(value) is not int or not 0 < value < 2**63:
                raise ValueError("Give a positive import_id.")
        elif not isinstance(value, str) or key != "text" and not value.strip():
            raise ValueError(f"Give a string for {key}.")
    if "storeys" in spec and (not spec.get("pairs") or "names" in spec):
        raise ValueError("Use storeys with pairs: true and without names.")
    if name == "elements":
        if "category" not in spec or "parameters" not in spec:
            raise ValueError("elements requires category and parameters.")
        if duplicate := set(spec["parameters"]).intersection(SOURCES[name][2].split()):
            raise ValueError(f"Duplicate elements field {sorted(duplicate)[0]}.")
    if name == "regions" and "level" not in spec:
        raise ValueError("regions requires level.")
    if name == "room_edges" and spec.get("on", "wall") != "wall":
        raise ValueError("room_edges supports on: wall.")
    if name == "lines":
        if spec.get("kind") not in ("model", "detail", "room_separation", "cad"):
            raise ValueError("lines requires kind: model, detail, room_separation or cad.")
        if "layer" in spec and "style" in spec:
            raise ValueError("Give layer or style.")
    cad = name == "cad_blocks" or spec.get("kind") == "cad"
    if len(spec.keys() & {"import_id", "import_name"}) != int(cad):
        raise ValueError("Use exactly one import_id or import_name for CAD only.")
    return name


def mm(feet):
    return round(feet * 304.8, 1)


def level_number(name):
    """Task book 32 N3: the last whole number in a level's name (F2 -> 2, Level 10 -> 10), else None."""
    digits = re.findall(r"[0-9]+", name or "")
    return int(digits[-1]) if digits else None


class Outline(list):
    def as_text(self):
        """The pinned polygon tools take x,y pairs separated by semicolons."""
        return ";".join(f"{x},{y}" for x, y in self)


def ends(a, b):
    return dict(start_x=mm(a[0]), start_y=mm(a[1]), end_x=mm(b[0]), end_y=mm(b[1]))


def crossing(left, right):
    (x, y), (u, v) = left["a"][:2], right["a"][:2]
    dx, dy = left["b"][0]-x, left["b"][1]-y
    du, dv = right["b"][0]-u, right["b"][1]-v
    det = dx*dv - dy*du
    if det == 0:
        return
    t = ((u-x)*dv - (v-y)*du) / det
    s = ((u-x)*dy - (v-y)*dx) / det
    if 0 <= t <= 1 and 0 <= s <= 1:
        return x+t*dx, y+t*dy


def grid_rows(name, items):
    lines = sorted(items, key=lambda item: item["name"])
    if len(lines) > 5000:
        raise ValueError("Select at most 5000 straight grids.")
    points = defaultdict(dict)
    count = 0
    for left, right in combinations(lines, 2):
        if not (point := crossing(left, right)):
            continue
        a, b = left["name"], right["name"]
        x, y = map(mm, point)
        if name == "grid_intersections":
            yield dict(x=x, y=y, grid_a=a, grid_b=b)
        else:
            for grid in (a, b):
                points[grid][x, y] = point
            count += 1
            if count > 50000:
                raise ValueError("Too many grid intersections for a bounded read.")
    if name == "grid_segments":
        for line in lines:
            grid = line["name"]
            a, b = sorted([line["a"][:2], line["b"][:2]])
            dx, dy = b[0]-a[0], b[1]-a[1]
            # Order by distance along the original grid before rounding either coordinate.
            hits = sorted(points[grid].values(), key=lambda p: p[0]*dx + p[1]*dy)
            for a, b in pairwise(hits):
                yield dict(**ends(a, b), grid=grid, length=mm(math.dist(a, b)))
    if name == "grid_outline" and points:
        xs, ys = zip(*(point for hits in points.values() for point in hits))
        l, r, b, t = min(xs), max(xs), min(ys), max(ys)
        if l < r and b < t:
            yield dict(points=Outline([[l, b], [r, b], [r, t], [l, t]]), min_x=l, min_y=b, max_x=r, max_y=t)


def edges(items, skipped):
    # Opposite boundaries share a wall and a span along its axis. A shared wall
    # id alone says nothing about a room adjoining a different part of the wall.
    groups = defaultdict(list)
    for item in items:
        groups[item["phase"], item["level"], item["wall_id"]].append(item)
    for (_, _, wall), group in groups.items():
        for item in group:
            start, end = min(item["span"]), max(item["span"])
            other = {r["id"]: r for r in group if r["id"] != item["id"]
                     and min(r["span"]) < end and max(r["span"]) > start}
            if len(other) > 1:
                skipped["ambiguous_neighbour"] += 1
                continue
            neighbour = next(iter(other.values()), {})
            yield dict(level=item["level"], room_number=item["room_number"], room_name=item["room_name"], wall_id=wall,
                       mid_x=mm(item["point"][0]), mid_y=mm(item["point"][1]), length=mm(item["length"]),
                       wall_x=mm(item["wall_point"][0]), wall_y=mm(item["wall_point"][1]),
                       offset_along_wall=mm(item["offset_along_wall"]),
                       exterior=not other, neighbour_number=neighbour.get("room_number"),
                       neighbour_name=neighbour.get("room_name"))


def project(spec, raw, skipped):
    name = spec["source"]
    selected = spec.get("grids", spec.get("names"))
    layer = spec.get("layer", spec.get("style"))
    items = []
    for item in raw:
        if name == "lines" and "line_kind" in item and item["line_kind"] != spec["kind"]:
            continue
        if item.get("reason") == "unreadable_geometry":
            skipped["unreadable_geometry"] += 1
            continue
        if selected is not None and item["name"] not in selected:
            continue
        if "level" in spec and item.get("level") != spec["level"]:
            continue
        if layer is not None and item.get("layer") != layer:
            continue
        if reason := item.get("reason"):
            skipped[reason] += 1
            continue
        if "block" in spec and item["block"] != spec["block"]:
            continue
        if name == "regions":
            if spec.get("without_room", True) and item["has_room"]:
                continue
            if item["point"] is None:
                skipped["no_point"] += 1
                continue
        items.append(item)
    if name.startswith("grid_"):
        yield from grid_rows(name, items)
    elif name == "regions":
        # Sort from native coordinates to avoid a second rounding at half millimetres.
        items.sort(key=lambda r: (round(r["point"][1] * 304.8), round(r["point"][0] * 304.8)))
        for r in items:
            x, y = mm(r["point"][0]), mm(r["point"][1])
            # region names the circuit by its interior point, a key for lookups of room numbers and names.
            yield dict(x=x, y=y, area_m2=round(r["area"] * 0.3048**2, 2),
                       has_room=r["has_room"], side_count=r["side_count"], region=f"{x:g},{y:g}")
    elif name == "levels":
        items.sort(key=lambda r: (r["z"], r["name"]))
        if spec.get("pairs"):
            bases = set(spec["storeys"]) if "storeys" in spec else None
            if bases is not None:
                # A misspelled storey must not vanish without a word.
                if unknown := len(bases - {r["name"] for r in items}):
                    skipped["unknown_storey"] += unknown
                if items and items[-1]["name"] in bases:
                    skipped["no_next_level"] += 1
            for a, b in pairwise(items):
                if bases is not None and a["name"] not in bases:
                    continue
                yield dict(level=a["name"], next_level=b["name"], height=mm(b["z"]-a["z"]),
                           level_number=level_number(a["name"]))
        else:
            for r in items:
                yield dict(level=r["name"], elevation=mm(r["z"]), level_number=level_number(r["name"]))
    else:
        items.sort(key=lambda r: r["id"])
        if name == "room_edges":
            # Task book 32 N3: every level in level order (elevation, then name), then the existing order.
            items.sort(key=lambda r: (r.get("level_z") is None, r.get("level_z") or 0, r.get("level") or ""))
            yield from edges(items, skipped)
            return
        for r in items:
            if name == "lines":
                a, b = r["a"], r["b"]
                yield dict(**ends(a, b), length=mm(math.dist(a, b)), layer=r["layer"])
            elif name == "cad_blocks":
                yield dict(x=mm(r["point"][0]), y=mm(r["point"][1]), rotation=r["rotation"],
                           block=r["block"], layer=r["layer"])
            else:
                location = (dict(x=mm(r["point"][0]), y=mm(r["point"][1])) if "point" in r
                            else ends(r["a"], r["b"]))
                yield dict(id=r["id"], type_name=r["type_name"], level=r["level"], **location, **r["values"])


def collect(spec, items, skipped):
    rows = []
    try:
        for row in project(spec, items, skipped):
            rows.append(row)
            if len(rows) > 5000:
                raise ValueError(f"{spec['source']} exceeds 5000 rows.")
    except (KeyError, IndexError, TypeError) as exc:
        raise ApiError(503, "source_read_failed", f"Invalid {spec['source']} read: {exc}") from None
    return rows


def empty(spec, skipped):
    args = {k: v for k, v in spec.items() if k != "source"}
    return ApiError(422, "no_rows", f"No rows from {spec['source']} with {json.dumps(args, ensure_ascii=False)[:500]}.",
                    skipped=dict(skipped), rows=0)


async def read(spec, stamp, directories, skipped, cache=None):
    name = validate(spec)
    if name == "table":
        rows = await asyncio.to_thread(row_table.parse, spec, directories)
    else:
        key = "grids" if name.startswith("grid_") else name
        saved = cache.reuse(key, spec, stamp) if cache else None
        if saved is None:
            items = await source_reads.primitives(key, spec, stamp, skipped)
        else:
            items, omissions = saved
            skipped.update(omissions)
        rows = await asyncio.to_thread(collect, spec, items, skipped)
    if not rows:
        raise empty(spec, skipped)
    return rows
