"""Fixed read bodies. Copy native primitives, then do joins, geometry and ordering off the API thread."""
import asyncio
from revit_harness.document_changes import DocumentHeader, document_state
from revit_harness.errors import ApiError
from revit_harness.ports import current
from revit_harness.read_client import StampedClient


# The document guard occupies the last slot. Every argument, including the page
# offset and parameter names, is data. The pinned add-in compiles each RPC.
HEAD = """// revit-harness: row source
string source = (string)parameters[0];
int offset = Convert.ToInt32(parameters[1]);
string kind = (string)parameters[2];
string wantedLevel = (string)parameters[3];
var items = new List<object>();
var skipped = new Dictionary<string,int>();
void Skip(string why) { skipped[why] = skipped.TryGetValue(why, out int n) ? n+1 : 1; }
double[] Point(XYZ p) => new double[] {p.X, p.Y, p.Z};
var deadline = DateTime.UtcNow.AddMilliseconds(180);
void Budget() {
    if (items.Count > 5000 || DateTime.UtcNow >= deadline)
        throw new InvalidOperationException("Source read exceeded the callback budget or 5000 rows.");
}
var collector = new FilteredElementCollector(document).WhereElementIsNotElementType();
"""
LOOP = """
int seen = 0;
foreach (var e in collector) {
    if (seen >= offset && (seen-offset >= 128 || (seen > offset && DateTime.UtcNow >= deadline)))
        return new { items, skipped, next = seen };
    if (seen++ < offset) { Budget(); continue; }
    long id = e.Id.Value;
    int before = items.Count;
    try {
"""
LEVEL = """
        string level = (document.GetElement(e.LevelId) as Level)?.Name ??
            (document.GetElement(e.OwnerViewId) as View)?.GenLevel?.Name;
        if (level == null) {
            var parameter = e is ImportInstance ? BuiltInParameter.IMPORT_BASE_LEVEL :
                BuiltInParameter.INSTANCE_REFERENCE_LEVEL_PARAM;
            if (e.get_Parameter(parameter)?.AsElementId() is ElementId reference)
                level = (document.GetElement(reference) as Level)?.Name;
        }
        if (wantedLevel != "" && level != wantedLevel) continue;
"""
END = """
    } catch (Autodesk.Revit.Exceptions.RegenerationFailedException) { throw; }
      catch (Exception) {
        Budget();
        items.RemoveRange(before, items.Count-before);
        Skip("unreadable_element");
    }
}
return new { items, skipped, next = (int?)null };
"""
GRIDS = HEAD + "collector.OfClass(typeof(Grid));" + LOOP + """
        var grid = (Grid)e;
        string name = grid.Name;
        if (grid.Curve is Line line && line.IsBound)
            items.Add(new { name, a = Point(line.GetEndPoint(0)), b = Point(line.GetEndPoint(1)) });
        else items.Add(new { name, reason = "curved_grid" });
""" + END
LEVELS = HEAD + "collector.OfClass(typeof(Level));" + LOOP + """
        items.Add(new { name = e.Name, z = ((Level)e).Elevation });
""" + END
LINES = HEAD + "collector.OfClass(typeof(CurveElement));" + LOOP + LEVEL + """
        var ce = (CurveElement)e;
        bool separation = ce.Category?.Id.Value == (long)BuiltInCategory.OST_RoomSeparationLines;
        string line_kind = separation ? "room_separation" : e is DetailCurve ? "detail" : e is ModelCurve ? "model" : "";
        if (line_kind == "" || kind != "" && kind != line_kind) continue;
        string layer = ce.LineStyle?.Name;
        if (ce.GeometryCurve is Line line && line.IsBound)
            items.Add(new { id, level, layer, line_kind, a = Point(line.GetEndPoint(0)), b = Point(line.GetEndPoint(1)) });
        else items.Add(new { id, level, layer, line_kind, reason = "curved_line" });
""" + END
CAD = HEAD + """
collector.OfClass(typeof(ImportInstance));
long wantedId = Convert.ToInt64(parameters[4]);
string wantedName = (string)parameters[5];
string wantedLayer = (string)parameters[7];
string wantedBlock = (string)parameters[8];
""" + LOOP + LEVEL + """
        if (wantedId > 0 ? id != wantedId : wantedName != e.Name && wantedName != e.Category?.Name &&
            wantedName != document.GetElement(e.GetTypeId())?.Name) continue;
        bool readable = false;
        void Walk(GeometryElement geometry, Transform parent, int depth) {
            if (geometry == null || depth > 32) { Skip("unreadable_geometry"); return; }
            foreach (GeometryObject obj in geometry) {
                Budget();
                string layer = (document.GetElement(obj.GraphicsStyleId) as GraphicsStyle)?.GraphicsStyleCategory?.Name;
                if (obj is GeometryInstance instance) {
                    var transform = parent.Multiply(instance.Transform);
                    // The top-level instance is the drawing container, never a block.
                    if (source == "cad_blocks" && depth > 0) {
                        string block = document.GetElement(instance.GetSymbolGeometryId().SymbolId)?.Name;
                        var axis = transform.BasisX;
                        if (String.IsNullOrEmpty(block) || layer == null || Math.Abs(axis.Z) > 1e-9)
                            Skip("unreadable_block");
                        else if (wantedBlock == "" || block == wantedBlock)
                            items.Add(new { id, layer, block, point = Point(transform.Origin),
                                rotation = Math.Atan2(axis.Y, axis.X) * 180 / Math.PI });
                        readable = true;
                    }
                    Walk(instance.GetSymbolGeometry(), transform, depth+1);
                    continue;
                }
                readable = true;
                if (source != "lines") continue;
                if (layer == null) { Skip("unreadable_layer"); continue; }
                if (wantedLayer != "" && layer != wantedLayer) continue;
                void Segment(XYZ start, XYZ finish) {
                    items.Add(new { id, level, layer, a = Point(parent.OfPoint(start)), b = Point(parent.OfPoint(finish)) });
                }
                if (obj is Line line && line.IsBound) Segment(line.GetEndPoint(0), line.GetEndPoint(1));
                else if (obj is PolyLine poly) {
                    var pts = poly.GetCoordinates();
                    for (int i = 1; i < pts.Count; ++i) { Budget(); Segment(pts[i-1], pts[i]); }
                }
                else items.Add(new { id, level, layer, reason = obj is Curve ? "curved_line" : "unsupported_geometry" });
            }
        }
        var root = ((ImportInstance)e).get_Geometry(new Options());
        if (root != null) Walk(root, Transform.Identity, 0);
        if (!readable) Skip("unreadable_geometry");
""" + END.replace("unreadable_element", "unreadable_geometry")
ELEMENTS = HEAD + """
string category = (string)parameters[6];
if (category.StartsWith("OST_") && Enum.TryParse(category, out BuiltInCategory builtin))
    collector.OfCategory(builtin);
else {
    var cat = document.Settings.Categories.Cast<Category>().SingleOrDefault(c => c.Name == category);
    if (cat == null) return new { items, skipped, next = (int?)null };
    collector.OfCategoryId(cat.Id);
}
object Value(Parameter p) {
    if (p == null || !p.HasValue) return null;
    if (p.StorageType == StorageType.String) return p.AsString();
    if (p.StorageType == StorageType.Integer) return p.AsInteger();
    if (p.StorageType == StorageType.ElementId) return p.AsElementId().Value;
    if (p.StorageType != StorageType.Double) return null;
    return p.Definition.GetDataType().Equals(SpecTypeId.Length) ? Math.Round(p.AsDouble()*304.8,1) : p.AsDouble();
}
""" + LOOP + LEVEL + """
        var type = document.GetElement(e.GetTypeId());
        string type_name = type?.Name;
        var values = new Dictionary<string,object>();
        for (int i=9; i<parameters.Length-1; ++i) {
            Budget();
            string field = (string)parameters[i];
            var found = e.GetParameters(field);
            if (found.Count == 0 && type != null) found = type.GetParameters(field);
            if (found.Count != 1) { Skip(found.Count == 0 ? "missing_parameter" : "ambiguous_parameter"); break; }
            values[field] = Value(found[0]);
        }
        if (values.Count != parameters.Length-10) continue;
        if (e.Location is LocationPoint lp)
            items.Add(new { id, level, type_name, values, point = Point(lp.Point) });
        else if (e.Location is LocationCurve lc && lc.Curve is Curve c && c.IsBound)
            items.Add(new { id, level, type_name, values, a = Point(c.GetEndPoint(0)), b = Point(c.GetEndPoint(1)) });
        else Skip("no_location");
""" + END
REGIONS = HEAD + """
string wantedPhase = (string)parameters[4];
collector.OfClass(typeof(Level));
var level = collector.Cast<Level>().FirstOrDefault(l => l.Name == wantedLevel);
var phases = document.Phases.Cast<Phase>();
var phase = wantedPhase == "" ? phases.LastOrDefault() : phases.FirstOrDefault(p => p.Name == wantedPhase);
if (level == null || phase == null) return new { items, skipped, next = (int?)null };
// Revit can calculate the topology here in the add-in's existing callback.
var topology = document.get_PlanTopology(level, phase);
int seen = 0;
foreach (PlanCircuit circuit in topology.Circuits) {
    if (seen >= offset && (seen-offset >= 128 || (seen > offset && DateTime.UtcNow >= deadline)))
        return new { items, skipped, next = seen };
    if (seen++ < offset) { Budget(); continue; }
    UV uv;
    try { uv = circuit.GetPointInside(); }
    catch (Autodesk.Revit.Exceptions.InvalidOperationException) { uv = null; }
    items.Add(new { level = wantedLevel, point = uv == null ? null : new [] { uv.U, uv.V },
        area = circuit.Area, has_room = circuit.IsRoomLocated, side_count = circuit.SideNum });
}
return new { items, skipped, next = (int?)null };
"""
ROOMS = HEAD + "collector.OfCategory(BuiltInCategory.OST_Rooms);" + LOOP + LEVEL + """
        if (!(e is Autodesk.Revit.DB.Architecture.Room room)) continue;
        string room_number = room.Number, room_name = room.get_Parameter(BuiltInParameter.ROOM_NAME)?.AsString();
        long phase = room.get_Parameter(BuiltInParameter.ROOM_PHASE_ID)?.AsElementId()?.Value ?? room.CreatedPhaseId.Value;
        using (var options = new SpatialElementBoundaryOptions()) {
            var loops = room.GetBoundarySegments(options);
            if (loops == null || loops.Count == 0) { Skip("no_boundary"); continue; }
            foreach (var loop in loops) foreach (var part in loop) {
                Budget();
                if (!(document.GetElement(part.ElementId) is Wall wall)) continue;
                var axis = (wall.Location as LocationCurve)?.Curve;
                if (axis == null || !axis.IsBound) { Skip("no_location"); continue; }
                var curve = part.GetCurve();
                if (curve == null || !curve.IsBound) { Skip("unreadable_edge"); continue; }
                var mid = curve.Evaluate(0.5, true);
                var start = axis.Project(curve.GetEndPoint(0));
                var hit = axis.Project(mid);
                var end = axis.Project(curve.GetEndPoint(1));
                if (start == null || hit == null || end == null) { Skip("unreadable_edge"); continue; }
                var span = new [] { start.Parameter, hit.Parameter, end.Parameter };
                items.Add(new { id, level, level_z = (document.GetElement(e.LevelId) as Level)?.Elevation,
                    phase, room_number, room_name, wall_id = wall.Id.Value,
                    wall_point = Point(hit.XYZPoint),
                    offset_along_wall = axis.ComputeNormalizedParameter(hit.Parameter) * axis.Length,
                    point = Point(mid), length = curve.Length, span });
            }
        }
""" + END

