"""Advisory checks on additions attributed to the just-completed code dispatch."""
import asyncio
from bisect import bisect_left
from collections import Counter
from math import isfinite

from revit_bridge.snapshot.query import CATEGORY_RE

from revit_harness import code_literals
from revit_harness.read_client import StampedClient


LIMIT = 2000
CATEGORIES = {"OST_StructuralColumns": "structural column", "OST_Columns": "architectural column",
              "OST_Walls": "wall"}
READ = """var offsets = new List<object[]>();
foreach (long id in new long[] { IDS }) {
    var e = document.GetElement(new ElementId(id));
    if (e == null || e is ElementType || e.Category == null) continue;
    var category = (BuiltInCategory)e.Category.Id.Value;
    bool wall = category == BuiltInCategory.OST_Walls;
    if (!wall && category != BuiltInCategory.OST_StructuralColumns && category != BuiltInCategory.OST_Columns) {
        offsets.Add(new object[] { category.ToString(), null, null });
        continue;
    }
    var bottom = e.get_Parameter(wall ? BuiltInParameter.WALL_BASE_OFFSET : BuiltInParameter.FAMILY_BASE_LEVEL_OFFSET_PARAM);
    var level = e.get_Parameter(wall ? BuiltInParameter.WALL_HEIGHT_TYPE : BuiltInParameter.FAMILY_TOP_LEVEL_PARAM);
    double? top = null;
    if (level != null && level.HasValue && level.AsElementId().Value > 0) {
        var p = e.get_Parameter(wall ? BuiltInParameter.WALL_TOP_OFFSET : BuiltInParameter.FAMILY_TOP_LEVEL_OFFSET_PARAM);
        if (p != null && p.HasValue) top = p.AsDouble() * 304.8;
    }
    offsets.Add(new object[] { category.ToString(), bottom != null && bottom.HasValue ? bottom.AsDouble() * 304.8 : (double?)null, top });
}
return offsets;"""


def newest(groups):
    ids = {}
    for group in reversed(groups):
        for key in reversed(group):
            if key > 0:
                ids[key] = None
                if len(ids) == LIMIT:
                    return list(ids)
    return list(ids)


def notices(rows, code, values):
    counts = Counter()
    for row in rows:
        if not isinstance(row, list) or len(row) != 3:
            continue
        category, base, top = row
        if not isinstance(category, str) or category not in CATEGORIES:
            continue
        if any(type(v) not in (float, int) or not isfinite(v) for v in ([base] if top is None else [base, top])):
            continue
        if base or top:
            counts[category, round(base, 6), None if top is None else round(top, 6)] += 1
    if not counts:
        return []
    sources = (code,) if isinstance(code, str) else code
    numbers = [n for source in sources for n in code_literals.numbers(source)]
    for value in values:
        if type(value) in (float, int, str):
            try:
                numbers.append(float(value))
            except ValueError:
                pass
    mm = sorted(x for n in numbers if isfinite(n) for x in (n, n * 304.8))

    def unexpected(offset):
        if not offset:
            return False
        pos = bisect_left(mm, offset - 0.5)
        return pos == len(mm) or mm[pos] > offset + 0.5

    lines = []
    for (category, base, top), count in counts.most_common():
        if not (unexpected(top) or unexpected(base)):
            continue
        subject = CATEGORIES[category] + ("s have" if count > 1 else " has")
        pair = (f"top offset {top:.12g} mm (base offset {base:.12g})" if top is not None
                else f"base offset {base:.12g} mm")
        lines.append(f"{count} new {subject} {pair}. Set both offsets in the code if this is not intended.")
        if len(lines) == 5:
            break
    return lines


class Placements:
    """Keep the newest additions across successful user writes on one card."""

    def __init__(self):
        self.ids = []
        self.sources = set()
        self.values = []
        self.document_id = None
        self.categories = set()

    def include(self, spec, pack):
        if pack is None:
            self.sources.add(spec.action.code)
            self.values.extend(spec.action.code_parameters or ())
        else:
            self.sources.add(pack.code_template)
            self.values.extend(p.value for p in spec.parameters)
            self.values.extend(spec.omitted_defaults.values())

    def additions(self, journal):
        self.document_id = journal.document_id
        groups = [self.ids[::-1], *(change.added for change in journal.changes)]
        self.ids = newest(groups)

    async def check(self, revit):
        if not self.ids:
            return []
        try:
            reader = StampedClient(await revit.client(), expected=self.document_id)
            result = await reader.send_code(READ.replace("IDS", ",".join(map(str, self.ids))))
            if result.success and isinstance(result.result, list):
                rows = result.result[:len(self.ids)]
                self.categories.update(row[0] for row in rows if isinstance(row, list) and len(row) == 3
                                       and isinstance(row[0], str) and CATEGORY_RE.fullmatch(row[0]))
                return await asyncio.to_thread(notices, rows, self.sources, self.values)
        except Exception:
            pass  # An advisory read cannot invalidate a completed write.
        return []
