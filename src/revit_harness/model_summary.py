"""One fixed, read-only model summary for the closing report. Aggregate on the API thread in pages."""
import asyncio
import math
from collections import Counter, defaultdict

from revit_harness.cards import line_json
from revit_harness.read_client import StampedClient


# Every argument is data: the page offset, then element IDs this connection created as types or
# materials (from the harness's own journal records), then the document guard in the last slot.
CODE = r"""// revit-harness: model summary
int offset = Convert.ToInt32(parameters[0]);
var deadline = DateTime.UtcNow.AddMilliseconds(180);
var reasons = new Dictionary<string, string>();
var skipped = new Dictionary<string, int>();
void Skip(string part) { skipped[part] = skipped.TryGetValue(part, out int n) ? n + 1 : 1; }
string Why(Exception ex) => ex.GetType().Name + ": " + ex.Message;
double Mm(double feet) => Math.Round(feet * 304.8, 1);
var levelNames = new Dictionary<long, string>();
string LevelName(ElementId id) {
    if (id == null || id.Value <= 0) return null;
    if (!levelNames.TryGetValue(id.Value, out string name))
        levelNames[id.Value] = name = (document.GetElement(id) as Level)?.Name;
    return name;
}
var levelKeys = new[] { BuiltInParameter.FAMILY_BASE_LEVEL_PARAM, BuiltInParameter.INSTANCE_REFERENCE_LEVEL_PARAM,
    BuiltInParameter.SCHEDULE_LEVEL_PARAM };
string LevelOf(Element e) {
    string name = LevelName(e.LevelId);
    foreach (var key in levelKeys) {
        if (name != null) break;
        name = LevelName(e.get_Parameter(key)?.AsElementId());
    }
    return name ?? "";
}
string TypeName(ElementType t) => t == null ? "" : t is FamilySymbol s ? s.FamilyName + ": " + s.Name : t.Name;
var typeNames = new Dictionary<long, string>();
string TypeOf(Element e) {
    var id = e.GetTypeId();
    if (id == null || id.Value <= 0) return "";
    if (!typeNames.TryGetValue(id.Value, out string name))
        typeNames[id.Value] = name = TypeName(document.GetElement(id) as ElementType);
    return name;
}
string OpeningLevel(Opening opening) {
    // An opening has the level of its host; a shaft opening has its base level.
    string name = opening.Host != null ? LevelOf(opening.Host) : "";
    if (name == "") name = LevelName(opening.get_Parameter(BuiltInParameter.WALL_BASE_CONSTRAINT)?.AsElementId()) ?? "";
    return name == "" ? LevelOf(opening) : name;
}
string Key(params string[] parts) => string.Join("\n", parts);
void Count(Dictionary<string, int> counts, string key) { counts[key] = counts.TryGetValue(key, out int n) ? n + 1 : 1; }
void Total(Dictionary<string, double> totals, string key, double value) {
    totals[key] = (totals.TryGetValue(key, out double sum) ? sum : 0) + value;
}
object levels = null, grids = null, warnings = null, created = null;
if (offset == 0) {
    try {
        levels = new FilteredElementCollector(document).OfClass(typeof(Level)).Cast<Level>()
            .OrderBy(l => l.ProjectElevation)
            .Select(l => new { name = l.Name, elevation_mm = Mm(l.ProjectElevation) }).ToList();
    } catch (Exception ex) { reasons["levels"] = Why(ex); }
    try {
        grids = new FilteredElementCollector(document).OfClass(typeof(Grid)).Select(g => g.Name)
            .OrderBy(n => n, StringComparer.Ordinal).ToList();
    } catch (Exception ex) { reasons["grids"] = Why(ex); }
    try {
        var all = document.GetWarnings();
        warnings = new { count = all.Count, first = all.Take(10).Select(w => w.GetDescriptionText()).ToList() };
    } catch (Exception ex) { reasons["warnings"] = Why(ex); }
    try {
        var materials = new List<string>();
        var types = new List<object>();
        for (int i = 1; i < parameters.Length - 1; ++i) {
            var made = document.GetElement(new ElementId(Convert.ToInt64(parameters[i])));
            if (made is Material material) materials.Add(material.Name);
            else if (made is ElementType type) types.Add(new { category = type.Category?.Name ?? "", name = TypeName(type) });
        }
        created = new { materials, types };
    } catch (Exception ex) { reasons["created"] = Why(ex); }
}
var byLevel = new Dictionary<string, int>();
var byType = new Dictionary<string, int>();
var rooms = new List<object>();
var walls = new Dictionary<string, double>();
var floors = new Dictionary<string, double>();
var openings = new Dictionary<string, int>();
var structure = new Dictionary<string, int>();
var doors = new Dictionary<string, int>();
var sills = new Dictionary<string, HashSet<double>>();
var finishKeys = new[] { BuiltInParameter.ROOM_FINISH_FLOOR, BuiltInParameter.ROOM_FINISH_WALL,
    BuiltInParameter.ROOM_FINISH_CEILING, BuiltInParameter.ROOM_FINISH_BASE };
var finishNames = new[] { "floor", "wall", "ceiling", "base" };
int? next = null;
int index = -1;
foreach (Element e in new FilteredElementCollector(document).WhereElementIsNotElementType()) {
    if (++index < offset) continue;
    if (index > offset && DateTime.UtcNow >= deadline) { next = index; break; }
    string category, level, type;
    bool building;
    try {
        var cat = e.Category;
        if (cat == null || cat.CategoryType != CategoryType.Model || e.ViewSpecific
            || e is ElementType || e is Material || e is View) continue;
        category = Enum.IsDefined(typeof(BuiltInCategory), (BuiltInCategory)cat.Id.Value)
            ? ((BuiltInCategory)cat.Id.Value).ToString() : cat.Name;
        level = e is Opening hole ? OpeningLevel(hole) : LevelOf(e);
        type = TypeOf(e);
        // A building element: a room or area, or a located instance that is not a model or sketch line.
        building = e is Autodesk.Revit.DB.Architecture.Room || e is Area || e.Location != null && !(e is CurveElement);
    } catch (Exception) { Skip("categories"); continue; }
    if (building) {
        Count(byLevel, Key(category, level));
        Count(byType, Key(category, type));
    }
    string part = null;
    try {
        if (e is Autodesk.Revit.DB.Architecture.Room room) {
            part = "rooms";
            var finish = new Dictionary<string, string>();
            for (int i = 0; i < finishKeys.Length; ++i) {
                string value = room.get_Parameter(finishKeys[i])?.AsString();
                if (!string.IsNullOrWhiteSpace(value)) finish[finishNames[i]] = value;
            }
            rooms.Add(new { number = room.Number ?? "", name = room.get_Parameter(BuiltInParameter.ROOM_NAME)?.AsString() ?? "",
                level, area = room.Area, finish });
        } else if (e is Wall wall) {
            part = "walls";
            var curve = (wall.Location as LocationCurve)?.Curve;
            Total(walls, Key(level, type), curve != null ? curve.Length
                : wall.get_Parameter(BuiltInParameter.CURVE_ELEM_LENGTH)?.AsDouble() ?? 0);
        } else if (e is Floor) {
            part = "floors";
            Total(floors, Key(level, type), e.get_Parameter(BuiltInParameter.HOST_AREA_COMPUTED)?.AsDouble() ?? 0);
        } else if (e is Opening) {
            part = "openings";
            Count(openings, level);  // the host's level, or a shaft's base level
        } else if (e is FamilyInstance instance) {
            if (category == "OST_StructuralColumns" || category == "OST_StructuralFraming") {
                part = "structure";
                string material = (document.GetElement(instance.StructuralMaterialId) as Material)?.Name ?? "";
                Count(structure, Key(category, level, type, material));
            } else if (category == "OST_Doors" || category == "OST_Windows") {
                part = "doors_windows";
                Count(doors, Key(category, level, type));
                var sill = instance.get_Parameter(BuiltInParameter.INSTANCE_SILL_HEIGHT_PARAM);
                if (sill != null && sill.HasValue) {
                    string key = Key(category, type);
                    if (!sills.TryGetValue(key, out var heights)) sills[key] = heights = new HashSet<double>();
                    heights.Add(Mm(sill.AsDouble()));
                }
            }
        }
    } catch (Exception) { Skip(part ?? "categories"); }
}
return new { levels, grids, warnings, created, by_level = byLevel, by_type = byType, rooms, walls, floors, openings,
    structure, doors_windows = doors, sills = sills.ToDictionary(p => p.Key, p => p.Value.OrderBy(v => v).ToList()),
    reasons, skipped, next };"""

