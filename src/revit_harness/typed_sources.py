"""Suggest a replayable source, never infer permission to execute a replacement."""
import asyncio
from collections import Counter, OrderedDict, defaultdict
from contextvars import ContextVar
import json
import math

from revit_harness import repeated_storeys, row_mapping, row_sources, source_reads
from revit_harness.lean_spec import same_json
from revit_harness.ports import current
from revit_harness.read_client import leave_running, within


POINT = ("x", "y")
ENDS = ("start_x", "start_y", "end_x", "end_y")
LEVELS = {"level", "base", "baselevel", "bottomlevel", "fromlevel", "startlevel", "level1"}
TOP = {"top", "toplevel", "nextlevel", "tolevel", "endlevel", "level2"}
# Task book 29: a proposal longer than this share of the typed rows' characters saves the caller nothing.
SHORTER = 0.6


def shape(rows):
    keys = {key.replace("_", "").lower().removesuffix("mm"): key for key in rows[0]}
    for fields, names in ((ENDS, ("startx", "starty", "endx", "endy")),
                          (ENDS, ("x1", "y1", "x2", "y2")), (ENDS, ("x0", "y0", "x1", "y1")),
                          (POINT, POINT), (POINT, ("midx", "midy")), (("elevation",), ("elevation",))):
        if all(k in keys for k in names):
            coords = dict(zip((keys[k] for k in names), fields))
            break
    else:
        return
    if not all(type(row.get(k)) in (int, float) and math.isfinite(row[k]) for k in coords for row in rows):
        return
    levels = {}
    for key, original in keys.items():
        role = key.removesuffix("name")
        if role in LEVELS | TOP and all(isinstance(r.get(original), str) for r in rows):
            levels[original] = "level" if role in LEVELS else "next_level"
    return coords, levels


def assign(rows, source, coords, levels):
    """Maximum bipartite matching. An earlier ambiguous hit may move to free a later unique hit."""
    buckets = defaultdict(list)
    axis = next(iter(coords))

    def key(row, names, x):
        return tuple(row[k] for k in names) + (math.floor(x),)

    for j, item in enumerate(source):
        buckets[key(item, levels.values(), item[coords[axis]])].append(j)
    choices, taken = [], {}
    for row in rows:
        candidates = (j for d in (0, -1, 1) for j in buckets.get(key(row, levels, row[axis]+d), ()))
        choices.append([j for j in candidates if all(abs(row[k]-source[j][f]) <= 1 for k, f in coords.items())])

    def place(i, seen):
        for j in choices[i]:
            if j in seen:
                continue
            seen.add(j)
            if j not in taken or place(taken[j], seen):
                taken[j] = i
                return True
        return False

    for i in range(len(rows)):
        place(i, set())
    return taken


