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
    assert '{"OST_Doors|rough width", new[] { "FAMILY_ROUGH_WIDTH_PARAM" }}' in code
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
    STRUCTURAL_SECTION_COMMON_WIDTH, WALL_ATTR_WIDTH_PARAM }
record ElementId(long Value);
class Category { public ElementId Id; }
class Definition { public string Name; }
class InternalDefinition : Definition { public BuiltInParameter BuiltInParameter; }
class Parameter {
    public string Name;
    public BuiltInParameter BuiltIn;
    public bool IsReadOnly;
    public Definition Definition => new InternalDefinition { Name = Name, BuiltInParameter = BuiltIn };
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
