var doc = new Document();
var result = JsonSerializer.SerializeToElement(Runner.Execute(doc, null)).GetProperty("Value");
var errors = result.GetProperty("failed");
if (errors.GetArrayLength() != 3 || errors[0].GetProperty("check").GetString() != "set"
    || errors[0].GetProperty("error").GetString() != "wrong: No such parameter. Writable: 名称."
    || !errors[1].GetProperty("error").GetString().Contains("locked")
    || errors[2].GetProperty("check").GetString() != "verify" || doc.Rooms.Count != 2)
    throw new Exception(result.ToString());
var first = doc.Rooms[0];
var expected = new Dictionary<string, object> {
    {"编号","101"}, {"名称","办公室"}, {"楼板面层","地毯"}, {"ROOM_NUMBER","101"},
    {"Height",10.0}, {"Ratio",3.14}, {"Seats",5}, {"Enabled",1},
    {"Type",new ElementId(1)}, {"Level",new ElementId(2)}, {"Finish",new ElementId(3)},
    {"STRUCTURAL_MATERIAL_PARAM",new ElementId(3)}, {"INSTANCE_SILL_HEIGHT_PARAM",900 / 304.8},
    {"ROOM_FINISH_FLOOR","Tile"}
};
foreach (var pair in expected)
    if (!Equals(first.P[pair.Key].Value, pair.Value)) throw new Exception(pair.Key);
if (doc.Rooms[1].P["名称"].AsString() != "102") throw new Exception("next row");

static class Runner {
    public static object Execute(Document document, object[] parameters) {
        // BODY
    }
}
record ElementId(long Value);
enum BuiltInParameter { INVALID = -1, ROOM_NAME, ROOM_NUMBER, STRUCTURAL_MATERIAL_PARAM, INSTANCE_SILL_HEIGHT_PARAM, ROOM_FINISH_FLOOR }
enum BuiltInCategory { OST_Rooms }
enum StorageType { String, Integer, Double, ElementId }
enum SpecTypeId { Length, Number }
enum UnitTypeId { Millimeters }
class UnitUtils { public static double ConvertToInternalUnits(double n, UnitTypeId u) => n / 304.8; }
record Definition(SpecTypeId Spec, string Name = "") { public SpecTypeId GetDataType() => Spec; }
record InternalDefinition(SpecTypeId Spec, string Name, BuiltInParameter BuiltInParameter) : Definition(Spec, Name);
class Parameter {
    public string Id => Key;
    public object Value;
    public string Key;
    public bool IsReadOnly => Key == "locked";
    public bool HasValue => Value != null;
    public Definition Definition => Enum.TryParse(Key, out BuiltInParameter b)
        ? new InternalDefinition(Key == "INSTANCE_SILL_HEIGHT_PARAM" ? SpecTypeId.Length : SpecTypeId.Number, Key, b)
        : new Definition(Key is "Height" ? SpecTypeId.Length : SpecTypeId.Number, Key);
    public StorageType StorageType => Key switch {
        "Type" or "Finish" or "Level" or "STRUCTURAL_MATERIAL_PARAM" => StorageType.ElementId,
        "Height" or "Ratio" or "drift" or "INSTANCE_SILL_HEIGHT_PARAM" => StorageType.Double,
        "Seats" or "Enabled" => StorageType.Integer, _ => StorageType.String };
    public bool Set(string x) { Value = x; return true; }
    public bool Set(int x) { Value = x; return true; }
    public bool Set(double x) { Value = x; return true; }
    public bool Set(ElementId x) { Value = x; return true; }
    public string AsString() => (string)Value;
    public double AsDouble() => (double)Value + (Key == "drift" ? 0.000002 : 0.0000005);
    public int AsInteger() => (int)Value;
    // Like Revit before regeneration: a material set in this transaction reads back the old ID.
    public ElementId AsElementId() => Key == "STRUCTURAL_MATERIAL_PARAM" ? new ElementId(-1) : (ElementId)Value;
}
class Document {
    public List<Autodesk.Revit.DB.Architecture.Room> Rooms = new();
    public void Regenerate() {}
    public Document Create => this;
    public Autodesk.Revit.DB.Architecture.Room GetRoomAtPoint(XYZ p) => null;
    public Autodesk.Revit.DB.Architecture.Room NewRoom(Level l, UV p) {
        Rooms.Add(new() { Id = new(10+Rooms.Count), Location = new LocationPoint(new(p.X,p.Y,0)) });
        return Rooms.Last();
    }
    public Element GetElement(ElementId id) => id.Value == 2 ? new Level() : null;
}
record UV(double X, double Y);
record XYZ(double X, double Y, double Z) {
    public static bool IsWithinLengthLimits(XYZ p) => true;
    public double DistanceTo(XYZ p) => p == this ? 0 : 10;
}
record LocationPoint(XYZ Point);
class Category { public ElementId Id = new(0); }
class Element {
    public ElementId Id, LevelId = new(2);
    public Category Category = new();
    public string Name;
    public object Location;
    public bool IsValidObject => true;
    public Dictionary<string, Parameter> P = new();
    public IEnumerable<Parameter> Parameters => P.Values.ToList();
    public Parameter LookupParameter(string k) => k == "wrong" || Enum.IsDefined(typeof(BuiltInParameter), k) ? null : Get(k);
    public Parameter get_Parameter(BuiltInParameter b) => Get(b.ToString());
    Parameter Get(string k) => P.TryGetValue(k,out var p) ? p : P[k] = new() { Key=k };
}
class ElementType : Element { public ElementType() { Id=new(1); Name="A"; } }
class Level : Element { public double ProjectElevation; public Level() { Id=new(2); Name="L1"; } }
class Material : Element { public Material() { Id=new(3); Name="Oak"; } }
class FilteredElementCollector : List<Element> {
    public FilteredElementCollector(Document d) {}
    public FilteredElementCollector OfClass(Type t) { Add((Element)Activator.CreateInstance(t)); return this; }
    public FilteredElementCollector WhereElementIsElementType() => OfClass(typeof(ElementType));
}
enum TransactionStatus { Started, Committed, RolledBack }
class SubTransaction : IDisposable {
    Document doc;
    public SubTransaction(Document d) { doc = d; }
    public TransactionStatus Start() => TransactionStatus.Started;
    public TransactionStatus Commit() => TransactionStatus.Committed;
    public TransactionStatus RollBack() { doc.Rooms.RemoveAt(doc.Rooms.Count-1); return TransactionStatus.RolledBack; }
    public void Dispose() {}
}
namespace Autodesk.Revit.DB.Architecture { class Room : Element { public int Area => 1; } }
// Task book 33 Q3: FindParameter tries a built-in parameter's English label.
static class LabelUtils {
    public static string GetLabelFor(BuiltInParameter b, Autodesk.Revit.ApplicationServices.LanguageType l) => "Label " + b;
}
namespace Autodesk.Revit.ApplicationServices { enum LanguageType { English_USA } }
