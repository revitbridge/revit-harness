"""Task book 31 M4: set on a type or instance finds a parameter by its exact name, then a BuiltInParameter member
name, then a common English name for the element's category; an unknown name lists the writable parameters."""
from revit_harness import element_source as cs
from tests.test_element_source import PRELUDE
from tests.test_helpers import compile_standins


def test_table_covers_the_names_the_task_book_lists():
    for category in ("OST_Doors", "OST_Windows"):
        assert {"Width", "Height", "Rough Width", "Rough Height", "Thickness", "Sill Height", "Head Height", "Mark",
                "Comments"} <= set(cs.COMMON_NAMES[category])
    for category in ("OST_StructuralColumns", "OST_Columns", "OST_StructuralFraming"):
        assert {"b", "h", "Mark", "Comments"} <= set(cs.COMMON_NAMES[category])
    assert all(member.isupper() for names in cs.COMMON_NAMES.values() for members in names.values() for member in members)


def test_program_with_set_carries_the_lookup(local):
    method = cs.from_pack(local.store.load("create_room"), True)
    code = cs.program(method, [dict(x=0, y=0, level_name="L1", set={"Comments": "A"})])
    assert "OST_Doors|rough width" not in code and "OST_Doors|width" in code
    assert "FindParameter(target, key)" in code and "WritableNames(target)" in code
    assert "CommonNames" not in cs.program(method, [dict(x=0, y=0, level_name="L1")])


