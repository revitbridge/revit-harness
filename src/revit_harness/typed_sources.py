"""Suggest a replayable source, never infer permission to execute a replacement."""
import asyncio
from collections import Counter, OrderedDict, defaultdict
import json
import math

from revit_harness import row_mapping, row_sources, source_reads
from revit_harness.lean_spec import same_json
from revit_harness.ports import current


POINT = ("x", "y")
ENDS = ("start_x", "start_y", "end_x", "end_y")
LEVELS = {"level", "base", "baselevel", "bottomlevel", "fromlevel", "startlevel", "level1"}
TOP = {"top", "toplevel", "nextlevel", "tolevel", "endlevel", "level2"}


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
        result["skip"] = [{k: source[j][k] for k in fields} for j in sorted(omitted)]
    return result


def proposal(rows, spec, left, right, coords, levels, integers):
    if not left or not right or not len(rows)*.9 <= len(left)*len(right) <= 5000:
        return
    source = [a | b for a in left for b in right]
    taken = assign(rows, source, coords, levels)
    if len(taken)*10 < len(rows)*9:
        return
    mapping = coords | levels
    # Map nearby millimetres to the caller's integer coordinates explicitly.
    # Leave normal rows_from numeric validation strict.
    for key, field in coords.items():
        if key in integers and any(source[j][field] != rows[i][key] for j, i in taken.items()):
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
        if k in mapping:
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
    for j, i in list(taken.items()):
        if not same_json(generated[j] | {k: rows[i][k] for k in coords if k not in integers}, rows[i]):
            del taken[j]
    if not taken:
        return
    query.update(exclusions(source, taken, [*coords.values(), *levels.values()]))
    matched = set(taken.values())
    plus = [row for i, row in enumerate(rows) if i not in matched]
    if plus:
        query["plus"] = plus
    # Exercise the actual grammar, including duplicate skip keys and optional row fields.
    replay = row_mapping.combine(query, left, right, [], Counter())
    if same_json(replay, [generated[j] for j in sorted(taken)] + plus):
        return query


class SourceCache:
    """One connection. Cache copied primitives, including empty reads, for the current revision."""
    def __init__(self):
        self.lock = asyncio.Lock()
        self.documents = OrderedDict()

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
        if identity not in data:
            data[identity] = None
            omissions = Counter()
            args = {} if key == "lines" else spec
            raw = await source_reads.primitives(key, args, stamp, omissions)
            data[identity] = raw, omissions
        if cached := data[identity]:
            return await asyncio.to_thread(row_sources.collect, spec, cached[0], Counter())
        return []

    async def match(self, rows, stamp, integers):
        if not stamp or not (fields := shape(rows)):
            return
        clock = current().clock.monotonic
        start = clock()
        try:
            async with asyncio.timeout(.5), self.lock:
                result = await self.find(rows, stamp, *fields, integers)
                if result:
                    await source_reads.check_stamp(stamp)
                    if clock() - start <= .5:
                        return result
        except Exception:
            # This optional check must never make a valid typed table depend on a reader.
            return

    async def find(self, rows, stamp, coords, levels, integers):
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
        else:
            candidates = [dict(source="grid_intersections")]
            base = next((k for k, field in levels.items() if field == "level"), None)
            if base:
                candidates.append(dict(source="regions", level=rows[0][base]))
            candidates.append(dict(source="room_edges"))
        for spec in candidates:
            left = await self.read(spec, stamp)
            fields = coords
            if spec["source"] == "room_edges":
                fields = {k: "mid_"+f for k, f in coords.items()}
            result = await asyncio.to_thread(proposal, rows, spec | cross, left, right, fields, varying, integers)
            if result:
                return result
