"""Run with uv run scripts/check_helpers.py on an open small Revit test project.

Include a movable straight basic wall with computed area, a floor type in OST_Floors
and a material. The level with the most basic walls has seven wall figures and a
straight exterior corner. An optional room separation line in the fixture enables
the merge check for CircuitLoops and BoundaryOffsetsMm. Each such line must split
a figure on that level into two. Every probe rolls back.
Ctrl+C stops the run.
"""
import asyncio
import json
import math
import re
import sys

from revit_harness import cli, helpers, written_code
from revit_harness.service import Service

if __package__:
    from . import check_geometry_helpers
else:
    import check_geometry_helpers


WALLS = """var wall = new FilteredElementCollector(document).OfClass(typeof(Wall))
    .Cast<Wall>().FirstOrDefault(w => w.WallType.Kind == WallKind.Basic && """
WALL = WALLS + """w.Location is Autodesk.Revit.DB.LocationCurve)
    ?? throw new InvalidOperationException("Need a basic wall with a location curve.");
"""
STRAIGHT_WALL = WALLS + """LocationCurve(w) is Line)
    ?? throw new InvalidOperationException("Need a basic wall with a straight location curve.");
var normal = XYZ.BasisZ.CrossProduct(((Line)LocationCurve(wall)).Direction).Normalize();
"""
BASIC = """var basic = new FilteredElementCollector(document).OfClass(typeof(WallType))
    .Cast<WallType>().FirstOrDefault(t => t.Kind == WallKind.Basic)
    ?? throw new InvalidOperationException("No basic wall type loaded.");
"""
COPIES = BASIC + """var floorType = new FilteredElementCollector(document).OfCategory(BuiltInCategory.OST_Floors).OfClass(typeof(FloorType))
    .Cast<FloorType>().FirstOrDefault(t => t.GetCompoundStructure() != null)
    ?? throw new InvalidOperationException("Need a floor type with a compound structure.");
var label = "Probe " + Guid.NewGuid().ToString("N");
var wallCopy = DuplicateType(basic, label + " wall");
var floorCopy = DuplicateType(floorType, label + " floor");
"""
MATERIAL = """var mat = (Material)new FilteredElementCollector(document).OfClass(typeof(Material)).FirstElement()
    ?? throw new InvalidOperationException("No material in the project.");
"""
POINTS = """var a = XYZ.Zero;
var b = XYZ.BasisX;
var c = XYZ.BasisY;
"""
RECT = "0, 0, 2000, 0, 2000, 1000, 0, 1000"
FIXTURE_LEVEL = """var groups = new FilteredElementCollector(document).OfClass(typeof(Wall)).Cast<Wall>()
    .Where(w => w.WallType.Kind == WallKind.Basic && w.LevelId != ElementId.InvalidElementId)
    .GroupBy(w => w.LevelId).OrderByDescending(g => g.Count()).Take(2).ToArray();
if (groups.Length == 0) throw new InvalidOperationException("No level with basic walls.");
if (groups.Length == 2 && groups[0].Count() == groups[1].Count())
    throw new InvalidOperationException("Tie for most basic walls on a level.");
var walls = groups[0];
var level = (Level)document.GetElement(walls.Key);
"""
# Measure the committed split at the centre line. Offset only the wall figures.
CIRCUIT_BASE = FIXTURE_LEVEL + """var rooms = new FilteredElementCollector(document).OfCategory(BuiltInCategory.OST_Rooms).ToElementIds();
var lineIds = new FilteredElementCollector(document).OfCategory(BuiltInCategory.OST_RoomSeparationLines)
    .WhereElementIsNotElementType().ToElementIds().Select(id => id.Value).ToArray();
var split = CircuitLoops(document, level, SpatialElementBoundaryLocation.Center);
var segments = split.sources.SelectMany((row,i) => row.Where(s => s.source == "separation").Select(s => (loop:i+1, id:s.id.Value))).ToList();
if (!split.complete || split.wallsOnly != (lineIds.Length == 0) || split.merges.Any()
    || split.linkSegments != 0 || split.otherSegments != 0 || split.separationSegments != segments.Count
    || segments.Count != 2 * lineIds.Length || split.reasons.Count != lineIds.Length
    || lineIds.Any(id => segments.Where(s => s.id == id).Select(s => s.loop).Distinct().Count() != 2
        || !split.reasons.Contains($"2 loops share a room separation line {id}."))
    || split.sources.Count != split.loops.Count || split.sourceCounts.Count != split.loops.Count
    || !split.loops.Select((loop,i) => !loop.IsOpen() && loop.Count() == split.sources[i].Count
        && split.sourceCounts[i].All(kv => kv.Value == split.sources[i].Count(s => s.source == kv.Key))).All(x => x))
    throw new InvalidOperationException("Unexpected circuit sources: " + string.Join("; ", split.reasons));
var result = lineIds.Length == 0 ? split :
    CircuitLoops(document, level, SpatialElementBoundaryLocation.Center, mergeAcrossSeparation: true);
if (!result.merges.SelectMany(m => m.lineIds).OrderBy(id => id).SequenceEqual(lineIds.OrderBy(id => id))
    || result.merges.Any(m => m.loops.Length != m.lineIds.Length + 1
        || !new HashSet<int>(m.loops).SetEquals(segments.Where(s => m.lineIds.Contains(s.id)).Select(s => s.loop)))
    || result.sources.SelectMany(row => row).Any(s => s.source != "wall"))
    throw new InvalidOperationException("Unexpected merge: " + string.Join("; ", result.reasons));
var after = new FilteredElementCollector(document).OfCategory(BuiltInCategory.OST_Rooms).ToElementIds();
if (!new HashSet<ElementId>(rooms).SetEquals(after)) throw new InvalidOperationException("Room ids changed.");
var warnings = new List<string>();
double Area(CurveLoop loop)
{
    var slab = GeometryCreationUtilities.CreateExtrusionGeometry(new[] { loop }, XYZ.BasisZ, Ft(10));
    return Math.Abs(slab.Volume) / Ft(10) * 0.09290304;
}
var centreAreasM2 = result.loops.Select(Area).ToArray();
"""
CIRCUIT_RESULT = """var value = new { result.complete, result.wallsOnly, result.reasons, result.separationSegments, result.location,
    result.locationText, lineIds, merged = result.merges.Select(m => m.loops).ToArray(), count = result.loops.Count,
    beforeAreasM2 = split.loops.Select(Area).ToArray(), centreAreasM2, areasM2 = Areas(), to, warnings };"""