def test_resolution_order_with_standins(tmp_path):
    compile_standins(tmp_path, PRELUDE + """
var lookup = new Lookup();
Parameter Find(Element e, string key) => lookup.Find(e, key);
var door = new Element(BuiltInCategory.OST_Doors, "宽度", BuiltInParameter.DOOR_WIDTH);
door.Add("Mark", BuiltInParameter.ALL_MODEL_MARK);
door.Add("粗略宽度", BuiltInParameter.FAMILY_ROUGH_WIDTH_PARAM);
// 1. the exact name wins
var named = new Element(BuiltInCategory.OST_Doors, "Width", BuiltInParameter.INVALID);
named.Add("宽度", BuiltInParameter.DOOR_WIDTH);
if (Find(named, "Width").Name != "Width") throw new Exception("exact name");
// 2. a member name
if (Find(door, "DOOR_WIDTH").Name != "宽度") throw new Exception("member name");
// 3. the common name for the category, in any case
if (Find(door, "Width").Name != "宽度" || Find(door, " rough width ").Name != "粗略宽度")
    throw new Exception("common name");
var window = new Element(BuiltInCategory.OST_Windows, "宽度", BuiltInParameter.FAMILY_WIDTH_PARAM);
if (Find(window, "Width").Name != "宽度") throw new Exception("second member");
var column = new Element(BuiltInCategory.OST_StructuralColumns, "截面宽", BuiltInParameter.STRUCTURAL_SECTION_COMMON_WIDTH);
if (Find(column, "b").Name != "截面宽" || Find(column, "Width") != null) throw new Exception("column");
var wall = new Element(BuiltInCategory.OST_Walls, "厚度", BuiltInParameter.WALL_ATTR_WIDTH_PARAM);
if (Find(wall, "Width") != null || Find(door, "Depth") != null) throw new Exception("no common name");
// Task book 33 Q3: the English label of a built-in parameter, after the member name and before the table.
wall.Add("无连接高度", BuiltInParameter.WALL_USER_HEIGHT_PARAM);
wall.Add("坏标签", BuiltInParameter.BROKEN_LABEL_PARAM);
wall.Add("unreadable", BuiltInParameter.INVALID);
if (Find(wall, "unconnected HEIGHT").Name != "无连接高度") throw new Exception("english label");
if (!lookup.Names(wall).Contains("WALL_USER_HEIGHT_PARAM")) throw new Exception("unreadable definition");
wall.Add("one", BuiltInParameter.DOOR_WIDTH);
wall.Add("two", BuiltInParameter.FAMILY_WIDTH_PARAM);
if (Find(wall, "Width") != null) throw new Exception("two labels without a table entry");
var both = new Element(BuiltInCategory.OST_Doors, "宽度", BuiltInParameter.DOOR_WIDTH);
both.Add("框宽", BuiltInParameter.FAMILY_WIDTH_PARAM);
if (Find(both, "Width").Name != "宽度") throw new Exception("a shared label falls back to the table");
var labelled = new Element(BuiltInCategory.OST_Doors, "头高", BuiltInParameter.INSTANCE_HEAD_HEIGHT_PARAM);
labelled.Add("门头", BuiltInParameter.HEAD_LABEL_PARAM);
if (Find(labelled, "Head Height").Name != "门头") throw new Exception("the label before the table");
// The listing: writable only, sorted, built-in names shown, at most 30.
door.Add("Locked", BuiltInParameter.INVALID, true);
if (lookup.Names(door) != "Mark (ALL_MODEL_MARK), 宽度 (DOOR_WIDTH), 粗略宽度 (FAMILY_ROUGH_WIDTH_PARAM)")
    throw new Exception(lookup.Names(door));
for (int i = 0; i < 40; i++) door.Add("P" + i.ToString("D2"), BuiltInParameter.INVALID);
var many = lookup.Names(door);
if (!many.StartsWith("Mark (ALL_MODEL_MARK), P00, P01") || !many.EndsWith(", and 13 more") || many.Split(", ").Length != 31)
    throw new Exception(many);
return 0;

class Lookup {
    public Parameter Find(Element e, string key) => FindParameter(e, key);
    public string Names(Element e) => WritableNames(e);
""" + cs.common_names() + "\n" + cs.FIND_PARAMETER + """
}
enum BuiltInCategory { OST_Doors = -2000023, OST_Windows = -2000014, OST_StructuralColumns = -2001330, OST_Walls = -2000011 }
enum BuiltInParameter { INVALID = -1, DOOR_WIDTH, FAMILY_WIDTH_PARAM, FAMILY_ROUGH_WIDTH_PARAM, ALL_MODEL_MARK,
    STRUCTURAL_SECTION_COMMON_WIDTH, WALL_ATTR_WIDTH_PARAM, WALL_USER_HEIGHT_PARAM, BROKEN_LABEL_PARAM,
    INSTANCE_HEAD_HEIGHT_PARAM, HEAD_LABEL_PARAM }
static class LabelUtils {
    public static string GetLabelFor(BuiltInParameter b, Autodesk.Revit.ApplicationServices.LanguageType language) => b switch {
        BuiltInParameter.BROKEN_LABEL_PARAM => throw new InvalidOperationException("no label"),
        BuiltInParameter.WALL_USER_HEIGHT_PARAM => "Unconnected Height",
        BuiltInParameter.DOOR_WIDTH or BuiltInParameter.FAMILY_WIDTH_PARAM => "Width",
        BuiltInParameter.FAMILY_ROUGH_WIDTH_PARAM => "Rough Width",
        BuiltInParameter.HEAD_LABEL_PARAM => "Head Height",
        BuiltInParameter.INSTANCE_HEAD_HEIGHT_PARAM => "Top Height",
        _ => b.ToString() };
}
namespace Autodesk.Revit.ApplicationServices { enum LanguageType { English_USA, Chinese_Simplified } }
record ElementId(long Value);
class Category { public ElementId Id; }
class Definition { public string Name; }
class InternalDefinition : Definition { public BuiltInParameter BuiltInParameter; }
class Parameter {
    public string Name;
    public BuiltInParameter BuiltIn;
    public bool IsReadOnly;
    public Definition Definition => Name == "unreadable" ? throw new InvalidOperationException()
        : new InternalDefinition { Name = Name, BuiltInParameter = BuiltIn };
}
class Element {
    public Category Category;
    public List<Parameter> Parameters = new();
    public Element(BuiltInCategory c, string name, BuiltInParameter b) {
        Category = new Category { Id = new ElementId((long)c) };
        Add(name, b);
    }
    public void Add(string name, BuiltInParameter b, bool locked = false) =>
        Parameters.Add(new Parameter { Name = name, BuiltIn = b, IsReadOnly = locked });
    public Parameter LookupParameter(string name) => Parameters.FirstOrDefault(p => p.Name == name);
    public Parameter get_Parameter(BuiltInParameter b) => Parameters.FirstOrDefault(p => p.BuiltIn == b && b != BuiltInParameter.INVALID);
}
""")


