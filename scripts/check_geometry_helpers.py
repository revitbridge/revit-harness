"""Run with uv run scripts/check_geometry_helpers.py on an open small Revit test project.

Checks the planar-region and 3D geometry base helpers on real Revit, one
rollback-only probe per helper. Most probes build their own lines, arcs, loops
and solids. The probes for FacesAlong, DimensionLine, RayHits and
GeometryPoints need a straight basic wall; DimensionLine also needs a floor
plan of that wall's level. SectionBox, ViewFrame and DimensionLine create a
section view inside the probe, and RayHits creates a 3D view, so the project
needs section and 3D view types. ScreenMap reads the active view's window: make
a plan, section, elevation or orthographic 3D view active. A probe whose
fixture is missing prints NOT RUN with the reason. Every probe rolls back.
Ctrl+C stops the run.
"""
import asyncio
import json
import re
import sys

from revit_harness import cli, helpers
from revit_harness.service import Service


PRE = """var fails = new List<string>();
var info = new List<string>();
int checks = 0;
void Check(bool ok, string what) { checks++; if (!ok) fails.Add(what); }
bool Near(double a, double b, double tol = 1e-6) => Math.Abs(a - b) <= tol * Math.Max(1, Math.Abs(b));
XYZ Mp(double x, double y, double z = 0) => new XYZ(x / 0.3048, y / 0.3048, z / 0.3048);
CurveLoop Rect(double x0, double y0, double x1, double y1) => CurveLoop.Create(new List<Curve> {
    Line.CreateBound(Mp(x0, y0), Mp(x1, y0)), Line.CreateBound(Mp(x1, y0), Mp(x1, y1)),
    Line.CreateBound(Mp(x1, y1), Mp(x0, y1)), Line.CreateBound(Mp(x0, y1), Mp(x0, y0)) });
"""
RETURN = """
var value = new { failed = fails, checks, info };
return new { checkDoc, year = document.Application.VersionNumber, value };"""


def skip(condition, reason):
    # No Application read here: the probe check would take the member assignments for setting changes.
    return f"if ({condition}) return new {{ checkDoc, value = new {{ skip = {json.dumps(reason)} }} }};\n"


WALL = """var wall = new FilteredElementCollector(document).OfClass(typeof(Wall)).Cast<Wall>()
    .FirstOrDefault(w => w.WallType.Kind == WallKind.Basic && w.Location is Autodesk.Revit.DB.LocationCurve lc
        && lc.Curve is Line && w.get_BoundingBox(null) != null);
""" + skip("wall == null", "no straight basic wall in the project") + """var line = (Line)((Autodesk.Revit.DB.LocationCurve)wall.Location).Curve;
var n = XYZ.BasisZ.CrossProduct(line.Direction).Normalize();
var bb = wall.get_BoundingBox(null);
"""
SECTION_TYPE = """var sectionType = new FilteredElementCollector(document).OfClass(typeof(ViewFamilyType)).Cast<ViewFamilyType>()
    .FirstOrDefault(t => t.ViewFamily == ViewFamily.Section);
""" + skip("sectionType == null", "no section view type in the project")
INSTANCE = """var instance = new FilteredElementCollector(document).OfClass(typeof(FamilyInstance)).Cast<FamilyInstance>()
    .FirstOrDefault(i => i.get_BoundingBox(null) != null);
double slack = 1 / 304.8;
bool Inside(XYZ p, BoundingBoxXYZ b) => p.X >= b.Min.X - slack && p.X <= b.Max.X + slack
    && p.Y >= b.Min.Y - slack && p.Y <= b.Max.Y + slack && p.Z >= b.Min.Z - slack && p.Z <= b.Max.Z + slack;
"""
# A section looking north at three points: right is east, up is Z, the cut plane 0.5 m in front.
NORTH = "SectionBox(new List<XYZ> { Mp(0,0,0), Mp(4,1,3), Mp(2,2,1) }, XYZ.BasisY, null, 500)"


def block(*lines):
    return "{\n" + "\n".join(lines).strip("\n") + "\n}\n"


def probe(body, uses=(), conditional=0):
    """A probe body, the other helpers it calls and the fewest checks it runs."""
    # Count calls of Check itself, not of helpers whose names end in Check, such as TilingCheck.
    return body, list(uses), len(re.findall(r"(?<![\w.])Check\(", body)) - conditional


AREA = [block("""var sq = Rect(0, 0, 10, 5);
Check(Near(LoopAreaM2(sq, XYZ.BasisZ), 50), "ccw +50");
var cw = CurveLoop.CreateViaCopy(sq); cw.Flip();
Check(Near(LoopAreaM2(cw, XYZ.BasisZ), -50), "cw -50");
Check(Near(LoopAreaM2(cw), 50), "unsigned 50");"""), block("""// A 10 x 4 rectangle whose right side bulges out as a half circle of radius 2 m, then bites in.
var l = CurveLoop.Create(new List<Curve> { Line.CreateBound(Mp(0,0), Mp(10,0)), Arc.Create(Mp(10,0), Mp(10,4), Mp(12,2)), Line.CreateBound(Mp(10,4), Mp(0,4)), Line.CreateBound(Mp(0,4), Mp(0,0)) });
Check(Near(LoopAreaM2(l, XYZ.BasisZ), 40 + Math.PI * 2, 1e-9), "bulge " + LoopAreaM2(l, XYZ.BasisZ));
var bite = CurveLoop.Create(new List<Curve> { Line.CreateBound(Mp(0,0), Mp(10,0)), Arc.Create(Mp(10,0), Mp(10,4), Mp(8,2)), Line.CreateBound(Mp(10,4), Mp(0,4)), Line.CreateBound(Mp(0,4), Mp(0,0)) });
Check(Near(LoopAreaM2(bite, XYZ.BasisZ), 40 - Math.PI * 2, 1e-9), "bite " + LoopAreaM2(bite, XYZ.BasisZ));
bite.Flip();
Check(Near(LoopAreaM2(bite, XYZ.BasisZ), -(40 - Math.PI * 2), 1e-9), "bite cw");"""), block("""var tn = new XYZ(1, 1, 1).Normalize(); var u = XYZ.BasisZ.CrossProduct(tn).Normalize(); var v = tn.CrossProduct(u);
var o = Mp(5, 6, 7);
XYZ Q(double a, double b) => o + u * (a / 0.3048) + v * (b / 0.3048);
var t = CurveLoop.Create(new List<Curve> { Line.CreateBound(Q(0,0), Q(3,0)), Arc.Create(Q(3,0), Q(3,2), Q(4,1)), Line.CreateBound(Q(3,2), Q(0,2)), Line.CreateBound(Q(0,2), Q(0,0)) });
Check(Near(LoopAreaM2(t, tn), 6 + Math.PI / 2, 1e-9), "tilted " + LoopAreaM2(t, tn));
Check(Near(LoopAreaM2(t), 6 + Math.PI / 2, 1e-9), "own plane");
Check(Near(LoopAreaM2(t, -tn), -(6 + Math.PI / 2), 1e-9), "opposite normal negative");""")]

CONTAINS = [block("""var sq = Rect(0, 0, 10, 10);
Check(LoopContains(sq, Mp(5, 5)) == 1, "inside");
Check(LoopContains(sq, Mp(15, 5)) == -1, "outside");
Check(LoopContains(sq, Mp(10, 5)) == 0, "on edge");
Check(LoopContains(sq, Mp(10.0005, 5), 1) == 0, "within 1 mm counts as boundary");
Check(LoopContains(sq, Mp(10.002, 5), 1) == -1, "2 mm outside");
Check(LoopContains(sq, Mp(5, 5, 3), 1, XYZ.BasisZ) == 1, "projected along normal");
var cw = CurveLoop.CreateViaCopy(sq); cw.Flip();
Check(LoopContains(cw, Mp(5, 5)) == 1 && LoopContains(cw, Mp(-1, 5)) == -1, "cw same");"""), block("""var bulge = CurveLoop.Create(new List<Curve> { Line.CreateBound(Mp(0,0), Mp(10,0)), Arc.Create(Mp(10,0), Mp(10,4), Mp(12,2)), Line.CreateBound(Mp(10,4), Mp(0,4)), Line.CreateBound(Mp(0,4), Mp(0,0)) });
Check(LoopContains(bulge, Mp(11.5, 2)) == 1, "inside the bulge beyond the chord");
Check(LoopContains(bulge, Mp(12.5, 2)) == -1, "beyond the bulge");
Check(LoopContains(bulge, Mp(11.9, 3.9)) == -1, "outside near the arc's end");
Check(LoopContains(bulge, Mp(12, 2)) == 0, "on the arc");
var bite = CurveLoop.Create(new List<Curve> { Line.CreateBound(Mp(0,0), Mp(10,0)), Arc.Create(Mp(10,0), Mp(10,4), Mp(8,2)), Line.CreateBound(Mp(10,4), Mp(0,4)), Line.CreateBound(Mp(0,4), Mp(0,0)) });
Check(LoopContains(bite, Mp(9, 2)) == -1, "in the bite");
Check(LoopContains(bite, Mp(7, 2)) == 1, "before the bite");
Check(LoopContains(bite, Mp(9, 0.1)) == 1, "corner beside the bite");
Check(LoopContains(bite, Mp(9.9, 0.5)) == -1, "just inside the bite's disk");
var circle = CurveLoop.Create(new List<Curve> { Arc.Create(Mp(1,0), Mp(-1,0), Mp(0,1)), Arc.Create(Mp(-1,0), Mp(1,0), Mp(0,-1)) });
Check(LoopContains(circle, Mp(0, 0)) == 1 && LoopContains(circle, Mp(0.9, 0.4)) == 1 && LoopContains(circle, Mp(0.8, 0.8)) == -1, "circle");
circle.Flip();
Check(LoopContains(circle, Mp(0.1, -0.2)) == 1 && LoopContains(circle, Mp(2, 0)) == -1, "circle cw");""")]

