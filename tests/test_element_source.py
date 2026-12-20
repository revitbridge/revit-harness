"""Compile the actual generated method and callback against reversible stand-ins."""
from revit_harness import helpers
from tests.test_helpers import compile_standins


def test_typed_builtin_source(local):
    from revit_harness import element_source as source, mcp_server

    for name in mcp_server.CREATING_BUILTINS:
        pack = local.store.load(name)
        method = source.from_pack(pack, True)
        assert bool(method) == (name not in {"create_grids_array", "create_walls_by_points", "create_pipes_by_points"}), name
    pack = local.store.load("create_structural_column")
    method = source.from_pack(pack, True)
    rows = [dict(type_name="柱甲", level_name="L1", x=i, y=0) for i in range(3)]
    code = source.program(method, rows)
    assert code.count("Element CreateStructuralColumn(") == code.count("sealed class CreateStructuralColumnRow") == 1
    assert "string typeName" in code and "string levelName" in code and "double x" in code
    assert "var rows = new List<CreateStructuralColumnRow>" in code
    assert code.count('new CreateStructuralColumnRow { TypeName = "柱甲"') == 3
    assert "double X { get; set; }" in code and 'LevelName = "L1"' in code
    assert ".Split(" not in code and "TryParse(" not in code and "type_name" not in code
    assert "FAMILY_BASE_LEVEL_OFFSET_PARAM" in code and "FAMILY_TOP_LEVEL_PARAM" in code
    for kind in ("door", "window"):
        item = source.from_pack(local.store.load(f"create_{kind}_on_wall"), True)
        built = source.program(item, [dict(x=10, y=20, level_name="L1", type_name="A")])
        assert built.count("OfClass(typeof(Wall))") == 1
        assert "HostWallAt(" in built and "instance.Host" in built


def test_compact_bad_receipt_is_not_a_success():
    from revit_harness import element_rows
    plan = dict(name="wall", category="OST_Walls", verifier=True, looped=True, generated=False)
    for reply in (None, dict(created=[1], failed=[dict(index=10)]), dict(created=[], failed="bad")):
        parts = [({"result": reply, "additions": {"OST_Walls": 1}}, 1)]
        result = element_rows.judge([{"x": 0}], parts, plan, 0)
        assert result["state"] == "check" and not result["rows_ok"] and result["notices"]


def test_bare_slot_and_legacy_template(local):
    from revit_harness import element_source as source
    fields = [dict(name="type_name", type="string"), dict(name="x", type="double")]
    assert source.substitute('Log("type {type_name}", "{type_name}", {x});', fields) == (
        'Log($"type {typeName}", typeName, x);')
    assert source.substitute('var {type_name} = 1;', fields) is None
    for name in ("create_door_on_wall", "create_window_on_wall", "create_wall"):
        method = source.from_pack(local.store.load(name), True)
        assert ".TryParse(wallText" not in method.body and "double.TryParse(" not in method.body


def test_program_rollback_verify_and_cache(tmp_path):
    from revit_harness import element_source as source
    from revit_harness.read_client import callback

    method = source.Method("add_item", [dict(name="index", type="int")], """
var type = TypeByName<ElementType>(document, "A");
document.Added.Add(index);
if (index == 7) throw new Exception("bad row");
return new Element(index);""", verify="return row.Index != 3;")
    body = source.program(method, [dict(index=i) for i in range(1, 101)])
    guarded = callback(body, elements=True)
    compile_standins(tmp_path, PRELUDE + """
var doc = new Document();
var report = JsonSerializer.SerializeToElement(Runner.Execute(doc, null)).GetProperty("Value");
if (doc.Reads != 1 || doc.Added.Count != 98 || doc.Added.Contains(3) || doc.Added.Contains(7)
    || report.GetProperty("created").GetArrayLength() != 98
    || report.GetProperty("failed")[0].GetProperty("check").GetString() != "verify")
    throw new Exception("incorrect reads or rollback");
static class Runner {
public static object Execute(Document document, object[] parameters) {
""" + guarded + """
}
}
class Document {
    public List<int> Added = new();
    public int Reads;
    public Element GetElement(ElementId id) => new Element((int)id.Value);
}
class ElementId { public long Value; public ElementId(long id) => Value = id; }
enum BuiltInCategory { OST_Walls }
class Category { public ElementId Id = new(0); }
class Element {
    public ElementId Id;
    public Category Category = new();
    public string Name => "A";
    public bool IsValidObject => true;
    public Element(int i = 0) => Id = new ElementId(i);
}
class ElementType : Element {}
class FilteredElementCollector : List<Element> {
    public FilteredElementCollector(Document d) { d.Reads++; Add(new ElementType()); }
    public FilteredElementCollector WhereElementIsElementType() => this;
}
enum TransactionStatus { Started, Committed, RolledBack }
class SubTransaction : IDisposable {
    Document doc;
    int count;
    public SubTransaction(Document d) { doc = d; count = d.Added.Count; }
    public TransactionStatus Start() => TransactionStatus.Started;
    public TransactionStatus Commit() => TransactionStatus.Committed;
    public TransactionStatus RollBack() { doc.Added.RemoveRange(count,doc.Added.Count-count); return TransactionStatus.RolledBack; }
    public void Dispose() {}
}
""")


PRELUDE = """
using System;
using System.Linq;
using System.Collections.Generic;
using System.Text.Json;
"""