# Keep the clean reference in its own rollback probe. Including the circuit helpers
# in the column case would exceed the combined source limit.
REFERENCE = FIXTURE_LEVEL + """var rooms = CircuitLoops(document, level, SpatialElementBoundaryLocation.Center);
if (!rooms.complete || rooms.loops.Count == 0)
    throw new InvalidOperationException("Incomplete centre-line circuits: " + string.Join("; ", rooms.reasons));
double height = Ft(10);
Solid Extrude(CurveLoop loop) => GeometryCreationUtilities.CreateExtrusionGeometry(new[] { loop }, XYZ.BasisZ, height);
double Area(CurveLoop loop) => Math.Abs(Extrude(loop).Volume) / height;
var union = rooms.loops.Select(Extrude).Aggregate((a, b) =>
    BooleanOperationsUtils.ExecuteBooleanOperation(a, b, BooleanOperationsType.Union));
var bottoms = union.Faces.OfType<PlanarFace>().Where(f => f.FaceNormal.Z < -0.99999999).ToList();
if (bottoms.Count != 1) throw new InvalidOperationException("Expected one connected room footprint.");
var outline = FaceLoops(bottoms[0]).OrderByDescending(Area).FirstOrDefault()
    ?? throw new InvalidOperationException("Room union has no outline.");

// Match the original segments, since union can merge adjacent collinear wall edges.
var exterior = new HashSet<ElementId>();
for (int i = 0; i < rooms.loops.Count; i++)
{
    int j = 0;
    foreach (var curve in rooms.loops[i])
    {
        var source = rooms.sources[i][j++];
        var mid = curve.Evaluate(0.5, true);
        if (!outline.Any(edge => edge.Distance(mid) < 1e-6)) continue;
        if (!(document.GetElement(source.id) is Wall wall) || wall.LevelId != level.Id || wall.WallType.Kind != WallKind.Basic)
            throw new InvalidOperationException("Room outline is not bounded by basic walls on this level.");
        exterior.Add(wall.Id);
    }
}
if (exterior.Count == 0) throw new InvalidOperationException("No walls found on the room outline.");
// The fixture reference assumes exterior walls of one width. Interior partitions may differ.
var widths = walls.Where(w => exterior.Contains(w.Id)).Select(w => w.Width).Distinct().ToArray();
if (widths.Length != 1)
    return new { checkDoc, value = new { skip = "Exterior walls on the room outline have different widths." } };
var outside = OffsetLoop(outline, Mm(widths[0] / 2));
var columnType = new[] { BuiltInCategory.OST_StructuralColumns, BuiltInCategory.OST_Columns }.SelectMany(c =>
    new FilteredElementCollector(document).OfCategory(c).OfClass(typeof(FamilySymbol)).Cast<FamilySymbol>()).FirstOrDefault();
var value = new { referenceM2 = Area(outside) * 0.09290304, levelId = level.Id.Value,
    columnTypeId = columnType?.Id.Value,
    verticesMm = outside.Select(c => c.GetEndPoint(0)).Select(p => new[] { Mm(p.X), Mm(p.Y) }).ToArray(),
    exteriorIds = exterior.Select(id => id.Value).ToArray(), width = widths[0] };
"""
CORNER = """var ends = exterior.Where(w => LocationCurve(w) is Line l && l.Length > Ft(1500))
  .SelectMany(w => new[] {0,1}.Select(k => (wall:w, end:k, line:(Line)LocationCurve(w)))).ToArray();
var corner = (from a in ends from b in ends
  let p = a.line.GetEndPoint(a.end)
  let v = p-b.line.GetEndPoint(b.end)
  where Math.Abs(a.line.Direction.DotProduct(b.line.Direction)) < 1e-6 && new XYZ(v.X,v.Y,0).GetLength() < Ft(10)
  orderby a.line.Length descending, b.line.Length descending
  select new { a, b, p }).FirstOrDefault()
  ?? throw new InvalidOperationException("Need a square corner over 1500 mm.");
var legs = new[] {corner.a,corner.b};
"""
SHORTEN = """foreach (var x in legs)
{
  var far = x.line.GetEndPoint(1-x.end);
  var dir = (far-corner.p).Normalize();
  var near = corner.p + dir*retreat(dir);
  WallUtils.DisallowWallJoinAtEnd(x.wall,x.end);
  ((Autodesk.Revit.DB.LocationCurve)x.wall.Location).Curve =
    x.end == 0 ? Line.CreateBound(near,far) : Line.CreateBound(far,near);
}
document.Regenerate();
"""
COLUMN_TYPE = """var symbol = document.GetElement(columnTypeId) as FamilySymbol;
if (symbol == null) return new { checkDoc, value = new { skip = "No column type loaded." } };
if (!symbol.IsActive) { symbol.Activate(); document.Regenerate(); }
var kind = (BuiltInCategory)symbol.Category.Id.Value == BuiltInCategory.OST_StructuralColumns
    ? Autodesk.Revit.DB.Structure.StructuralType.Column : Autodesk.Revit.DB.Structure.StructuralType.NonStructural;
"""
COLUMN = COLUMN_TYPE + """var elevation = level.ProjectElevation;
double Reach(List<Solid> slabs,XYZ dir) => slabs.SelectMany(s => s.Edges.Cast<Edge>()).SelectMany(e => e.Tessellate())
  .Max(p => (p-corner.p).DotProduct(dir));
var center = corner.p;
foreach (var x in legs)
{
  var dir = (x.line.GetEndPoint(1-x.end)-corner.p).Normalize();
  var other = x.wall.Id == corner.a.wall.Id ? corner.b.wall : corner.a.wall;
  center += dir*Reach(PlanFootprint(other,Transform.Identity,elevation).slabs,dir);
}
var column = document.Create.NewFamilyInstance(center, symbol, level, kind);
document.Regenerate();
var plan = PlanFootprint(column, Transform.Identity, elevation);
bool columnByBox = plan.footprint == "box";
double retreat(XYZ dir) => Reach(plan.slabs,dir)-Ft(2);
"""
# Keep room for the fixture wall ids under the combined source limit.
BOUNDARY = """var r = OuterBoundary(document, level, false);
var value = new { r.status, r.confidence, r.advice, r.components, r.complete, r.used, r.skipped, r.unread,
    r.failed, r.failure, r.skippedComponents, outerCount = r.outer.Count,
    r.bridges, r.gaps, referenceM2, numbers = r.numbers.Where(p=>p.Key != "pairs").ToDictionary(p=>p.Key,p=>p.Value) };"""
SHORTENED = CORNER + "double retreat(XYZ dir) => Ft(400);\n" + SHORTEN
OUTLINE = BOUNDARY.replace(
    "referenceM2,", """referenceM2,
    verticesMm = r.outer.SelectMany(l => l).Select(c => c.GetEndPoint(0)).Select(p => new[] { Mm(p.X), Mm(p.Y) }).ToArray(),""")
BRIDGED = OUTLINE.replace("level, false)", "level, false, gapMm: 600)")
# A fresh level isolates a single ring from the fixture's other enclosed rooms.
# Shorten one side and keep a stub on the far side of the missing span.
RING = """var z = new FilteredElementCollector(document).OfClass(typeof(Level)).Cast<Level>().Max(l => l.ProjectElevation) + 100;
var level = Level.Create(document,z);
Level.Create(document,z+12);
var type = exterior[0].WallType;
XYZ P(double x, double y = 0) => new XYZ(x,y,z);
Wall Side(XYZ a, XYZ b) => Wall.Create(document,Line.CreateBound(a,b),type.Id,level.Id,10,0,false,false);
var span = Side(P(0),P(40));
void CloseRing(double overhang)
{
    // Extend only the perpendicular walls to fill the four unjoined corners.
    Side(P(40,-overhang),P(40,30+overhang));
    Side(P(40,30),P(0,30));
    Side(P(0,30+overhang),P(0,-overhang));
    document.Regenerate();
}
"""
REMOVE_SPAN = """WallUtils.DisallowWallJoinAtEnd(span,1);
((Autodesk.Revit.DB.LocationCurve)span.Location).Curve = Line.CreateBound(P(0),P(left));
WallUtils.DisallowWallJoinAtEnd(Side(P(right),P(40)),0);
document.Regenerate();
"""
COLUMN_GAP = RING + "CloseRing(0);\n" + COLUMN_TYPE + """double left = 12, right = 28;
var columns = new[] { left,right }.Select(x => document.Create.NewFamilyInstance(P(x),symbol,level,kind).Id.Value.ToString()).ToArray();
document.Regenerate();
var intact = OuterBoundary(document, level, false);
var before = new { intact.status, intact.confidence, intact.complete, intact.failed, intact.advice };
""" + REMOVE_SPAN + BOUNDARY.replace("referenceM2,", "referenceM2, columns, before,")
OPEN_CORE = RING + """double left = 20, right = left + Ft(400), w = type.Width/2;
CloseRing(w);
var coreIds = new[] { Side(P(16,11),P(24,11)), Side(P(24,11-w),P(24,19+w)),
    Side(P(24,19),P(16,19)), Side(P(16,19+w),P(16,11-w)) }.Select(wall => wall.Id.Value.ToString()).ToArray();
""" + REMOVE_SPAN + BOUNDARY.replace("referenceM2,", "referenceM2, coreIds,")
STRAIGHT = RING + """double left = 20, right = left + Ft(400), w = type.Width/2;
CloseRing(w);
referenceM2 = (40+2*w)*(30+2*w)*0.09290304;
var expectedVerticesMm = new[] { P(-w,-w),P(40+w,-w),P(40+w,30+w),P(-w,30+w) }
    .Select(p => new[] { Mm(p.X),Mm(p.Y) }).ToArray();
""" + REMOVE_SPAN + BRIDGED.replace("referenceM2,", "referenceM2, expectedVerticesMm,")
CASES = {
    "shortened_corner": (SHORTENED + BOUNDARY, ["OuterBoundary", "LocationCurve"], "shortened"),
    "shortened_corner_bridged": (SHORTENED + BRIDGED, ["OuterBoundary", "LocationCurve"], "bridged"),
    "straight_bridged": (STRAIGHT, ["OuterBoundary"], "straight"),
    "missing_span_between_columns": (COLUMN_GAP, ["OuterBoundary"], "band"),
    "core_inside_open_perimeter": (OPEN_CORE, ["OuterBoundary"], "core"),
    "deleted_wall": (CORNER + "document.Delete(corner.a.wall.Id);\ndocument.Regenerate();\n" + BOUNDARY,
                     ["OuterBoundary", "LocationCurve"], "deleted"),
    "column_corner": (CORNER + COLUMN + SHORTEN + BOUNDARY.replace(
        "referenceM2,", "referenceM2, columnId = column.Id.Value.ToString(), columnByBox,"),
                      ["OuterBoundary", "LocationCurve"], "column"),
}
SPLIT_EDGE = """var split = LoopOf(0,0,1000,0,2000,0,2000,1000,0,1000);
var widths = new double[] { 100,0,100,100,100 };
var stepped = OffsetLoopEach(split,widths);
var step = stepped.ElementAt(1);
if (stepped.IsOpen() || !stepped.HasPlane() || stepped.Count() != 6 ||
    step.GetEndPoint(0).DistanceTo(Pt(1000,-100)) > 1e-9 || step.GetEndPoint(1).DistanceTo(Pt(1000,0)) > 1e-9)
    throw new InvalidOperationException("Expected a perpendicular step from 100 mm to the centre line.");
"""
STOREY = """var levels = new FilteredElementCollector(document).OfClass(typeof(Level)).Cast<Level>()
    .OrderBy(l => l.ProjectElevation).ToList();
Level lower = null, upper = null;
var members = new List<ElementId>();
foreach (var level in levels)
{
    upper = levels.FirstOrDefault(l => l.ProjectElevation > level.ProjectElevation);
    if (upper == null) break;
    members = LevelElements(document, level);
    if (members.Count > 0) { lower = level; break; }
}
if (lower == null)
    return new { checkDoc, value = new { skip = "Need two distinct levels with elements on the lower level." } };
"""
HOST_TIMING = """
var sample = new FilteredElementCollector(document).OfClass(typeof(Wall)).Cast<Wall>()
    .Where(w => (w.Location as LocationCurve)?.Curve?.IsBound == true).Take(500).ToList();
if (sample.Count < 500) return new { checkDoc, value = new { skip = "Need 500 walls with bounded curves." } };
var walls = sample.GroupBy(w => w.LevelId.Value).ToDictionary(g => g.Key, g => g.ToList());
var points = sample.Select(w => new { id = w.Id, level = w.LevelId.Value,
    point = ((LocationCurve)w.Location).Curve.Evaluate(0.5, true) }).ToList();
var started = DateTime.UtcNow;
int found = 0;
foreach (var item in points)
    if (HostWallAt(walls, item.level, item.point, "sample") != null) found++;
var split = DateTime.UtcNow;
foreach (var item in points)
    if (document.GetElement(item.id) != null) found++;
var value = new { hostWallAtMs = (split - started).TotalMilliseconds,
                  getElementMs = (DateTime.UtcNow - split).TotalMilliseconds, found };
"""

