using System;
using System.Collections.Generic;
using System.Linq;

class Program
{
    static void Main()
    {
        // HELPERS

        var d = new Document();
        var a = new Level(d, 1, 0);
        var b = new Level(d, 2, 12) { Elevation = 112 };
        var floor = new Element(3, BuiltInCategory.OST_Floors, a);
        var wall = new Wall(4, b);
        wall.Set(BuiltInParameter.WALL_BASE_CONSTRAINT, a.Id);
        wall.Set(BuiltInParameter.WALL_HEIGHT_TYPE, b.Id);
        var column = new FamilyInstance(5, BuiltInCategory.OST_StructuralColumns, b);
        column.Set(BuiltInParameter.FAMILY_BASE_LEVEL_PARAM, a.Id);
        column.Set(BuiltInParameter.FAMILY_TOP_LEVEL_OFFSET_PARAM, null, 3);
        var beam = new FamilyInstance(6, BuiltInCategory.OST_StructuralFraming, b);
        beam.Set(BuiltInParameter.INSTANCE_REFERENCE_LEVEL_PARAM, a.Id);
        var upper = new FamilyInstance(7, BuiltInCategory.OST_Columns, a);
        upper.Set(BuiltInParameter.FAMILY_BASE_LEVEL_PARAM, b.Id);
        d.AddRange(new Element[] {
            new Opening(8, floor), new Opening(9, upper), a, b, floor, wall, column, beam, upper,
            new FamilyInstance(10, BuiltInCategory.OST_Doors, a),
            new Element(11, BuiltInCategory.OST_Rooms, a),
            new Element(12, BuiltInCategory.OST_Ceilings, a),
            new Element(13, BuiltInCategory.OST_Roofs, a),
            new Element(14, BuiltInCategory.OST_RoomSeparationLines, a),
            new Element(15, BuiltInCategory.OST_Grids, a),
            new Element(16, BuiltInCategory.OST_Views, a),
            new Element(17, BuiltInCategory.OST_WallTags, a),
            new FamilyInstance(18, BuiltInCategory.OST_Windows, a),
            new Opening(19, null)
        });
        var ids = LevelElements(d, a);
        if (!ids.Select(x => x.Value).OrderBy(x => x).SequenceEqual(new long[] {3,4,5,6,8,10,11,12,13,14,18}))
            throw new Exception("Incorrect level members");
        if (TopsNotAtALevel(d, ids).Single() != column.Id) throw new Exception("Column offset");
        wall.Set(BuiltInParameter.WALL_HEIGHT_TYPE, ElementId.InvalidElementId);
        if (TopsNotAtALevel(d, ids).Count != 2) throw new Exception("Unconnected wall");
        wall.Set(BuiltInParameter.WALL_HEIGHT_TYPE, b.Id);
        wall.Set(BuiltInParameter.WALL_TOP_OFFSET, null, -0.25);
        if (TopsNotAtALevel(d, ids).Count != 2) throw new Exception("Wall offset");
        foreach (var list in new[] { new List<ElementId>(), ids })
        {
            try { CopyToLevel(d, list, a, list.Count == 0 ? b : a); }
            catch (InvalidOperationException e) when (e.Message.Length > 5) { continue; }
            throw new Exception("Invalid copy");
        }
        foreach (var forbidden in new[] { a.Id, new ElementId(15), new ElementId(16) })
        {
            try { CopyToLevel(d, new[] { floor.Id, forbidden }, a, b); }
            catch (InvalidOperationException e) when (e.Message == "Levels, grids and views cannot be copied.") { continue; }
            throw new Exception("Copied a level, grid or view");
        }
        try { CopyToLevel(d, ids, a, new Level(new Document(), 2, 12)); throw new Exception("Foreign target"); }
        catch (InvalidOperationException) {}
        try { CopyToLevel(d, ids, a, new Level(d, 99, 12)); throw new Exception("Missing target"); }
        catch (InvalidOperationException) {}
        if (d.Calls != 0) throw new Exception("Invalid ids reached Revit");
        var copies = CopyToLevel(d, ids, a, b);
        if (d.Calls != 1 || d.Regenerations != 1 ||
            !copies.Select(i => i.Value).SequenceEqual(ids.Select(i => i.Value + 20)))
            throw new Exception("Wrong copy result");
        // PROBES
        d.WrongLevel = true;
        try { CopyToLevel(d, ids, a, b); }
        catch (InvalidOperationException e) when (e.Message == "4 copied elements are not on level Upper." &&
                                                 d.Regenerations == 3) { return; }
        throw new Exception("Missed wrong floor, wall, column or beam level");
    }
}

record ElementId(long Value)
{
    public static ElementId InvalidElementId = new ElementId(-1);
}
record XYZ(double X, double Y, double Z);
enum BuiltInCategory { OST_Levels, OST_StructuralColumns, OST_Columns, OST_Walls, OST_StructuralFraming, OST_Ceilings,
    OST_Floors, OST_Roofs, OST_Rooms, OST_RoomSeparationLines, OST_Doors, OST_Windows, OST_Grids, OST_Views, OST_WallTags }
