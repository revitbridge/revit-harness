"""Run with uv run scripts/check_helpers.py on an open small Revit test project.

Include a movable basic wall with a location curve and computed area, a floor type in OST_Floors,
a level and a material. Boundary cases expect one level with seven slabs and an enclosed
straight wall corner. Each check runs alone inside a rollback-only probe. Ctrl+C stops it.
"""
import asyncio
import json
import math
import sys

from revit_harness import cli, helpers, written_code
from revit_harness.service import Service


WALLS = """var wall = new FilteredElementCollector(document).OfClass(typeof(Wall))
    .Cast<Wall>().First(w => w.WallType.Kind == WallKind.Basic && """
WALL = WALLS + "w.Location is Autodesk.Revit.DB.LocationCurve);\n"
BASIC = """var basic = new FilteredElementCollector(document).OfClass(typeof(WallType))
    .Cast<WallType>().First(t => t.Kind == WallKind.Basic);
"""
COPIES = BASIC + """var floorType = new FilteredElementCollector(document).OfCategory(BuiltInCategory.OST_Floors).OfClass(typeof(FloorType))
    .Cast<FloorType>().First(t => t.GetCompoundStructure() != null);
var label = "Probe " + Guid.NewGuid().ToString("N");
var wallCopy = DuplicateType(basic, label + " wall");
var floorCopy = DuplicateType(floorType, label + " floor");
"""
MATERIAL = "var mat = (Material)new FilteredElementCollector(document).OfClass(typeof(Material)).FirstElement();\n"
POINTS = """var a = XYZ.Zero;
var b = XYZ.BasisX;
var c = XYZ.BasisY;
"""
RECT = "0, 0, 2000, 0, 2000, 1000, 0, 1000"
# The fixture identifies the level by its seven slabs. Refuse ambiguous projects.
FIXTURE_LEVEL = """var slabs = new FilteredElementCollector(document).OfClass(typeof(Floor)).Cast<Floor>()
    .GroupBy(f => f.LevelId).Single(g => g.Count() == 7);
var level = (Level)document.GetElement(slabs.Key);
"""
SLABS = FIXTURE_LEVEL + """var slab = slabs.SelectMany(f => ElementSolids(f, Transform.Identity))
    .Aggregate((a, b) => BooleanOperationsUtils.ExecuteBooleanOperation(a, b, BooleanOperationsType.Union));
var tops = slab.Faces.OfType<PlanarFace>().Where(f => f.FaceNormal.Z > 0.99999999).ToList();
double referenceM2 = tops.Sum(f => f.Area) * 0.09290304;
"""
CORNER = SLABS + """var ends = new FilteredElementCollector(document).OfClass(typeof(Wall)).Cast<Wall>()
    .Where(w => w.LevelId == level.Id && w.WallType.Kind == WallKind.Basic && LocationCurve(w) is Line)
    .SelectMany(w => new[] { 0, 1 }.Select(k => (wall: w, end: k, line: (Line)LocationCurve(w)))).ToArray();
double PlanDistance(XYZ p, XYZ q) => new XYZ(p.X-q.X, p.Y-q.Y, 0).GetLength();
var outline = tops.SelectMany(f => FaceLoops(f)).OrderByDescending(l => l.GetExactLength()).First();
var corners = outline.Select(c => c.GetEndPoint(0)).ToList();
var corner = (from a in ends from b in ends
    where a.wall.Id != b.wall.Id && a.line.Length > Ft(1500) && b.line.Length > Ft(1500)
       && Math.Abs(a.line.Direction.DotProduct(b.line.Direction)) < 0.01
       && PlanDistance(a.line.GetEndPoint(a.end), b.line.GetEndPoint(b.end)) < Ft(10)
    let p = a.line.GetEndPoint(a.end)
    orderby corners.Min(c => PlanDistance(p, c)), a.line.Length descending
    select (a, b, p)).First();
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
var center = corner.p;
foreach (var x in new[] { corner.a, corner.b })
{
    var dir = (x.line.GetEndPoint(1-x.end)-corner.p).Normalize();
    var other = x.wall.Id == corner.a.wall.Id ? corner.b.wall : corner.a.wall;
    var reach = ElementSolids(other, Transform.Identity).SelectMany(s => s.Faces.OfType<PlanarFace>())
        .Where(f => f.FaceNormal.Z < -0.99999999).SelectMany(f => FaceLoops(f)).SelectMany(l => l)
        .Max(c => (c.GetEndPoint(0)-corner.p).DotProduct(dir));
    center += reach * dir;
}
var column = document.Create.NewFamilyInstance(center, symbol, level, kind);
document.Regenerate();
var points = ElementSolids(column, Transform.Identity).SelectMany(s => s.Faces.OfType<PlanarFace>())
    .Where(f => f.FaceNormal.Z < -0.99999999).SelectMany(f => FaceLoops(f)).SelectMany(l => l)
    .SelectMany(c => c.Tessellate()).ToList();
double retreat(XYZ dir) => points.Max(p => (p-corner.p).DotProduct(dir)) - Ft(2);
"""
BOUNDARY = """var result = OuterBoundary(document, level, false);
var value = new { result.status, result.components, result.complete, result.used, result.skipped,
    result.bridges, result.gaps, referenceM2, numbers = result.numbers.Where(kv => kv.Key != "pairs")
        .ToDictionary(kv => kv.Key, kv => kv.Value) };"""
