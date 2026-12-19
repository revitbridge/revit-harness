"""Task book 31 M2: door and window rows accept what both clients sent, table cells bind to bool fields, derived
names set values, and every creating tool's start pack line is exactly what its rows accept."""
import re

import pytest

from revit_harness import builtin_rows, element_rows, element_source as cs, lean_spec, start_pack
from revit_harness.row_table import Cell
from tests.test_element_rows import Rows
from tests.test_element_source import PRELUDE
from tests.test_grants_and_review import accepting
from tests.test_helpers import compile_standins
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_write_code import call

DOOR_TYPE = "OST_Doors-TypeA"


def value_for(name, kind):
    if name == "level_name":
        return "L1"
    if name == "wall_id":
        return 41
    return {"bool": True, "boolean": True, "int": 41, "integer": 41, "long": 41}.get(kind, 1000.0 if kind in (
        "double", "number", "float") else "A")


def creating_tools(local):
    names = sorted(element_rows.CREATING_BUILTINS)
    return [(local.store.load(n), True) for n in names if local.store.load(n)] + \
        [(tool, False) for tool in builtin_rows.HARNESS.values()]


def parse(line):
    """(required, optional, placements) as the start pack line shows them."""
    _, _, rest = line.partition(": ")
    fields, _, place = rest.partition("; place by ")
    words = fields.split()
    required = [w for w in words if not w.endswith("?")]
    optional = [w[:-1] for w in words if w.endswith("?")]
    choices = [tuple(choice.split()) for choice in place.split(" | ")] if place else [()]
    return required, optional, choices


def accepts(tool, builtin, row):
    try:
        element_rows.resolve([tool], [dict(row)], builtin)
        return True
    except ValueError:
        return False


def test_start_pack_line_is_what_rows_accept(local):
    """For every creating tool: each placement with the required fields passes, each optional field may be added,
    and dropping a required or placement field or adding an unknown one is refused."""
    checked = 0
    for tool, builtin in creating_tools(local):
        line = start_pack.creating_line(tool)
        assert line.split(": ", 1)[1].split("; place by ")[0] == " ".join(
            f for f in builtin_rows.row_fields(tool) if f != "set?")
        required, optional, choices = parse(line)
        kinds = {p["name"]: p["type"] for p in builtin_rows.table_parameters(tool)}
        placing = {k for choice in choices for k in choice}
        for choice in choices:
            row = {k: value_for(k, kinds[k]) for k in [*required, *choice] if k not in placing or k in choice}
            assert accepts(tool, builtin, row), (line, row)
            for extra in optional:
                if extra not in placing:
                    assert accepts(tool, builtin, {**row, extra: value_for(extra, kinds[extra])}), (line, extra)
            for key in row:
                smaller = {k: v for k, v in row.items() if k != key}
                if key in required or key in choice and not any(
                        set(other) - {"level_name"} == set(smaller) & placing - {"level_name"}
                        and ("level_name" not in other or "level_name" in smaller) for other in choices):
                    assert not accepts(tool, builtin, smaller), (line, key)
            assert not accepts(tool, builtin, {**row, "zz_unknown": 1}), line
            checked += 1
    assert checked >= len(element_rows.CREATING_BUILTINS)


def test_door_rows_take_a_wall_and_a_point(local):
    pack = local.store.load("create_door_on_wall")
    row = dict(wall_id=41, x=1500, y=50, type_name=DOOR_TYPE, level_name="L1")
    assert accepts(pack, True, row)
    for bad in (dict(row, offset_along_wall=1500), {k: v for k, v in row.items() if k != "y"},
                dict(row, wall_id=0), {k: v for k, v in row.items() if k != "wall_id" and k != "level_name"}):
        with pytest.raises(ValueError, match="Place each row with one of: wall_id offset_along_wall | "
                                             "wall_id x y | x y level_name|wall_id must be positive"):
            element_rows.resolve([pack], [bad], True)
    method = cs.from_pack(pack, True)
    code = cs.program(method, [row, dict(wall_id=41, offset_along_wall=900, type_name=DOOR_TYPE),
                               dict(x=10, y=20, level_name="L1", type_name=DOOR_TYPE)])
    rows = re.findall(r"new CreateDoorOnWallRow \{[^}]*\}", code)
    assert "OffsetAlongWall = double.NaN" in rows[0] and "WallId = 41L" in rows[0]
    assert "OffsetAlongWall = 900" in rows[1] and "double.NaN" not in rows[2] + rows[1]
    assert "double.IsNaN(row.OffsetAlongWall)" in code and "HostWallAt(walls," in code


