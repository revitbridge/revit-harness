"""Run with uv run scripts/check_helpers.py on an open small Revit test project.

Include a movable basic wall with a location curve and computed area, a floor type in OST_Floors,
a level and a material. The fixture has eight circuits, one room separation line and a
straight exterior corner on the level with the most basic walls. Each probe rolls back.
Ctrl+C stops the run.
"""
import asyncio
import json
import math
import re
import sys

from revit_harness import cli, helpers, written_code
from revit_harness.service import Service


WALLS = """var wall = new FilteredElementCollector(document).OfClass(typeof(Wall))
    .Cast<Wall>().FirstOrDefault(w => w.WallType.Kind == WallKind.Basic && """
WALL = WALLS + """w.Location is Autodesk.Revit.DB.LocationCurve)
    ?? throw new InvalidOperationException("Need a basic wall with a location curve.");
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
var value = new { referenceM2 = Area(outside) * 0.09290304, levelId = level.Id.Value,
    exteriorIds = exterior.Select(id => id.Value).ToArray(), width = widths[0] };
"""
CORNER = """var ends = exterior.Where(w => LocationCurve(w) is Line)
    .SelectMany(w => new[] { 0, 1 }.Select(k => (wall: w, end: k, line: (Line)LocationCurve(w)))).ToArray();
double PlanDistance(XYZ p, XYZ q) => new XYZ(p.X-q.X, p.Y-q.Y, 0).GetLength();
var corner = (from a in ends from b in ends
    where a.wall.Id != b.wall.Id && a.line.Length > Ft(1500) && b.line.Length > Ft(1500)
       && Math.Abs(a.line.Direction.DotProduct(b.line.Direction)) < 0.01
       && PlanDistance(a.line.GetEndPoint(a.end), b.line.GetEndPoint(b.end)) < Ft(10)
    let p = a.line.GetEndPoint(a.end)
    orderby a.line.Length descending, b.line.Length descending
    select new { a, b, p }).FirstOrDefault()
    ?? throw new InvalidOperationException("No perpendicular exterior corner with two straight walls over 1500 mm.");
"""
SHORTEN = """foreach (var x in new[] { corner.a, corner.b })
{
    var far = x.line.GetEndPoint(1-x.end);
    var dir = (far-corner.p).Normalize();
    var near = corner.p + dir * retreat(dir);
    WallUtils.DisallowWallJoinAtEnd(x.wall, x.end);
    ((Autodesk.Revit.DB.LocationCurve)x.wall.Location).Curve =
        x.end == 0 ? Line.CreateBound(near, far) : Line.CreateBound(far, near);
}
document.Regenerate();
"""
COLUMN = """var symbol = new[] { BuiltInCategory.OST_StructuralColumns, BuiltInCategory.OST_Columns }
    .SelectMany(c => new FilteredElementCollector(document).OfCategory(c).OfClass(typeof(FamilySymbol)).Cast<FamilySymbol>())
    .FirstOrDefault();
if (symbol == null) return new { checkDoc, value = new { skip = "No architectural or structural column type loaded." } };
if (!symbol.IsActive) { symbol.Activate(); document.Regenerate(); }
var kind = (BuiltInCategory)symbol.Category.Id.Value == BuiltInCategory.OST_StructuralColumns
    ? Autodesk.Revit.DB.Structure.StructuralType.Column : Autodesk.Revit.DB.Structure.StructuralType.NonStructural;
var elevation = level.ProjectElevation;
IEnumerable<XYZ> Points(List<Solid> slabs) => slabs.SelectMany(s => s.Edges.Cast<Edge>()).SelectMany(e => e.Tessellate());
var center = corner.p;
foreach (var x in new[] { corner.a, corner.b })
{
    var dir = (x.line.GetEndPoint(1-x.end)-corner.p).Normalize();
    var other = x.wall.Id == corner.a.wall.Id ? corner.b.wall : corner.a.wall;
    var reach = Points(PlanFootprint(other, Transform.Identity, elevation).slabs).Max(p => (double?)(p-corner.p).DotProduct(dir))
        ?? throw new InvalidOperationException("No footprint on corner wall.");
    center += reach * dir;
}
var column = document.Create.NewFamilyInstance(center, symbol, level, kind);
document.Regenerate();
var plan = PlanFootprint(column, Transform.Identity, elevation);
bool columnByBox = plan.footprint == "box";
var points = Points(plan.slabs).ToList();
double retreat(XYZ dir) => points.Max(p => (p-corner.p).DotProduct(dir)) - Ft(2);
"""
BOUNDARY = """var result = OuterBoundary(document, level, false);
var value = new { result.status, result.components, result.complete, result.used, result.skipped,
    result.failed, result.failure, result.skippedComponents, outerCount = result.outer.Count,
    result.bridges, result.gaps, referenceM2, numbers = result.numbers.Where(kv => kv.Key != "pairs")
        .ToDictionary(kv => kv.Key, kv => kv.Value) };"""