CASES = {
    "shortened_corner": (CORNER + "double retreat(XYZ dir) => Ft(400);\n" + SHORTEN + BOUNDARY,
                         ["OuterBoundary", "LocationCurve"], "shortened"),
    "deleted_wall": (CORNER + "document.Delete(corner.a.wall.Id);\ndocument.Regenerate();\n" + BOUNDARY,
                     ["OuterBoundary", "LocationCurve"], "deleted"),
    "column_corner": (CORNER + COLUMN + SHORTEN + BOUNDARY.replace("referenceM2,", "referenceM2, columnId = column.Id.Value.ToString(),"),
                      ["OuterBoundary", "LocationCurve"], "column"),
}
CHECKS = {
    "ElementSolids": (WALL + """var solids = ElementSolids(wall, Transform.Identity);
var value = solids.Any() && solids.All(s => s.Volume != 0);""", [], True),
    "LinkedElements": ("""var rows = LinkedElements(document, BuiltInCategory.OST_Walls).ToList();
var value = new FilteredElementCollector(document).OfClass(typeof(RevitLinkInstance)).Cast<RevitLinkInstance>()
    .Where(link => link.GetLinkDocument() != null)
    .Sum(link => new FilteredElementCollector(link.GetLinkDocument()).OfCategory(BuiltInCategory.OST_Walls)
        .WhereElementIsNotElementType().ToElementIds().Count) == rows.Count
    && rows.Select(x => x.key).Distinct().Count() == rows.Count && rows.All(x => x.transform != null);""", [], True),
    "UnionStatus": (FIXTURE_LEVEL + """var probe = UnionStatus(document, level, false);
var value = new { probe.status, probe.components, probe.skipped, probe.numbers };""", [], "probe"),
    "OuterBoundary": (SLABS + BOUNDARY, [], "enclosed"),
    "RoomLoops": (WALL + """var level = (Level)document.GetElement(wall.LevelId);
var circuit = document.get_PlanTopology(level).Circuits.Cast<PlanCircuit>().First();
var point = circuit.GetPointInside();
var room = circuit.IsRoomLocated ? document.GetRoomAtPoint(new XYZ(point.U, point.V, level.ProjectElevation + 1))
    : document.Create.NewRoom(null, circuit);
var finish = RoomLoops(room);
var center = RoomLoops(room, SpatialElementBoundaryLocation.Center);
var missing = RoomLoops(document.Create.NewRoom(document.Phases.Cast<Phase>().Last()));
var value = finish.complete && center.complete && finish.loops.Count > 0 && !missing.complete && missing.reasons.Any()
    && finish.loops.Select((loop, i) => !loop.IsOpen() && loop.Count() == finish.sources[i].Count).All(x => x)
    && center.sources.SelectMany(row => row).Any(s => document.GetElement(s.id) is Wall);""", [], True),
    "FaceLoops": (f"""var outer = LoopOf({RECT});
var hole = LoopOf(200, 200, 200, 400, 400, 400, 400, 200);
var solid = GeometryCreationUtilities.CreateExtrusionGeometry(new[] {{ outer, hole }}, XYZ.BasisZ, 1);
var bottom = solid.Faces.OfType<PlanarFace>().Single(f => f.FaceNormal.Z < -0.999);
var value = FaceLoops(bottom).Where(x => !x.IsOpen()).Select(x => x.GetExactLength() * 304.8).OrderBy(x => x).ToArray();""",
                  ["LoopOf"], [800, 6000]),
    "CircuitLoops": (WALL + """var level = (Level)document.GetElement(wall.LevelId);
var rooms = new FilteredElementCollector(document).OfCategory(BuiltInCategory.OST_Rooms).ToElementIds();
var result = CircuitLoops(document, level);
var after = new FilteredElementCollector(document).OfCategory(BuiltInCategory.OST_Rooms).ToElementIds();
var value = result.complete && !result.reasons.Any() && result.loops.Any()
    && result.loops.All(x => !x.IsOpen()) && result.sources.Count == result.loops.Count
    && new HashSet<ElementId>(rooms).SetEquals(after);""", [], True),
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
var value = new[] {{ outer.IsOpen() ? -1 : outer.GetExactLength() * 304.8,
    arcLoop.IsOpen() ? -1 : arcLoop.OfType<Arc>().Single().Radius }};""", ["LoopOf"], [7000, 1.1]),
    "CopyBy": (WALL + """var ids = CopyBy(document, wall.Id, 0, 0, 500);
var value = ids.Any(id => id != wall.Id && document.GetElement(id) is Wall);""", [], True),
    "MoveBy": (WALLS + """LocationCurve(w) is Line);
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
var value = rows.First();""", [], "wall"),
    "LevelByName": ("""var level = (Level)new FilteredElementCollector(document).OfClass(typeof(Level)).FirstElement();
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