CHECKS = {
    "HostWallAt": ("""var level = new FilteredElementCollector(document).OfClass(typeof(Level)).Cast<Level>().First();
var start = new XYZ(0, 0, 0);
var wall = Wall.Create(document, Line.CreateBound(start, new XYZ(10, 0, 0)), level.Id, false);
var walls = new Dictionary<long, List<Wall>> { [level.Id.Value] = new List<Wall> { wall } };
var value = HostWallAt(walls, level.Id.Value, new XYZ(5, 0, 0), level.Name).Id == wall.Id;""", [], True),
    "IsCreated": ("var value = IsCreated(Level.Create(document, 1001.0)) && !IsCreated(null);", [], True),
    "TryEach": ("""var ids = new List<ElementId>();
var result = TryEach(document, new[] { 1, 2, 3, 4 }, i => {
    var level = Level.Create(document, 1000.0 + i);
    ids.Add(level.Id);
    if (i == 2) return null;
    if (i == 3) throw new InvalidOperationException("wrong level");
    return level;
});
var failed = (List<Dictionary<string, object>>)result["failed"];
var value = (int)result["rows"] == 4 && ids.Count == 4 && !result.ContainsKey("warned") &&
    ((List<object>)result["hosted"]).Count == 0 &&
    ((List<long>)result["created"]).SequenceEqual(new[] { ids[0].Value, ids[3].Value }) &&
    ids.Select(id => document.GetElement(id) != null).SequenceEqual(new[] { true, false, false, true }) &&
    failed.Count == 2 && (string)failed[0]["check"] == "not_created" && (int)failed[0]["index"] == 1 &&
    (string)failed[1]["row"] == "3" && (string)failed[1]["check"] == "exception" &&
    (string)failed[1]["error"] == "wrong level";""", [], True),
    "LevelElements": (STOREY + """var value = members.Distinct().Count() == members.Count &&
    members.Select(id => document.GetElement(id)).All(e => e != null && !e.ViewSpecific &&
        !(e is Level || e is Grid || e is View || e is IndependentTag));""", [], True),
    "CopyToLevel": (STOREY + """var source = members.FirstOrDefault(id => document.GetElement(id) is Wall) ?? members.First();
var copied = CopyToLevel(document, new[] { source }, lower, upper);
var target = new HashSet<ElementId>(LevelElements(document, upper));
var value = copied.Any(target.Contains) && !copied.Intersect(members).Any()
    && copied.All(id => document.GetElement(id) != null);""", ["LevelElements"], True),
    "TopsNotAtALevel": (STOREY + """var expected = new HashSet<ElementId>();
foreach (var id in members)
{
    var e = document.GetElement(id);
    var category = (BuiltInCategory?)e.Category?.Id.Value;
    if (category == BuiltInCategory.OST_Walls)
    {
        var top = e.get_Parameter(BuiltInParameter.WALL_HEIGHT_TYPE)?.AsElementId();
        if (!(document.GetElement(top ?? ElementId.InvalidElementId) is Level) ||
            (e.get_Parameter(BuiltInParameter.WALL_TOP_OFFSET)?.AsDouble() ?? 0) != 0) expected.Add(id);
    }
    else if ((category == BuiltInCategory.OST_Columns || category == BuiltInCategory.OST_StructuralColumns)
        && (e.get_Parameter(BuiltInParameter.FAMILY_TOP_LEVEL_OFFSET_PARAM)?.AsDouble() ?? 0) != 0) expected.Add(id);
}
var flagged = TopsNotAtALevel(document, members);
var value = expected.SetEquals(flagged) && expected.Count == flagged.Count;""", ["LevelElements"], True),
    "PlanFootprint": (WALL + """var z = ((Level)document.GetElement(wall.LevelId)).ProjectElevation;
var plan = PlanFootprint(wall, Transform.Identity, z);
var value = plan.footprint == "top" && !plan.partialTop && plan.slabs.Any() && plan.slabs.All(s =>
    s.Faces.OfType<PlanarFace>().Any(f => f.FaceNormal.Z < -0.99999999 && Math.Abs(f.Origin.Z-z) < 1e-6));""", [], True),
    "ElementSolids": (WALL + """var solids = ElementSolids(wall, Transform.Identity);
var value = solids.Any() && solids.All(s => s.Volume != 0);""", [], True),
    "LinkedElements": ("""var links = new FilteredElementCollector(document).OfClass(typeof(RevitLinkInstance))
    .Cast<RevitLinkInstance>().ToList();
if (!links.Any()) return new { checkDoc, value = new { skip = "not verified: no link in the project" } };
var direct = links.Where(link => !((RevitLinkType)document.GetElement(link.GetTypeId())).IsNestedLink
    && link.GetLinkDocument() != null).ToList();
var count = direct.Sum(link =>
    new FilteredElementCollector(link.GetLinkDocument()).OfCategory(BuiltInCategory.OST_Walls)
        .WhereElementIsNotElementType().ToElementIds().Count);
if (count == 0) return new { checkDoc, value = new { skip = "not verified: no loaded link with walls" } };
var unread = new List<string>();
var rows = LinkedElements(document, BuiltInCategory.OST_Walls, unread).ToList();
var value = count == rows.Count && links.Except(direct).All(l => unread.Any(s => s.StartsWith(l.Id.Value + ": ")))
    && direct.All(l => new FilteredElementCollector(l.GetLinkDocument()).OfClass(typeof(RevitLinkInstance))
        .All(child => unread.Contains(l.Id.Value + ":" + child.Id.Value + ": nested link")))
    && rows.Select(x => x.key).Distinct().Count() == rows.Count && rows.All(x => x.transform != null);""", [], True),
    "UnionStatus": (FIXTURE_LEVEL + """var probe = UnionStatus(document, level, false);
var value = new { probe.status, probe.confidence, probe.advice, probe.complete, probe.components,
    probe.skipped, probe.unread, probe.numbers, probe.failed, probe.failure, probe.skippedComponents,
    probe.bridges, probe.remaining, gapCount = probe.gaps.Count };""", [], "probe"),
    "OuterBoundary": (OUTLINE, [], "enclosed"),
    "LoopRoles": (WALL + f"""var outside = LoopOf({RECT});
var hole = LoopOf(300,300,700,300,700,700,300,700);
var island = LoopOf(400,400,600,400,600,600,400,600);
outside.Flip();
var loops = new[] {{ hole, island, outside }};
var offsets = BoundaryOffsetsMm(document, Enumerable.Repeat(wall.Id,4).ToList(), "outer", loops, 0);
var value = offsets.outerLoop || offsets.mm.Any(x => x <= 0) ? null : LoopRoles(loops);""",
                  ["LoopOf", "BoundaryOffsetsMm"], [False, True, True]),
    "RoomLoops": (FIXTURE_LEVEL + """var circuit = document.get_PlanTopology(level).Circuits.Cast<PlanCircuit>().FirstOrDefault()
    ?? throw new InvalidOperationException("No plan circuit on the fixture level.");
var point = circuit.GetPointInside();
var room = circuit.IsRoomLocated ? document.GetRoomAtPoint(new XYZ(point.U, point.V, level.ProjectElevation + 1))
    : document.Create.NewRoom(null, circuit);
var finish = RoomLoops(room);
var center = RoomLoops(room, SpatialElementBoundaryLocation.Center);
var phase = document.Phases.Cast<Phase>().LastOrDefault() ?? throw new InvalidOperationException("No project phase.");
var missing = RoomLoops(document.Create.NewRoom(phase));
var value = finish.complete && center.complete && finish.loops.Count > 0 && !missing.complete && missing.reasons.Any()
    && finish.outerLoop.Count == finish.loops.Count && finish.outerLoop.Any(x => x)
    && finish.loops.Select((loop, i) => !loop.IsOpen() && loop.Count() == finish.sources[i].Count).All(x => x)
    && center.sources.SelectMany(row => row).Any(s => document.GetElement(s.id) is Wall);""", [], True),
    "FaceLoops": (f"""var outer = LoopOf({RECT});
var hole = LoopOf(200, 200, 200, 400, 400, 400, 400, 200);
var solid = GeometryCreationUtilities.CreateExtrusionGeometry(new[] {{ outer, hole }}, XYZ.BasisZ, 1);
var bottoms = solid.Faces.OfType<PlanarFace>().Where(f => f.FaceNormal.Z < -0.999).ToList();
if (bottoms.Count != 1) throw new InvalidOperationException("Expected one bottom face on the test extrusion.");
var value = FaceLoops(bottoms[0]).Where(x => !x.IsOpen()).Select(x => x.GetExactLength() * 304.8).OrderBy(x => x).ToArray();""",
                  ["LoopOf"], [800, 6000]),
    "CircuitLoops": (CIRCUIT_BASE + """var to = "centre";
double[] Areas() => centreAreasM2;
""" + CIRCUIT_RESULT, [], "circuits"),
    "BoundaryOffsetsMm": (CIRCUIT_BASE + """var to = "outer";
double[] Areas() => result.loops.Select((loop, i) =>
{
    var row = result.sources[i];
    var ids = row.Select(s => s.id).ToList();
    var rings = new[] { loop };
    var (mm,outerLoop) = BoundaryOffsetsMm(document, ids, to, rings, 0, row.Select(s => s.linkElementId).ToList(), warnings);
    var inner = BoundaryOffsetsMm(document, ids, "inner", rings, 0).mm;
    if (loop.IsOpen() || row.Count != loop.Count() || row.Any(s => s.source != "wall")
        || result.sourceCounts[i]["wall"] != row.Count || mm.Any(x => x <= 0)
        || !outerLoop || !mm.SequenceEqual(inner.Select(x => -x)) || BoundaryOffsetsMm(document, ids, "centre", rings, 0).mm.Any(x => x != 0))
        throw new InvalidOperationException("Unexpected wall sources or offsets at loop " + (i+1));
    return Area(OffsetLoopEach(loop, mm));
}).ToArray();
""" + CIRCUIT_RESULT, ["CircuitLoops", "OffsetLoopEach"], "wall_figures"),
    "OffsetLoopOn": (WALLS + """w.Location is Autodesk.Revit.DB.LocationCurve lc && lc.Curve is Line);
var face = ElementSolids(wall, Transform.Identity).SelectMany(s => s.Faces.OfType<PlanarFace>())
    .Where(f => Math.Abs(f.FaceNormal.Z) < 1e-9).OrderByDescending(f => f.Area).FirstOrDefault()
    ?? throw new InvalidOperationException("Need a straight wall with a vertical face.");
var p = face.Origin;
var x = face.XVector.Normalize() * 2;
var y = face.YVector.Normalize();
var normal = face.FaceNormal;
CurveLoop Polygon(params XYZ[] ps) => CurveLoop.Create(ps.Select((q,i) =>
    (Curve)Line.CreateBound(q, ps[(i+1)%ps.Length])).ToList());
double Area(CurveLoop loop) => Math.Abs(GeometryCreationUtilities.CreateExtrusionGeometry(new[] { loop },normal,1).Volume);
var profile = Polygon(p, p+x, p+x+y, p+y);
var plan = LoopOf(0, 0, 2000, 0, 2000, 1000, 0, 1000);
var lengths = new List<double>();
for (int i = 0; i < 2; i++)
{
    double area = Area(profile);
    if (Area(OffsetLoopOn(profile,30.48,normal)) <= area || Area(OffsetLoopOn(profile,-30.48,-normal)) >= area)
        throw new InvalidOperationException("Wrong side on the wall plane.");
    lengths.Add(OffsetLoopOn(plan,100,XYZ.BasisZ).GetExactLength()*304.8);
    profile.Flip();
    plan.Flip();
}
bool Reject(CurveLoop loop, XYZ n, string why)
{
    try { OffsetLoopOn(loop,10,n); return false; }
    catch (ArgumentException ex) { return ex.Message.Contains(why); }
}
var open = CurveLoop.Create(new Curve[] { Line.CreateBound(p,p+x) });
var value = Reject(profile,XYZ.BasisZ,"parallel") && Reject(open,null,"open")
    && Reject(Polygon(p,p+x,p+x+y+normal,p+y),null,"non-planar") && Area(OffsetLoopOn(profile,30.48,null)) > 2
    ? lengths : null;""", ["ElementSolids", "LoopOf"], [6800, 6800]),
    "OffsetLoopEachOn": (SPLIT_EDGE.replace("OffsetLoopEach(split,widths)", "OffsetLoopEachOn(split,widths,null)") + """var x = XYZ.BasisX;
var z = XYZ.BasisZ;
var profile = CurveLoop.Create(new Curve[] { Arc.Create(x,-x,z), Line.CreateBound(-x,x) });
var mm = new double[] { 30.48, 15.24 };
var outer = OffsetLoopEachOn(profile,mm,XYZ.BasisY);
bool rejected = false;
try { OffsetLoopEachOn(profile,mm,z); }
catch (ArgumentException ex) { rejected = ex.Message.Contains("parallel"); }
profile.Flip();
var reverse = OffsetLoopEachOn(profile,profile.Select(c => c is Arc ? 30.48 : 15.24).ToList(),null);
var value = rejected && !outer.IsOpen() && !reverse.IsOpen()
    ? new[] { outer.OfType<Arc>().Single().Radius, reverse.OfType<Arc>().Single().Radius,
        outer.OfType<Line>().Single().GetEndPoint(0).Z } : null;""", ["LoopOf"], [1.1, 1.1, -0.05]),
    "OffsetCurve": (POINTS + """var line = OffsetCurve(Line.CreateBound(a, b), 30.48, XYZ.BasisZ);
var arc = OffsetCurve(Arc.Create(b, -b, c), 30.48, XYZ.BasisZ);
var value = new[] { line.GetEndPoint(0).Y, ((Arc)arc).Radius };""", [], [-0.1, 1.1]),
    "SplitCurve": (POINTS + """var arc = Arc.Create(b, -b, c);
var halves = SplitCurve(arc, c + XYZ.BasisZ);
bool rejected = false;
try { SplitCurve(arc, b); }
catch (System.ArgumentException ex) { rejected = ex.Message.Contains("end"); }
var value = rejected && halves.All(x => x is Arc) ? halves.Select(x => x.Length).ToArray() : null;""",
                   [], [math.pi / 2, math.pi / 2]),
    "JoinLoop": (POINTS + """var edges = new Curve[] {
    Arc.Create(b, -b, c), Line.CreateBound(a, b), Line.CreateBound(a, -b + 0.001 * c) };
bool rejected = false;
try { JoinLoop(edges, 0.1); }
catch (System.ArgumentException ex) { rejected = ex.Message.Contains("close"); }
var chain = JoinLoop(edges, 0.5);
var value = rejected && !chain.IsOpen() ? chain.GetExactLength() : -1;""", [], math.pi + 2),
    "OffsetLoopEach": (SPLIT_EDGE + f"""var original = LoopOf({RECT});
var outer = OffsetLoopEach(original, new double[] {{ 50, 100, 150, 200 }});
var semi = CurveLoop.Create(new Curve[] {{ Arc.Create(XYZ.BasisX, -XYZ.BasisX, XYZ.BasisY),
    Line.CreateBound(-XYZ.BasisX, XYZ.BasisX) }});
var arcLoop = OffsetLoopEach(semi, new double[] {{ 30.48, 15.24 }});
var arcs = arcLoop.OfType<Arc>().ToList();
if (arcs.Count != 1) throw new InvalidOperationException("Expected one arc in the offset semicircle.");
var value = new[] {{ outer.IsOpen() ? -1 : outer.GetExactLength() * 304.8,
    arcLoop.IsOpen() ? -1 : arcs[0].Radius }};""", ["LoopOf"], [7000, 1.1]),
    "CopyBy": (STRAIGHT_WALL + """var before = LocationCurve(wall).Evaluate(0.5,true);
var ids = CopyBy(document, wall.Id, 500 * normal.X, 500 * normal.Y, 0);
document.Regenerate();
var copy = ids.Where(id => id != wall.Id).Select(id => document.GetElement(id)).OfType<Wall>().Single();
var shift = LocationCurve(copy).Evaluate(0.5,true)-before;
var value = new[] { Mm(shift.DotProduct(normal)), Mm(shift.Z) };""", ["LocationCurve", "Mm"], [500, 0]),
    "MoveBy": (STRAIGHT_WALL + """var before = LocationCurve(wall).GetEndPoint(0);
MoveBy(document, wall.Id, 100 * normal.X, 100 * normal.Y, 0);
document.Regenerate();
var value = (LocationCurve(wall).GetEndPoint(0) - before).DotProduct(normal) * 304.8;""", ["LocationCurve"], 100),
    "SetLocationCurve": (WALL + """var target = OffsetCurve(LocationCurve(wall), 100, XYZ.BasisZ);
bool rejected = false;
try { SetLocationCurve(document.ActiveView, target); }
catch (System.ArgumentException ex) { rejected = ex.Message.Contains("no location curve"); }
SetLocationCurve(wall, target);
document.Regenerate();
var value = rejected && LocationCurve(wall).Project(target.Evaluate(0.5, true)).XYZPoint
    .DistanceTo(target.Evaluate(0.5, true)) < 1e-6;""", ["OffsetCurve", "LocationCurve"], True),
    "TypeOfCategory": ("""var seeds = TypeOfCategory<FloorType>(document, BuiltInCategory.OST_Floors);
var value = seeds.Count > 0 && seeds.All(t => (BuiltInCategory)t.Category.Id.Value == BuiltInCategory.OST_Floors);""",
                       [], True),
    "Mm": ("var value = Mm(2);", [], 609.6),
    "Ft": ("var value = Ft(1524);", [], 5),
    "IdOf": ("var value = IdOf(document.ActiveView) == document.ActiveView.Id.Value;", [], True),
    "ById": ("var value = ById(document, document.ActiveView.Id.Value).Id == document.ActiveView.Id;", [], True),
    "Pt": ("var value = Pt(304.8, 609.6).DistanceTo(new XYZ(1, 2, 0));", [], 0),
    "LoopOf": (f"""var polygon = LoopOf({RECT});
bool rejected = false;
try {{ LoopOf(0, 0, 1000, 0, 1000, 0); }}
catch (System.ArgumentException) {{ rejected = true; }}
var value = rejected && !polygon.IsOpen() ? polygon.GetExactLength() * 304.8 : -1;""", [], 6000),
    "ArcOf": (POINTS + "var value = ArcOf(b, -b, c).Length;", [], math.pi),
    "LoopFrom": (POINTS + """var edges = new List<Curve> { Arc.Create(b, -b, c), Line.CreateBound(-b, b) };
var chain = LoopFrom(edges);
bool rejected = false;
try { LoopFrom(new List<Curve> { edges[0] }); }
catch (System.ArgumentException) { rejected = true; }
var value = rejected && !chain.IsOpen() ? chain.GetExactLength() : -1;""", [], math.pi + 2),
    "OffsetLoop": (f"""var ccw = OffsetLoop(LoopOf({RECT}), 100);
var cw = OffsetLoop(LoopOf(0, 0, 0, 1000, 2000, 1000, 2000, 0), 100);
var value = new[] {{ ccw.GetExactLength() * 304.8, cw.GetExactLength() * 304.8 }};""", ["LoopOf"], [6800, 6800]),
    "LocationCurve": (WALL + "var value = LocationCurve(wall) != null && LocationCurve(document.ActiveView) == null;",
                      [], True),
    "CurveInfo": (POINTS + "var value = CurveInfo(Arc.Create(b, -b, c));", [],
                  {"kind": "arc", "start": [304.8, 0, 0], "end": [-304.8, 0, 0], "mid": [0, 304.8, 0],
                   "centre": [0, 0, 0], "radius": 304.8, "length": math.pi * 304.8}),
    "WallLines": (WALL + """var rows = WallLines(document, document.GetElement(wall.LevelId).Name);
var value = rows.FirstOrDefault() ?? throw new InvalidOperationException("No bounded wall curves on this level.");""", [], "wall"),
    "LevelByName": ("""var level = (Level)new FilteredElementCollector(document).OfClass(typeof(Level)).FirstElement()
    ?? throw new InvalidOperationException("No level in the project.");
var value = LevelByName(document, level.Name).Id == level.Id;""", [], True),
    "TypeByName": (BASIC + "var value = TypeByName<WallType>(document, basic.Name).Id == basic.Id;", [], True),
    "MaterialByName": (MATERIAL + "var value = MaterialByName(document, mat.Name).Id == mat.Id;", [], True),
    "AreaM2": (WALL + """var expected = wall.get_Parameter(BuiltInParameter.HOST_AREA_COMPUTED).AsDouble();
var value = AreaM2(wall) - expected * 0.09290304;""", [], 0),
    "DuplicateType": (COPIES + """var value = new[] {
    wallCopy.Id != basic.Id && DuplicateType(basic, label + " wall").Id == wallCopy.Id,
    floorCopy.Id != floorType.Id && DuplicateType(floorType, label + " floor").Id == floorCopy.Id
};""", [], [True, True]),
    "SetSingleLayer": (COPIES + MATERIAL + """SetSingleLayer(wallCopy, 150, mat.Id);
SetSingleLayer(floorCopy, 200, mat.Id);
var value = new[] { (HostObjAttributes)wallCopy, floorCopy }.Select(t => {
    var layers = t.GetCompoundStructure().GetLayers();
    return layers.Count == 1 && layers[0].MaterialId == mat.Id ? layers[0].Width * 304.8 : -1;
}).ToArray();""", ["DuplicateType"], [150, 200]),
}