SHORTENED = CORNER + "double retreat(XYZ dir) => Ft(400);\n" + SHORTEN
CASES = {
    "shortened_corner": (SHORTENED + BOUNDARY, ["OuterBoundary", "LocationCurve"], "shortened"),
    "shortened_corner_bridged": (SHORTENED + BOUNDARY.replace("level, false)", "level, false, gapMm: 600)"),
                                 ["OuterBoundary", "LocationCurve"], "bridged"),
    "deleted_wall": (CORNER + "document.Delete(corner.a.wall.Id);\ndocument.Regenerate();\n" + BOUNDARY,
                     ["OuterBoundary", "LocationCurve"], "deleted"),
    "column_corner": (CORNER + COLUMN + SHORTEN + BOUNDARY.replace(
        "referenceM2,", "referenceM2, columnId = column.Id.Value.ToString(), columnByBox,"),
                      ["OuterBoundary", "LocationCurve"], "column"),
}
CHECKS = {
    "PlanFootprint": (WALL + """var z = ((Level)document.GetElement(wall.LevelId)).ProjectElevation;
var plan = PlanFootprint(wall, Transform.Identity, z);
var value = plan.footprint == "top" && plan.slabs.Any() && plan.slabs.All(s =>
    s.Faces.OfType<PlanarFace>().Any(f => f.FaceNormal.Z < -0.99999999 && Math.Abs(f.Origin.Z-z) < 1e-6));""", [], True),
    "ElementSolids": (WALL + """var solids = ElementSolids(wall, Transform.Identity);
var value = solids.Any() && solids.All(s => s.Volume != 0);""", [], True),
    "LinkedElements": ("""var rows = LinkedElements(document, BuiltInCategory.OST_Walls).ToList();
var value = new FilteredElementCollector(document).OfClass(typeof(RevitLinkInstance)).Cast<RevitLinkInstance>()
    .Where(link => link.GetLinkDocument() != null)
    .Sum(link => new FilteredElementCollector(link.GetLinkDocument()).OfCategory(BuiltInCategory.OST_Walls)
        .WhereElementIsNotElementType().ToElementIds().Count) == rows.Count
    && rows.Select(x => x.key).Distinct().Count() == rows.Count && rows.All(x => x.transform != null);""", [], True),
    "UnionStatus": (FIXTURE_LEVEL + """var probe = UnionStatus(document, level, false);
var value = new { probe.status, probe.components, probe.skipped, probe.numbers, probe.failed,
    probe.failure, probe.skippedComponents, probe.bridges };""", [], "probe"),
    "OuterBoundary": (BOUNDARY, [], "enclosed"),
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
    && finish.loops.Select((loop, i) => !loop.IsOpen() && loop.Count() == finish.sources[i].Count).All(x => x)
    && center.sources.SelectMany(row => row).Any(s => document.GetElement(s.id) is Wall);""", [], True),
    "FaceLoops": (f"""var outer = LoopOf({RECT});
var hole = LoopOf(200, 200, 200, 400, 400, 400, 400, 200);
var solid = GeometryCreationUtilities.CreateExtrusionGeometry(new[] {{ outer, hole }}, XYZ.BasisZ, 1);
var bottoms = solid.Faces.OfType<PlanarFace>().Where(f => f.FaceNormal.Z < -0.999).ToList();
if (bottoms.Count != 1) throw new InvalidOperationException("Expected one bottom face on the test extrusion.");
var value = FaceLoops(bottoms[0]).Where(x => !x.IsOpen()).Select(x => x.GetExactLength() * 304.8).OrderBy(x => x).ToArray();""",
                  ["LoopOf"], [800, 6000]),
    "CircuitLoops": (FIXTURE_LEVEL + """var rooms = new FilteredElementCollector(document).OfCategory(BuiltInCategory.OST_Rooms).ToElementIds();
var result = CircuitLoops(document, level, SpatialElementBoundaryLocation.Center);
var after = new FilteredElementCollector(document).OfCategory(BuiltInCategory.OST_Rooms).ToElementIds();
var lines = result.sources.SelectMany(row => row).Where(s => s.source == "separation").Select(s => s.id).Distinct().ToList();
var value = result.complete && !result.wallsOnly && result.loops.Count == 8 && result.merges.Count == 0
    && result.separationSegments == 2 && result.linkSegments == 0 && result.otherSegments == 0
    && result.location == "Center" && result.locationText.Contains("centre line")
    && lines.Count == 1 && document.GetElement(lines[0]).Category.Id.Value == (long)BuiltInCategory.OST_RoomSeparationLines
    && result.reasons.Any(r => r.Contains(lines[0].Value.ToString()))
    && result.loops.Select((loop,i) => !loop.IsOpen() && loop.Count() == result.sources[i].Count
        && result.sourceCounts[i].All(kv => kv.Value == result.sources[i].Count(s => s.source == kv.Key))).All(x => x)
    && result.sources.Count == result.loops.Count && new HashSet<ElementId>(rooms).SetEquals(after);""", [], True),
    "BoundaryOffsetsMm": (FIXTURE_LEVEL + """var result = CircuitLoops(document, level,
    SpatialElementBoundaryLocation.Center, mergeAcrossSeparation: true);
var warnings = new List<string>();
var areas = new List<double>();
for (int i = 0; i < result.loops.Count; i++)
{
    var loop = result.loops[i];
    var row = result.sources[i];
    var ids = row.Select(s => s.id).ToList();
    var mm = BoundaryOffsetsMm(document, ids, "outer", row.Select(s => s.linkElementId).ToList(), warnings);
    var inner = BoundaryOffsetsMm(document, ids, "inner");
    if (loop.IsOpen() || row.Count != loop.Count() || row.Any(s => s.source != "wall")
        || result.sourceCounts[i]["wall"] != row.Count || mm.Any(x => x <= 0)
        || !mm.SequenceEqual(inner.Select(x => -x)) || BoundaryOffsetsMm(document, ids, "centre").Any(x => x != 0))
        throw new InvalidOperationException("Unexpected merged sources or offsets at loop " + (i+1));
    var outer = OffsetLoopEach(loop, mm);
    var slab = GeometryCreationUtilities.CreateExtrusionGeometry(new[] { outer }, XYZ.BasisZ, Ft(10));
    areas.Add(Math.Abs(slab.Volume) / Ft(10) * 0.09290304);
}
var lineIds = result.merges.SelectMany(m => m.lineIds).Distinct().ToArray();
var value = new { result.complete, result.wallsOnly, result.reasons, result.separationSegments, result.location,
    result.locationText, lineIds, merged = result.merges.Select(m => m.loops).ToArray(), warnings,
    count = result.loops.Count, to = "outer", areasM2 = areas };""", ["CircuitLoops", "OffsetLoopEach"], "wall_figures"),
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
    "OffsetLoopEachOn": ("""var x = XYZ.BasisX;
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
        outer.OfType<Line>().Single().GetEndPoint(0).Z } : null;""", [], [1.1, 1.1, -0.05]),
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
    "OffsetLoopEach": (f"""var original = LoopOf({RECT});