ISLANDS = [block("""var big = Rect(0, 0, 20, 20); var hole = Rect(5, 5, 15, 15);
var inner = Rect(8, 8, 12, 12); inner.Flip(); var other = Rect(30, 0, 35, 5); other.Flip();
var isl = LoopIslands(new[] { inner, hole, other, big });
Check(isl.Count == 3, "three islands " + isl.Count);
Check(isl[0].holes.Count == 1 && Near(LoopAreaM2(isl[0].outer, XYZ.BasisZ), 400) && Near(LoopAreaM2(isl[0].holes[0], XYZ.BasisZ), -100), "big with hole");
Check(isl[1].holes.Count == 0 && Near(LoopAreaM2(isl[1].outer, XYZ.BasisZ), 25), "separate, wound ccw");
Check(isl[2].holes.Count == 0 && Near(LoopAreaM2(isl[2].outer, XYZ.BasisZ), 16), "island in hole");
Check(Near(LoopAreaM2(inner, XYZ.BasisZ), -16), "input unchanged");
bool threw = false; try { LoopIslands(new[] { Rect(0, 0, 1, 1) }, XYZ.BasisX); } catch (ArgumentException e) { threw = e.Message.Contains("no area"); }
Check(threw, "zero area about a wrong normal refused");""")]

CLEAN = [block("""// A 10 x 5 rectangle whose bottom edge is split in three, with a 0.9 mm edge and a 0.3 mm gap, out of order.
var c = new List<Curve> { Line.CreateBound(Mp(0,0), Mp(3,0)), Line.CreateBound(Mp(3,0), Mp(7,0)), Line.CreateBound(Mp(7,0), Mp(10,0)),
  Line.CreateBound(Mp(10,0), Mp(10,5)), Line.CreateBound(Mp(10,5), Mp(0.0003,5)), Line.CreateBound(Mp(0.0003,5), Mp(0.0003,5.0009)), Line.CreateBound(Mp(0,5), Mp(0,0)) };
var loop = CleanLoop(new[] { c[3], c[0], c[6], c[2], c[5], c[1], c[4] }, 1, XYZ.BasisZ);
Check(loop.Count() == 4, "four edges " + loop.Count());
Check(Near(LoopAreaM2(loop, XYZ.BasisZ), 50, 1e-3), "area " + LoopAreaM2(loop, XYZ.BasisZ));
var cw = new List<Curve> { Line.CreateBound(Mp(0,0), Mp(0,5)), Line.CreateBound(Mp(0,5), Mp(10,5)), Line.CreateBound(Mp(10,5), Mp(10,0)), Line.CreateBound(Mp(10,0), Mp(0,0)) };
Check(LoopAreaM2(CleanLoop(cw, 1, XYZ.BasisZ), XYZ.BasisZ) > 0, "wound counterclockwise");"""), block("""// The top edge steps down by 100 mm halfway: that perpendicular edge is real and stays.
var c = new List<Curve> { Line.CreateBound(Mp(0,0), Mp(10,0)), Line.CreateBound(Mp(10,0), Mp(10,5)), Line.CreateBound(Mp(10,5), Mp(5,5)),
  Line.CreateBound(Mp(5,5), Mp(5,5.1)), Line.CreateBound(Mp(5,5.1), Mp(0,5.1)), Line.CreateBound(Mp(0,5.1), Mp(0,0)) };
var loop = CleanLoop(c, 1, XYZ.BasisZ);
Check(loop.Count() == 6, "step kept " + loop.Count());
Check(loop.Any(x => Near(x.Length * 304.8, 100, 1e-6)), "100 mm edge intact");
Check(CleanLoop(c, 150, XYZ.BasisZ).Count() == 4, "a 150 mm tolerance merges the step");"""), block("""// A spike that runs out 2 m and back on the bottom edge, and the right side as two arcs of one circle.
var c = new List<Curve> { Line.CreateBound(Mp(0,0), Mp(7,0)), Line.CreateBound(Mp(7,0), Mp(5,0)), Line.CreateBound(Mp(5,0), Mp(10,0)),
  Arc.Create(Mp(10,0), Mp(12,2), Mp(10 + 2 * Math.Cos(-Math.PI / 4), 2 + 2 * Math.Sin(-Math.PI / 4))), Arc.Create(Mp(12,2), Mp(10,4), Mp(10 + 2 * Math.Cos(Math.PI / 4), 2 + 2 * Math.Sin(Math.PI / 4))),
  Line.CreateBound(Mp(10,4), Mp(0,4)), Line.CreateBound(Mp(0,4), Mp(0,0)) };
var loop = CleanLoop(c, 1, XYZ.BasisZ);
Check(loop.Count() == 4, "spike gone and arcs merged " + loop.Count());
Check(loop.Count(x => x is Arc) == 1, "one arc");"""), block("""bool threw = false;
try { CleanLoop(new List<Curve> { Line.CreateBound(Mp(0,0), Mp(1,0)), Line.CreateBound(Mp(1,0), Mp(1,1)), Line.CreateBound(Mp(1,1), Mp(0,1.01)) }, 1); }
catch (ArgumentException e) { threw = e.Message.Contains("CleanLoop"); }
Check(threw, "a 10 mm gap is refused");""")]

CARRIERS = [block("""// Three pieces of one wall line about 1 mm apart, a parallel line 5 mm off, a sloped line and two arcs of one circle.
var c = new List<Curve> { Line.CreateBound(Mp(0,0), Mp(3,0.0008)), Line.CreateBound(Mp(4,0.0005), Mp(6,0)), Line.CreateBound(Mp(9,0), Mp(7,-0.0004)),
  Line.CreateBound(Mp(0,0.005), Mp(5,0.005)), Line.CreateBound(Mp(0,0), Mp(3,3)),
  Arc.Create(Mp(12,0), Mp(10,2), Mp(10 + 2 * Math.Cos(Math.PI / 4), 2 * Math.Sin(Math.PI / 4))), Arc.Create(Mp(8,0.0003), Mp(10,2.0003), Mp(10 - 2 * Math.Cos(Math.PI / 4), 0.0003 + 2 * Math.Sin(Math.PI / 4))) };
var r = CurveCarriers(c, 2);
Check(r[0].group == r[1].group && r[1].group == r[2].group && r[3].group != r[0].group && r[4].group != r[0].group, "one wall line, the parallel apart");
Check(r[0].direction.IsAlmostEqualTo(XYZ.BasisX) || r[0].direction.IsAlmostEqualTo(-XYZ.BasisX), "snapped to X: " + r[0].direction);
Check(Math.Abs(r[4].direction.DotProduct(new XYZ(1, 1, 0).Normalize())) > 1 - 1e-12 && r[4].radius == 0, "sloped kept");
Check(r[5].group == r[6].group && Near(r[5].radius * 0.3048, 2, 1e-3) && r[5].origin.DistanceTo(Mp(10, 0.00015)) < 1e-6, "one circle: " + r[5].origin);
var face = CurveCarriers(c.Take(3).ToList(), 2, new List<Curve> { Line.CreateBound(Mp(-10, 0.0002), Mp(20, 0.0002)) });
Check(Math.Abs(face[0].origin.Y - Mp(0, 0.0002).Y) < 1e-12 && Math.Abs(face[0].direction.Y) < 1e-12, "reference line wins");
Check(Math.Abs(CurveCarriers(c.Take(3).ToList(), 2, null, new List<XYZ>())[0].direction.Y) > 0, "no axes keeps the fitted slope");""")]