CHARS = 8000
ROOM_ROWS = 60
PAGES = 40
TIMEOUT_S = 10
SQUARE_METRES = 0.09290304
FIXED = ("levels", "grids", "warnings", "created")
ELEMENT_PARTS = ("categories", "rooms", "walls", "floors", "openings", "structure", "doors_windows")
# Pageable lists: harness_status section -> summary key.
SECTIONS = {"summary_rooms": "rooms", "summary_categories": "categories", "summary_walls": "walls",
            "summary_floors": "floors", "summary_structure": "structure", "summary_doors_windows": "doors_windows",
            "summary_sills": "sills", "summary_grids": "grids", "summary_levels": "levels",
            "summary_types_created": "types_created", "summary_materials_created": "materials_created"}
LISTS = tuple(SECTIONS.values())
BUDGET_REASON = "The model has more elements than one bounded summary read covers."


class Unreadable(ValueError):
    pass


def _counts(value, kind=int):
    if not isinstance(value, dict) or any(not isinstance(k, str) or type(v) not in (int, float) or not math.isfinite(v)
                                          or kind is int and type(v) is not int for k, v in value.items()):
        raise Unreadable("Incomplete summary page.")
    return value


def _parts(key, size):
    parts = key.split("\n")
    if len(parts) != size:
        raise Unreadable("Incomplete summary page.")
    return parts


