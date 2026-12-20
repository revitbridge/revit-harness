"""Position marks and advisory placement checks for a guarded journal slice."""
import asyncio
from bisect import bisect_left
from collections import Counter, OrderedDict
from math import isfinite

from revit_bridge.snapshot.query import CATEGORY_RE

from revit_harness import code_literals
from revit_harness.document_changes import document_changes
from revit_harness.read_client import StampedClient


LIMIT = 2000
MARK_LIMIT = 50000
CREATED_LIMIT = 200000  # IDs created on one connection and document; beyond it nothing more is learned
REPORT_FIELDS = ("classes", "moved", "removed", "counts_measured", "expect_missing")
CATEGORIES = {"OST_StructuralColumns": "structural column", "OST_Columns": "architectural column",
              "OST_Walls": "wall"}

# Stable source. The first argument of the follow-up is the number of newest
# additions to check for offsets. Journal IDs precede the final document guard.
MARK = """string HarnessPoint(XYZ p) {
    return (long)Math.Round(p.X * 304.8) + "," + (long)Math.Round(p.Y * 304.8) + "," + (long)Math.Round(p.Z * 304.8);
}
object[] HarnessPosition(Element e, bool baseline) {
    if (e == null) return null;
    var cat = e.Category;
    string category = cat == null ? "(none)" : Enum.IsDefined(typeof(BuiltInCategory), (BuiltInCategory)cat.Id.Value)
        ? ((BuiltInCategory)cat.Id.Value).ToString() : "(other)";
    if (e is ElementType)
        return baseline ? null : new object[] { e.Id.Value, "(types)", category, null };
    string mark = null;
    if (!e.ViewSpecific && cat != null && cat.CategoryType == CategoryType.Model) {
        var location = e.Location;
        if (location is LocationCurve lc && lc.Curve is Curve c && c.IsBound)
            mark = "C:" + HarnessPoint(c.GetEndPoint(0)) + "/" + HarnessPoint(c.GetEndPoint(1));
        else if (location is LocationPoint lp && lp.Point != null) {
            // Some points, including rooms, do not support Rotation. Retain the ID and point.
            string rotation;
            try {
                var angle = Math.Round(lp.Rotation, 6);
                rotation = angle == 0 ? "0" : angle.ToString(System.Globalization.CultureInfo.InvariantCulture);
            } catch (Autodesk.Revit.Exceptions.InvalidOperationException) { rotation = "?"; }
            mark = "P:" + HarnessPoint(lp.Point) + "/" + rotation;
        }
        if (mark != null && e.LevelId != null && e.LevelId.Value > 0) mark += "@" + e.LevelId.Value;
    }
    if (baseline && mark == null) return null;
    return new object[] { e.Id.Value, category, e.Name, mark };
}
"""
BASELINE = MARK + """var harnessBaseline = new List<object[]>();
var deadline = DateTime.UtcNow.AddMilliseconds(250);
foreach (Element e in new FilteredElementCollector(document).WhereElementIsNotElementType().WhereElementIsViewIndependent()) {
    if (DateTime.UtcNow >= deadline) return null;
    var row = HarnessPosition(e, true);
    if (row == null) continue;
    if (harnessBaseline.Count == 50000) return new { full = true };
    harnessBaseline.Add(row);
}
return harnessBaseline;"""
POSITIONS = MARK + """var harnessPositions = new List<object[]>();
var offsets = new List<object[]>();
int count = Convert.ToInt32(parameters[0]);
for (int i = 1; i < parameters.Length - 1; i++) {
    var e = document.GetElement(new ElementId(Convert.ToInt64(parameters[i])));
    var row = HarnessPosition(e, false);
    if (row == null) continue;
    harnessPositions.Add(row);
"""
RESULT = """
}
return new { positions = harnessPositions, offsets };"""
READ = POSITIONS + """
    if (i > count || e is ElementType || e.Category == null) continue;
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
""" + RESULT


def positions(rows):
    """Keep copied values only. A missing location is different from a zero coordinate."""
    result = {}
    for row in rows:
        if not isinstance(row, list) or len(row) != 4:
            continue
        key, category, name, mark = row
        if (type(key) is int and key > 0 and isinstance(category, str) and isinstance(name, (str, type(None)))
                and (mark is None or isinstance(mark, str) and 0 < len(mark) <= 256)):
            result[key] = category[:128], (name or "")[:160], mark
    return result