ALIGN = [block("""// Room A and room B share x = 5 m, but B's edge lies 0.4 mm off and its corners 0.3 mm off.
var a = Rect(0, 0, 5, 4).ToList();
var b = new List<Curve> { Line.CreateBound(Mp(5.0004,0.0003), Mp(9,0)), Line.CreateBound(Mp(9,0), Mp(9,4)), Line.CreateBound(Mp(9,4), Mp(5.0004,4.0003)), Line.CreateBound(Mp(5.0004,4.0003), Mp(5.0004,0.0003)) };
var r = AlignCurves(new[] { a, b }, 1);
Check(r.loops.All(x => x != null), "both still closed");
var ea = r.curves[0][1]; var eb = r.curves[1][3];
Check(ea.GetEndPoint(0).DistanceTo(eb.GetEndPoint(1)) < 1e-12 && ea.GetEndPoint(1).DistanceTo(eb.GetEndPoint(0)) < 1e-12, "shared edges identical");
Check(r.moved > 0 && r.maxMoveMm <= 1 && r.collapsed == 0, "moved " + r.moved + " max " + r.maxMoveMm);
Check(Near(ea.GetEndPoint(0).X, ea.GetEndPoint(1).X, 1e-12), "shared edge exactly vertical");"""), block("""// A 10 m line 1.5 mm off level, and a 100 mm step that must stay.
var c = new List<Curve> { Line.CreateBound(Mp(0,0), Mp(10,0.0015)), Line.CreateBound(Mp(10,0.0015), Mp(10,5)), Line.CreateBound(Mp(10,5), Mp(5,5)),
  Line.CreateBound(Mp(5,5), Mp(5,5.1)), Line.CreateBound(Mp(5,5.1), Mp(0,5.1)), Line.CreateBound(Mp(0,5.1), Mp(0,0)) };
var r = AlignCurves(new[] { c }, 2);
var bottom = r.curves[0][0];
Check(Math.Abs(bottom.GetEndPoint(0).Y - bottom.GetEndPoint(1).Y) < 1e-12, "snapped to X");
Check(r.curves[0].Count == 6 && Near(r.curves[0][3].Length * 304.8, 100, 1e-6), "100 mm step intact");
Check(r.loops[0] != null && r.maxMoveMm <= 2, "closed, max " + r.maxMoveMm);
var none = AlignCurves(new[] { c }, 2, null, null, new List<XYZ>());
Check(Math.Abs(none.curves[0][0].GetEndPoint(1).Y - Mp(0, 0.0015).Y) < 1e-12, "no axes keeps the slope");"""), block("""// A 0.9 mm edge collapses at 1 mm. Revit cannot make lines under about 0.78 mm.
var c = new List<Curve> { Line.CreateBound(Mp(0,0), Mp(4,0)), Line.CreateBound(Mp(4,0), Mp(4,3)), Line.CreateBound(Mp(4,3), Mp(0.0009,3)), Line.CreateBound(Mp(0.0009,3), Mp(0,3)), Line.CreateBound(Mp(0,3), Mp(0,0)) };
var r = AlignCurves(new[] { c }, 1);
Check(r.collapsed == 1 && r.curves[0].Count == 4 && r.loops[0] != null, "collapsed " + r.collapsed);
// Ends chained 0.9 mm apart would move 1.35 mm: refused, naming the place.
var lines = Enumerable.Range(0, 4).Select(i => (IEnumerable<Curve>)new List<Curve> { Line.CreateBound(Mp(i * 0.0009, 0, 0), Mp(i * 0.0009, 1, 0)) }).ToList();
string msg = ""; try { AlignCurves(lines, 1, null, null, new List<XYZ>()); } catch (ArgumentException e) { msg = e.Message; }
Check(msg.Contains("would move") && msg.Contains("mm"), "chain refused: " + msg);
// A 1 mm edge whose ends are pulled to reference points 0.5 mm apart would fall below 0.8 mm.
var s = new List<Curve> { Line.CreateBound(Mp(0,0), Mp(0.001,0)), Line.CreateBound(Mp(0.001,0), Mp(0.001,1)), Line.CreateBound(Mp(0.001,1), Mp(0,0)) };
msg = ""; try { AlignCurves(new[] { s }, 0.4, new List<XYZ> { Mp(0.00025,0), Mp(0.00075,0) }, null, new List<XYZ>()); } catch (ArgumentException e) { msg = e.Message; }
Check(msg.Contains("short-curve"), "short edge refused: " + msg);"""), block("""// A wall face line at y = 0; a loop's bottom edge lies 0.6 mm above it.
var c = Rect(0, 0.0006, 3, 2).ToList();
var r = AlignCurves(new[] { c }, 1, null, new List<Curve> { Line.CreateBound(Mp(-5,0), Mp(5,0)) }, new List<XYZ>());
Check(Math.Abs(r.curves[0][0].GetEndPoint(0).Y) < 1e-12 && Math.Abs(r.curves[0][0].GetEndPoint(1).Y) < 1e-12, "bottom edge on the wall face");
Check(Near(r.maxMoveMm, 0.6, 1e-6), "moved 0.6 mm: " + r.maxMoveMm);"""), block("""// Two regions share a curved edge; one copy's centre is 0.3 mm off and runs the other way.
var a = new List<Curve> { Line.CreateBound(Mp(0,0), Mp(4,0)), Arc.Create(Mp(4,0), Mp(4,4), Mp(6,2)), Line.CreateBound(Mp(4,4), Mp(0,4)), Line.CreateBound(Mp(0,4), Mp(0,0)) };
var b = new List<Curve> { Arc.Create(Mp(4,4.0003), Mp(4,0.0003), Mp(6,2.0003)), Line.CreateBound(Mp(4,0.0003), Mp(8,0)), Line.CreateBound(Mp(8,0), Mp(8,4)), Line.CreateBound(Mp(8,4), Mp(4,4.0003)) };
var r = AlignCurves(new[] { a, b }, 1);
var p = (Arc)r.curves[0][1]; var q = (Arc)r.curves[1][0];
Check(p.Center.DistanceTo(q.Center) < 1e-9 && Math.Abs(p.Radius - q.Radius) < 1e-9, "one circle");
Check(p.GetEndPoint(0).DistanceTo(q.GetEndPoint(1)) < 1e-12 && p.Evaluate(0.5, true).DistanceTo(q.Evaluate(0.5, true)) < 1e-9, "identical arcs");
Check(r.loops.All(x => x != null), "both closed");""")]

SOLID = [block("""var solid = GeometryCreationUtilities.CreateExtrusionGeometry(new List<CurveLoop> { Rect(0, 0, 10, 10), Rect(4, 4, 6, 6) }, XYZ.BasisZ, 1);
var bottom = SolidLoops(solid, Plane.CreateByNormalAndOrigin(XYZ.BasisZ, XYZ.Zero));
Check(bottom.Count == 2 && LoopAreaM2(bottom[0], XYZ.BasisZ) > 0 && LoopAreaM2(bottom[1], XYZ.BasisZ) < 0, "outer ccw, hole cw: " + bottom.Count);
Check(Near(bottom.Sum(l => LoopAreaM2(l, XYZ.BasisZ)), 96, 1e-9), "96 m2: " + bottom.Sum(l => LoopAreaM2(l, XYZ.BasisZ)));
var top = SolidLoops(solid, Plane.CreateByNormalAndOrigin(-XYZ.BasisZ, new XYZ(0, 0, 1)));
Check(top.Count == 2 && Near(top.Sum(l => LoopAreaM2(l, -XYZ.BasisZ)), 96, 1e-9), "top about a downward normal");
Check(SolidLoops(solid, Plane.CreateByNormalAndOrigin(XYZ.BasisZ, new XYZ(0, 0, 0.5))).Count == 0, "no face in the middle");"""), block("""// A cylinder's cap is one loop of arcs with an exact area.
var disk = CurveLoop.Create(new List<Curve> { Arc.Create(Mp(2, 0), Mp(-2, 0), Mp(0, 2)), Arc.Create(Mp(-2, 0), Mp(2, 0), Mp(0, -2)) });
var cyl = GeometryCreationUtilities.CreateExtrusionGeometry(new List<CurveLoop> { disk }, XYZ.BasisZ, 1);
var cap = SolidLoops(cyl, Plane.CreateByNormalAndOrigin(XYZ.BasisZ, XYZ.Zero));
Check(cap.Count == 1 && cap[0].All(x => x is Arc) && Near(LoopAreaM2(cap[0], XYZ.BasisZ), 4 * Math.PI, 1e-9), "disk cap: " + string.Join(", ", cap.Select(l => LoopAreaM2(l, XYZ.BasisZ))));""")]

