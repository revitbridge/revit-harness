var checkedDoc = new Document();
var checkedRun = JsonSerializer.SerializeToElement(Checked.Execute(checkedDoc, null)).GetProperty("Value");
var failed = checkedRun.GetProperty("failed");
if (failed.GetArrayLength() != 1 || failed[0].GetProperty("index").GetInt32() != 1
    || failed[0].GetProperty("check").GetString() != "verify"
    || failed[0].GetProperty("error").GetString() != "FAMILY_TOP_LEVEL_OFFSET_PARAM is 300 mm, expected 0 mm."
    || checkedRun.GetProperty("created").GetArrayLength() != 2 || checkedDoc.Made.Count != 2)
    throw new Exception("checked: " + checkedRun);
if (checkedRun.GetProperty("compared").GetInt32() != 2) throw new Exception("compared: " + checkedRun);
// An unconnected column has no top level, and one offset may be missing: nothing or not everything is compared.
foreach (var gone in new[] { BuiltInParameter.FAMILY_TOP_LEVEL_PARAM, BuiltInParameter.FAMILY_BASE_LEVEL_OFFSET_PARAM }) {
    var looseRun = JsonSerializer.SerializeToElement(Checked.Execute(new Document { Without = gone }, null)).GetProperty("Value");
    if (looseRun.GetProperty("compared").GetInt32() != 0 || looseRun.GetProperty("created").GetArrayLength() < 2)
        throw new Exception("not compared: " + looseRun);
}
var skippedDoc = new Document();
var skippedRun = JsonSerializer.SerializeToElement(Skipped.Execute(skippedDoc, null)).GetProperty("Value");
if (skippedRun.GetProperty("failed").GetArrayLength() != 0 || skippedDoc.Made.Count != 3)
    throw new Exception("skipped: " + skippedRun);

static class Checked {
    public static object Execute(Document document, object[] parameters) {
        // CHECKED
    }
}
static class Skipped {
    public static object Execute(Document document, object[] parameters) {
        // SKIPPED
    }
}
record ElementId(long Value);
enum BuiltInParameter { FAMILY_TOP_LEVEL_PARAM, FAMILY_TOP_LEVEL_OFFSET_PARAM, FAMILY_BASE_LEVEL_OFFSET_PARAM }
enum BuiltInCategory { OST_StructuralColumns }
enum StorageType { String, Integer, Double, ElementId }
class Parameter {
    public object Value;
    public bool HasValue => Value != null;
    public StorageType StorageType => Value is ElementId ? StorageType.ElementId : StorageType.Double;
    public double AsDouble() => (double)Value;
    public ElementId AsElementId() => (ElementId)Value;
}
class Document {
    public List<Element> Made = new();
    public BuiltInParameter? Without;
    // A stand-in for a column function that leaves a top offset on the second row: before
    // regeneration Revit already reports the stored offset.
    public Element Place(double x) {
        var column = new Element { Id = new(100 + Made.Count) };
        column.P[BuiltInParameter.FAMILY_TOP_LEVEL_PARAM] = new() { Value = new ElementId(5) };
        column.P[BuiltInParameter.FAMILY_TOP_LEVEL_OFFSET_PARAM] = new() { Value = (x == 2 ? 300 : 0) / 304.8 };
        column.P[BuiltInParameter.FAMILY_BASE_LEVEL_OFFSET_PARAM] = new() { Value = 0.0 };
        if (Without is BuiltInParameter gone) column.P.Remove(gone);
        Made.Add(column);
        return column;
    }
    public Element GetElement(ElementId id) => Made.FirstOrDefault(e => e.Id == id);
}
class Category { public ElementId Id = new(0); }
class Element {
    public ElementId Id;
    public Category Category = new();
    public bool IsValidObject => true;
    public Dictionary<BuiltInParameter, Parameter> P = new();
    public Parameter get_Parameter(BuiltInParameter b) => P.TryGetValue(b, out var p) ? p : null;
}
enum TransactionStatus { Started, Committed, RolledBack }
class SubTransaction : IDisposable {
    Document doc;
    int count;
    public SubTransaction(Document d) { doc = d; count = d.Made.Count; }
    public TransactionStatus Start() => TransactionStatus.Started;
    public TransactionStatus Commit() => TransactionStatus.Committed;
    public TransactionStatus RollBack() { doc.Made.RemoveRange(count, doc.Made.Count - count); return TransactionStatus.RolledBack; }
    public void Dispose() {}
}
