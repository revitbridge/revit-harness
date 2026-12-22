var doc = new Document();
doc.Seed();
var result = JsonSerializer.SerializeToElement(Runner.Execute(doc, null)).GetProperty("Value");
var failed = result.GetProperty("failed").EnumerateArray()
    .Select(f => f.GetProperty("index").GetInt32() + ":" + f.GetProperty("check").GetString() + ":" + f.GetProperty("error").GetString())
    .ToList();
var created = result.GetProperty("created").EnumerateArray().Select(c => doc.GetElement(new ElementId(c.GetInt64()))).ToList();
void Expect(bool ok, string what) { if (!ok) throw new Exception(what + " | " + result.ToString()); }
// CHECKS

// SHARED
static class Runner {
    public static object Execute(Document document, object[] parameters) {
        // BODY
    }
}
// SHARED
record ElementId(long Value);
enum BuiltInCategory { INVALID = -1, OST_Materials = 1, OST_Doors = 2, OST_Walls = 3, OST_Floors = 4 }
enum BuiltInParameter { INVALID = -1, ALL_MODEL_DESCRIPTION, FAMILY_ROUGH_WIDTH_PARAM }
enum StorageType { String, Integer, Double, ElementId }
enum SpecTypeId { Length, Number }
enum UnitTypeId { Millimeters }
class UnitUtils { public static double ConvertToInternalUnits(double n, UnitTypeId u) => n / 304.8; }
record Definition(SpecTypeId Spec, string Name = "") { public SpecTypeId GetDataType() => Spec; }
record InternalDefinition(SpecTypeId Spec, string Name, BuiltInParameter BuiltInParameter) : Definition(Spec, Name);
class Parameter {
    public object Value;
    public string Key;
    public string Id => Key;
    public bool IsReadOnly => false;
    public bool HasValue => Value != null;
    public Definition Definition => Key == "FAMILY_ROUGH_WIDTH_PARAM"
        ? new InternalDefinition(SpecTypeId.Length, "Rough Width", BuiltInParameter.FAMILY_ROUGH_WIDTH_PARAM)
        : new Definition(Key == "Width" ? SpecTypeId.Length : SpecTypeId.Number, Key);
    public StorageType StorageType => Key is "Width" or "FAMILY_ROUGH_WIDTH_PARAM" ? StorageType.Double : StorageType.String;
    public bool Set(string x) { Value = x; return true; }
    public bool Set(int x) { Value = x; return true; }
    public bool Set(double x) { Value = x; return true; }
    public bool Set(ElementId x) { Value = x; return true; }
    public string AsString() => (string)Value;
    public double AsDouble() => (double)Value;
    public int AsInteger() => (int)Value;
    public ElementId AsElementId() => (ElementId)Value;
}
class Category { public ElementId Id; public Category(BuiltInCategory c) => Id = new((long)c); }
class Element {
    public ElementId Id;
    public Document Doc;
    public Category Category;
    public string Name;
    public bool IsValidObject => true;
    public Dictionary<string, Parameter> P = new();
    public IEnumerable<Parameter> Parameters => new[] { LookupParameter("Width"), get_Parameter(BuiltInParameter.FAMILY_ROUGH_WIDTH_PARAM) };
    public Parameter LookupParameter(string k) => k == "Width" || k == "Description" ? (P.TryGetValue(k, out var p) ? p : P[k] = new() { Key = k }) : null;
    // A door type's rough width is a built-in parameter whose shown name is localized.
    public Parameter get_Parameter(BuiltInParameter b) => b == BuiltInParameter.FAMILY_ROUGH_WIDTH_PARAM && this is FamilySymbol
        ? (P.TryGetValue(b.ToString(), out var p) ? p : P[b.ToString()] = new() { Key = b.ToString() }) : null;
}
class ElementType : Element { public virtual ElementType Duplicate(string name) => throw new InvalidOperationException("not here"); }
class Level : Element {}
class Color { public byte Red, Green, Blue; public Color(byte r, byte g, byte b) { Red = r; Green = g; Blue = b; } }
class Material : Element {
    public Color Color;
    public Material() { Category = new(BuiltInCategory.OST_Materials); }
    public static ElementId Create(Document d, string name) => d.Add(new Material { Name = name }).Id;
    public Material Duplicate(string name) => Doc.Add(new Material { Name = name, Color = Color });
}
class FamilySymbol : ElementType {
    public string FamilyName;
    public override ElementType Duplicate(string name) => Doc.Add(new FamilySymbol { Name = name, FamilyName = FamilyName, Category = Category });
}
enum MaterialFunctionAssignment { None, Structure, Substrate, Insulation, Finish1, Finish2, Membrane, StructuralDeck }
enum ShellLayerType { Exterior, Interior }
class CompoundStructureLayer {
    public double Width;
    public MaterialFunctionAssignment Function;
    public ElementId MaterialId;
    public CompoundStructureLayer(double width, MaterialFunctionAssignment function, ElementId material) {
        Width = width; Function = function; MaterialId = material;
    }
}
class CompoundStructure {
    public List<CompoundStructureLayer> Layers = new();
    public int StructuralMaterialIndex = -1;
    public Dictionary<ShellLayerType, int> Shells = new() { [ShellLayerType.Exterior] = 1, [ShellLayerType.Interior] = 1 };
    public int LayerCount => Layers.Count;
    public void SetLayers(IList<CompoundStructureLayer> layers) => Layers = layers.ToList();
    public void SetNumberOfShellLayers(ShellLayerType t, int n) => Shells[t] = n;
    public CompoundStructure Copy() => new() { Layers = Layers.ToList(), StructuralMaterialIndex = StructuralMaterialIndex, Shells = new(Shells) };
}
class HostObjAttributes : ElementType {
    public CompoundStructure Structure;
    public CompoundStructure GetCompoundStructure() => Structure?.Copy();
    public void SetCompoundStructure(CompoundStructure s) => Structure = s;
}
class WallType : HostObjAttributes {
    public override ElementType Duplicate(string name) => Doc.Add(new WallType { Name = name, Structure = Structure?.Copy(), Category = Category });
}
class FloorType : HostObjAttributes {
    public override ElementType Duplicate(string name) => Doc.Add(new FloorType { Name = name, Structure = Structure?.Copy(), Category = Category });
}
class Document {
    public List<Element> Elements = new();
    long next = 100;
    public T Add<T>(T e) where T : Element { e.Id = new(next++); e.Doc = this; Elements.Add(e); return e; }
    public Element GetElement(ElementId id) => Elements.FirstOrDefault(e => e.Id == id);
    public void Seed() {
        Add(new Material { Name = "Concrete", Color = new Color(1, 2, 3) });
        Add(new Material { Name = "Plaster" });
        Add(new FamilySymbol { Name = "900", FamilyName = "Door", Category = new(BuiltInCategory.OST_Doors) });
        Add(new FamilySymbol { Name = "800", FamilyName = "Door", Category = new(BuiltInCategory.OST_Doors) });
        Add(new FamilySymbol { Name = "900", FamilyName = "Sliding", Category = new(BuiltInCategory.OST_Doors) });
        var one = new CompoundStructure();
        one.SetLayers(new List<CompoundStructureLayer> { new(0.5, MaterialFunctionAssignment.Structure, Elements[0].Id) });
        Add(new WallType { Name = "Generic", Structure = one, Category = new(BuiltInCategory.OST_Walls) });
    }
}
class FilteredElementCollector : List<Element> {
    public FilteredElementCollector(Document d) { AddRange(d.Elements); }
    public FilteredElementCollector OfClass(Type t) { RemoveAll(e => !t.IsInstanceOfType(e)); return this; }
    public FilteredElementCollector OfCategory(BuiltInCategory c) { RemoveAll(e => e.Category == null || e.Category.Id.Value != (long)c); return this; }
    public FilteredElementCollector WhereElementIsElementType() { RemoveAll(e => !(e is ElementType)); return this; }
}
enum TransactionStatus { Started, Committed, RolledBack }
class SubTransaction : IDisposable {
    Document doc;
    int count;
    public SubTransaction(Document d) { doc = d; count = d.Elements.Count; }
    public TransactionStatus Start() => TransactionStatus.Started;
    public TransactionStatus Commit() => TransactionStatus.Committed;
    public TransactionStatus RollBack() { doc.Elements.RemoveRange(count, doc.Elements.Count - count); return TransactionStatus.RolledBack; }
    public void Dispose() {}
}
// Task book 33 Q3: FindParameter tries a built-in parameter's English label.
static class LabelUtils {
    public static string GetLabelFor(BuiltInParameter b, Autodesk.Revit.ApplicationServices.LanguageType l) =>
        b == BuiltInParameter.FAMILY_ROUGH_WIDTH_PARAM ? "Rough Width" : "Label " + b;
}
namespace Autodesk.Revit.ApplicationServices { enum LanguageType { English_USA } }