SECTIONS = """var shape = DirectShape.CreateElement(document, new ElementId(BuiltInCategory.OST_GenericModel));
bool Check(double step, string kind, double width)
{
    XYZ P(double x, double z) => new XYZ(x,0,z);
    var profile = step > 0
        ? new[] { P(0,0),P(4,0),P(4,step),P(2,step),P(2,4),P(0,4) }
        : new[] { P(0,0),P(4,0),P(2,4) };
    var loop = CurveLoop.Create(profile.Select((p,i) => (Curve)Line.CreateBound(p,profile[(i+1)%profile.Length])).ToList());
    var solid = GeometryCreationUtilities.CreateExtrusionGeometry(new[] { loop },XYZ.BasisY,1);
    shape.SetShape(new GeometryObject[] { solid });
    document.Regenerate();
    var plan = PlanFootprint(shape,Transform.Identity,0);
    return plan.footprint == kind && plan.partialTop == (step > 0) &&
        Math.Abs(plan.slabs.Sum(s => s.Volume)/Ft(50)-width) < 1e-6;
}
var value = Check(3,"section",4) && Check(1,"partialTop",2) && Check(0,"section",3.996);"""
# Both figures claim 80 x 130 mm at the re-entrant corner before clipping.
CHECKS["SlabRegions"] = ("""var a = LoopOf(0,0, 1000,0, 2000,0, 2000,1000, 0,1000);
var b = LoopOf(1000,0, 1000,-1000, 2000,-1000, 2000,0);
List<double> MmList(params double[] values) => values.ToList();
var figures = new[] {
    (a, MmList(80,100,110,90,100), MmList(80,0,110,90,100)),
    (b, MmList(130,120,110,100), MmList(130,120,110,0))
};
bool Check(bool reverse)
{
    var r = SlabRegions(reverse ? figures.Reverse() : figures);
    var t = TilingCheck(r.parts,r.outline);
    var expected = reverse ? new[] { 1.3888, 2.4865 } : new[] { 2.4969, 1.3784 };
    return t.tiles && Math.Abs(t.outlineM2 - 3.8753) < 1e-6 && t.areasM2.Count == 2
        && t.areasM2.Select((area,i) => Math.Abs(area - expected[i]) < 1e-6).All(x => x);
}
var value = Check(false) && Check(true);""", ["LoopOf", "TilingCheck"], True)

