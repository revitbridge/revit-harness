// Grid.Curve is derived: it stays null until the document regenerates.
var lazy = new Document();
var report = JsonSerializer.SerializeToElement(Runner.Execute(lazy, null)).GetProperty("Value");
if (report.GetProperty("failed").GetArrayLength() != 0 || report.GetProperty("created").GetArrayLength() != 3
    || report.GetProperty("category").GetString() != "OST_Grids" || lazy.Grids.Count != 3 || lazy.Regenerations != 0)
    throw new Exception("lazy curve: " + report);
lazy.Regenerate();
if (lazy.Grids.Any(g => g.Curve == null)) throw new Exception("stand-in curve");
// Once a curve exists, the ends must still match the row.
var moved = new Document { Ready = true, Shift = 1 };
Fails(moved, "moved curve");
// The name is checked even while the curve is null.
var renamed = new Document { Rename = true };
Fails(renamed, "renamed grid");
// Correct ends with a curve present pass.
var ready = new Document { Ready = true };
report = JsonSerializer.SerializeToElement(Runner.Execute(ready, null)).GetProperty("Value");
if (report.GetProperty("failed").GetArrayLength() != 0 || ready.Grids.Count != 3 || ready.Regenerations != 0)
    throw new Exception("ready curve: " + report);

void Fails(Document doc, string label) {
    var value = JsonSerializer.SerializeToElement(Runner.Execute(doc, null)).GetProperty("Value");
    var failed = value.GetProperty("failed");
    if (failed.GetArrayLength() != 3 || failed[0].GetProperty("check").GetString() != "verify"
        || failed[0].GetProperty("error").GetString() != "Verification failed." || doc.Grids.Count != 0)
        throw new Exception(label + ": " + value);
}

static class Runner {
    public static object Execute(Document document, object[] parameters) {
        // BODY
    }
}
record ElementId(long Value);
enum BuiltInCategory { OST_Grids = -2000220 }
enum TransactionStatus { Started, Committed, RolledBack }
static class NamingUtils { public static bool IsValidName(string name) => true; }
class Application { public double ShortCurveTolerance => 0.003; }
class Category { public ElementId Id = new((long)BuiltInCategory.OST_Grids); }
class Element {
    public ElementId Id;
    public Category Category = new();
    public virtual string Name { get; set; }
    public bool IsValidObject => true;
}
record XYZ(double X, double Y, double Z) {
    public static bool IsWithinLengthLimits(XYZ p) => true;
    public double DistanceTo(XYZ p) => Math.Sqrt((X - p.X) * (X - p.X) + (Y - p.Y) * (Y - p.Y) + (Z - p.Z) * (Z - p.Z));
}
class Curve {
    public XYZ A, B;
    public bool IsBound => true;
    public XYZ GetEndPoint(int i) => i == 0 ? A : B;
}
class Line : Curve { public static Line CreateBound(XYZ a, XYZ b) => new Line { A = a, B = b }; }
class Grid : Element {
    Document doc;
    Line line;
    string name;
    public bool Regenerated;
    public Curve Curve => doc.Ready || Regenerated ? Line.CreateBound(line.A with { X = line.A.X + doc.Shift }, line.B) : null;
    public override string Name { get => name; set => name = doc.Rename ? value + "x" : value; }
    public static Grid Create(Document d, Line l) {
        var grid = new Grid { doc = d, line = l, Id = new(100 + d.Grids.Count) };
        d.Grids.Add(grid);
        return grid;
    }
}
class Document {
    public List<Grid> Grids = new();
    public bool Ready, Rename;
    public double Shift;
    public int Regenerations;
    public Application Application => new();
    public void Regenerate() { Regenerations++; foreach (var grid in Grids) grid.Regenerated = true; }
    public Element GetElement(ElementId id) => Grids.FirstOrDefault(g => g.Id.Value == id.Value);
}
class FilteredElementCollector : List<Element> {
    public FilteredElementCollector(Document d) { AddRange(d.Grids); }
    public FilteredElementCollector OfClass(Type t) => this;
}
class SubTransaction : IDisposable {
    Document doc;
    int count;
    public SubTransaction(Document d) { doc = d; count = d.Grids.Count; }
    public TransactionStatus Start() => TransactionStatus.Started;
    public TransactionStatus Commit() => TransactionStatus.Committed;
    public TransactionStatus RollBack() { doc.Grids.RemoveRange(count, doc.Grids.Count - count); return TransactionStatus.RolledBack; }
    public void Dispose() {}
}
namespace Autodesk.Revit.Exceptions { class ArgumentException : System.Exception {} }