BOOLEAN = [block("""var a = new[] { Rect(0, 0, 10, 10) }; var b = new[] { Rect(5, 5, 15, 15) };
double M2(List<CurveLoop> r) => r.Sum(l => LoopAreaM2(l, XYZ.BasisZ));
Check(Near(M2(RegionBoolean(a, b, "union")), 175), "union");
Check(Near(M2(RegionBoolean(a, b, "intersect")), 25), "intersect");
Check(Near(M2(RegionBoolean(a, b, "difference")), 75), "difference");
var ring = RegionBoolean(a, new[] { Rect(3, 3, 7, 7) }, "difference");
Check(ring.Count == 2 && Near(M2(ring), 84) && ring.Count(l => LoopAreaM2(l, XYZ.BasisZ) < 0) == 1, "hole wound clockwise");
var apart = RegionBoolean(a, new[] { Rect(20, 0, 25, 5) }, "union");
Check(apart.Count == 2 && Near(M2(apart), 125), "disjoint union");
Check(RegionBoolean(a, new[] { Rect(20, 0, 25, 5) }, "intersect").Count == 0, "empty intersect");
Check(Near(M2(RegionBoolean(a, new CurveLoop[0], "difference")), 100) && RegionBoolean(new CurveLoop[0], a, "intersect").Count == 0, "empty operands");
var cw = Rect(0, 0, 10, 10); cw.Flip();
Check(Near(M2(RegionBoolean(new[] { cw }, b, "union")), 175), "winding ignored");
bool threw = false; try { RegionBoolean(a, b, "xor"); } catch (ArgumentException) { threw = true; }
Check(threw, "unknown op refused");
// A slab with a shaft hole, given first, minus a strip.
Check(Near(M2(RegionBoolean(new[] { Rect(4, 4, 6, 6), Rect(0, 0, 10, 10) }, new[] { Rect(0, 0, 10, 1) }, "difference")), 86), "hole in the input");"""), block("""double M2(List<CurveLoop> r) => r.Sum(l => LoopAreaM2(l, XYZ.BasisZ));
// A half disk on a rectangle's right side: arcs survive the boolean and the area stays exact.
var disk = CurveLoop.Create(new List<Curve> { Arc.Create(Mp(12, 2), Mp(8, 2), Mp(10, 4)), Arc.Create(Mp(8, 2), Mp(12, 2), Mp(10, 0)) });
var u = RegionBoolean(new[] { Rect(0, 0, 10, 4) }, new[] { disk }, "union");
Check(u.Count == 1 && u[0].Any(c => c is Arc) && Near(M2(u), 40 + 2 * Math.PI, 1e-9), "rectangle and half disk: " + M2(u));
// Neighbours sharing a whole edge merge; touching only gives no area.
var pair = RegionBoolean(new[] { Rect(0, 0, 5, 4) }, new[] { Rect(5, 0, 10, 4) }, "union");
Check(pair.Count == 1 && Near(M2(pair), 40, 1e-9), "shared edge merges: " + pair.Count);
string touch;
try { touch = Math.Round(RegionBoolean(new[] { Rect(0, 0, 5, 4) }, new[] { Rect(5, 0, 10, 4) }, "intersect").Sum(l => Math.Abs(LoopAreaM2(l, XYZ.BasisZ))), 9).ToString(); }
catch (InvalidOperationException e) { touch = e.Message; }
Check(touch == "0", "touching only: " + touch);
// A wall face with a door at its foot, in a vertical plane: the opening shares the bottom edge.
var face = CurveLoop.Create(new List<Curve> { Line.CreateBound(Mp(0,0,0), Mp(4,0,0)), Line.CreateBound(Mp(4,0,0), Mp(4,0,3)), Line.CreateBound(Mp(4,0,3), Mp(0,0,3)), Line.CreateBound(Mp(0,0,3), Mp(0,0,0)) });
var door = CurveLoop.Create(new List<Curve> { Line.CreateBound(Mp(1,0,0), Mp(2,0,0)), Line.CreateBound(Mp(2,0,0), Mp(2,0,2)), Line.CreateBound(Mp(2,0,2), Mp(1,0,2)), Line.CreateBound(Mp(1,0,2), Mp(1,0,0)) });
var cut = RegionBoolean(new[] { face }, new[] { door }, "difference", -XYZ.BasisY);
Check(cut.Count == 1 && Near(cut.Sum(l => LoopAreaM2(l, -XYZ.BasisY)), 10, 1e-9) && cut[0].All(c => Math.Abs(c.GetEndPoint(0).Y) < 1e-9), "U-shaped face in its own plane: " + cut.Count);""")]

TILING = [block("""var rooms = new[] { new[] { Rect(0,0,5,5) }, new[] { Rect(5,0,10,5) }, new[] { Rect(0,5,5,10) }, new[] { Rect(5,5,10,10) } };
var t = TilingCheck(rooms, new[] { Rect(0,0,10,10) });
Check(t.tiles && t.overlaps.Count == 0 && Near(t.partsM2, 100) && Near(t.outlineM2, 100) && Near(t.uncoveredM2, 0) && t.gaps.Count == 0, "tiles");
var bad = TilingCheck(new[] { new[] { Rect(0,0,6,5) }, new[] { Rect(5,0,10,5) }, new[] { Rect(0,5,5,10) } }, new[] { Rect(0,0,10,10) });
Check(!bad.tiles && bad.overlaps.Count == 1 && bad.overlaps[0].a == 0 && bad.overlaps[0].b == 1 && Near(bad.overlaps[0].m2, 5), "overlap 5 m2");
Check(Near(bad.uncoveredM2, 25) && bad.gaps.Count == 1, "gap 25 m2: " + bad.uncoveredM2);
var out1 = TilingCheck(new[] { new[] { Rect(0,0,12,10) } }, new[] { Rect(0,0,10,10) });
Check(Near(out1.outsideM2, 20) && !out1.tiles, "outside 20");"""), block("""var ring = new[] { new[] { Rect(0,0,10,3) }, new[] { Rect(0,7,10,10) }, new[] { Rect(0,3,3,7) }, new[] { Rect(7,3,10,7) } };
var t = TilingCheck(ring);
Check(!t.tiles && Near(t.uncoveredM2, 16) && t.gaps.Count == 1 && t.overlaps.Count == 0, "courtyard is a gap: " + t.uncoveredM2);""")]

SHARED = [block("""var a = Rect(0, 0, 10, 5); var b = Rect(10, 2, 20, 8); var c = Rect(10, -3, 20, 2);
var s = SharedEdges(new[] { a, b, c }, 1);
var right = s[0][1];
Check(right.role == "shared" && Near(right.sharedMm, 5000, 1e-6) && right.with.Count == 2 && right.exterior.Count == 0, "A right edge shared with B and C: " + right.role + " " + right.sharedMm);
Check(s[0][0].role == "exterior" && s[0][0].exterior.Count == 1, "A bottom exterior");
var bl = s[1][3];
Check(bl.role == "partial" && Near(bl.sharedMm, 3000, 1e-6) && bl.exterior.Count == 1 && Near(bl.exterior[0].Length * 304.8, 3000, 1e-6), "B left partial: " + bl.role + " " + bl.sharedMm);
Check(s[2][2].role == "shared" && s[2][2].with[0].loop == 1, "C top shared with B bottom");"""), block("""var a = CurveLoop.Create(new List<Curve> { Line.CreateBound(Mp(0,0), Mp(4,0)), Arc.Create(Mp(4,0), Mp(4,4), Mp(6,2)), Line.CreateBound(Mp(4,4), Mp(0,4)), Line.CreateBound(Mp(0,4), Mp(0,0)) });
var b = CurveLoop.Create(new List<Curve> { Arc.Create(Mp(4,4), Mp(4,0), Mp(6,2)), Line.CreateBound(Mp(4,0), Mp(8,0)), Line.CreateBound(Mp(8,0), Mp(8,4)), Line.CreateBound(Mp(8,4), Mp(4,4)) });
var s = SharedEdges(new[] { a, b });
Check(s[0][1].role == "shared" && s[1][0].role == "shared", "shared arc");
var half = CurveLoop.Create(new List<Curve> { Arc.Create(Mp(4,4), Mp(6,2), Mp(4 + 2 * Math.Sin(Math.PI / 4), 2 + 2 * Math.Cos(Math.PI / 4))), Line.CreateBound(Mp(6,2), Mp(8,2)), Line.CreateBound(Mp(8,2), Mp(8,4)), Line.CreateBound(Mp(8,4), Mp(4,4)) });
var s2 = SharedEdges(new[] { a, half });
Check(s2[0][1].role == "partial" && s2[0][1].exterior.Count == 1 && s2[0][1].exterior[0] is Arc, "half arc shared: " + s2[0][1].role + " " + s2[0][1].sharedMm);""")]

SPLIT = [block("""double M2(List<CurveLoop> r) => r.Sum(l => LoopAreaM2(l, XYZ.BasisZ));
var sq = new[] { Rect(0, 0, 10, 10) };
var full = SplitRegion(sq, new[] { Line.CreateBound(Mp(5, -1), Mp(5, 11)) });
Check(full.pieces.Count == 2 && full.pieces.All(p => Near(M2(p), 50)), "full cut: " + full.pieces.Count);
var part = SplitRegion(sq, new[] { Line.CreateBound(Mp(5, -1), Mp(5, 6)) });
Check(part.pieces.Count == 1 && Near(M2(part.pieces[0]), 100), "partial cut leaves one piece: " + part.pieces.Count);
var cross = SplitRegion(sq, new[] { Line.CreateBound(Mp(5, -1), Mp(5, 11)), Line.CreateBound(Mp(-1, 5), Mp(11, 5)) });
Check(cross.pieces.Count == 4 && cross.pieces.All(p => Near(M2(p), 25)), "two cuts four pieces: " + cross.pieces.Count);
Check(SplitRegion(sq, new[] { Line.CreateBound(Mp(5, 20), Mp(5, 30)) }).pieces.Count == 1, "cut outside the region");"""), block("""double M2(List<CurveLoop> r) => r.Sum(l => LoopAreaM2(l, XYZ.BasisZ));
// A U open at the top: arms 0..3 and 7..10 rise from a base 0..3 high. A cut at y = 6 crossing only the left arm.
var u = RegionBoolean(new[] { Rect(0, 0, 10, 10) }, new[] { Rect(3, 3, 7, 11) }, "difference");
var one = SplitRegion(u, new[] { Line.CreateBound(Mp(-1, 6), Mp(4, 6)) });
Check(one.pieces.Count == 2 && one.pieces.Any(p => Near(M2(p), 12)), "left arm top cut off: " + string.Join(",", one.pieces.Select(M2)));
Check(SplitRegion(u, new[] { Line.CreateBound(Mp(-1, 6), Mp(11, 6)) }).pieces.Count == 3, "both arms cut");"""), block("""double M2(List<CurveLoop> r) => r.Sum(l => LoopAreaM2(l, XYZ.BasisZ));
var slab = new[] { Rect(0, 0, 10, 10), Rect(1, 1, 2, 2) };
var r = SplitRegion(slab, null, new[] { new[] { Rect(4, 4, 6, 6) } });
Check(r.pieces.Count == 2 && r.inRegion.Count(i => i == 0) == 1 && r.inRegion.Count(i => i == -1) == 1, "inside and outside the zone");
Check(Near(M2(r.pieces[r.inRegion.IndexOf(0)]), 4) && Near(M2(r.pieces[r.inRegion.IndexOf(-1)]), 95), "areas with the slab's hole kept");
var cut = SplitRegion(slab, new[] { Line.CreateBound(Mp(5, -1), Mp(5, 11)) });
Check(cut.pieces.Count == 2 && cut.pieces.Any(p => p.Count == 2 && Near(M2(p), 49)), "the half with the hole keeps it");""")]