def _page(data, first):
    if not isinstance(data, dict) or not isinstance(data.get("rooms"), list) or "next" not in data:
        raise Unreadable("Incomplete summary page.")
    for key in ("by_level", "by_type", "openings", "structure", "doors_windows"):
        _counts(data.get(key))
    for key in ("walls", "floors"):
        _counts(data.get(key), float)
    if not isinstance(data.get("sills"), dict) or not isinstance(data.get("reasons"), dict):
        raise Unreadable("Incomplete summary page.")
    _counts(data.get("skipped"))
    if data["next"] is not None and type(data["next"]) is not int:
        raise Unreadable("Incomplete summary page.")
    return data


class Pages:
    """Merge page aggregates. Fixed parts come only from the first page."""

    def __init__(self):
        self.fixed = {}
        self.reasons = {}
        self.skipped = Counter()
        self.by_level = defaultdict(Counter)
        self.by_type = defaultdict(Counter)
        self.rooms = []
        self.walls = Counter()
        self.floors = Counter()
        self.openings = Counter()
        self.structure = Counter()
        self.doors = Counter()
        self.sills = defaultdict(set)

    def add(self, data, first):
        if first:
            levels, grids, warnings, created = (data.get(key) for key in FIXED)
            if (levels is not None and (not isinstance(levels, list) or not all(isinstance(r, dict) for r in levels))
                    or grids is not None and (not isinstance(grids, list) or not all(isinstance(g, str) for g in grids))
                    or warnings is not None and not isinstance(warnings, dict)
                    or created is not None and not isinstance(created, dict)):
                raise Unreadable("Incomplete summary page.")
            self.fixed = {key: data.get(key) for key in FIXED}
            self.reasons.update({str(k): str(v)[:300] for k, v in data["reasons"].items()})
        self.skipped.update(data["skipped"])
        for key, n in data["by_level"].items():
            category, level = _parts(key, 2)
            self.by_level[category][level] += n
        for key, n in data["by_type"].items():
            category, name = _parts(key, 2)
            self.by_type[category][name] += n
        for row in data["rooms"]:
            if (not isinstance(row, dict) or not isinstance(row.get("finish"), dict)
                    or type(row.get("area")) not in (int, float)):
                raise Unreadable("Incomplete summary page.")
            self.rooms.append(dict(number=str(row.get("number", "")), name=str(row.get("name", "")),
                                   level=str(row.get("level", "")), area_m2=round(row["area"] * SQUARE_METRES, 2),
                                   finish={str(k): str(v) for k, v in row["finish"].items()}))
        self.walls.update(data["walls"])
        self.floors.update(data["floors"])
        self.openings.update(data["openings"])
        self.structure.update(data["structure"])
        self.doors.update(data["doors_windows"])
        for key, values in data["sills"].items():
            if not isinstance(values, list) or any(type(v) not in (int, float) for v in values):
                raise Unreadable("Incomplete summary page.")
            self.sills[tuple(_parts(key, 2))].update(values)

    def summary(self, complete):
        def ordered(counter):
            return dict(sorted(counter.items(), key=lambda item: (-item[1], item[0])))

        fixed = self.fixed
        grids = fixed.get("grids")
        warnings = fixed.get("warnings")
        created = fixed.get("created")
        # Drop a category whose every element has neither a level nor a type.
        anchored = {c for c, levels in self.by_level.items() if any(levels) or any(self.by_type[c])}
        result = dict(
            levels=fixed.get("levels"), grid_count=len(grids) if isinstance(grids, list) else None, grids=grids,
            categories=[dict(category=c, count=sum(levels.values()), by_level=ordered(levels),
                             by_type=ordered(self.by_type[c])) for c, levels in sorted(self.by_level.items())
                        if c in anchored],
            rooms=sorted(self.rooms, key=lambda r: (r["level"], r["number"], r["name"])),
            rooms_by_level=ordered(Counter(r["level"] for r in self.rooms)),
            walls=[dict(level=level, type=name, length_mm=round(total * 304.8))
                   for (level, name), total in sorted((tuple(_parts(k, 2)), v) for k, v in self.walls.items())],
            floors=[dict(level=level, type=name, area_m2=round(total * SQUARE_METRES, 2))
                    for (level, name), total in sorted((tuple(_parts(k, 2)), v) for k, v in self.floors.items())],
            openings=ordered(self.openings),
            structure=[dict(category=c, level=level, type=name, material=material, count=n) for (c, level, name, material), n
                       in sorted((tuple(_parts(k, 4)), v) for k, v in self.structure.items())],
            doors_windows=[dict(category=c, level=level, type=name, count=n) for (c, level, name), n
                           in sorted((tuple(_parts(k, 3)), v) for k, v in self.doors.items())],
            sills=[dict(category=c, type=name, sill_mm=sorted(values)) for (c, name), values in sorted(self.sills.items())],
            materials_created=created.get("materials") if isinstance(created, dict) else None,
            types_created=created.get("types") if isinstance(created, dict) else None,
            warnings=warnings)
        reasons = dict(self.reasons)
        if not complete:
            for part in ELEMENT_PARTS:
                reasons[part] = BUDGET_REASON
            for key in ("categories", "rooms", "walls", "floors", "openings", "structure", "doors_windows", "sills"):
                result[key] = None
            result["rooms_by_level"] = None
        for part, reason in reasons.items():
            for key in {"created": ("materials_created", "types_created"), "grids": ("grids", "grid_count")}.get(part, (part,)):
                result[key] = None
        if reasons:
            result["reasons"] = reasons
        if self.skipped:
            result["skipped"] = dict(self.skipped)
        return result