var outer = OffsetLoopEach(original, new double[] {{ 50, 100, 150, 200 }});
var semi = CurveLoop.Create(new Curve[] {{ Arc.Create(XYZ.BasisX, -XYZ.BasisX, XYZ.BasisY),
    Line.CreateBound(-XYZ.BasisX, XYZ.BasisX) }});
var arcLoop = OffsetLoopEach(semi, new double[] {{ 30.48, 15.24 }});
var arcs = arcLoop.OfType<Arc>().ToList();
if (arcs.Count != 1) throw new InvalidOperationException("Expected one arc in the offset semicircle.");
var value = new[] {{ outer.IsOpen() ? -1 : outer.GetExactLength() * 304.8,
    arcLoop.IsOpen() ? -1 : arcs[0].Radius }};""", ["LoopOf"], [7000, 1.1]),
    "CopyBy": (WALL + """var ids = CopyBy(document, wall.Id, 0, 0, 500);
var value = ids.Any(id => id != wall.Id && document.GetElement(id) is Wall);""", [], True),
    "MoveBy": (WALLS + """LocationCurve(w) is Line)
    ?? throw new InvalidOperationException("Need a basic wall with a straight location curve.");
var before = LocationCurve(wall).GetEndPoint(0);
var normal = XYZ.BasisZ.CrossProduct(((Line)LocationCurve(wall)).Direction).Normalize();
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