FRAME = [block("""var f = FrameOf(Mp(1, 2, 3), new XYZ(2, 0, 0));
Check(f.BasisX.IsAlmostEqualTo(XYZ.BasisX) && f.BasisY.IsAlmostEqualTo(XYZ.BasisY) && f.BasisZ.IsAlmostEqualTo(XYZ.BasisZ), "x along, z up");
var g = FrameOf(XYZ.Zero, new XYZ(1, 1, 1));
Check(Near(g.BasisX.CrossProduct(g.BasisY).DotProduct(g.BasisZ), 1) && Near(g.BasisZ.DotProduct(g.BasisX), 0) && g.BasisZ.Z > 0, "orthonormal right-handed");
var h = FrameOf(XYZ.Zero, XYZ.BasisZ);
Check(Near(h.BasisX.CrossProduct(h.BasisY).DotProduct(h.BasisZ), 1) && Near(h.BasisZ.DotProduct(XYZ.BasisZ), 0), "vertical direction falls back");
Check(Near(h.Inverse.OfPoint(Mp(0, 0, 2)).X * 0.3048, 2), "local x along direction");
Check(f.IsConformal && g.IsConformal && h.IsConformal, "Revit reads the frames as conformal");""")]

PAIR = [block("""var skew = SegmentPair(Mp(0,0,0), Mp(10,0,0), Mp(5,-5,2), Mp(5,5,2));
Check(skew.relation == "skew" && Near(skew.distanceMm, 2000) && skew.onA.IsAlmostEqualTo(Mp(5,0,0)) && !skew.meets, "skew 2 m");
var cross = SegmentPair(Mp(0,0), Mp(10,0), Mp(5,-5), Mp(5,5));
Check(cross.relation == "coplanar" && cross.meets && Near(cross.s, 0.5) && Near(cross.t, 0.5), "crossing");
var miss = SegmentPair(Mp(0,0), Mp(10,0), Mp(12,-5), Mp(12,5));
Check(miss.relation == "coplanar" && !miss.meets && Near(miss.distanceMm, 2000) && Near(miss.s, 1), "lines meet beyond the segment");
Check(SegmentPair(Mp(0,0), Mp(10,0), Mp(12,-5), Mp(12,5), 1, false).meets, "infinite lines meet");
var over = SegmentPair(Mp(0,0), Mp(10,0), Mp(6,0), Mp(14,0));
Check(over.relation == "collinear" && over.meets && Near(over.s, 0.8), "overlap middle at 8 m: " + over.s);
var par = SegmentPair(Mp(0,0), Mp(10,0), Mp(12,1), Mp(14,1));
Check(par.relation == "parallel" && Near(par.distanceMm, Math.Sqrt(4 + 1) * 1000, 1e-6), "parallel apart: " + par.distanceMm);
var foot = SegmentPair(Mp(3,4), Mp(3,4), Mp(0,0), Mp(10,0));
Check(foot.relation == "point" && foot.onB.IsAlmostEqualTo(Mp(3,0)) && Near(foot.distanceMm, 4000), "point to segment");
var clash = SegmentPair(Mp(0,0,0), Mp(10,0,0), Mp(5,-5,0.08), Mp(5,5,0.08), 1, true, 50, 40);
Check(Near(clash.clearanceMm, -10), "clash by 10 mm: " + clash.clearanceMm);
// Revit's own closest points on unbounded lines agree.
var la = Line.CreateUnbound(Mp(0,0,0), XYZ.BasisX); var lb = Line.CreateUnbound(Mp(5,-5,2), XYZ.BasisY);
Check(la.Project(skew.onB).XYZPoint.IsAlmostEqualTo(skew.onA) && lb.Project(skew.onA).XYZPoint.IsAlmostEqualTo(skew.onB), "matches Curve.Project");""")]

PLANE = [block("""var pl = Plane.CreateByNormalAndOrigin(XYZ.BasisZ, Mp(0, 0, 3));
Check(PlaneHit(Mp(1,1,0), Mp(1,1,6), pl).IsAlmostEqualTo(Mp(1,1,3)), "crosses");
Check(PlaneHit(Mp(1,1,0), Mp(1,1,2), pl) == null, "segment stops short");
Check(PlaneHit(Mp(1,1,0), Mp(1,1,2), pl, false).IsAlmostEqualTo(Mp(1,1,3)), "line reaches");
Check(PlaneHit(Mp(0,0,1), Mp(5,0,1), pl, false) == null, "parallel");
var tilt = Plane.CreateByThreePoints(Mp(0,0,0), Mp(1,0,1), Mp(0,1,0));
var hit = PlaneHit(Mp(2,0,-5), Mp(2,0,5), tilt);
Check(hit != null && Math.Abs((hit - tilt.Origin).DotProduct(tilt.Normal)) < 1e-9 && Near(hit.Z * 0.3048, 2), "tilted plane: " + hit);""")]

PROJECT = [block("""var pl = Plane.CreateByNormalAndOrigin(XYZ.BasisZ, XYZ.Zero);
// A box edge loop that rises: bottom, a vertical edge, a sloped top edge, a vertical edge back.
var c = new List<Curve> { Line.CreateBound(Mp(0,0,1), Mp(4,0,1)), Line.CreateBound(Mp(4,0,1), Mp(4,0,3)), Line.CreateBound(Mp(4,0,3), Mp(4,3,5)), Line.CreateBound(Mp(4,3,5), Mp(0,3,5)), Line.CreateBound(Mp(0,3,5), Mp(0,0,1)) };
var r = ProjectToPlane(pl, new[] { Mp(1,2,9) }, c);
Check(r.collapsed == 1 && r.curves.Count == 4 && r.loop != null && Near(LoopAreaM2(r.loop, XYZ.BasisZ), 12), "plan loop: " + r.collapsed);
Check(r.points[0].IsAlmostEqualTo(Mp(1,2,0)), "point");
var ob = ProjectToPlane(pl, new[] { Mp(0,0,2) }, null, new XYZ(1, 0, -1));
Check(ob.points[0].IsAlmostEqualTo(Mp(2,0,0)), "oblique direction");
// A vertical half circle seen from 45 degrees becomes an elliptical arc through the projected arc points.
var arc = Arc.Create(Mp(0,0,0), Mp(4,0,0), Mp(2,0,2));
var e = ProjectToPlane(Plane.CreateByNormalAndOrigin(XYZ.BasisY, XYZ.Zero), null, new[] { arc }, new XYZ(0, 1, 0));
Check(e.curves[0].GetEndPoint(0).IsAlmostEqualTo(Mp(0,0,0)), "parallel arc kept");
var e2 = ProjectToPlane(pl, null, new[] { arc }, new XYZ(1, 1, -1));
var k = new XYZ(1, 1, -1).Normalize();
XYZ P(XYZ p) => p - k * (p.Z / k.Z);
bool same = Enumerable.Range(0, 9).All(i => e2.curves[0].Evaluate(i / 8.0, true).IsAlmostEqualTo(P(arc.Evaluate(i / 8.0, true)), 1e-9));
Check(e2.curves[0] is Ellipse && same, "ellipse matches projected arc points");
bool threw = false; try { ProjectToPlane(pl, null, new[] { arc }, new XYZ(1, 0, -1)); } catch (ArgumentException) { threw = true; }
Check(threw, "edge-on arc refused");""")]

BEND = [block("""var b = BendAround(Mp(0,0,3), Mp(10,0,3), XYZ.BasisZ, 300, 45, 4000, 6000);
Check(Near(b.runMm, 300) && Near(b.diagonalMm, 300 * Math.Sqrt(2)), "45 degrees");
Check(b.points.Count == 6 && b.points[1].IsAlmostEqualTo(Mp(3.7,0,3)) && b.points[2].IsAlmostEqualTo(Mp(4,0,3.3)) && b.points[3].IsAlmostEqualTo(Mp(6,0,3.3)) && b.points[4].IsAlmostEqualTo(Mp(6.3,0,3)), "points");
var t = BendAround(Mp(0,0), Mp(10,0), new XYZ(1, 1, 0), 500, 30, 2000, 2000);
Check(Near(t.runMm, 500 * Math.Sqrt(3)) && Near(t.diagonalMm, 1000) && t.points[2].IsAlmostEqualTo(Mp(2, 0.5)), "30 degrees, side from offset");
bool threw = false; try { BendAround(Mp(0,0), Mp(10,0), XYZ.BasisY, 300, 45, 100, 200); } catch (ArgumentException e) { threw = e.Message.Contains("need"); }
Check(threw, "no room refused");
var legs = Enumerable.Range(1, 5).Select(i => Line.CreateBound(b.points[i - 1], b.points[i])).ToList();
Check(Near(legs.Sum(l => l.Length) * 304.8, 9400 + 600 * Math.Sqrt(2)), "Revit makes every leg: " + legs.Sum(l => l.Length) * 304.8);""")]