class Marks:
    """One connection's observations of one live document, never keyed by its file path."""

    def __init__(self, seq):
        self.seq = seq
        self.held = {}
        self.baseline = self.full = False
        self.created = set()  # journal additions of this connection's writes, kept across mark resets

    async def start(self, reader):
        try:
            response = await reader.send_code(BASELINE, guard_parameter=True)
            rows = response.result if response.success else None
            if not isinstance(rows, list) or len(rows) > MARK_LIMIT:
                self.full = isinstance(rows, list) or rows == {"full": True}
                return
            initial = await asyncio.to_thread(positions, rows)
            if len(initial) == len(rows) and all(value[2] for value in initial.values()):
                self.held = initial
                self.baseline = True
        except Exception:
            pass  # A failed baseline must not prevent the first write.

    def internal(self, key):
        """Task book 30 L3: Revit deletes and re-creates internal elements, for example when a family
        symbol is duplicated. An ID the harness has no record of is internal only while a complete
        baseline of located model instances is held; it never came from a write of this connection."""
        return self.baseline and not self.full and key not in self.held and key not in self.created

    def classify(self, receipt, added, modified, deleted, current):
        moved, removed = [], []
        counts = Counter()
        internal = 0
        for key in sorted(deleted - added):
            if self.internal(key):
                internal += 1
                continue
            category, name, _ = self.held.pop(key, (None, None, None))
            counts[category or "(unknown)"] -= 1
            if len(removed) < 20:
                removed.append(dict(id=key, category=category, name=name))
        existing = modified - added - deleted
        moved_count = 0
        for key in sorted(existing | added):
            previous = self.held.get(key)
            row = current.get(key)
            category, name, mark = row or previous or (None, None, None)
            if key not in deleted:
                counts[category or "(unknown)"] += int(key in added)
            if not row or not mark or key in deleted:
                self.held.pop(key, None)
                continue
            if key in existing and previous and previous[2] != mark:
                moved_count += 1
                if len(moved) < 20:
                    moved.append({"id": key, "category": category, "name": name, "from": previous[2], "to": mark})
            if previous or len(self.held) < MARK_LIMIT:
                self.held[key] = row
            else:
                self.full = True
        if len(self.created) < CREATED_LIMIT:
            self.created.update(added)
        receipt.update(classes=dict(added=len(added), touched=len(existing) - moved_count,
                                    moved=moved_count, removed=len(deleted - added) - internal), moved=moved, removed=removed)
        if internal:
            receipt["classes"]["internal"] = internal
            line = (f"Revit replaced {internal} internal element{'s' if internal > 1 else ''}"
                    + ("; no model element was removed." if internal == len(deleted - added) else "."))
            receipt["notices"] = [line, *receipt.get("notices", [])][:5]
        if receipt.get("expect_missing"):
            receipt["counts_measured"] = dict(counts)


class MarkStore:
    def __init__(self):
        self.documents = OrderedDict()

    async def before(self, client, state, writes):
        key = state.watch_id, state.document_id
        if key not in self.documents:
            if len(self.documents) == 8:
                self.documents.popitem(last=False)
            marks = self.documents[key] = Marks(state.change_seq)
            await marks.start(StampedClient(client, expected=state.document_id))
        self.documents.move_to_end(key)
        marks = self.documents[key]
        if marks.seq != state.change_seq:
            # Never attribute an intervening user edit to the next write.
            gap = await document_changes(client, marks.seq, state, writes)
            if (gap and gap.same_project(state) and gap.complete
                    and not any(event.truncated for event in gap.changes)):
                for event in gap.changes:
                    for element_id in event.added + event.modified + event.deleted:
                        marks.held.pop(element_id, None)
            else:
                marks.held.clear()
                marks.baseline = False
            marks.seq = state.change_seq
        return marks

    def status(self, state):
        marks = state and self.documents.get((state.watch_id, state.document_id))
        return dict(marks_baseline=bool(marks and marks.baseline), marks_full=bool(marks and marks.full))


def prevents_reuse(spec, receipt):
    if receipt.get("moved"):
        return True
    if not receipt.get("removed"):
        return False
    allowed = Counter({e.category: e.deleted for e in spec.expect or () if getattr(e, "deleted", 0)})
    removed = Counter(item["category"] for item in receipt["removed"])
    return receipt["classes"]["removed"] > len(receipt["removed"]) or not removed <= allowed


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

    async def read(self, revit, ids, offset_count, *, marks_only=False):
        if not ids:
            return {}, []
        rows, current = [], {}
        try:
            reader = StampedClient(await revit.client(), expected=self.document_id)
            code = POSITIONS + RESULT if marks_only else READ
            for start in range(0, len(ids), LIMIT):
                page = ids[start:start + LIMIT]
                count = offset_count if not start else 0
                result = await reader.send_code(code, parameters=[count, *page], guard_parameter=True)
                if not result.success:
                    break
                data = result.result
                if isinstance(data, dict):
                    current.update(positions(data.get("positions", [])[:len(page)]))
                    data = data.get("offsets")
                if count and isinstance(data, list):
                    rows = data[:count]
        except Exception:
            pass  # An advisory read cannot invalidate a completed write.
        self.categories.update(row[0] for row in rows if isinstance(row, list) and len(row) == 3
                               and isinstance(row[0], str) and CATEGORY_RE.fullmatch(row[0]))
        return current, await asyncio.to_thread(notices, rows, self.sources, self.values)

    async def check(self, revit):
        _, lines = await self.read(revit, self.ids, len(self.ids))
        return lines

    async def observe(self, revit, marks, journal, receipt, *, batch, offsets):
        self.document_id = journal.document_id
        if offsets:
            self.additions(journal)
        added, modified, deleted = (set(i for event in journal.changes for i in getattr(event, kind))
                                    for kind in ("added", "modified", "deleted"))
        newest_ids = self.ids if not batch and offsets else []
        ids = newest_ids + sorted((added | modified) - set(newest_ids))
        current, lines = await self.read(revit, ids, len(newest_ids), marks_only=bool(batch))
        if receipt.get("element_write") and journal.complete and not any(e.truncated for e in journal.changes):
            by_id = {}
            for event in journal.changes:
                for i in event.added:
                    if i in current and i not in deleted:
                        category, name, _ = current[i]
                        # Types have no position mark. Its name slot carries the reporting category.
                        by_id[i] = name if category == "(types)" and CATEGORY_RE.fullmatch(name) else category
            receipt["addition_ids"] = by_id
            receipt["deleted_ids"] = deleted
            receipt["additions"] = dict(Counter(by_id.values()))
            if by_id:
                receipt["first_category"] = next(iter(by_id.values()))
        if lines:
            receipt["notices"] = lines
        if journal.complete and not any(event.truncated for event in journal.changes):
            marks.classify(receipt, added, modified, deleted, current)
        else:
            marks.held.clear()
            marks.baseline = False
        marks.seq = journal.change_seq
