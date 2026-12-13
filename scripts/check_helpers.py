"""Run with uv run scripts/check_helpers.py on an open small Revit test project.

Include a movable basic wall with a location curve and computed area, a floor type in OST_Floors,
a level and a material. Each check runs alone inside a rollback-only probe. Ctrl+C stops it.
"""
import asyncio
import json
import math
import sys

from revit_harness import cli, helpers
from revit_harness.service import Service


WALL = """var wall = new FilteredElementCollector(document).OfClass(typeof(Wall))
    .Cast<Wall>().First(w => w.WallType.Kind == WallKind.Basic && w.Location is Autodesk.Revit.DB.LocationCurve);
"""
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
CHECKS = {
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
var value = outer.IsOpen() ? -1 : outer.GetExactLength() * 304.8;""", ["LoopOf"], 7000),
    "CopyBy": (WALL + """var ids = CopyBy(document, wall.Id, 0, 0, 500);
var value = ids.Any(id => id != wall.Id && document.GetElement(id) is Wall);""", [], True),
    "MoveBy": (WALL + """var before = LocationCurve(wall).GetEndPoint(0);
MoveBy(document, wall.Id, 100, 0, 0);
document.Regenerate();
var value = (LocationCurve(wall).GetEndPoint(0).X - before.X) * 304.8;""", ["LocationCurve"], 100),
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


def matches(actual, expected):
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
    body, extra, _ = CHECKS[name]
    guard = "var checkDoc = document.GetHashCode().ToString();\n"
    if document_id is not None:
        guard += 'if (checkDoc != ' + json.dumps(document_id) + ') return new { changed = true };\n'
    return {"task": "Check base helper " + name, "probe": True, "uses": [name, *extra],
            "code": guard + body + "\nreturn new { checkDoc, year = document.Application.VersionNumber, value };"}


async def run(service):
    if set(CHECKS) != set(helpers.catalogue.latest):
        raise ValueError("Helper checks and catalogue names differ.")
    failures = 0
    document_id = None
    for name, (_, _, expected) in CHECKS.items():
        async for frame in service.code(request(name, document_id)):
            if frame["event"] == "turn_completed":
                result = frame["data"]
        receipt = result.get("execution", {})
        payload = receipt.get("result")
        payload = payload if isinstance(payload, dict) else {}
        if document_id is None and payload.get("checkDoc"):
            document_id = payload["checkDoc"]
            print("Revit", payload.get("year"), flush=True)
        ok = (result["state"] == "answered" and receipt.get("success") is True
              and receipt.get("rolled_back") is True and document_id and payload.get("checkDoc") == document_id
              and matches(payload.get("value"), expected))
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