SETUP = {"room_reference": (REFERENCE, ["CircuitLoops", "FaceLoops", "OffsetLoop", "Mm"], "reference")}
BOUNDARIES = {"OuterBoundary", *CASES}


def mismatch(path, expected, actual):
    return f"{path} expected {json.dumps(expected)}, actual {json.dumps(actual)}"


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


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
        if case != "deleted" and abs(mm - 424) > 5:
            return mismatch(path + ".mm", "424 +/- 5", mm)
        rows.append(dict(a=gap["a"], b=gap["b"], lengthMm=mm))
    if case == "bridged":
        return difference(value.get("bridges"), rows, "value.bridges")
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


def boundary_difference(value, case):
    if not isinstance(value, dict):
        return mismatch("value", "boundary result", value)
    failed = case in ("shortened", "deleted")
    status = "open" if failed or case == "bridged" else "enclosed"
    if value.get("status") != status:
        return mismatch("value.status", status, value.get("status"))
    if not isinstance(value.get("components"), list) or not value["components"]:
        return mismatch("value.components", "nonempty list", value.get("components"))
    if case != "deleted" and value.get("skipped") != []:
        return mismatch("value.skipped", [], value.get("skipped"))
    n = value.get("numbers")
    if not isinstance(n, dict):
        return mismatch("value.numbers", "object", n)
    footprints = n.get("footprints")
    if not isinstance(footprints, list) or not footprints or any(
            not isinstance(p, dict) or not isinstance(p.get("id"), str) or p.get("footprint") not in ("top", "section", "box")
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
    if case != "bridged" and value.get("bridges") != []:
        return mismatch("value.bridges", [], value.get("bridges"))
    if case == "probe":
        if n.get("attempted") != 0:
            return mismatch("value.numbers.attempted", 0, n.get("attempted"))
        return None
    for key in ("attempted", "done", "skipped", "outerM2", "elapsedMs"):
        if not number(n.get(key)):
            return mismatch("value.numbers." + key, "number", n.get(key))
    if n["attempted"] != n["done"] + n["skipped"]:
        return mismatch("value.numbers.attempted", n["done"] + n["skipped"], n["attempted"])
    if status == "enclosed" and n["skipped"] != 0:
        return mismatch("value.numbers.skipped", 0, n["skipped"])
    if value.get("complete") is not (status == "enclosed"):
        return mismatch("value.complete", status == "enclosed", value.get("complete"))
    if problem := difference(value.get("outerCount"), 0 if failed else 1, "value.outerCount"):
        return problem
    if status == "open":
        if problem := gap_difference(value, case):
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
    tolerance = 0.01 if case == "bridged" else 0.005
    if abs(area - reference) > reference * tolerance:
        return mismatch("value.numbers.outerM2", f"{reference} +/- {tolerance:.1%}", area)


WALL_AREAS = sorted([32.86, 14.26, 16.64, 42.16, 16.64, 17.82, 68.92])


def figure_difference(value):
    if not isinstance(value, dict):
        return mismatch("value", "merged wall figures", value)
    for key, expected in dict(complete=True, wallsOnly=False, separationSegments=2, count=7, location="Center",
                              locationText="loops are at the wall centre line", to="outer", warnings=[]).items():
        if problem := difference(value.get(key), expected, "value." + key):
            return problem
    lines, merged, reasons = value.get("lineIds"), value.get("merged"), value.get("reasons")
    if not isinstance(lines, list) or len(lines) != 1 or type(lines[0]) is not int:
        return mismatch("value.lineIds", "one separation line id", lines)
    if not isinstance(reasons, list) or not any(isinstance(r, str) and f"room separation line {lines[0]}." in r for r in reasons):
        return mismatch("value.reasons", f"room separation line {lines[0]}", reasons)
    if (not isinstance(merged, list) or len(merged) != 1 or not isinstance(merged[0], list) or len(merged[0]) != 2
            or any(type(i) is not int or not 1 <= i <= 8 for i in merged[0]) or merged[0][0] == merged[0][1]):
        return mismatch("value.merged", "two distinct original loops", merged)
    areas = value.get("areasM2")
    if not isinstance(areas, list) or len(areas) != len(WALL_AREAS) or not all(map(number, areas)):
        return mismatch("value.areasM2", "seven areas", areas)
    for i, (area, target) in enumerate(zip(sorted(areas), WALL_AREAS)):
        if abs(area / target - 1) > 0.005:
            return mismatch(f"value.areasM2 sorted[{i}]", f"{target} +/- 0.5%", area)


def difference(actual, expected, path="value"):
    # Only top-level check labels select special comparisons. Nested strings are data.
    if path == "value" and expected in ("probe", "enclosed", "shortened", "bridged", "deleted", "column"):
        return boundary_difference(actual, expected)
    if path == "value" and expected == "wall_figures":
        return figure_difference(actual)
    if path == "value" and expected == "reference":
        if not isinstance(actual, dict):
            return mismatch(path, "room reference", actual)
        for key in ("referenceM2", "width"):
            if not number(actual.get(key)) or actual[key] <= 0:
                return mismatch(f"{path}.{key}", "positive number", actual.get(key))
        if type(actual.get("levelId")) is not int:
            return mismatch("value.levelId", "integer", actual.get("levelId"))
        ids = actual.get("exteriorIds")
        if not isinstance(ids, list) or not ids or any(type(i) is not int for i in ids):
            return mismatch("value.exteriorIds", "nonempty list of wall ids", ids)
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


def fixture_guard(reference):
    if problem := difference(reference, "reference"):
        raise ValueError(problem)
    ids = ",\n".join(str(i) for i in reference["exteriorIds"])
    return FIXTURE_LEVEL + f"""var outlineIds = new HashSet<long> {{ {ids} }};
var exterior = walls.Where(w => outlineIds.Contains(w.Id.Value)).ToList();
if (level.Id.Value != {reference['levelId']} || exterior.Count != outlineIds.Count ||
    exterior.Any(w => Math.Abs(w.Width - {reference['width']}d) > 1e-9))
    throw new InvalidOperationException("Fixture level or exterior walls changed since the room reference.");
double referenceM2 = {reference['referenceM2']}d;
"""


def request(name, document_id, reference=None):
    body, extra, _ = (CHECKS | SETUP | CASES)[name]
    guard = "var checkDoc = document.GetHashCode().ToString();\n"
    if document_id is not None:
        guard += 'if (checkDoc != ' + json.dumps(document_id) + ') return new { changed = true };\n'
    if name in BOUNDARIES:
        guard += fixture_guard(reference)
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
    return {"status": None, "components": None, "gaps": None, "bridges": None, "skippedComponents": None,
            "failed": None, "failure": None, "outerCount": None,
            "referenceM2": reference["referenceM2"], **row, "numbers": dict.fromkeys(keys) | numbers}


async def run(service):
    if set(CHECKS) != set(helpers.catalogue.latest):
        raise ValueError("Helper checks and catalogue names differ.")
    failures = 0
    document_id = None
    reference = None
    reason = "Room reference failed."
    checks = {name: check for name, check in CHECKS.items() if name != "OuterBoundary"}
    checks.update(SETUP, OuterBoundary=CHECKS["OuterBoundary"], **CASES)
    for name, (_, _, expected) in checks.items():
        if name in BOUNDARIES and reference is None:
            print("SKIP", name, reason, flush=True)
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
        if not problem and name in ("room_reference", "column_corner") and isinstance(value, dict) and value.get("skip"):
            reason = value["skip"]
            print("SKIP", name, reason, flush=True)
            continue
        problem = problem or difference(value, expected)
        if not problem and name == "room_reference":
            reference = value
        shown = payload.get("value", result.get("errors", receipt.get("error", result.get("text"))))
        if name in BOUNDARIES:
            shown = boundary_report(value, reference)
            if not isinstance(value, dict):
                shown["error"] = result.get("errors", receipt.get("error", result.get("text", value)))
        print("FAIL" if problem else "PASS", name, json.dumps(shown, ensure_ascii=True), flush=True)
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