# TilingCheck omits pairs at or below its tolerance. Measure all 21 for the strict bound.
SLABS = FIXTURE_LEVEL + """var c = CircuitLoops(document, level, SpatialElementBoundaryLocation.Center, mergeAcrossSeparation: true);
if (!c.complete || c.loops.Count != 7 || c.sources.SelectMany(r => r).Any(s => s.source != "wall"))
    throw new InvalidOperationException("Wall figures: " + string.Join(", ",c.reasons));
int shared = 0;
var r = SlabRegions(c.loops.Select((loop,i) => {
    var ids = c.sources[i].Select(s => s.id).ToList();
    var mm = BoundaryOffsetsMm(document,ids,"exterior",c.loops,i).mm;
    shared += mm.Count(x => x == 0);
    return (loop,ids.Select(id => Mm(((Wall)document.GetElement(id)).Width)/2).ToList(),mm);
}));
var t = TilingCheck(r.parts,r.outline);
var overlapsM2 = r.parts.SelectMany((a,i) => r.parts.Skip(i+1)
    .Select(b => RegionBoolean(a,b,"intersect").Sum(l => LoopAreaM2(l,XYZ.BasisZ)))).ToArray();
var value = new { shared, t.tiles, t.areasM2, t.outlineM2, t.uncoveredM2, t.outsideM2, overlapsM2 };"""
EXTRA = {"host_timing": (HOST_TIMING, ["HostWallAt"], "host_timing"),
         "footprint_sections": (SECTIONS, ["PlanFootprint"], True),
         "non_overlapping_slabs": (SLABS, ["CircuitLoops", "BoundaryOffsetsMm", "SlabRegions", "Mm",
                                          "TilingCheck", "RegionBoolean", "LoopAreaM2"], "slabs")}
