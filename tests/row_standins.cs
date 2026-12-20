// Compile and exercise the same guarded bodies the fake TCP port receives.
using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;

class Runner {
    static object Grids(Document document, object[] parameters) { /*grids*/ }
    static object Levels(Document document, object[] parameters) { /*levels*/ }
    static object Lines(Document document, object[] parameters) { /*lines*/ }
    static object Cad(Document document, object[] parameters) { /*cad_blocks*/ }
    static object Elements(Document document, object[] parameters) { /*elements*/ }
    static object Rooms(Document document, object[] parameters) { /*room_edges*/ }
    static object Regions(Document document, object[] parameters) { /*regions*/ }

    static void Main() {
        var doc = new Document();
        JsonElement Run(Func<Document,object[],object> read, string key, string kind = "", string level = "",
                        string layer = "", string block = "") {
            var parameters = new object[]{key, 0, kind, level, 10, "", "OST_Doors", layer, block, "Mark",
                                          doc.GetHashCode().ToString()};
            var result = JsonSerializer.SerializeToElement(read(doc, parameters)).GetProperty("Value");
            return result.GetProperty("items");
        }
        doc.All.Add(new Grid());
        doc.All.Add(new Level());
        doc.All.Add(new ModelCurve());
        doc.All.Add(new ModelCurve { Category = new Category { Id = new ElementId(1) } });
        doc.All.Add(new DetailCurve());
        doc.All.Add(new Autodesk.Revit.DB.Architecture.Room { Category = new Category { Id = new ElementId(2) } });
        doc.All.Add(new Element { Category = new Category { Id = new ElementId(3) } });
        doc.All.Add(new ImportInstance());
        if (Run(Grids,"grids")[0].GetProperty("b")[0].GetInt32()!=3 ||
            Run(Levels,"levels")[0].GetProperty("z").GetDouble()!=10) throw new Exception("grid or level");
        foreach (string kind in new[]{"model","detail","room_separation"})
            if (Run(Lines,"lines",kind).GetArrayLength()!=1) throw new Exception(kind);
        var cad = Run(Cad,"lines","cad");
        if (cad.GetArrayLength()!=3 || cad[0].GetProperty("a")[0].GetDouble()!=20) throw new Exception("CAD transform");
        var blocks = Run(Cad,"cad_blocks");
        if (blocks.GetArrayLength()!=1 || blocks[0].GetProperty("block").GetString()!="Door" ||
            blocks[0].GetProperty("point")[1].GetDouble()!=6) throw new Exception("block");
        if (Run(Cad,"lines","cad","Door","not this layer").GetArrayLength()!=0 ||
            Run(Cad,"cad_blocks","","","","unknown").GetArrayLength()!=0 ||
            Run(Cad,"lines","cad","Door","Layer").GetArrayLength()!=3)
            throw new Exception("filter before copying CAD");
        if (Run(Elements,"elements","","Door")[0].GetProperty("values").GetProperty("Mark").GetString()!="001")
            throw new Exception("parameter");
        var rooms = JsonSerializer.SerializeToElement(Rooms(doc,
            new object[]{"room_edges", 0, "", "", doc.GetHashCode().ToString()})).GetProperty("Value");
        var edge = rooms.GetProperty("items")[0];
        if (edge.GetProperty("wall_id").GetInt32()!=10 ||
            Math.Abs(edge.GetProperty("point")[1].GetDouble()*304.8-5950)>1e-6 ||
            Math.Abs(edge.GetProperty("wall_point")[0].GetDouble()*304.8-1500)>1e-6 ||
            Math.Abs(edge.GetProperty("wall_point")[1].GetDouble()*304.8-6000)>1e-6 ||
            Math.Abs(edge.GetProperty("offset_along_wall").GetDouble()*304.8-4500)>1e-6 ||
            rooms.GetProperty("skipped").GetProperty("no_location").GetInt32()!=1)
            throw new Exception("room boundary on a reversed wall");
        JsonElement Circuits(string level, string phase, int offset = 0) {
            var args = new object[]{"regions", offset, "", level, phase, doc.GetHashCode().ToString()};
            return JsonSerializer.SerializeToElement(Regions(doc, args)).GetProperty("Value");
        }
        var last = Circuits("Door", "").GetProperty("items");
        if (last.GetArrayLength()!=3 || last[0].GetProperty("point")[0].GetDouble()!=2 ||
            !last[0].GetProperty("has_room").GetBoolean() || last[0].GetProperty("side_count").GetInt32()!=4 ||
            last[0].GetProperty("area").GetDouble()!=100 || last[1].GetProperty("point").ValueKind!=JsonValueKind.Null ||
            last[2].GetProperty("point")[1].GetDouble()!=9) throw new Exception("last phase");
        var first = Circuits("Door", "Existing");
        if (first.GetProperty("items").GetArrayLength()!=128 || first.GetProperty("next").GetInt32()!=128 ||
            Circuits("Door", "Existing", 128).GetProperty("items").GetArrayLength()!=1 ||
            Circuits("Missing", "").GetProperty("items").GetArrayLength()!=0 ||
            Circuits("Door", "Missing").GetProperty("items").GetArrayLength()!=0) throw new Exception("phase pages");
    }
}