enum BuiltInParameter { FAMILY_BASE_LEVEL_PARAM, WALL_BASE_CONSTRAINT, INSTANCE_REFERENCE_LEVEL_PARAM, LEVEL_PARAM,
    ROOF_BASE_LEVEL_PARAM, FAMILY_TOP_LEVEL_OFFSET_PARAM, WALL_TOP_OFFSET, WALL_HEIGHT_TYPE }
record Category(ElementId Id);
record Parameter(ElementId Level, double Offset)
{
    public ElementId AsElementId() => Level;
    public double AsDouble() => Offset;
}
class Element
{
    public bool ViewSpecific => false;
    public ElementId Id, LevelId;
    public Category Category;
    Dictionary<BuiltInParameter,Parameter> pars = new();
    public Element(int id, BuiltInCategory? cat, Level level)
    {
        Id = new ElementId(id);
        Category = cat.HasValue ? new Category(new ElementId((long)cat)) : null;
        LevelId = level?.Id ?? ElementId.InvalidElementId;
    }
    public void Set(BuiltInParameter key, ElementId level, double offset=0) => pars[key]=new Parameter(level, offset);
    public Parameter get_Parameter(BuiltInParameter key) => pars.GetValueOrDefault(key);
}
class Grid : Element { public Grid() : base(15, null, null) {} }
class View : Element { public View() : base(16, null, null) {} }
class IndependentTag : Element { public IndependentTag() : base(17, null, null) {} }
class Wall : Element { public Wall(int id, Level level) : base(id, BuiltInCategory.OST_Walls, level) {} }
class Level : Element
{
    public Document Document;
    public string Name => Id.Value == 2 ? "Upper" : "Lower";
    public double Elevation, ProjectElevation;
    public Level(Document d, int id, double z) : base(id, BuiltInCategory.OST_Levels, null)
    { Document = d; Elevation = ProjectElevation = z; }
}
class FamilyInstance : Element
{
    public FamilyInstance(int id, BuiltInCategory cat, Level level) : base(id, cat, level) {}
}
class Opening : Element
{
    public Element Host;
    public Opening(int id, Element host) : base(id, null, null) { Host = host; }
}
class CurveElement : Element
{
    public CurveElement() : base(22, BuiltInCategory.OST_RoomSeparationLines, null) {}
    public CurveElement GeometryCurve => this;
    public XYZ GetEndPoint(int i) => new XYZ(2, 2, 0);
}
class Document : List<Element>
{
    public Document Application => this;
    public string VersionNumber => "stand-in";
    public int Calls, Regenerations;
    public bool WrongLevel;
    public void Regenerate()
    {
        Regenerations++;
        var upper = (Level)GetElement(new ElementId(2));
        var target = WrongLevel ? (Level)GetElement(new ElementId(1)) : upper;
        int start = Calls * 20;
        Add(new Element(start + 3, BuiltInCategory.OST_Floors, target));
        var wall = new Element(start + 4, BuiltInCategory.OST_Walls, upper);
        wall.Set(BuiltInParameter.WALL_BASE_CONSTRAINT, target.Id);
        var column = new FamilyInstance(start + 5, BuiltInCategory.OST_StructuralColumns, upper);
        column.Set(BuiltInParameter.FAMILY_BASE_LEVEL_PARAM, target.Id);
        var beam = new FamilyInstance(start + 6, BuiltInCategory.OST_StructuralFraming, upper);
        beam.Set(BuiltInParameter.INSTANCE_REFERENCE_LEVEL_PARAM, target.Id);
        AddRange(new Element[] {wall, column, beam, new Opening(start + 8, wall)});
        foreach (int i in new[] {10,11,12,13,14,18})
            Add(new Element(start + i, (BuiltInCategory)GetElement(new ElementId(i)).Category.Id.Value, upper));
    }
    public Element GetElement(ElementId id) => this.FirstOrDefault(x => x.Id == id);
}
class FilteredElementCollector : List<Element>
{
    public FilteredElementCollector(Document d) : base(d) {}
    public IEnumerable<Element> OfClass(Type type) => this.Where(type.IsInstanceOfType);
    public FilteredElementCollector WhereElementIsNotElementType() => this;
    public FilteredElementCollector WhereElementIsViewIndependent() => this;
}
static class ElementTransformUtils
{
    public static ICollection<ElementId> CopyElements(Document d, ICollection<ElementId> ids, XYZ offset)
    {
        d.Calls++;
        if (offset != new XYZ(0,0,12)) throw new Exception("Wrong displacement");
        return ids.Select(x => new ElementId(x.Value + d.Calls * 20)).ToList();
    }
}