SETUP = {"room_reference": (REFERENCE, ["CircuitLoops", "FaceLoops", "OffsetLoop", "Mm"], "reference")}
BOUNDARIES = {"OuterBoundary", *CASES}


def mismatch(path, expected, actual):
    return f"{path} expected {json.dumps(expected)}, actual {json.dumps(actual)}"


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def outline_vertices(points):
    """Drop only subdivisions of a straight side. Preserve every turn in traversal order."""
    if not isinstance(points, list) or len(points) < 3 or any(
            not isinstance(p, list) or len(p) != 2 or not all(map(number, p)) for p in points):
        return []
    corners = []
    for i, b in enumerate(points):
        a, c = points[i-1], points[(i+1) % len(points)]
        if a == b:
            return []
        cross = (b[0]-a[0])*(c[1]-a[1]) - (b[1]-a[1])*(c[0]-a[0])
        if abs(cross) > 1e-6 * math.dist(a, c) or math.dist(a, b) + math.dist(b, c) > math.dist(a, c) + 1e-6:
            corners.append(b)
    return corners


def vertex_difference(value):
    actual = outline_vertices(value.get("verticesMm"))
    expected = outline_vertices(value.get("expectedVerticesMm"))
    n = len(expected)
    if n >= 3 and len(actual) == n and any(
            all(math.dist(p, actual[(start + direction*i) % n]) <= 0.1 for i, p in enumerate(expected))
            for start in range(n) for direction in (1, -1)):
        return None
    return mismatch("value.verticesMm", expected, actual)


def gap_difference(value, case):
    original = value["numbers"].get("gaps")
    count = 2 if case == "deleted" else 1
    if not isinstance(original, list) or len(original) != count:
        return mismatch("value.numbers.gaps", f"{count} measured gaps", original)
    rows = []
    for i, gap in enumerate(original):
        path = f"value.numbers.gaps[{i}]"
        if not isinstance(gap, dict) or not all(isinstance(gap.get(k), str) and gap[k] for k in ("a", "b")):
            return mismatch(path, "element ids at both ends", gap)
        mm = gap.get("mm")
        if not number(mm) or mm <= 0:
            return mismatch(path + ".mm", "positive length", mm)
        target = 400 if case in ("straight", "core") else 424
        if case != "deleted" and abs(mm - target) > 5:
            return mismatch(path + ".mm", f"{target} +/- 5", mm)
        rows.append(dict(a=gap["a"], b=gap["b"], lengthMm=mm))
    if case in ("bridged", "straight"):
        return difference(value.get("bridges"), rows, "value.bridges") or vertex_difference(value)
    if problem := difference(value.get("gaps"), rows, "value.gaps"):
        return problem
    skipped = value.get("skippedComponents")
    if not isinstance(skipped, list) or not skipped or (case == "shortened" and len(skipped) != 1):
        return mismatch("value.skippedComponents", "skipped open component(s)", skipped)
    ids = set()
    for i, component in enumerate(skipped):
        path = f"value.skippedComponents[{i}]"
        keys = component.get("ids") if isinstance(component, dict) else None
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) and k for k in keys):
            return mismatch(path + ".ids", "element ids", keys)
        ids.update(keys)
        incident = [g for g in rows if g["a"] in keys or g["b"] in keys]
        if problem := difference(component.get("gaps"), incident, path + ".gaps"):
            return problem
    if any(g[k] not in ids for g in rows for k in ("a", "b")):
        return mismatch("value.skippedComponents", "all gap ends", skipped)
    failure = value.get("failure")
    if not isinstance(failure, str) or not all(word in failure for word in (
            "perimeter is open", f"({count} gap", "designer's instruction", "length")):
        return mismatch("value.failure", "open perimeter, gap count and instructions", failure)
    rows.sort(key=lambda g: g["lengthMm"])
    for label, gap in (("shortest", rows[0]), ("longest", rows[-1])):
        match = re.search(rf"{label} ([0-9]+(?:[.,][0-9]+)?) mm between elements (\S+) and ([\d:]+)", failure)
        if (not match or abs(float(match[1].replace(",", ".")) - gap["lengthMm"]) > 0.01
                or (match[2], match[3]) != (gap["a"], gap["b"])):
            return mismatch("value.failure", f"{label} gap with length and end elements", failure)


def band_difference(value):
    before = dict(status="enclosed", confidence="simple", complete=True, failed=False, advice="")
    if problem := difference(value.get("before"), before, "value.before"):
        return problem
    n = value["numbers"]
    for key, expected in (("freeEnds", 0), ("gaps", []), ("loopCount", 1)):
        if n.get(key) != expected:
            return mismatch("value.numbers." + key, expected, n.get(key))
    columns = value.get("columns")
    if not isinstance(columns, list) or len(columns) != 2 or not all(isinstance(i, str) for i in columns) or columns[0] == columns[1]:
        return mismatch("value.columns", "two placed columns", columns)
    skipped = value.get("skippedComponents")
    if not isinstance(skipped, list) or len(skipped) != 1 or not isinstance(skipped[0], dict) or not all(
            i in skipped[0].get("ids", []) for i in columns) or skipped[0].get("gaps") != []:
        return mismatch("value.skippedComponents", "one band with both columns and no free ends", skipped)
    if value.get("gaps") != [] or "perimeter is open" not in (value.get("failure") or ""):
        return mismatch("value.failure", "open perimeter with no measured gaps", value.get("failure"))


def core_difference(value):
    ids = value.get("coreIds")
    if not isinstance(ids, list) or len(ids) != 4 or not all(isinstance(i, str) and i for i in ids) or len(set(ids)) != 4:
        return mismatch("value.coreIds", "four distinct core wall ids", ids)

    def is_core(component):
        keys = component.get("ids")
        return isinstance(keys, list) and len(keys) == len(ids) and all(i in keys for i in ids)

    components = value["components"]
    if sorted(c["innerRings"] for c in components) != [0, 1] or not any(
            c["innerRings"] == 1 and is_core(c) for c in components):
        return mismatch("value.components", "an open perimeter and a closed core", components)
    skipped = value["skippedComponents"]
    if len(skipped) != 2 or not any(is_core(c) and c.get("reason") == "inside an open perimeter"
                                    and c["gaps"] == [] for c in skipped):
        return mismatch("value.skippedComponents", "closed core inside an open perimeter", skipped)
    if value.get("used") != []:
        return mismatch("value.used", [], value.get("used"))