enum BuiltInCategory { OST_RoomSeparationLines=1, OST_Rooms, OST_Doors }
enum BuiltInParameter { ROOM_NAME, ROOM_PHASE_ID, IMPORT_BASE_LEVEL, INSTANCE_REFERENCE_LEVEL_PARAM }
enum StorageType { String, Integer, ElementId, Double }
class SpecTypeId { public static object Length = new(); }
class Definition { public object GetDataType() => SpecTypeId.Length; }
class Parameter {
    public bool HasValue => true;
    public StorageType StorageType => StorageType.String;
    public Definition Definition => new();
    public string AsString() => "001";
    public int AsInteger() => 0;
    public double AsDouble() => 0;
    public ElementId AsElementId() => new(7);
}
class ElementId { public long Value; public ElementId(long v) { Value=v; } }
class Category { public string Name => "Layer"; public ElementId Id = new(0); }
class Element {
    public ElementId Id => new(10);
    public string Name => "Door";
    public Category Category = new();
    public ElementId LevelId => new(this is ImportInstance || Category.Id.Value == 3 ? 0 : 1);
    public ElementId OwnerViewId => new(2);
    public ElementId CreatedPhaseId => new(7);
    public ElementId GetTypeId() => new(3);
    public IList<Parameter> GetParameters(string name) => new List<Parameter>{new()};
    public Parameter get_Parameter(BuiltInParameter name) => new();
    public object Location = new LocationPoint();
}
class Level : Element { public double Elevation => 10; }
class View : Element { public Level GenLevel => new(); }
class Wall : Element { public Wall() { Location = new LocationCurve(); } }
class GraphicsStyle : Element { public Category GraphicsStyleCategory => new(); }
record Phase(string Name);
record UV(double U, double V);
record PlanCircuit(UV Point, bool IsRoomLocated = false, int SideNum = 4, double Area = 100) {
    public UV GetPointInside() => Point ?? throw new Autodesk.Revit.Exceptions.InvalidOperationException();
}
record PlanTopology(IEnumerable<PlanCircuit> Circuits);
class Document {
    public Phase[] Phases = { new("Existing"), new("New") };
    public PlanTopology get_PlanTopology(Level level, Phase phase) => phase == Phases[0]
        ? new(Enumerable.Repeat(new PlanCircuit(new UV(1,2)), 129))
        : new(new PlanCircuit[]{new(new UV(2,3), true), new(null), new(new UV(1,9))});
    public Document Settings => this;
    public List<Category> Categories = new();
    public List<Element> All = new();
    public Element GetElement(ElementId id) => id.Value switch { 1 or 7 => new Level(), 4 => new GraphicsStyle(),
        5 => new Wall(), 6 => new Wall { Location = null }, _ => new Element() };
}
class FilteredElementCollector : List<Element> {
    public FilteredElementCollector(Document d) : base(d.All) {}
    public FilteredElementCollector WhereElementIsNotElementType() => this;
    public void OfClass(Type c) => RemoveAll(e => !c.IsInstanceOfType(e));
    public void OfCategory(BuiltInCategory c) => RemoveAll(e => e.Category.Id.Value!=(long)c);
    public void OfCategoryId(ElementId id) => RemoveAll(e => e.Category.Id.Value!=id.Value);
}
record XYZ(double X, double Y, double Z);
record Hit(XYZ XYZPoint, double Parameter);
class GeometryObject { public ElementId GraphicsStyleId => new(4); }
class Curve : GeometryObject {
    public bool IsBound => true;
    public double Start, End = 3, Y;
    public double Length => Math.Abs(End-Start);
    public XYZ GetEndPoint(int i) => Evaluate(i,true);
    public XYZ Evaluate(double t,bool norm) => new(Start+t*(End-Start),Y,0);
    public Hit Project(XYZ p) => new(new XYZ(p.X,Y,0), 10+(Start-p.X));
    public double ComputeNormalizedParameter(double raw) => (raw-10)/Length;
}
class Line : Curve {}
class Grid : Element { public Curve Curve => new Line(); }
class CurveElement : Element {
    public Element LineStyle => new();
    public Curve GeometryCurve => new Line();
}
class ModelCurve : CurveElement {}
class DetailCurve : CurveElement {}
class LocationPoint { public XYZ Point => new(1,2,0); }
class LocationCurve { public Curve Curve => new Line { Start=6000/304.8, End=0, Y=6000/304.8 }; }
class Transform {
    public static Transform Identity => new();
    public XYZ BasisX => new(1,0,0);
    public XYZ Origin = new(0,0,0);
    public XYZ OfPoint(XYZ p) => new(Origin.X+p.X,Origin.Y+p.Y,Origin.Z+p.Z);
    public Transform Multiply(Transform t) => new() { Origin=OfPoint(t.Origin) };
}
class Options {}
class GeometryElement : List<GeometryObject> {}
class PolyLine : GeometryObject { public IList<XYZ> GetCoordinates() => new XYZ[]{new(0,0,0),new(0,1,0),new(1,1,0)}; }
class GeometryInstance : GeometryObject {
    public GeometryElement Children = new();
    public Transform Transform => new() { Origin=new(10,3,0) };
    public GeometryInstance GetSymbolGeometryId() => this;
    public ElementId SymbolId => new(8);
    public GeometryElement GetSymbolGeometry() => Children;
}
class ImportInstance : Element {
    public GeometryElement get_Geometry(Options opts) => new() {
        new GeometryInstance { Children = { new GeometryInstance { Children = {new Line(),new PolyLine()} } } } };
}
class SpatialElementBoundaryOptions : IDisposable { public void Dispose() {} }
record BoundarySegment(long Id) {
    public ElementId ElementId => new(Id);
    public Curve GetCurve() => new Line { Start=500/304.8, End=2500/304.8, Y=5950/304.8 };
}
namespace Autodesk.Revit.DB.Architecture {
    class Room : Element {
        public string Number => "A";
        public List<List<BoundarySegment>> GetBoundarySegments(SpatialElementBoundaryOptions opts)
            => new() { new() { new(5), new(6) } };
    }
}
namespace Autodesk.Revit.Exceptions { class RegenerationFailedException : Exception {} }
namespace Autodesk.Revit.Exceptions { class InvalidOperationException : Exception {} }