async def read(client, document, ids=()):
    """Return the full summary, or None when nothing could be read. A failed part is null with a reason."""
    reader = StampedClient(client, expected=document)
    pages = Pages()
    offset = 0
    try:
        async with asyncio.timeout(TIMEOUT_S):
            for _ in range(PAGES):
                reply = await reader.send_code(CODE, parameters=[offset, *ids], guard_parameter=True)
                if reader.changed or not reply.success:
                    return None
                data = _page(reply.result, offset == 0)
                pages.add(data, offset == 0)
                if data["next"] is None:
                    return pages.summary(True)
                if not offset < data["next"]:
                    return None
                offset = data["next"]
                await asyncio.sleep(0)
    except TimeoutError:
        if not offset:
            return None
    except Exception:
        return None  # The closing report falls back to built; a failed read is never a wrong summary.
    # Fixed parts and the first pages were read. Element parts are null with the budget reason.
    return pages.summary(False)


def wire(value):
    return line_json(value, separators=(",", ":"))


def cut(summary, budget=CHARS):
    """A bounded copy: whole rows only, with <key>_more counts and the sections that page the rest.
    Cutting a cut copy again adds to its counts."""
    result = {key: (list(value) if isinstance(value, list) else value) for key, value in summary.items()}
    more = {key: result.pop(key + "_more") for key in LISTS if key + "_more" in result}

    def trim(key, limit):
        rows = result.get(key)
        if isinstance(rows, list) and len(rows) > limit:
            more[key] = more.get(key, 0) + len(rows) - limit
            result[key] = rows[:limit]

    trim("rooms", ROOM_ROWS)
    types_cut = "summary_categories" in result.get("sections", ())
    if isinstance(result.get("categories"), list):
        rows = []
        for row in result["categories"]:
            if len(row["by_type"]) > 10:
                types = dict(list(row["by_type"].items())[:10])
                row = dict(row, by_type=types, by_type_more=len(row["by_type"]) - 10)
                types_cut = True
            rows.append(row)
        result["categories"] = rows
    for limit in (None, 40, 20, 10, 5, 2, 0):
        if limit is not None:
            for key in LISTS:
                trim(key, limit)
        for key, n in more.items():
            result[key + "_more"] = n
        if more or types_cut:
            # The categories section pages whole rows, with every type.
            result["sections"] = [name for name, key in SECTIONS.items()
                                  if key in more or key == "categories" and types_cut]
        if len(wire(result)) <= budget:
            return result
    warnings = result.get("warnings")
    if isinstance(warnings, dict):
        result["warnings"] = dict(count=warnings.get("count"))
    for key in ("rooms_by_level", "openings", "skipped"):
        if len(wire(result)) > budget and isinstance(result.get(key), dict):
            result[key + "_more"] = len(result[key])
            result[key] = {}
    return result


def rows(summary, section):
    value = (summary or {}).get(SECTIONS[section])
    return value if isinstance(value, list) else []