def boundary_difference(value, case):
    if not isinstance(value, dict):
        return mismatch("value", "boundary result", value)
    failed = case in ("shortened", "deleted", "band", "core")
    bridged = case in ("bridged", "straight")
    status = "open" if failed or bridged else "enclosed"
    if case == "probe":
        status = "not united: use OuterBoundary for the outline"
    if value.get("status") != status:
        return mismatch("value.status", status, value.get("status"))
    if not isinstance(value.get("components"), list) or not value["components"]:
        return mismatch("value.components", "nonempty list", value.get("components"))
    if value.get("unread") != []:
        return mismatch("value.unread", [], value.get("unread"))
    rings = [c.get("innerRings") for c in value["components"] if isinstance(c, dict)]
    if (len(rings) != len(value["components"]) or any(type(k) is not int or k < 0 for k in rings)
            or not failed and case != "probe" and not any(rings) or case == "band" and rings != [0]):
        return mismatch("value.components.innerRings", "ring counts consistent with enclosure", rings)
    if case == "straight" and rings != [1]:
        return mismatch("value.components.innerRings", "one plain ring", rings)
    if case in ("enclosed", "probe") and rings == [1]:
        return mismatch("value.components.innerRings", "partitioned fixture", rings)
    confidence = "simple" if rings == [1] else "undetermined"
    if value.get("confidence") != confidence:
        return mismatch("value.confidence", confidence, value.get("confidence"))
    advice = value.get("advice")
    if confidence == "undetermined":
        if not isinstance(advice, str) or not all(s in advice for s in (
                "missing exterior span", "designed recess", "check the outline against the walls",
                "room or circuit loops", "see guide defaults")):
            return mismatch("value.advice", "outline limitations and alternatives", advice)
    elif advice != "":
        return mismatch("value.advice", "", advice)
    complete = confidence == "simple" and status == "enclosed"
    if value.get("complete") is not complete:
        return mismatch("value.complete", complete, value.get("complete"))
    if case != "deleted" and value.get("skipped") != []:
        return mismatch("value.skipped", [], value.get("skipped"))
    n = value.get("numbers")
    if not isinstance(n, dict):
        return mismatch("value.numbers", "object", n)
    footprints = n.get("footprints")
    if not isinstance(footprints, list) or not footprints or any(
            not isinstance(p, dict) or not isinstance(p.get("id"), str) or p.get("footprint") not in ("top", "partialTop", "section", "box")
            or type(p.get("partialTop")) is not bool or p["partialTop"] != (p["footprint"] == "partialTop") and p["footprint"] != "section"
            or p.get("byBox") is not (p["footprint"] == "box") or type(p.get("cutAtBottom")) is not bool
            for p in footprints) or len({p["id"] for p in footprints}) != len(footprints):
        return mismatch("value.numbers.footprints", "one footprint per element", footprints)
    cuts = sum(p["cutAtBottom"] for p in footprints)
    if type(n.get("elementsCutAtBottom")) is not int or n["elementsCutAtBottom"] != cuts:
        return mismatch("value.numbers.elementsCutAtBottom", cuts, n.get("elementsCutAtBottom"))
    for key in ("bottomFaces", "seamEdges", "loopCount"):
        minimum = 0 if key == "seamEdges" or case == "deleted" else 1
        if type(n.get(key)) is not int or n[key] < minimum:
            return mismatch("value.numbers." + key, "positive count" if minimum else "nonnegative count", n.get(key))
    if status == "enclosed":
        for key, expected in (("freeEnds", 0), ("gaps", [])):
            if n.get(key) != expected:
                return mismatch("value.numbers." + key, expected, n.get(key))
    if case != "deleted" and n.get("outside") != 0:
        return mismatch("value.numbers.outside", 0, n.get("outside"))
    if value.get("failed") is not failed:
        return mismatch("value.failed", failed, value.get("failed"))
    if not failed:
        for key, expected in (("failure", ""), ("skippedComponents", [])):
            if value.get(key) != expected:
                return mismatch("value." + key, expected, value.get(key))
    if not bridged and value.get("bridges") != []:
        return mismatch("value.bridges", [], value.get("bridges"))
    if case == "probe":
        for key, expected in (("attempted", 0), ("gaps", [])):
            if n.get(key) != expected:
                return mismatch("value.numbers." + key, expected, n.get(key))
        for key, expected in (("gapCount", 0), ("remaining", [])):
            if value.get(key) != expected:
                return mismatch("value." + key, expected, value.get(key))
        return None
    for key in ("attempted", "done", "skipped", "outerM2", "elapsedMs"):
        if not number(n.get(key)):
            return mismatch("value.numbers." + key, "number", n.get(key))
    if n["attempted"] != n["done"] + n["skipped"]:
        return mismatch("value.numbers.attempted", n["done"] + n["skipped"], n["attempted"])
    if status == "enclosed" and n["skipped"] != 0:
        return mismatch("value.numbers.skipped", 0, n["skipped"])
    if problem := difference(value.get("outerCount"), 0 if failed else 1, "value.outerCount"):
        return problem
    if case == "band":
        if problem := band_difference(value):
            return problem
    elif status == "open":
        if problem := gap_difference(value, case):
            return problem
        if case == "core" and (problem := core_difference(value)):
            return problem
    elif case == "enclosed" and (problem := vertex_difference(value)):
        return problem
    if failed:
        for key, expected in (("outerM2", 0), ("areasM2", []), ("voidsM2", [])):
            if n.get(key) != expected:
                return mismatch("value.numbers." + key, expected, n.get(key))
        return None
    for key in ("roomsM2", "hullM2", "gridDifferencePct"):
        if not number(n.get(key)):
            return mismatch("value.numbers." + key, "number", n.get(key))
    if value.get("gaps") != []:
        return mismatch("value.gaps", [], value.get("gaps"))
    area = n["outerM2"]
    if n.get("areasM2") != [area]:
        return mismatch("value.numbers.areasM2", [area], n.get("areasM2"))
    if not n["roomsM2"] < area <= n["hullM2"] + 1e-6:
        return mismatch("value.numbers.outerM2", f"> {n['roomsM2']} and <= {n['hullM2'] + 1e-6}", area)
    if case == "column":
        column, by_box, used = value.get("columnId"), value.get("columnByBox"), value.get("used")
        if not column or type(by_box) is not bool or not isinstance(used, list) or not any(
                isinstance(row, dict) and row.get("id") == column and row.get("byBox") is by_box for row in used):
            return mismatch("value.used", f"includes column {column} with byBox {by_box}", used)
        return None
    reference = value.get("referenceM2")
    if not number(reference) or reference <= 0:
        return mismatch("value.referenceM2", "positive area", reference)
    tolerance = 0.01 if bridged else 0.005
    if abs(area - reference) > reference * tolerance:
        return mismatch("value.numbers.outerM2", f"{reference} +/- {tolerance:.1%}", area)


WALL_AREAS = sorted([32.86, 14.26, 16.64, 42.16, 16.64, 17.82, 68.92])


def figure_difference(value, to):
    if not isinstance(value, dict):
        return mismatch("value", "merged circuits", value)
    lines = value.get("lineIds")
    if not isinstance(lines, list) or any(type(i) is not int for i in lines) or len(set(lines)) != len(lines):
        return mismatch("value.lineIds", "distinct fixture line ids", lines)
    count = len(WALL_AREAS)
    for key, expected in dict(complete=True, wallsOnly=not lines, separationSegments=2 * len(lines), count=count,
                              location="Center", locationText="loops are at the wall centre line", to=to, warnings=[]).items():
        if problem := difference(value.get(key), expected, "value." + key):
            return problem
    reasons = [f"2 loops share a room separation line {i}." for i in lines]
    actual = value.get("reasons")
    if not isinstance(actual, list) or len(actual) != len(reasons) or any(r not in actual for r in reasons):
        return mismatch("value.reasons", reasons, actual)
    before = value.get("beforeAreasM2")
    if not isinstance(before, list) or len(before) != count + len(lines) or not all(number(a) and a > 0 for a in before):
        return mismatch("value.beforeAreasM2", f"{count + len(lines)} positive circuit areas", before)
    merged = value.get("merged")
    if not isinstance(merged, list) or any(not isinstance(group, list) or len(group) < 2 for group in merged):
        return mismatch("value.merged", "groups of original loops", merged)
    members = [i for group in merged for i in group]
    if (any(type(i) is not int or not 1 <= i <= len(before) for i in members)
            or len(set(members)) != len(members) or len(members) - len(merged) != len(lines)):
        return mismatch("value.merged", "one fewer loop per shared line", merged)
    expected = [a for i, a in enumerate(before, 1) if i not in members]
    expected.extend(sum(before[i - 1] for i in group) for group in merged)
    for key, targets in (("centreAreasM2", sorted(expected)), ("areasM2", WALL_AREAS if to == "outer" else sorted(expected))):
        areas = value.get(key)
        if not isinstance(areas, list) or len(areas) != count or not all(number(a) and a > 0 for a in areas):
            return mismatch("value." + key, "seven positive areas", areas)
        tolerance = 0.005 if key == "areasM2" and to == "outer" else 1e-9
        for i, (area, target) in enumerate(zip(sorted(areas), targets)):
            if abs(area - target) > max(1e-6, target * tolerance):
                return mismatch(f"value.{key} sorted[{i}]", target, area)