SPANS = [block("""var m = MergeSpans(new[] { (0.0, 10.0), (20.0, 5.0), (30.0, 40.0) });
Check(m.merged.Count == 2 && Near(m.merged[0].to, 20) && Near(m.covered, 30) && m.gaps.Count == 1 && Near(m.gaps[0].from, 20) && Near(m.gaps[0].to, 30), "merged");
var w = MergeSpans(new[] { (0.0, 10.0), (10.5, 20.0), (30.0, 60.0) }, 1, -5, 50);
Check(w.merged.Count == 2 && Near(w.covered, 20 + 20) && w.gaps.Count == 2 && Near(w.gaps[0].from, -5) && Near(w.gaps[1].to, 30), "window: " + string.Join(";", w.gaps));
var e = MergeSpans(new (double, double)[0], 0, 0, 10);
Check(e.gaps.Count == 1 && Near(e.covered, 0), "empty window is one gap");""")]

HULL = [block("""var pts = new List<XYZ> { Mp(0,0,1), Mp(4,0,1), Mp(4,3,2), Mp(0,3,2), Mp(2,0,1), Mp(2,1.5,1.5), Mp(1,1,0), Mp(4,1.5,1), Mp(0,0.0003,1) };
var h = ConvexHull(pts);
Check(h.points.Count == 4 && h.loop != null && Near(LoopAreaM2(h.loop, XYZ.BasisZ), 12), "four corners ccw: " + h.points.Count);
var line = ConvexHull(new[] { Mp(0,0), Mp(1,1), Mp(2,2), Mp(3,3) });
Check(line.points.Count == 2 && line.loop == null, "collinear");
Check(ConvexHull(new[] { Mp(1,1), Mp(1,1.0002) }).points.Count == 1, "duplicates within tolerance");""")]

RECT = [block("""var a = 30 * Math.PI / 180; XYZ R(double x, double y) => Mp(x * Math.Cos(a) - y * Math.Sin(a), x * Math.Sin(a) + y * Math.Cos(a));
var pts = new List<XYZ> { R(0,0), R(10,0), R(10,4), R(0,4), R(5,2), R(3,4), R(10,1) };
var r = MinAreaRect(pts);
Check(Near(r.lengthMm, 10000, 1e-6) && Near(r.widthMm, 4000, 1e-6) && Near(r.areaM2, 40, 1e-6), "10 x 4: " + r.lengthMm + " " + r.widthMm);
Check(Math.Abs(Math.Abs(r.along.DotProduct(new XYZ(Math.Cos(a), Math.Sin(a), 0))) - 1) < 1e-9, "long axis at 30 degrees");
var d = MinAreaRect(pts, null, XYZ.BasisX);
Check(d.along.IsAlmostEqualTo(XYZ.BasisX) && d.areaM2 > 40, "along a given direction");
var box = FrameBox(pts, r.frame);
Check(Near(box.sizeMm.X, 10000, 1e-6) && Near(box.sizeMm.Y, 4000, 1e-6) && r.frame.IsConformal, "frame feeds FrameBox");""")]

BOX = [block("""var f = FrameOf(Mp(0,0,0), new XYZ(1, 1, 0));
var s = Math.Sqrt(0.5);
var pts = new List<XYZ> { Mp(0,0,0), Mp(3*s,3*s,0), Mp(3*s - s, 3*s + s, 2), Mp(-s, s, 2) };
var b = FrameBox(pts, f);
Check(Near(b.sizeMm.X, 3000) && Near(b.sizeMm.Y, 1000) && Near(b.sizeMm.Z, 2000) && Near(b.minMm.X, 0), "oriented sizes: " + b.sizeMm);
Check(b.corners.Count == 8 && b.corners[0].IsAlmostEqualTo(Mp(0,0,0)) && b.centre.IsAlmostEqualTo(Mp(s, 2 * s, 1)), "corners and centre");
var t = Transform.Identity; t.Origin = Mp(5, 5, 0); t.BasisX = XYZ.BasisY; t.BasisY = -XYZ.BasisX;
var bb = new BoundingBoxXYZ { Transform = t, Min = Mp(-1, -2, -3), Max = Mp(1, 2, 0) };
var back = FrameBox(null, null, bb);
Check(Near(back.sizeMm.X, 2000) && Near(back.sizeMm.Y, 4000) && Near(back.sizeMm.Z, 3000) && Near(back.minMm.Z, -3000) && back.centre.IsAlmostEqualTo(Mp(5, 5, -1.5)), "box read back");
var world = FrameBox(pts);
Check(Near(world.minMm.X, -s * 1000) && world.frame.BasisX.IsAlmostEqualTo(XYZ.BasisX), "axis-aligned");""")]

SAMPLES = [block("""var l = Line.CreateBound(Mp(0,0), Mp(10,0));
var c = CurveSamples(l, 5);
Check(c.Count == 5 && Near(c[1].atMm, 2500) && c[4].point.IsAlmostEqualTo(Mp(10,0)) && c[0].tangent.IsAlmostEqualTo(XYZ.BasisX) && c[0].normal.IsAlmostEqualTo(XYZ.BasisY), "count");
var s = CurveSamples(l, 0, 3000);
Check(s.Count == 4 && Near(s[3].atMm, 9000), "spacing leaves the remainder: " + s.Count);
var e = CurveSamples(l, 0, 2500);
Check(e.Count == 5 && Near(e[4].atMm, 10000), "spacing that divides includes the end");
var arc = Arc.Create(Mp(2,0), Mp(0,2), Mp(Math.Sqrt(2), Math.Sqrt(2)));
var a = CurveSamples(arc, 3);
Check(a[1].point.IsAlmostEqualTo(Mp(Math.Sqrt(2), Math.Sqrt(2)), 1e-9) && a[1].normal.IsAlmostEqualTo(new XYZ(-1, -1, 0).Normalize(), 1e-6), "arc normal toward the centre");
var at = CurveSamples(arc, 0, 0, new[] { 0.0, arc.Length * 304.8 });
Check(at.Count == 2 && at[1].point.IsAlmostEqualTo(Mp(0,2)), "at distances");
bool threw = false; try { CurveSamples(l, 0, 0, new[] { 20000.0 }); } catch (ArgumentException) { threw = true; }
Check(threw, "beyond the end refused");
// A clockwise arc from Revit: tangents follow the arc's own direction.
var cw = Arc.Create(Mp(0,2), Mp(2,0), Mp(Math.Sqrt(2), Math.Sqrt(2)));
var w = CurveSamples(cw, 3);
Check(w[0].tangent.IsAlmostEqualTo(XYZ.BasisX, 1e-9) && w[2].point.IsAlmostEqualTo(Mp(2,0), 1e-9), "clockwise arc: " + w[0].tangent);""")]

CROSSINGS = [block("""var ls = new List<Line>();
for (int i = 0; i < 3; i++) ls.Add(Line.CreateBound(Mp(0, i * 2, 3), Mp(10, i * 2, 3)));
for (int i = 0; i < 3; i++) ls.Add(Line.CreateBound(Mp(2 + i * 3, -1, 2.5), Mp(2 + i * 3, 5, 2.5)));
ls.Add(Line.CreateBound(Mp(8, 0, 3), Mp(12, 0, 3)));
ls.Add(Line.CreateBound(Mp(5, 1, 0), Mp(5, 1, 4)));
var x = SegmentCrossings(ls);
Check(x.Count(r => r.kind == "cross" && r.a < 3 && r.b >= 3 && r.b < 6) == 9, "grid crossings: " + x.Count);
Check(x.All(r => r.a < 3 && r.b < 6 ? Near(r.gapMm, -500) : true), "gap below by 500 mm");
Check(x.Count(r => r.kind == "overlap") == 1 && x.Any(r => r.kind == "overlap" && r.a == 0 && r.b == 6 && r.point.IsAlmostEqualTo(Mp(9, 0, 3))), "collinear overlap middle");
Check(!x.Any(r => r.a == 7 || r.b == 7), "vertical segment not compared");
var touch = SegmentCrossings(new List<Line> { Line.CreateBound(Mp(0,0), Mp(5,0)), Line.CreateBound(Mp(5,0), Mp(9,0)), Line.CreateBound(Mp(5,0), Mp(5,3)) });
Check(touch.Count == 3 && touch.All(r => r.kind == "cross"), "ends touching count as cross: " + touch.Count);""")]

