// A small model read in pages. The slow element ends the first page at its deadline.
var doc = new Document();
var l1 = doc.Add(new Level { Name = "L1", ProjectElevation = 0 });
var l2 = doc.Add(new Level { Name = "L2", ProjectElevation = 3500 / 304.8 });
doc.Add(new Grid { Name = "B" });
doc.Add(new Grid { Name = "A" });
var wallType = doc.Add(new WallType { Name = "Generic 200" });
var floorType = doc.Add(new FloorType { Name = "Slab 150" });
var columnType = doc.Add(new FamilySymbol { Name = "300x300", FamilyName = "Concrete Column", Cat = Cats.Columns });
var doorType = doc.Add(new FamilySymbol { Name = "900x2100", FamilyName = "Single Door", Cat = Cats.Doors });
var concrete = doc.Add(new Material { Name = "Concrete C30" });
doc.Add(new Wall { LevelId = l1.Id, TypeId = wallType.Id, Length = 5000 / 304.8, Slow = true });
doc.Add(new Wall { LevelId = l1.Id, TypeId = wallType.Id, Length = 3000 / 304.8 });
doc.Add(new Wall { LevelId = l2.Id, TypeId = wallType.Id, Length = 4000 / 304.8 });
doc.Add(new Floor { LevelId = l1.Id, TypeId = floorType.Id, Area = 20 / 0.09290304 });
doc.Add(new Autodesk.Revit.DB.Architecture.Room { LevelId = l1.Id, Number = "101", RoomName = "Office",
                                                  Area = 12.5 / 0.09290304, FloorFinish = "Tile" });
doc.Add(new FamilyInstance { LevelId = ElementId.Invalid, ReferenceLevel = l2.Id, TypeId = columnType.Id,
                             Cat = Cats.Columns, StructuralMaterialId = concrete.Id });
doc.Add(new FamilyInstance { LevelId = l1.Id, TypeId = doorType.Id, Cat = Cats.Doors, Sill = 0 });
doc.Add(new FamilyInstance { LevelId = l1.Id, TypeId = doorType.Id, Cat = Cats.Doors, Sill = 0 });
doc.Add(new Opening { LevelId = l2.Id });
doc.Add(new Element { Cat = Cats.Tags, ViewSpecific = true });
doc.Add(new Element { Cat = Cats.Broken });
doc.Warnings.Add(new FailureMessage("Wall overlaps another wall."));
var pages = new List<object>();
int? offset = 0;
while (offset != null) {
    var page = JsonSerializer.SerializeToElement(Runner.Execute(doc, new object[] { offset.Value, wallType.Id.Value,
                                                                                    concrete.Id.Value, "guard" }));
    pages.Add(page);
    int? next = page.GetProperty("next").ValueKind == JsonValueKind.Null ? null : page.GetProperty("next").GetInt32();
    if (next != null && next <= offset) throw new Exception("no progress");
    offset = next;
}
if (pages.Count < 2) throw new Exception("the slow element must end the first page");
File.WriteAllText("pages.json", JsonSerializer.Serialize(pages));

static class Runner {
    public static object Execute(Document document, object[] parameters) {
        // BODY
    }
}
record ElementId(long Value) { public static ElementId Invalid => new(-1); }
enum CategoryType { Model, Annotation }
enum BuiltInCategory { OST_Walls = -2000011, OST_Floors = -2000032, OST_Rooms = -2000160, OST_Doors = -2000023,
                       OST_StructuralColumns = -2001330, OST_SWallRectOpening = -2000996, OST_Levels = -2000240,
                       OST_Grids = -2000220, OST_RoomTags = -2000480 }
enum BuiltInParameter { FAMILY_BASE_LEVEL_PARAM, INSTANCE_REFERENCE_LEVEL_PARAM, SCHEDULE_LEVEL_PARAM, ROOM_FINISH_FLOOR,
                        ROOM_FINISH_WALL, ROOM_FINISH_CEILING, ROOM_FINISH_BASE, ROOM_NAME, CURVE_ELEM_LENGTH,
                        HOST_AREA_COMPUTED, INSTANCE_SILL_HEIGHT_PARAM }