def test_room_set_rollback_and_readback(tmp_path, local):
    from pathlib import Path
    from revit_harness import element_source as source
    from revit_harness.read_client import callback

    method = source.from_pack(local.store.load("create_room"), True)
    values = {"编号": "101", "名称": "办公室", "楼板面层": "地毯", "ROOM_NUMBER": "101",
              "Height": 3048, "Ratio": 3.14, "Seats": 5, "Enabled": True,
              "Type": {"type": "A"}, "Level": {"level": "L1"}, "Finish": {"material": "Oak"},
              # BuiltInParameter names; the material reads back stale until regeneration (task book 29).
              "STRUCTURAL_MATERIAL_PARAM": {"material": "Oak"}, "INSTANCE_SILL_HEIGHT_PARAM": 900,
              "ROOM_FINISH_FLOOR": "Tile"}
    rows = [dict(x=i * 100, y=10, level_name="L1", set=setting) for i, setting in
            enumerate([values, {"名称": "bad", "wrong": "x"}, {"locked": 0}, {"drift": 2.5},
                       {"名称": "102", "Height": 3048}])]
    body = callback(source.program(method, rows), elements=True)
    standins = Path(__file__).with_name("room_standins.cs").read_text(encoding="utf-8")
    compile_standins(tmp_path, PRELUDE + standins.replace("// BODY", body))


def test_builtin_grid_rows_pass_before_regeneration(tmp_path, local):
    """Mutations: require Grid.Curve before regeneration, regenerate in the loop, or drop the end or name check."""
    from pathlib import Path
    from revit_harness import element_source as source
    from revit_harness.read_client import callback

    method = source.from_pack(local.store.load("create_grid"), True)
    rows = [dict(name=n, start_x=i * 6000, start_y=0, end_x=i * 6000, end_y=20000) for i, n in enumerate("ABC")]
    body = callback(source.program(method, rows), elements=True)
    assert "Regenerate" not in body
    standins = Path(__file__).with_name("grid_standins.cs").read_text(encoding="utf-8")
    compile_standins(tmp_path, PRELUDE + standins.replace("// BODY", body))


def test_set_in_array_tools(local):
    from revit_harness import element_source as source
    for name in source.MULTIPLE:
        method = source.array_method(local.store.load(name))
        body = source.program(method, [{"set": {"Comments": "A"}}])
        assert "foreach (var item in group)" in body and "ApplyValues(item" in body
        assert "created.AddRange(" in body and '{"Comments", "A"}' in body


def test_host_wall_at_with_standins(tmp_path):
    from scripts import check_helpers
    body = helpers.catalogue.latest["HostWallAt"].body
    assert "HostWallAt" in check_helpers.CHECKS
    assert "500" in check_helpers.HOST_TIMING and "GetElement" in check_helpers.HOST_TIMING
    compile_standins(tmp_path, PRELUDE + body + """
var a = new Wall(new Curve(0,0,10,0));
var b = new Wall(new Curve(10,0,10,10));
var walls = new Dictionary<long,List<Wall>> { [1] = new() { a,b }, [2] = new() { b } };
if (HostWallAt(walls, 1, new XYZ(5,0,6), "L1") != a) return 1;
void Fails(long id, XYZ p, string expected) {
    try { HostWallAt(walls, id, p, "L1"); }
    catch (InvalidOperationException ex) when (ex.Message.Contains(expected)) { return; }
    throw new Exception(expected);
}
Fails(1, new XYZ(0, 1, 0), "No wall at this point on L1.");
Fails(1, new XYZ(10, 0, 0), "ambiguous_host");
Fails(2, new XYZ(5, 0, 0), "no_host");
XYZ Point(double mm) => new XYZ(5,mm/304.8,0);
if (HostWallAt(walls, 1, Point(50), "L1") != a) return 1;
if (HostWallAt(walls, 1, Point(51), "L1") != a) return 1;
Fails(1, Point(60), "no_host");
var parallel = new Wall(new Curve(2,100/304.8,8,100/304.8));
walls[1].Add(parallel);
Fails(1, Point(50), "ambiguous_host");
Fails(1, Point(49.5), "ambiguous_host");
if (HostWallAt(walls, 1, Point(49), "L1") != a ||
    HostWallAt(walls, 1, Point(51), "L1") != parallel) return 1;
walls[1].Reverse();
if (HostWallAt(walls, 1, Point(51), "L1") != parallel) return 1;
walls[1].Add(new Wall(new Curve(5,0,5,10)));
Fails(1, Point(0), "ambiguous_host");
""" + helpers.catalogue.versions["HostWallAt", 1].body.replace("HostWallAt", "PinnedHost") + """
if (PinnedHost(walls, 1, Point(0), "L1") != a) return 1;
return 0;
record XYZ(double X, double Y, double Z) {
    public double DistanceTo(XYZ p) => Math.Sqrt(Math.Pow(X-p.X,2)+Math.Pow(Y-p.Y,2)+Math.Pow(Z-p.Z,2));
}
record Wall(Curve C) {
    public double Width => 100 / 304.8;
    public object Location => new LocationCurve(C);
}
record LocationCurve(Curve Curve);
record Curve(double X,double Y,double U,double V) {
    public bool IsBound => true;
    public XYZ GetEndPoint(int i) => i==0 ? new XYZ(X,Y,0) : new XYZ(U,V,0);
    public double Distance(XYZ p) => p.DistanceTo(new XYZ(Math.Clamp(p.X,X,U),Math.Clamp(p.Y,Y,V),0));
}
""")