def test_name_on_a_type_or_material_sets_the_element_name_with_standins(tmp_path):
    """Task book 33 Q3: Name on an element type or a material sets Element.Name and reads it back; a duplicate name
    fails the row cleanly. Other elements keep the parameter path."""
    compile_standins(tmp_path, PRELUDE + """
var run = new Run();
var type = new ElementType { Name = "A" };
run.ApplyValues(type, new() { {"Name", "B"} }, false);
run.ApplyValues(type, new() { {"name", "B"} }, true);
if (type.Name != "B") throw new Exception("type name");
var material = new Material { Name = "Oak" };
run.ApplyValues(material, new() { {" Name ", "Walnut"} }, false);
if (material.Name != "Walnut") throw new Exception("material name");
void Fails(Element target, Dictionary<string, object> values, bool verify, string expected) {
    try { run.ApplyValues(target, values, verify); }
    catch (InvalidOperationException ex) when (ex.Message == expected) { return; }
    catch (Exception ex) { throw new Exception(ex.Message); }
    throw new Exception("no failure: " + expected);
}
Fails(new ElementType { Name = "Taken" }, new() { {"Name", "Used"} }, false, "Name: The name Used is already in use.");
Fails(new ElementType { Name = "C" }, new() { {"Name", 3.0} }, false, "Name: Wrong value type.");
Fails(type, new() { {"Name", "Z"} }, true, "Name: Readback mismatch.");
// A level is no type: its Name goes through the parameter table (DATUM_TEXT), not Element.Name.
var level = new Element { Category = new Category { Id = new ElementId((long)BuiltInCategory.OST_Levels) } };
level.Parameters.Add(new Parameter { Name = "名称", BuiltIn = BuiltInParameter.DATUM_TEXT });
run.ApplyValues(level, new() { {"Name", "F2"} }, false);
if (level.Parameters[0].Text != "F2" || level.Name != null) throw new Exception("level");
return 0;

class Run {
    object document = null;
    T TypeByName<T>(object d, string n) => default;
    Element LevelByName(object d, string n) => null;
    Element MaterialByName(object d, string n) => null;
    public void Apply(Element e, Dictionary<string, object> v, bool verify) => ApplyValues(e, v, verify);
""" + cs.common_names() + "\n" + cs.FIND_PARAMETER + "\n" + cs.SET_VALUES.replace("void ApplyValues", "public void ApplyValues") + """
}
enum BuiltInCategory { OST_Levels = -2000240, OST_Materials = -2000700 }
enum BuiltInParameter { INVALID = -1, DATUM_TEXT }
enum StorageType { String, Integer, Double, ElementId }
enum SpecTypeId { Length, Number }
enum UnitTypeId { Millimeters }
static class UnitUtils { public static double ConvertToInternalUnits(double n, UnitTypeId u) => n / 304.8; }
static class LabelUtils {
    public static string GetLabelFor(BuiltInParameter b, Autodesk.Revit.ApplicationServices.LanguageType l) => "Name";
}
record ElementId(long Value);
class Category { public ElementId Id; }
class Definition { public string Name; public SpecTypeId GetDataType() => SpecTypeId.Number; }
class InternalDefinition : Definition { public BuiltInParameter BuiltInParameter; }
class Parameter {
    public string Id => Name;
    public string Name, Text;
    public BuiltInParameter BuiltIn;
    public bool IsReadOnly;
    public StorageType StorageType => StorageType.String;
    public Definition Definition => new InternalDefinition { Name = Name, BuiltInParameter = BuiltIn };
    public bool Set(string x) { Text = x; return true; }
    public bool Set(int x) => false;
    public bool Set(double x) => false;
    public bool Set(ElementId x) => false;
    public string AsString() => Text;
    public int AsInteger() => 0;
    public double AsDouble() => 0;
}
class Element {
    string name;
    public ElementId Id = new(1);
    public Category Category;
    public List<Parameter> Parameters = new();
    public virtual string Name { get => name; set => name = value; }
    public Parameter LookupParameter(string n) => Parameters.FirstOrDefault(p => p.Name == n);
    public Parameter get_Parameter(BuiltInParameter b) => Parameters.FirstOrDefault(p => p.BuiltIn == b);
}
class ElementType : Element {
    string name;
    public override string Name { get => name; set {
        if (value == "Used") throw new ArgumentException("The name " + value + " is already in use.");
        name = value; } }
}
class Material : Element {
    public Material() { Category = new Category { Id = new ElementId((long)BuiltInCategory.OST_Materials) };
        // Like Revit: the material's own Name parameter (MATERIAL_NAME) is read-only.
        Parameters.Add(new Parameter { Name = "Name", IsReadOnly = true }); }
}
namespace Autodesk.Revit.ApplicationServices { enum LanguageType { English_USA } }
""")