SECTION = [block("""var pts = new List<XYZ> { Mp(0,0,0), Mp(4,1,3), Mp(2,2,1) };
var b = SectionBox(pts, XYZ.BasisY, null, 500);
Check(b.Transform.BasisZ.IsAlmostEqualTo(XYZ.BasisY) && b.Transform.BasisY.IsAlmostEqualTo(XYZ.BasisZ) && b.Transform.BasisX.IsAlmostEqualTo(-XYZ.BasisX), "box looks along BasisZ: " + b.Transform.BasisX + " " + b.Transform.BasisZ);
Check(Near(b.Min.Z, 0) && Near(b.Max.Z * 0.3048, 2 + 1) && Near(b.Transform.Origin.Y * 0.3048, -0.5), "cut 0.5 m in front at Min.Z, far to the back plus margin");
Check(Near((b.Max.X - b.Min.X) * 0.3048, 5) && Near((b.Max.Y - b.Min.Y) * 0.3048, 4) && Enumerable.Range(0, 3).All(i => b.get_MinEnabled(i) && b.get_MaxEnabled(i)), "extents with margins");
var c = SectionBox(pts, new XYZ(1, 0, -1), null, 0, -500, 1000);
Check(Near(c.Min.Z, 0) && Near(c.Max.Z * 0.3048, 1) && c.Transform.BasisY.Z > 0 && Near(c.Transform.BasisZ.DotProduct(new XYZ(1, 0, -1).Normalize()), 1) && Near(c.Transform.Origin.DotProduct(new XYZ(1, 0, -1).Normalize()) * 0.3048, 0.5), "inclined look, cut into the points");
bool threw = false; try { SectionBox(pts, XYZ.BasisZ); } catch (ArgumentException) { threw = true; }
Check(threw, "vertical look needs an up");"""), SECTION_TYPE, block(f"""// Revit's own reading of the box: the section looks north, so right is east and the view direction points back south.
var view = ViewSection.CreateSection(document, sectionType.Id, {NORTH});
document.Regenerate();
Check(view.ViewDirection.IsAlmostEqualTo(-XYZ.BasisY), "view direction toward the viewer: " + view.ViewDirection);
Check(view.RightDirection.IsAlmostEqualTo(XYZ.BasisX) && view.UpDirection.IsAlmostEqualTo(XYZ.BasisZ), "right east, up Z: " + view.RightDirection + " " + view.UpDirection);
Check(view.Origin.IsAlmostEqualTo(Mp(-0.5, -0.5, -0.5)), "origin at the crop's bottom-left corner on the cut plane 0.5 m in front: " + view.Origin);
var crop = FrameBox(null, null, view.CropBox);
Check(Near(crop.sizeMm.X, 5000) && Near(crop.sizeMm.Y, 4000), "crop size: " + crop.sizeMm);
Check(Near(crop.centre.X * 0.3048, 2) && Near(crop.centre.Z * 0.3048, 1.5), "crop centre: " + crop.centre);
var far = view.get_Parameter(BuiltInParameter.VIEWER_BOUND_OFFSET_FAR);
Check(far != null && Near(far.AsDouble() * 0.3048, 3), "far clip 3 m: " + (far == null ? "none" : Math.Round(far.AsDouble() * 304.8, 1) + " mm"));""")]

VIEW = [SECTION_TYPE, block(f"""var view = ViewSection.CreateSection(document, sectionType.Id, {NORTH});
document.Regenerate();
var f = ViewFrame(view, Mp(1, 1, 2), 300, 200, 0, XYZ.BasisX);
Check(f.frame.BasisX.IsAlmostEqualTo(view.RightDirection) && f.frame.BasisY.IsAlmostEqualTo(view.UpDirection) && f.frame.BasisZ.IsAlmostEqualTo(view.ViewDirection), "frame from the view");
Check(Near(f.viewMm.Z, -1500), "1.5 m beyond the cut plane is depth -1500 mm: " + f.viewMm);
Check(f.point.IsAlmostEqualTo(Mp(1, 1, 2) + view.RightDirection * (300 / 304.8) + view.UpDirection * (200 / 304.8)), "shifted right and up in the view");
Check(f.frame.OfPoint(f.viewMm / 304.8).IsAlmostEqualTo(Mp(1, 1, 2)), "back to world");
Check(f.relation == "in-plane" && ViewFrame(view, null, 0, 0, 0, XYZ.BasisY).relation == "perpendicular", "relations");
var o = ViewFrame(view, null, 0, 0, 0, new XYZ(1, 1, 1));
Check(o.relation == "oblique" && o.inView.IsAlmostEqualTo(new XYZ(1, 0, 1).Normalize()) && Near(o.outDeg, Math.Asin(Math.Sqrt(1.0 / 3)) * 180 / Math.PI), "oblique: " + o.outDeg);"""), block("""var plan = new FilteredElementCollector(document).OfClass(typeof(ViewPlan)).Cast<ViewPlan>()
    .FirstOrDefault(v => !v.IsTemplate && v.ViewType == ViewType.FloorPlan);
if (plan != null) Check(Near(ViewFrame(plan, Mp(1, 2, 3)).viewMm.Z, 3000) && plan.ViewDirection.IsAlmostEqualTo(XYZ.BasisZ), "plan depth is world Z");""")]

FACES = [WALL, block("""var found = FacesAlong(new object[] { wall }, n, "either", 1, 1);
Check(found.clusters.Count == 2, "two side planes: " + found.clusters.Count);
Check(found.faces.All(f => f.reference != null && f.id == wall.Id), "references and ids");
Check(Near(found.faces.Last().atMm - found.faces[0].atMm, wall.Width * 304.8), "a wall width apart: " + (found.faces.Last().atMm - found.faces[0].atMm));
Check(found.faces.All(f => Math.Abs(Math.Abs(f.normal.DotProduct(n)) - 1) < 1e-9), "normals along the wall normal");
var along = FacesAlong(new object[] { wall }, n, "parallel");
Check(along.faces.Count > 0 && along.faces.All(f => f.normal.DotProduct(n) > 0), "parallel only");
Check(FacesAlong(new object[] { wall }, n, "perpendicular").faces.All(f => Math.Abs(f.normal.DotProduct(n)) < 0.02), "perpendicular faces");"""), INSTANCE, block("""// Family geometry arrives through a GeometryInstance and must come back in model coordinates.
if (instance != null) Check(FacesAlong(new object[] { instance }, XYZ.BasisZ, "either", 1).faces.All(f => Inside(f.centre, instance.get_BoundingBox(null))), "instance faces in its box");""")]

PLAN = """var plan = new FilteredElementCollector(document).OfClass(typeof(ViewPlan)).Cast<ViewPlan>()
    .FirstOrDefault(v => !v.IsTemplate && v.ViewType == ViewType.FloorPlan && v.GenLevel != null && v.GenLevel.Id == wall.LevelId);
""" + skip("plan == null", "no floor plan of the wall's level")
DIMENSION = """var refs = new ReferenceArray(); refs.Append(pair[0].reference); refs.Append(pair[1].reference);
string got;
try { var dim = document.Create.NewDimension(VIEW, dl, refs); got = dim == null || !dim.Value.HasValue ? "none" : Math.Round(dim.Value.Value * 304.8, 3).ToString(); }
catch (Autodesk.Revit.Exceptions.ApplicationException e) { got = e.GetType().Name + ": " + e.Message; }
Check(got == Math.Round(wall.Width * 304.8, 3).ToString(), "VIEW dimension " + got + " for a wall " + Math.Round(wall.Width * 304.8, 3) + " mm wide");"""
DIM = [WALL, PLAN, SECTION_TYPE, block("""var faces = FacesAlong(new object[] { wall }, n, "either", 1, 1, plan);
Check(faces.clusters.Count >= 2, "two side planes in the plan: " + faces.clusters.Count);
var pair = new[] { faces.faces[faces.clusters[0][0]], faces.faces[faces.clusters.Last()[0]] };
var dl = DimensionLine(plan, pair.Select(f => (f.normal, f.centre)), line.Evaluate(0.5, true));
Check(Near(dl.Length * 304.8, wall.Width * 304.8) && Math.Abs(dl.Direction.DotProduct(n)) > 1 - 1e-9, "line across the wall");
""" + DIMENSION.replace("VIEW", "plan")), block("""// A section looking along the wall: the faces are seen edge-on and the line lies at their mean depth.
var section = ViewSection.CreateSection(document, sectionType.Id, SectionBox(new[] { bb.Min, bb.Max }, line.Direction, null, 500));
document.Regenerate();
var faces = FacesAlong(new object[] { wall }, n, "either", 1, 1, section);
Check(faces.clusters.Count >= 2, "two side planes in the section: " + faces.clusters.Count);
var pair = new[] { faces.faces[faces.clusters[0][0]], faces.faces[faces.clusters.Last()[0]] };
var dl = DimensionLine(section, pair.Select(f => (f.normal, f.centre)), null, 300);
""" + DIMENSION.replace("VIEW", "section")), block("""string msg = ""; try { DimensionLine(plan, new[] { (XYZ.BasisZ, Mp(0, 0, 0)), (XYZ.BasisZ, Mp(0, 0, 1)) }); } catch (ArgumentException e) { msg = e.Message; }
Check(msg.Contains("out of the view plane"), "face-on in a plan refused: " + msg);
msg = ""; try { DimensionLine(plan, new[] { (XYZ.BasisX, Mp(0, 0, 0)), (XYZ.BasisY, Mp(1, 0, 0)) }); } catch (ArgumentException e) { msg = e.Message; }
Check(msg.Contains("face 2"), "faces that are not parallel refused: " + msg);""")]