def difference(actual, expected, path="value"):
    if path == "value" and expected == "host_timing":
        if (isinstance(actual, dict) and actual.get("found") == 1000
                and all(number(actual.get(k)) and actual[k] >= 0 for k in ("hostWallAtMs", "getElementMs"))):
            return None
        return mismatch(path, "500 successful lookups by each method with both times", actual)
    # Only top-level check labels select special comparisons. Nested strings are data.
    if path == "value" and expected in ("probe", "enclosed", "shortened", "bridged", "straight", "band", "core", "deleted", "column"):
        return boundary_difference(actual, expected)
    if path == "value" and expected in ("circuits", "wall_figures"):
        return figure_difference(actual, "centre" if expected == "circuits" else "outer")
    if path == "value" and expected == "slabs":
        if not isinstance(actual, dict) or type(actual.get("shared")) is not int or actual["shared"] <= 0:
            return mismatch(path, "wall figures with shared spans", actual)
        if actual.get("tiles") is not True:
            return mismatch("value.tiles", True, actual.get("tiles"))
        areas, overlaps, outline = (actual.get(k) for k in ("areasM2", "overlapsM2", "outlineM2"))
        if not isinstance(areas, list) or len(areas) != 7 or not all(number(a) and a > 0 for a in areas):
            return mismatch("value.areasM2", "seven positive areas", areas)
        total = math.fsum(areas)
        if not number(outline) or outline <= 0 or not total - 0.01 <= outline <= total + 0.01:
            return mismatch("value.outlineM2", total, outline)
        if not isinstance(overlaps, list) or len(overlaps) != 21 or not all(number(a) and 0 <= a < 0.0001 for a in overlaps):
            return mismatch("value.overlapsM2", "all 21 overlaps below 0.0001 m2", overlaps)
        return None
    if path == "value" and expected == "reference":
        if not isinstance(actual, dict):
            return mismatch(path, "room reference", actual)
        for key in ("referenceM2", "width"):
            if not number(actual.get(key)) or actual[key] <= 0:
                return mismatch(f"{path}.{key}", "positive number", actual.get(key))
        if type(actual.get("levelId")) is not int:
            return mismatch("value.levelId", "integer", actual.get("levelId"))
        if actual.get("columnTypeId") is not None and type(actual["columnTypeId"]) is not int:
            return mismatch("value.columnTypeId", "integer or null", actual["columnTypeId"])
        ids = actual.get("exteriorIds")
        if not isinstance(ids, list) or not ids or any(type(i) is not int for i in ids):
            return mismatch("value.exteriorIds", "nonempty list of wall ids", ids)
        if len(outline_vertices(actual.get("verticesMm"))) < 3:
            return mismatch("value.verticesMm", "room outline vertices", actual.get("verticesMm"))
        return None
    if path == "value" and expected == "wall":
        fields = {"id", "kind", "start", "end", "mid", "centre", "radius", "widthMm", "levelName", "typeName"}
        if not isinstance(actual, dict) or set(actual) != fields:
            return mismatch("value.keys", sorted(fields), sorted(actual) if isinstance(actual, dict) else actual)
        if not number(actual["widthMm"]) or actual["widthMm"] <= 0:
            return mismatch("value.widthMm", "positive number", actual["widthMm"])
        if actual["kind"] not in ("line", "arc", "other"):
            return mismatch("value.kind", "line, arc or other", actual["kind"])
        if not isinstance(actual["start"], list) or len(actual["start"]) != 3:
            return mismatch("value.start", "three coordinates", actual["start"])
        return None
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key, value in expected.items():
            if key not in actual:
                return mismatch(f"{path}.{key}", value, "<missing>")
            if problem := difference(actual[key], value, f"{path}.{key}"):
                return problem
        for key in actual.keys() - expected.keys():
            return mismatch(f"{path}.{key}", "<absent>", actual[key])
        return None
    if isinstance(expected, list) and isinstance(actual, list):
        if len(actual) != len(expected):
            return mismatch(path + ".length", len(expected), len(actual))
        for i, (a, b) in enumerate(zip(actual, expected)):
            if problem := difference(a, b, f"{path}[{i}]"):
                return problem
        return None
    if type(expected) in (int, float):
        if number(actual) and math.isclose(actual, expected, abs_tol=1e-6):
            return None
    elif type(actual) is type(expected) and actual == expected:
        return None
    return mismatch(path, expected, actual)


def matches(actual, expected):
    return difference(actual, expected) is None


def fixture_guard(reference, isolated=False):
    if problem := difference(reference, "reference"):
        raise ValueError(problem)
    ids = ",\n".join(str(i) for i in reference["exteriorIds"])
    prefix = "" if isolated else f"var level = (Level)document.GetElement(new ElementId({reference['levelId']}L));\n"
    return prefix + f"""var outlineIds = new long[] {{ {ids} }};
var exterior = outlineIds.Select(id => document.GetElement(new ElementId(id)) as Wall).ToList();
if (exterior.Any(w => w == null || w.LevelId.Value != {reference['levelId']}L || w.WallType.Kind != WallKind.Basic ||
    Math.Abs(w.Width - {reference['width']}d) > 1e-9))
    throw new InvalidOperationException("Fixture walls changed.");
double referenceM2 = {reference['referenceM2']}d;
"""


def request(name, document_id, reference=None):
    body, extra, case = (CHECKS | EXTRA | SETUP | CASES)[name]
    guard = "var checkDoc = document.GetHashCode().ToString();\n"
    if document_id is not None:
        guard += 'if (checkDoc != ' + json.dumps(document_id) + ') return new { changed = true };\n'
    if name in BOUNDARIES:
        guard += fixture_guard(reference, case in ("straight", "band", "core"))
        if case in ("column", "band"):
            guard += f"var columnTypeId = new ElementId({reference.get('columnTypeId') or -1}L);\n"
    return {"task": "Check base helper " + name, "probe": True, "uses": [name, *extra] if name in CHECKS else extra,
            "code": guard + body + "\nreturn new { checkDoc, year = document.Application.VersionNumber, value };"}


async def deleted_wall(harness, document_id, reference):
    """Fixed fixture only. Production probes must still refuse caller-authored deletion."""
    if not document_id:
        raise ValueError("No guarded fixture document.")
    async with harness.bound():
        args = request("deleted_wall", document_id, reference)
        args.pop("probe")
        params = written_code.arguments(args, client=True, probe=True)
        if problem := written_code._check_request(args, probe=True):
            return {"state": "error", "errors": problem.result}
        rendered = await written_code._review(params)
        if not isinstance(rendered, written_code.RenderedCode):
            return {"state": "error", "errors": rendered.result}
        if written_code._probe_effect(rendered.code):
            raise ValueError("External effect in fixture")
        if problem := await written_code._compile(rendered):
            return {"state": "error", "errors": problem.result}
        receipt = await harness.ports.revit.dry_run_code(rendered.code, rendered.values)
        return {"state": "answered", "execution": receipt}


def receipt_difference(result, receipt, payload, document_id):
    if result.get("state") != "answered":
        return mismatch("state", "answered", result.get("state"))
    for key in ("success", "rolled_back"):
        if receipt.get(key) is not True:
            return mismatch("execution." + key, True, receipt.get(key))
    if not document_id or payload.get("checkDoc") != document_id:
        return mismatch("execution.result.checkDoc", document_id or "document id", payload.get("checkDoc"))


def boundary_report(value, reference):
    # Keep measurements even when the first comparison failed. Missing data stays null.
    row = value if isinstance(value, dict) else {}
    numbers = row.get("numbers")
    numbers = numbers if isinstance(numbers, dict) else {}
    keys = ("attempted", "done", "skipped", "bottomFaces", "seamEdges", "loopCount",
            "elementsCutAtBottom", "footprints", "gaps", "outerM2", "gridDifferencePct", "elapsedMs")
    return {"status": None, "confidence": None, "advice": None, "complete": None,
            "components": None, "gaps": None, "bridges": None, "skippedComponents": None, "unread": None,
            "failed": None, "failure": None, "outerCount": None,
            "referenceM2": reference["referenceM2"], **row, "numbers": dict.fromkeys(keys) | numbers}


async def run(service):
    if set(CHECKS) != set(helpers.catalogue.latest) - set(check_geometry_helpers.CHECKS):
        raise ValueError("Helper checks and catalogue names differ.")
    failures = 0
    document_id = None
    reference = None
    reason = "Room reference failed."
    checks = {name: check for name, check in CHECKS.items() if name != "OuterBoundary"}
    checks.update(EXTRA)
    checks.update(SETUP, OuterBoundary=CHECKS["OuterBoundary"], **CASES)
    for name, (_, _, expected) in checks.items():
        if name in BOUNDARIES and reference is None:
            print("NOT RUN", name, reason, flush=True)
            continue
        if name == "deleted_wall":
            result = await deleted_wall(service.harness, document_id, reference)
        else:
            result = {}
            async for frame in service.code(request(name, document_id, reference)):
                if frame["event"] == "turn_completed":
                    result = frame["data"]
        receipt = result.get("execution", {})
        payload = receipt.get("result")
        payload = payload if isinstance(payload, dict) else {}
        if document_id is None and payload.get("checkDoc"):
            document_id = payload["checkDoc"]
            print("Revit", payload.get("year"), flush=True)
        problem = receipt_difference(result, receipt, payload, document_id)
        value = payload.get("value")
        if (not problem and isinstance(value, dict) and value.get("skip") and name in (
                "room_reference", "column_corner", "missing_span_between_columns", "LinkedElements",
                "LevelElements", "CopyToLevel", "TopsNotAtALevel", "host_timing")):
            reason = value["skip"]
            print("NOT RUN", name, reason, flush=True)
            continue
        if expected in ("enclosed", "bridged") and isinstance(value, dict):
            value["expectedVerticesMm"] = reference["verticesMm"]
        problem = problem or difference(value, expected)
        if not problem and name == "room_reference":
            reference = value
        shown = payload.get("value", result.get("errors", receipt.get("error", result.get("text"))))
        if name in BOUNDARIES:
            shown = boundary_report(value, reference)
            if not isinstance(value, dict):
                shown["error"] = result.get("errors", receipt.get("error", result.get("text", value)))
        print("FAIL" if problem else "PASS", name, json.dumps(shown, ensure_ascii=True), flush=True)
        if not problem and name in ("CircuitLoops", "BoundaryOffsetsMm") and not value["lineIds"]:
            print("NOT RUN", name + ":merge", "no room separation line in the project", flush=True)
        if problem:
            print("  " + problem, flush=True)
            failures += 1
            if (payload.get("changed") or result.get("code") in ("dry_run_not_rolled_back", "revit_unreachable",
                                                                "probe_unavailable", "unsupported_addin")
                    or receipt and (not document_id or receipt.get("rolled_back") is not True)):
                print("Stopping. Check the active document and rollback status.", flush=True)
                break
        await asyncio.sleep(0.2)
    return int(bool(failures))


async def main():
    harness, _, _ = cli.build(cli.BuildOptions(), without_model=True)
    try:
        return await run(Service(harness))
    finally:
        await harness.ports.revit.disconnect()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