class Category {
    public ElementId Id;
    public string Name;
    public CategoryType CategoryType = CategoryType.Model;
}
static class Cats {
    public static Category Walls = new() { Id = new((long)BuiltInCategory.OST_Walls), Name = "Walls" };
    public static Category Floors = new() { Id = new((long)BuiltInCategory.OST_Floors), Name = "Floors" };
    public static Category Rooms = new() { Id = new((long)BuiltInCategory.OST_Rooms), Name = "Rooms" };
    public static Category Doors = new() { Id = new((long)BuiltInCategory.OST_Doors), Name = "Doors" };
    public static Category Columns = new() { Id = new((long)BuiltInCategory.OST_StructuralColumns), Name = "Structural Columns" };
    public static Category Openings = new() { Id = new((long)BuiltInCategory.OST_SWallRectOpening), Name = "Rectangular Opening" };
    public static Category Levels = new() { Id = new((long)BuiltInCategory.OST_Levels), Name = "Levels",
                                            CategoryType = CategoryType.Annotation };
    public static Category Grids = new() { Id = new((long)BuiltInCategory.OST_Grids), Name = "Grids",
                                           CategoryType = CategoryType.Annotation };
    public static Category Tags = new() { Id = new((long)BuiltInCategory.OST_RoomTags), Name = "Room Tags",
                                          CategoryType = CategoryType.Annotation };
    public static Category Broken = new() { Id = new(-5), Name = "Throws" };
    public static Category Materials = new() { Id = new(-2000700), Name = "Materials", CategoryType = CategoryType.Annotation };
}
class Parameter {
    object value;
    public Parameter(object v) { value = v; }
    public bool HasValue => value != null;
    public ElementId AsElementId() => value as ElementId;
    public string AsString() => value as string;
    public double AsDouble() => value is double d ? d : 0;
}
class Location {}
class Curve { public double Length; }
class LocationCurve : Location { public Curve Curve; }
class Element {
    public Document Doc;
    public ElementId Id;
    public virtual string Name { get; set; } = "";
    public Category Cat;
    public bool Slow;
    public virtual Category Category {
        get {
            if (Cat == Cats.Broken) throw new InvalidOperationException("unreadable");
            if (Slow) System.Threading.Thread.Sleep(250);
            return Cat;
        }
    }
    public bool ViewSpecific;
    public ElementId LevelId = ElementId.Invalid;
    public ElementId TypeId = ElementId.Invalid;
    public virtual Location Location => null;
    public ElementId GetTypeId() => TypeId;
    public virtual Parameter get_Parameter(BuiltInParameter p) => null;
}
class Level : Element { public double ProjectElevation; public Level() { Cat = Cats.Levels; } }
class Grid : Element { public Grid() { Cat = Cats.Grids; } }
class ElementType : Element {}
class WallType : ElementType { public WallType() { Cat = Cats.Walls; } }
class FloorType : ElementType { public FloorType() { Cat = Cats.Floors; } }
class FamilySymbol : ElementType { public string FamilyName; }
class Material : Element { public Material() { Cat = Cats.Materials; } }
class Wall : Element {
    public double Length;
    public Wall() { Cat = Cats.Walls; }
    public override Location Location => new LocationCurve { Curve = new Curve { Length = Length } };
}
class Floor : Element {
    public double Area;
    public Floor() { Cat = Cats.Floors; }
    public override Parameter get_Parameter(BuiltInParameter p) => p == BuiltInParameter.HOST_AREA_COMPUTED ? new(Area) : null;
}
class Opening : Element { public Opening() { Cat = Cats.Openings; } }
class FamilyInstance : Element {
    public ElementId StructuralMaterialId = ElementId.Invalid;
    public ElementId ReferenceLevel;
    public double? Sill;
    public override Parameter get_Parameter(BuiltInParameter p) =>
        p == BuiltInParameter.INSTANCE_REFERENCE_LEVEL_PARAM && ReferenceLevel != null ? new(ReferenceLevel)
        : p == BuiltInParameter.INSTANCE_SILL_HEIGHT_PARAM && Sill != null ? new(Sill.Value) : null;
}
class FailureMessage {
    string text;
    public FailureMessage(string t) { text = t; }
    public string GetDescriptionText() => text;
}
class Document {
    public List<Element> Elements = new();
    public List<FailureMessage> Warnings = new();
    public T Add<T>(T e) where T : Element { e.Doc = this; e.Id = new(100 + Elements.Count); Elements.Add(e); return e; }
    public Element GetElement(ElementId id) => id == null ? null : Elements.FirstOrDefault(e => e.Id.Value == id.Value);
    public IList<FailureMessage> GetWarnings() => Warnings;
}
class FilteredElementCollector : IEnumerable<Element> {
    IEnumerable<Element> items;
    public FilteredElementCollector(Document d) { items = d.Elements; }
    FilteredElementCollector(IEnumerable<Element> e) { items = e; }
    public FilteredElementCollector OfClass(Type t) => new(items.Where(t.IsInstanceOfType));
    public FilteredElementCollector WhereElementIsNotElementType() => new(items.Where(e => !(e is ElementType)));
    public IEnumerator<Element> GetEnumerator() => items.GetEnumerator();
    System.Collections.IEnumerator System.Collections.IEnumerable.GetEnumerator() => GetEnumerator();
}
namespace Autodesk.Revit.DB.Architecture {
    class Room : Element {
        public string Number, RoomName, FloorFinish;
        public double Area;
        public Room() { Cat = Cats.Rooms; }
        public override Parameter get_Parameter(BuiltInParameter p) =>
            p == BuiltInParameter.ROOM_NAME ? new(RoomName) : p == BuiltInParameter.ROOM_FINISH_FLOOR ? new(FloorFinish)
            : p == BuiltInParameter.ROOM_FINISH_WALL ? new("  ") : null;
    }
}