RAYS = [WALL, """var viewType = new FilteredElementCollector(document).OfClass(typeof(ViewFamilyType)).Cast<ViewFamilyType>()
    .FirstOrDefault(t => t.ViewFamily == ViewFamily.ThreeDimensional);
""" + skip("viewType == null", "no 3D view type in the project"), block("""var v3 = View3D.CreateIsometric(document, viewType.Id);
document.Regenerate();
var ids = new List<ElementId> { wall.Id };
// Start 5 m in front of the wall at several places, in case an opening is in the way.
var origin = new[] { 0.5, 0.3, 0.7 }.SelectMany(a => new[] { 0.5, 0.25, 0.75 }.Select(h => new XYZ(line.Evaluate(a, true).X, line.Evaluate(a, true).Y, bb.Min.Z + (bb.Max.Z - bb.Min.Z) * h) + n * (5000 / 304.8)))
    .FirstOrDefault(o => RayHits(document, o, -n, v3, null, ids).hits.Count > 0);
if (origin == null) Check(false, "no ray from 5 m in front reached the wall");
else
{
    var r = RayHits(document, origin, -n, v3, null, ids);
    Check(r.hits[0].id == wall.Id && r.hits[0].linkedId == ElementId.InvalidElementId, "the wall, not a link");
    Check(r.hits.Count >= 2 && Near(r.hits[1].mm - r.hits[0].mm, wall.Width * 304.8), "in and out a wall width apart: " + string.Join(", ", r.hits.Select(h => Math.Round(h.mm, 2))));
    Check(r.nearestMm == r.hits[0].mm && r.hits[0].point.IsAlmostEqualTo(origin - n * (r.hits[0].mm / 304.8)), "distance and point agree");
    Check(r.hits[0].normal != null && r.hits[0].normal.DotProduct(n) > 0.999, "the face normal points back at the ray: " + r.hits[0].normal + " " + r.hits[0].note);
    Check(r.hits.All(h => (h.normal == null) == (h.note != null)), "a missing normal has a reason: " + string.Join("; ", r.hits.Select(h => h.note)));
    // What Revit itself returned, to show where repeated hits come from.
    info.Add("merged " + r.merged);
    var raw = new ReferenceIntersector(ids, FindReferenceTarget.Face, v3) { FindReferencesInRevitLinks = true }.Find(origin, -n).OrderBy(x => x.Proximity);
    info.AddRange(raw.Select(x => Math.Round(x.Proximity * 304.8, 2) + " mm " + x.GetReference().ElementReferenceType + " " + x.GetReference().ConvertToStableRepresentation(document)));
    Check(RayHits(document, origin, -n, v3, null, ids, r.hits[0].mm + 1).hits.Count == 1, "maxMm stops after the first face");
    Check(RayHits(document, origin, n, v3, null, ids).nearestMm == null, "a ray pointing away hits nothing");
    Check(r.view.Contains(v3.Name), "the given view: " + r.view);
}""")]

POINTS = [WALL, INSTANCE, block("""var g = GeometryPoints(new object[] { wall });
Check(g.fromGeometry == 1 && g.fromBoxes == 0 && g.skipped.Count == 0 && g.points.Count >= 8, "wall from geometry: " + g.points.Count);
Check(g.points.All(p => Inside(p, bb)), "points inside the wall's box");
var box = FrameBox(g.points);
Check(Near(box.minMm.Z, bb.Min.Z * 304.8, 1e-3) && Near(box.maxMm.Z, bb.Max.Z * 304.8, 1e-3), "base and top match the box: " + box.minMm + " " + box.maxMm);
var loose = GeometryPoints(new object[] { wall }, true);
Check(loose.fromBoxes == 1 && loose.fromGeometry == 0 && loose.points.Count == 8, "boxes only");
Check(GeometryPoints(new object[] { "text" }).skipped.Count == 1, "text skipped with a reason");
// Family geometry arrives through a GeometryInstance and must come back in model coordinates.
if (instance != null) Check(GeometryPoints(new object[] { instance }).points.All(p => Inside(p, instance.get_BoundingBox(null))), "instance points in its box");""")]

SCREEN = ["""var view = document.ActiveView;
""" + skip("view == null || !(view is ViewPlan || view is ViewSection || view is View3D v3 && !v3.IsPerspective)",
           "the active view is not a plan, section, elevation or orthographic 3D view") + """var ui = new UIDocument(document).GetOpenUIViews().FirstOrDefault(u => u.ViewId == view.Id);
""" + skip("ui == null", "the active view has no open window"), block("""var corners = ui.GetZoomCorners(); var rect = ui.GetWindowRectangle();
var c = (corners[0] + corners[1]) / 2;
var m = ScreenMap(view, c);
Check(m.inside && Near(m.x, (rect.Left + rect.Right) / 2.0) && Near(m.y, (rect.Top + rect.Bottom) / 2.0), "zoom centre at the window centre: " + Math.Round(m.x, 2) + ", " + Math.Round(m.y, 2));
var back = ScreenMap(view, null, m.x, m.y).point - c;
var z = view.ViewDirection.Normalize();
Check((back - z * back.DotProduct(z)).GetLength() < 1e-6, "the screen point maps back: " + back);
var k = ScreenMap(view, corners[0]);
Check((Near(k.x, rect.Left) || Near(k.x, rect.Right)) && (Near(k.y, rect.Top) || Near(k.y, rect.Bottom)), "a zoom corner at a window corner: " + Math.Round(k.x, 2) + ", " + Math.Round(k.y, 2));
var up = ScreenMap(view, c + view.UpDirection * (corners[1] - corners[0]).GetLength());
Check(!up.inside && up.y < rect.Top, "far above is outside, above the window: " + Math.Round(up.y, 2));""")]


CHECKS = {
    "LoopAreaM2": probe("".join(AREA)),
    "LoopContains": probe("".join(CONTAINS)),
    "LoopIslands": probe("".join(ISLANDS), ["LoopAreaM2"]),
    "CleanLoop": probe("".join(CLEAN), ["LoopAreaM2"]),
    "CurveCarriers": probe("".join(CARRIERS)),
    "AlignCurves": probe("".join(ALIGN)),
    "SolidLoops": probe("".join(SOLID), ["LoopAreaM2"]),
    "RegionBoolean": probe("".join(BOOLEAN), ["LoopAreaM2"]),
    "TilingCheck": probe("".join(TILING)),
    "SharedEdges": probe("".join(SHARED)),
    "SplitRegion": probe("".join(SPLIT), ["LoopAreaM2", "RegionBoolean"]),
    "FrameOf": probe("".join(FRAME)),
    "SegmentPair": probe("".join(PAIR)),
    "PlaneHit": probe("".join(PLANE)),
    "ProjectToPlane": probe("".join(PROJECT), ["LoopAreaM2"]),
    "BendAround": probe("".join(BEND)),
    "MergeSpans": probe("".join(SPANS)),
    "ConvexHull": probe("".join(HULL), ["LoopAreaM2"]),
    "MinAreaRect": probe("".join(RECT), ["FrameBox"]),
    "FrameBox": probe("".join(BOX), ["FrameOf"]),
    "CurveSamples": probe("".join(SAMPLES)),
    "SegmentCrossings": probe("".join(CROSSINGS)),
    "SectionBox": probe("".join(SECTION), ["FrameBox"]),
    "ViewFrame": probe("".join(VIEW), ["SectionBox"], conditional=1),
    "FacesAlong": probe("".join(FACES), conditional=1),
    "DimensionLine": probe("".join(DIM), ["FacesAlong", "SectionBox"]),
    "RayHits": probe("".join(RAYS), conditional=1),
    "GeometryPoints": probe("".join(POINTS), ["FrameBox"], conditional=1),
    "ScreenMap": probe("".join(SCREEN)),
}


def mismatch(path, expected, actual):
    return f"{path} expected {json.dumps(expected)}, actual {json.dumps(actual)}"


def difference(value, fewest):
    """A probe passes when no check failed and at least its unconditional checks ran."""
    if not isinstance(value, dict):
        return mismatch("value", "checks object", value)
    if value.get("failed") != []:
        return mismatch("value.failed", [], value.get("failed"))
    checks = value.get("checks")
    if type(checks) is not int or checks < fewest:
        return mismatch("value.checks", f"at least {fewest}", checks)
    return None


def request(name, document_id):
    body, extra, _ = CHECKS[name]
    guard = "var checkDoc = document.GetHashCode().ToString();\n"
    if document_id is not None:
        guard += "if (checkDoc != " + json.dumps(document_id) + ") return new { changed = true };\n"
    return {"task": "Check geometry helper " + name, "probe": True, "uses": [name, *extra],
            "code": guard + PRE + body + RETURN}


def receipt_difference(result, receipt, payload, document_id):
    if result.get("state") != "answered":
        return mismatch("state", "answered", result.get("state"))
    for key in ("success", "rolled_back"):
        if receipt.get(key) is not True:
            return mismatch("execution." + key, True, receipt.get(key))
    if not document_id or payload.get("checkDoc") != document_id:
        return mismatch("execution.result.checkDoc", document_id or "document id", payload.get("checkDoc"))
    return None


async def run(service, names=None):
    names = list(CHECKS) if names is None else names
    if not set(CHECKS) <= set(helpers.catalogue.latest):
        raise ValueError("A geometry check names a helper the catalogue lacks.")
    failures = 0
    document_id = None
    for name in names:
        result = {}
        async for frame in service.code(request(name, document_id)):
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
        if not problem and isinstance(value, dict) and value.get("skip"):
            print("NOT RUN", name, value["skip"], flush=True)
            continue
        problem = problem or difference(value, CHECKS[name][2])
        shown = payload.get("value", result.get("errors", receipt.get("error", result.get("text"))))
        # A failing line names what failed before the probe's own output.
        print(f"FAIL {name} ({problem})" if problem else f"PASS {name}", json.dumps(shown, ensure_ascii=True), flush=True)
        if problem:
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