def test_wall_and_point_project_onto_that_wall_with_standins(tmp_path):
    """The generated branch: the offset along the named wall, refused beyond half its width plus 1 mm."""
    body = "if (row.WallId == 0) { }" + cs.ON_WALL
    compile_standins(tmp_path, PRELUDE + """
var document = new Document();
document.Items[41] = new Wall(new Curve(0, 0, 10, 0));
document.Items[42] = new object();
string Place(long id, double x, double y) {
    var row = new Row { WallId = id, X = x, Y = y, OffsetAlongWall = double.NaN };
    try {
""" + body + """
    } catch (InvalidOperationException ex) { return ex.Message; }
    return Math.Round(row.OffsetAlongWall, 1).ToString(System.Globalization.CultureInfo.InvariantCulture);
}
if (Place(41, 1500, 50) != "1500") throw new Exception(Place(41, 1500, 50));
if (Place(41, 1500, -101) != "1500") throw new Exception("within half the width plus 1 mm");
if (!Place(41, 1500, 102).StartsWith("no_host: The point is 102 mm from wall 41")) throw new Exception(Place(41, 1500, 102));
if (!Place(42, 0, 0).StartsWith("no_host: Element 42 is not a wall")) throw new Exception("not a wall");
if (!Place(43, 0, 0).StartsWith("no_host: Element 43")) throw new Exception("missing");
return 0;
class Row { public long WallId; public double X, Y, OffsetAlongWall; }
class ElementId { public long Value; public ElementId(long v) { Value = v; } }
class Document {
    public Dictionary<long, object> Items = new();
    public object GetElement(ElementId id) => Items.TryGetValue(id.Value, out var item) ? item : null;
}
record XYZ(double X, double Y, double Z) {
    public double DistanceTo(XYZ p) => Math.Sqrt(Math.Pow(X-p.X,2)+Math.Pow(Y-p.Y,2)+Math.Pow(Z-p.Z,2));
}
record Wall(Curve C) {
    public double Width => 200 / 304.8;
    public object Location => new LocationCurve(C);
}
record LocationCurve(Curve Curve);
record Hit(double Parameter);
record Curve(double X, double Y, double U, double V) {
    public bool IsBound => true;
    public double Length => Math.Sqrt((U-X)*(U-X)+(V-Y)*(V-Y));
    public XYZ GetEndPoint(int i) => i == 0 ? new XYZ(X, Y, 0) : new XYZ(U, V, 0);
    XYZ Nearest(XYZ p) => new XYZ(Math.Clamp(p.X, Math.Min(X, U), Math.Max(X, U)), Math.Clamp(p.Y, Math.Min(Y, V), Math.Max(Y, V)), 0);
    public double Distance(XYZ p) => p.DistanceTo(Nearest(p));
    public Hit Project(XYZ p) => new Hit(Nearest(p).DistanceTo(GetEndPoint(0)));
    public double ComputeNormalizedParameter(double raw) => raw / Length;
}
""")


@pytest.mark.parametrize("text,value", [("1", True), ("YES", True), ("True", True), ("0", False), ("no", False),
                                        (" FALSE ", False), ("maybe", None)])
def test_table_cells_bind_to_bool_fields(local, text, value):
    pack = local.store.load("create_door_on_wall")
    row = dict(wall_id=Cell("41"), offset_along_wall=Cell("900"), type_name=Cell(DOOR_TYPE), flip=Cell(text))
    if value is None:
        with pytest.raises(ValueError, match="flip expects bool"):
            element_rows.resolve([pack], [row], True, True)
    else:
        rows = [row]
        element_rows.resolve([pack], rows, True, True)
        assert rows[0]["flip"] is value and rows[0]["wall_id"] == 41


def test_derived_names_set_values():
    rows = [{"name": "A", "set": {"Width": 900}}, {"name": "B", "set": {"Width": 1500, "Rough Width": 1500}},
            {"name": "C"}]
    lean_spec.check_derived_rows(rows, ["name", "set", "set.Width", "set.Rough Width"])
    for wrong in (["set.Height"], ["setx"], ["level_name"], ["set."]):
        with pytest.raises(ValueError, match="derived must name supplied parameters"):
            lean_spec.check_derived_rows(rows, wrong)
    lean_spec.check_derived({"name": "A", "set": {"Mark": "1"}}, ["set", "set.Mark"])
    with pytest.raises(ValueError):
        lean_spec.check_derived({"name": "A"}, ["set"])


class Doors(Rows):
    def handle(self, request):
        code = request.get("params", {}).get("code", "")
        if "OfCategory(BuiltInCategory.OST_Walls)" in code and "rows.Add(new { Id = e.Id" in code:
            return self.revit.code_result(request["id"], [{"Id": "41", "Name": "Basic"}])  # the wall_id choices
        if "new List<CreateDoorOnWallRow>" not in code:
            return super().handle(request)
        self.writes.append(code)
        size = len(re.findall(r"new \w+Row \{", code))
        start = max(self.current, default=100) + 1
        made = list(range(start, start + size))
        self.current.update({key: [key, "OST_Doors", "element", None] for key in made})
        self.revit.outside_edit(added=made, modified=[], deleted=[])
        return self.revit.code_result(request["id"], dict(created=made, failed=[], category="OST_Doors"))


@pytest.mark.anyio
async def test_codex_door_table_is_accepted(server, revit):
    """The call Codex sent (refused twice in the run): a table with the wall, a point and flip as 1 or 0."""
    doc = Doors(revit)
    text = "room,host,story,symbol,cx,cy,reverse\n101,41,L1,%s,3000,50,1\n102,41,L1,%s,9000,0,0" % (DOOR_TYPE, DOOR_TYPE)
    rows_from = {"source": "table", "text": text,
                 "map": {"wall_id": "host", "level_name": "story", "type_name": "symbol", "x": "cx", "y": "cy",
                         "sill_height": {"value": 0}, "flip": "reverse"}}
    async with connect(server(), accepting([])) as client:
        result = await call(client, "call", tool="create_door_on_wall", rows_from=rows_from,
                            derived=["wall_id", "x", "y", "flip"])
        assert result.get("code") != "invalid_args" and result.get("ok") == 2, result
        code, = doc.writes
        assert code.count("OffsetAlongWall = double.NaN") == 2 and "Flip = true" in code and "Flip = false" in code