def shorter(result, rows):
    """Proceed with the typed rows unless the proposed call has at most 60% of their characters."""
    size = len(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return size <= SHORTER * len(json.dumps(rows, ensure_ascii=False, separators=(",", ":")))


def label(value):
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def expression(source, matches, values):
    """Use a constant, an existing field or a single-field lookup. Never discard a varying value."""
    first = values[0]
    if all(same_json(v, first) for v in values):
        return {"value": first}
    for field in source[0]:
        if all(same_json(source[j][field], values[i]) for j, i in matches.items()):
            return field
    for field in source[0]:
        table = {}
        for j, i in matches.items():
            if not same_json(table.setdefault(label(source[j][field]), values[i]), values[i]):
                break
        else:
            # Mapping precedes skip. Excluded source rows still need a defined lookup.
            for item in source:
                table.setdefault(label(item[field]), first)
            return {"lookup": {"key": field, "table": table}}


def exclusions(source, taken, fields):
    """Use simple filters first. Skip the remaining holes in the product individually."""
    omitted = set(range(len(source))) - taken.keys()
    result = {}
    for field in fields:
        if not omitted:
            break
        keep = dict.fromkeys(source[j][field] for j in sorted(taken))
        outside = {j for j in omitted if source[j][field] not in keep}
        if len(outside) > len(keep):
            result.setdefault("where", {})[field] = {"in": list(keep)}
            omitted -= outside
    if omitted:
        if not fields:
            return None
        result["skip"] = [{k: source[j][k] for k in fields} for j in sorted(omitted)]
    return result


def proposal(rows, spec, left, right, coords, levels, integers, taken=None, place=None, prefer=()):
    """With taken, the caller matched rows to source rows another way, and place gives the mapping that
    replaces the typed coordinates (which then come from the source, not the typed rows)."""
    fixed = taken is not None
    if not left or not right or not (fixed or len(rows)*.9 <= len(left)*len(right)) or len(left)*len(right) > 5000:
        return
    source = [a | b for a in left for b in right]
    taken = dict(taken) if fixed else assign(rows, source, coords, levels)
    if len(taken)*10 < len(rows)*9:
        return
    mapping = (dict(place) if fixed else dict(coords)) | levels
    # Map nearby millimetres to the caller's integer coordinates explicitly.
    # Leave normal rows_from numeric validation strict.
    for key, field in coords.items():
        if not fixed and key in integers and any(source[j][field] != rows[i][key] for j, i in taken.items()):
            table = {label(item[field]): round(item[field]) for item in source}
            table.update((label(source[j][field]), rows[i][key]) for j, i in taken.items())
            mapping[key] = {"lookup": {"key": field, "table": table}}
    query = dict(spec, map=mapping)
    template = rows[next(iter(taken.values()))]
    residual = []

    def put(target, name, values):
        if form := expression(source, taken, values):
            target[name] = form
        else:
            residual.append((target, name, values))

    for k in template:
        if k in mapping or fixed and k in coords:
            continue
        if k == "set":
            for name, default in template[k].items():
                put(query.setdefault("set", {}), name, [r.get(k, {}).get(name, default) for r in rows])
        else:
            put(mapping, k, [r.get(k, template[k]) for r in rows])
    if residual:
        # Select a whole observed combination. Independent modes could describe no row at all.
        labels = {i: json.dumps([values[i] for _, _, values in residual], sort_keys=True) for i in taken.values()}
        frequency = Counter(labels.values())
        sample = max(labels, key=lambda i: frequency[labels[i]])
        for target, name, values in residual:
            target[name] = {"value": values[sample]}
    generated = row_mapping.combine(query, left, right, [], Counter())
    if len(generated) != len(source):
        return
    for j, i in list(taken.items()):
        given = {k: v for k, v in generated[j].items() if not fixed or k not in mapping or k in rows[i]}
        if not same_json(given | {k: rows[i][k] for k in coords if fixed or k not in integers}, rows[i]):
            del taken[j]
    if not taken:
        return
    fields = [*coords.values(), *levels.values()] if not fixed else []
    excluded = exclusions(source, taken, [*prefer, *(f for f in fields if f not in prefer)])
    if excluded is None:
        return
    query.update(excluded)
    matched = set(taken.values())
    plus = [row for i, row in enumerate(rows) if i not in matched]
    if plus:
        query["plus"] = plus
    # Exercise the actual grammar, including duplicate skip keys and optional row fields.
    replay = row_mapping.combine(query, left, right, [], Counter())
    if same_json(replay, [generated[j] for j in sorted(taken)] + plus):
        return query


def nearest_regions(rows, regions, coords):
    """Regions carry an interior point and no outline. A typed room point matches the region whose interior
    point is nearest, when no other typed point has that region as its nearest and the distance is within
    the side of a square of the region's area."""
    kx, ky = (k for k, f in coords.items() if f == "x"), (k for k, f in coords.items() if f == "y")
    kx, ky = next(kx, None), next(ky, None)
    if not regions or kx is None or ky is None:
        return {}
    best = [min((math.dist((row[kx], row[ky]), (r["x"], r["y"])), j) for j, r in enumerate(regions)) for row in rows]
    hits = Counter(j for _, j in best)
    return {j: i for i, (d, j) in enumerate(best)
            if hits[j] == 1 and d <= math.sqrt(max(regions[j].get("area_m2") or 0, 0)) * 1000}


def wall_axes(edges):
    """Per wall, the unit direction along it and whether that direction is the one in which
    offset_along_wall grows (known from two edges at different offsets)."""
    groups = defaultdict(list)
    for edge in edges:
        groups[edge["wall_id"]].append(edge)
    axes = {}
    for wall, group in groups.items():
        points = {}
        for edge in group:
            points.setdefault(edge["offset_along_wall"], (edge["wall_x"], edge["wall_y"]))
        if len(points) > 1:
            (o1, p1), (o2, p2) = min(points.items()), max(points.items())
            dx, dy = (p2[0] - p1[0]) / (o2 - o1), (p2[1] - p1[1]) / (o2 - o1)
            if abs(math.hypot(dx, dy) - 1) < .01:  # a straight wall
                axes[wall] = (dx, dy), True
            continue
        edge = group[0]
        nx, ny = edge["mid_x"] - edge["wall_x"], edge["mid_y"] - edge["wall_y"]
        size = math.hypot(nx, ny)
        if size > .5:
            axes[wall] = (-ny / size, nx / size), False
    return axes


def on_edges(rows, edges, coords):
    """For each typed point, the edges whose wall it lies on within the edge's extent, with the signed
    distance from the edge's midpoint along the wall and whether that sign is known."""
    kx, ky = next((k for k, f in coords.items() if f == "x"), None), next((k for k, f in coords.items() if f == "y"), None)
    axes = wall_axes(edges)
    found = []
    for row in rows:
        hits = []
        for k, edge in enumerate(edges):
            if edge["wall_id"] not in axes or kx is None:
                continue
            (dx, dy), signed = axes[edge["wall_id"]]
            px, py = row[kx] - edge["wall_x"], row[ky] - edge["wall_y"]
            along, across = px * dx + py * dy, abs(px * dy - py * dx)
            half = math.hypot(edge["mid_x"] - edge["wall_x"], edge["mid_y"] - edge["wall_y"])
            if across <= half + 1 and abs(along) <= edge["length"] / 2 + 1:
                hits.append((k, along, signed))
        found.append(hits)
    return found


def edge_choice(rows, edges, found):
    """One where condition on neighbour_name, room_number or exterior (or none) that keeps exactly one
    edge per matched row and no other edge."""
    conditions = [None]
    for field in ("neighbour_name", "room_number"):
        values = dict.fromkeys(edges[k][field] for hits in found for k, _, _ in hits if edges[k][field] is not None)
        conditions += [(field, value) for value in values]
    conditions += [("exterior", True), ("exterior", False)]
    for condition in conditions:
        keep = {k for k, edge in enumerate(edges) if condition is None or edge[condition[0]] == condition[1]}
        chosen = {}
        for i, hits in enumerate(found):
            inside = [hit for hit in hits if hit[0] in keep]
            if len(inside) > 1 or inside and inside[0][0] in chosen:
                break
            if inside:
                chosen[inside[0][0]] = (i, inside[0][1], inside[0][2])
        else:
            if chosen and set(chosen) == keep:
                return condition, chosen


def whole_spans(rows, crossings, coords):
    """Walls whose two ends are crossings on one grid: that grid and the two end grids. None otherwise."""
    names = {f: k for k, f in coords.items()}
    walls, ends = set(), set()
    for row in rows:
        pairs = []
        for end in ("start", "end"):
            x, y = row[names[end + "_x"]], row[names[end + "_y"]]
            hit = [c for c in crossings if abs(c["x"] - x) <= 1 and abs(c["y"] - y) <= 1]
            if len(hit) != 1:
                return None
            pairs.append({hit[0]["grid_a"], hit[0]["grid_b"]})
        common = pairs[0] & pairs[1]
        if len(common) != 1:
            return None
        wall, = common
        walls.add(wall)
        ends |= (pairs[0] | pairs[1]) - {wall}
    return walls, ends


MATCH_SECONDS = .5
_attempt = ContextVar("source_match_attempt", default=None)


class Abandoned(Exception):
    """The write went on without this check; start no further read for it."""


class SourceCache:
    """One connection. Cache copied primitives, including empty reads, for the current revision."""
    def __init__(self):
        self.lock = asyncio.Lock()
        self.documents = OrderedDict()
        self.background = set()
        self.typed = OrderedDict()  # (document_id, tool) -> typed rows this connection already sent

    def typed_total(self, document, tool, rows):
        """Task book 31 M5: typed rows of this tool's earlier calls on this connection and document, plus these.
        Every write changes the document state, so the family is the document, not its change number."""
        return self.typed.get((document, tool), 0) + len(rows)

    def add_typed(self, document, tool, rows):
        key = document, tool
        self.typed[key] = self.typed.pop(key, 0) + len(rows)
        while len(self.typed) > 64:
            self.typed.popitem(last=False)

    def revision(self, stamp):
        key = stamp.watch_id, stamp.document_id
        seq, data = self.documents.get(key, (None, None))
        if seq != stamp.change_seq:
            data = {}
            self.documents[key] = stamp.change_seq, data
        self.documents.move_to_end(key)
        if len(self.documents) > 8:
            self.documents.popitem(last=False)
        return data

    def reuse(self, key, spec, stamp):
        if stamp and spec.get("kind") != "cad" and "phase" not in spec:
            seq, data = self.documents.get((stamp.watch_id, stamp.document_id), (None, None))
            if seq == stamp.change_seq:
                return data.get((key, spec.get("level") if key == "regions" else None))

    async def read(self, spec, stamp):
        name = spec["source"]
        key = "grids" if name.startswith("grid_") else name
        identity = key, spec.get("level")
        data = self.revision(stamp)
        if identity not in data and (attempt := _attempt.get()) is not None and attempt["left"]:
            raise Abandoned
        if identity not in data:
            data[identity] = None
            omissions = Counter()
            args = {} if key == "lines" else spec
            raw = await source_reads.primitives(key, args, stamp, omissions)
            data[identity] = raw, omissions
        if cached := data[identity]:
            return await asyncio.to_thread(row_sources.collect, spec, cached[0], Counter())
        return []

    async def match(self, rows, stamp, integers, kind="", params=()):
        if not stamp or not (fields := shape(rows)):
            return
        clock = current().clock.monotonic
        start = clock()
        attempt = {"left": False}

        async def check():
            _attempt.set(attempt)
            async with self.lock:
                if attempt["left"]:
                    return None
                result = await self.find(rows, stamp, *fields, integers, kind, set(params))
                if result and shorter(result, rows):
                    await source_reads.check_stamp(stamp)
                    return result

        # Never cancel a read in flight: past its time the check finishes in the background, its reads go to
        # this cache, and the write goes on without it.
        task = leave_running(check(), self.background)
        try:
            result = await within(task, MATCH_SECONDS)
        except Exception:
            # This optional check must never make a valid typed table depend on a reader.
            return
        finally:
            attempt["left"] = True
        if result and clock() - start <= MATCH_SECONDS:
            return result

    async def storeys(self, rows, stamp, seconds=MATCH_SECONDS):
        """Task book 32 N3: (rows_from, count) when storeys repeat the same typed rows, within what is left of
        the match's time limit and never failing the typed table."""
        if not stamp or not rows or seconds <= 0 or not repeated_storeys.level_fields(rows):
            return
        clock = current().clock.monotonic
        start = clock()
        attempt = {"left": False}

        async def check():
            _attempt.set(attempt)
            async with self.lock:
                if attempt["left"]:
                    return None
                levels = await self.read(dict(source="levels"), stamp)
                found = await asyncio.to_thread(repeated_storeys.propose, rows, levels)
                if found and shorter(found[0], rows):
                    await source_reads.check_stamp(stamp)
                    return found

        task = leave_running(check(), self.background)
        try:
            result = await within(task, seconds)
        except Exception:
            return
        finally:
            attempt["left"] = True
        if result and clock() - start <= seconds:
            return result

    async def find(self, rows, stamp, coords, levels, integers, kind="", params=frozenset()):
        result = await self.find_equal(rows, stamp, coords, levels, integers, kind)
        if result or levels and any(r[k] != rows[0][k] for k in levels for r in rows):
            return result
        base = next((rows[0][k] for k, field in levels.items() if field == "level"), None)
        if len(coords) == 4:
            return await self.find_span(rows, stamp, coords)
        if kind == "OST_Rooms" and base:
            regions = await self.read(dict(source="regions", level=base), stamp)
            taken = await asyncio.to_thread(nearest_regions, rows, regions, coords)
            place = {k: f for k, f in coords.items()}
            return await asyncio.to_thread(proposal, rows, dict(source="regions", level=base), regions, [{}],
                                           coords, {}, integers, taken, place, ("x", "y"))
        if kind in ("OST_Doors", "OST_Windows"):
            spec = dict(source="room_edges", **({"level": base} if base else {}))
            edges = await self.read(spec, stamp)
            found = await asyncio.to_thread(on_edges, rows, edges, coords)
            if not (picked := edge_choice(rows, edges, found)):
                return None
            condition, chosen = picked
            if condition:
                spec["where"] = {condition[0]: {"eq": condition[1]}}
                kept = [k for k, edge in enumerate(edges) if edge[condition[0]] == condition[1]]
            else:
                kept = list(range(len(edges)))
            index = {k: n for n, k in enumerate(kept)}
            taken = {index[k]: i for k, (i, _, _) in chosen.items()}
            kx = next(k for k, f in coords.items() if f == "x")
            ky = next(k for k, f in coords.items() if f == "y")
            if all(abs(along) <= 1 for _, along, _ in chosen.values()):
                place = {kx: "wall_x", ky: "wall_y"}
            elif {"wall_id", "offset_along_wall"} <= params and all(signed for _, _, signed in chosen.values()):
                shifts = [round(along, 1) for _, along, _ in chosen.values()]
                if len(set(shifts)) == 1:
                    # The same distance from each edge's midpoint along its wall.
                    offset = {"add": ["offset_along_wall", shifts[0]]}
                else:
                    table = {}
                    for k, (_, along, _) in chosen.items():
                        value = round(edges[k]["offset_along_wall"] + along, 1)
                        if table.setdefault(label(edges[k]["wall_id"]), value) != value:
                            return None  # two openings on one wall at different distances stay typed
                    offset = {"lookup": {"key": "wall_id", "table": table}}
                place = {"wall_id": "wall_id", "offset_along_wall": offset}
            else:
                return None
            return await asyncio.to_thread(proposal, rows, spec, [edges[k] for k in kept], [{}], coords, {},
                                           integers, taken, place)

    async def find_span(self, rows, stamp, coords):
        """A wall from crossing to crossing along one grid is a whole span of grid_segments read over that
        grid and the grids at its two ends."""
        crossings = await self.read(dict(source="grid_intersections"), stamp)
        spans = await asyncio.to_thread(whole_spans, rows, crossings, coords)
        if not spans:
            return None
        walls, ends = spans
        spec = dict(source="grid_segments", grids=sorted(walls | ends))
        left = [dict(item) for item in await self.read(spec, stamp)]
        spec["where"] = {"grid": {"in": sorted(walls)}}
        left = [item for item in left if item["grid"] in walls]
        return await asyncio.to_thread(proposal, rows, spec, left, [{}], coords, {}, set())

    async def find_equal(self, rows, stamp, coords, levels, integers, kind=""):
        varying = {k: f for k, f in levels.items() if any(r[k] != rows[0][k] for r in rows)}
        cross, right = {}, [{}]
        if varying and len(coords) != 1:
            pairs = "next_level" in varying.values() and "level" in varying.values()
            if not pairs:
                varying = dict.fromkeys(varying, "level")
            cross = {"cross": dict(source="levels", pairs=pairs)}
            right = await self.read(cross["cross"], stamp)
            if not right:
                return
        if len(coords) == 1:
            candidates = [dict(source="levels")]
        elif len(coords) == 4:
            candidates = [dict(source="grid_segments"), *(dict(source="lines", kind=k)
                          for k in ("model", "detail", "room_separation"))]
        elif kind in ("OST_Doors", "OST_Windows"):
            # Task book 31 M6: an opening is never at a grid crossing or a room's interior point, and its edges
            # are its own level's. One read, the same one the edge path in find reuses, keeps the 500 ms budget.
            base = next((rows[0][k] for k, field in levels.items() if field == "level"), None)
            candidates = [dict(source="room_edges", **({"level": base} if base and not varying else {}))]
        else:
            candidates = [dict(source="grid_intersections")]
            base = next((k for k, field in levels.items() if field == "level"), None)
            if base:
                candidates.append(dict(source="regions", level=rows[0][base]))
            candidates.append(dict(source="room_edges"))
        for spec in candidates:
            left = await self.read(spec, stamp)
            fields, pairing, crossing, other = coords, varying, cross, right
            if spec["source"] == "room_edges":
                fields = {k: "mid_"+f for k, f in coords.items()}
                # Task book 32 N3: an edge carries its room's level, so a typed row pairs only with an edge
                # of its own level, and the edges need no cross with levels.
                pairing = {k: "level" for k, field in levels.items() if field == "level"}
                crossing, other = {}, [{}]
            result = await asyncio.to_thread(proposal, rows, spec | crossing, left, other, fields, pairing, integers)
            if result:
                return result