BODIES = dict(grids=GRIDS, levels=LEVELS, elements=ELEMENTS, lines=LINES, cad_blocks=CAD, regions=REGIONS,
              room_edges=ROOMS)


async def check_stamp(stamp):
    ports = current()
    now = await document_state(await ports.revit.client(), ports.writes)
    if not isinstance(now, DocumentHeader) or not now.same_project(stamp):
        raise ApiError(409, "rows_changed", "The document changed during the read. Preview again.", rows_changed=True)


async def primitives(key, args, stamp, skipped):
    client = StampedClient(await current().revit.client(), expected=stamp.document_id)
    kind = args.get("kind", "")
    code = CAD if kind == "cad" else BODIES[key]
    values = [kind, args.get("level", "")]
    if key == "regions":
        values.append(args.get("phase", ""))
    else:
        values.extend([args.get("import_id", 0), args.get("import_name", ""), args.get("category", ""),
                       args.get("layer", args.get("style", "")), args.get("block", ""), *args.get("parameters", [])])
    offset = 0
    items = []
    while True:
        reply = await client.send_code(code, parameters=[key, offset, *values], guard_parameter=True)
        if client.changed:
            raise ApiError(409, "rows_changed", "The active document changed. Preview again.", rows_changed=True)
        if not reply.success:
            raise ApiError(503, "source_read_failed", reply.error or f"Cannot read {key}.")
        page = reply.result
        if (not isinstance(page, dict) or not isinstance(page.get("items"), list) or "next" not in page
                or not isinstance(page.get("skipped"), dict)
                or any(type(n) is not int or n < 0 for n in page["skipped"].values())):
            raise ApiError(503, "source_read_failed", f"Incomplete {key} read.")
        items.extend(page["items"])
        skipped.update(page["skipped"])
        if page["next"] is None:
            return items
        if type(page["next"]) is not int or not offset < page["next"] <= 50000 or len(items) > 50000:
            raise ValueError(f"{key} exceeds the guarded read limit.")
        offset = page["next"]
        await asyncio.sleep(0)
        await check_stamp(stamp)