def boundary_matches(actual, expected):
    if not isinstance(actual, dict) or not actual.get("components"):
        return False
    numbers = actual["numbers"]
    if expected == "probe":
        return actual["status"] == "enclosed" and not actual["skipped"] and numbers["attempted"] == 0
    area = numbers["outerM2"]
    if numbers["attempted"] != numbers["done"] + numbers["skipped"]:
        return False
    if expected == "deleted":
        return (actual["status"] == "open" and actual["complete"] is False
                and any(g.get("lengthMm", 0) > 600 for g in actual["gaps"]))
    if not (actual["complete"] and not actual["skipped"] and numbers["outside"] == 0
            and numbers["roomsM2"] < area <= numbers["hullM2"] + 1e-6
            and numbers["gridDifferencePct"] is not None and numbers["finalStatus"] == "enclosed"):
        return False
    if expected == "shortened":
        return (actual["status"] == numbers["preliminary"] == "open" and len(numbers["gaps"]) == 1
                and abs(numbers["gaps"][0]["mm"] - 400) <= 150 and 1 <= len(actual["bridges"]) <= 2
                and abs(area / actual["referenceM2"] - 1) <= 0.01)
    return (actual["status"] == "enclosed" and not actual["bridges"]
            and (actual["columnId"] in actual["used"] if expected == "column"
                 else abs(area / actual["referenceM2"] - 1) <= 0.005))


def matches(actual, expected):
    if isinstance(expected, str) and expected != "wall":
        return boundary_matches(actual, expected)
    if expected == "wall":
        fields = {"id", "kind", "start", "end", "mid", "centre", "radius", "widthMm", "levelName", "typeName"}
        return (isinstance(actual, dict) and set(actual) == fields and actual["widthMm"] > 0
                and actual["kind"] in ("line", "arc", "other") and len(actual["start"]) == 3)
    if isinstance(expected, dict):
        return (isinstance(actual, dict) and set(actual) == set(expected)
                and all(matches(actual[k], v) for k, v in expected.items()))
    if isinstance(expected, list):
        return (isinstance(actual, list) and len(actual) == len(expected)
                and all(matches(a, b) for a, b in zip(actual, expected)))
    if type(expected) in (int, float):
        return type(actual) in (int, float) and math.isclose(actual, expected, abs_tol=1e-6)
    return type(actual) is type(expected) and actual == expected


def request(name, document_id):
    body, extra, _ = (CHECKS | CASES)[name]
    guard = "var checkDoc = document.GetHashCode().ToString();\n"
    if document_id is not None:
        guard += 'if (checkDoc != ' + json.dumps(document_id) + ') return new { changed = true };\n'
    return {"task": "Check base helper " + name, "probe": True, "uses": extra if name in CASES else [name, *extra],
            "code": guard + body + "\nreturn new { checkDoc, year = document.Application.VersionNumber, value };"}


async def deleted_wall(harness, document_id):
    """Fixed fixture only. Production probes must still refuse caller-authored deletion."""
    if not document_id:
        raise ValueError("No guarded fixture document.")
    async with harness.bound():
        args = request("deleted_wall", document_id)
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


async def run(service):
    if set(CHECKS) != set(helpers.catalogue.latest):
        raise ValueError("Helper checks and catalogue names differ.")
    failures = 0
    document_id = None
    for name, (_, _, expected) in (CHECKS | CASES).items():
        if name == "deleted_wall":
            result = await deleted_wall(service.harness, document_id)
        else:
            async for frame in service.code(request(name, document_id)):
                if frame["event"] == "turn_completed":
                    result = frame["data"]
        receipt = result.get("execution", {})
        payload = receipt.get("result")
        payload = payload if isinstance(payload, dict) else {}
        if document_id is None and payload.get("checkDoc"):
            document_id = payload["checkDoc"]
            print("Revit", payload.get("year"), flush=True)
        valid = (result["state"] == "answered" and receipt.get("success") is True
                 and receipt.get("rolled_back") is True and document_id and payload.get("checkDoc") == document_id)
        if valid and name == "column_corner" and isinstance(payload.get("value"), dict) and payload["value"].get("skip"):
            print("SKIP", name, payload["value"]["skip"], flush=True)
            continue
        ok = valid and matches(payload.get("value"), expected)
        shown = payload.get("value", result.get("errors", receipt.get("error", result.get("text"))))
        print("PASS" if ok else "FAIL", name, json.dumps(shown, ensure_ascii=True), flush=True)
        if not ok:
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
