"""Task book 29 K1: a built-in creating tool before the calling agent's own row function."""
from pathlib import Path

import pytest

from revit_harness import builtin_rows, element_source as source, written_elements
from tests.test_element_rows import Rows
from tests.test_element_source import PRELUDE
from tests.test_grants_and_review import accepting
from tests.test_helpers import compile_standins
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_row_sources import Drawing
from tests.test_write_code import call, compiling

TYPE = "OST_StructuralColumns-TypeA"
COLUMN = dict(
    name="place_column", task="Columns at the grid crossings",
    parameters=[dict(name="x", type="double"), dict(name="y", type="double"), dict(name="baseLevel", type="string"),
                dict(name="topLevel", type="string"), dict(name="typeName", type="string"),
                dict(name="material", type="string", default="C30")],
    code="var symbol = TypeByName<FamilySymbol>(document, typeName);\n"
         "var level = LevelByName(document, baseLevel);\n"
         "var top = LevelByName(document, topLevel);\n"
         "if (!symbol.IsActive) symbol.Activate();\n"
         "var column = document.Create.NewFamilyInstance(new XYZ(x / 304.8, y / 304.8, 0), symbol, level, "
         "StructuralType.Column);\n"
         "column.get_Parameter(BuiltInParameter.FAMILY_TOP_LEVEL_PARAM).Set(top.Id);\n"
         "var mat = MaterialByName(document, material);\n"
         "column.get_Parameter(BuiltInParameter.STRUCTURAL_MATERIAL_PARAM).Set(mat.Id);\n"
         "column.LookupParameter(\"Mark\").Set(\"C\");\n"
         "return column;",
    uses=["TypeByName", "LevelByName", "MaterialByName"],
    rows=[dict(x=0, y=0, baseLevel="L1", topLevel="L2", typeName=TYPE),
          dict(x=6000, y=0, baseLevel="L1", topLevel="L2", typeName=TYPE, material="C40")])
@pytest.mark.anyio
async def test_column_function_gets_the_builtin_with_a_filled_call(server, revit, model):
    doc = Rows(revit)
    async with connect(server(), accepting([])) as client:
        result = await call(client, "code", **COLUMN)
        assert result["code"] == "use_builtin" and result["status"] == 422, result
        assert builtin_rows.SAME_ROWS in result["text"] and "Nothing was run" in result["text"]
        assert result["tool"]["name"] == "create_structural_column"
        assert result["tool"]["creates"] == "OST_StructuralColumns"
        fields = {f["name"]: f for f in result["tool"]["fields"]}
        assert fields["x"]["type"] == "double" and fields["x"].get("unit") == "mm"
        assert "STRUCTURAL_MATERIAL_PARAM" in fields["set"]["description"]
        material = {"STRUCTURAL_MATERIAL_PARAM": {"material": "C30"}, "Mark": "C"}
        assert result["call"] == dict(tool="create_structural_column", rows=[
            dict(x=0, y=0, level_name="L1", top_level_name="L2", type_name=TYPE, set=material),
            dict(x=6000, y=0, level_name="L1", top_level_name="L2", type_name=TYPE,
                 set=dict(material, STRUCTURAL_MATERIAL_PARAM={"material": "C40"}))])
        assert result["set"] == {"STRUCTURAL_MATERIAL_PARAM": {"material": "<material>"}, "Mark": "C"}
        assert "create_structural_column cannot" in result["next"] and "keep_reason (30+" in result["next"] and not result.get("missing")
        assert not doc.writes and not model.requests
        own = await call(client, "code", **COLUMN, keep_reason="Each column needs its own rebar cage.")
        assert own.get("code") != "use_builtin", own
        # The filled call runs as it is.
        doc.category = "OST_StructuralColumns"
        done = await call(client, "call", **result["call"])
        assert done["state"] == "done" and done["ok"] == 2, done
        assert '{"STRUCTURAL_MATERIAL_PARAM", new KeyValuePair<string,string>("material", "C40")}' in doc.writes[-1]


@pytest.mark.anyio
async def test_rows_from_is_carried_over(server, revit):
    Drawing(revit)
    source_rows = {"source": "grid_intersections", "cross": {"source": "levels", "pairs": True},
                   "map": {"x": "x", "y": "y", "baseLevel": "level", "topLevel": "next_level",
                           "typeName": {"value": "C1"}, "material": {"value": "C35"}}}
    args = {k: v for k, v in COLUMN.items() if k != "rows"}
    async with connect(server(), accepting([])) as client:
        result = await call(client, "code", **args, rows_from=source_rows)
    assert result["code"] == "use_builtin", result
    assert result["call"]["rows_from"]["map"] == {"x": "x", "y": "y", "level_name": "level",
                                                  "top_level_name": "next_level", "type_name": {"value": "C1"}}
    assert result["call"]["rows_from"]["set"] == {"STRUCTURAL_MATERIAL_PARAM": {"value": {"material": "C35"}},
                                                  "Mark": {"value": "C"}}


def test_created_kind_and_refusals():
    floor = ("var loop = new CurveLoop(); var hole = new CurveLoop();\n"
             "return Floor.Create(document, new List<CurveLoop> { loop, hole }, type.Id, level.Id);")
    assert builtin_rows.created_category(floor) == "OST_Floors"
    assert "inner loops" in builtin_rows.cannot("OST_Floors", floor)
    wall = "return Wall.Create(document, Line.CreateBound(a, b), level.Id, false);"
    assert builtin_rows.created_category(wall) == "OST_Walls" and builtin_rows.cannot("OST_Walls", wall) is None
    assert builtin_rows.created_category(wall + " document.Create.NewRoom(level, uv);") is None
    assert builtin_rows.created_category('// Wall.Create(\nreturn Level.Create(document, 1);') == "OST_Levels"
    door = "var d = document.Create.NewFamilyInstance(p, symbol, host, level, StructuralType.NonStructural); d.flipHand();"
    assert builtin_rows.created_category(door, "add_door") == "OST_Doors"
    assert builtin_rows.cannot("OST_Doors", door) == "a hand flip"
    layered = "var t = (WallType)seed.Duplicate(name); var s = t.GetCompoundStructure(); s.SetLayers(l); t.SetCompoundStructure(s); return t;"
    assert builtin_rows.created_category(layered) == "(layered types)"
    assert builtin_rows.created_category("return ((FamilySymbol)seed).Duplicate(name);") == "(family types)"
    assert builtin_rows.created_category("return MaterialByName(document, a).Duplicate(name);") == "OST_Materials"


ENSURE_CASES = [
    ("ensure_material", [dict(name="M", set={"Name": "Final"})],
     'Expect(failed.Count == 0 && created.Single().Name == "Final", "material rename");'),
    ("ensure_family_type", [dict(category="Doors", name="D", family="Sliding", set={"Name": "Final"})],
     'Expect(failed.Count == 0 && created.Single().Name == "Final", "type rename");'),
    ("ensure_material",
     [dict(name="C30", copy_from="Concrete", color="#808080"), dict(name="concrete"),
      dict(name="Steel", color="10,20,30"), dict(name="Brick", copy_from="Missing")],
     """
Expect(failed.Count == 2 && failed[0].StartsWith("1:exists:") && failed[1].StartsWith("3:exception:No material named Missing"), "failed");
Expect(created.Count == 2 && created.All(e => e is Material), "created");
var c30 = (Material)created[0];
Expect(c30.Name == "C30" && c30.Color.Red == 128 && c30.Color.Blue == 128, "copy and color");
Expect(((Material)created[1]).Color.Green == 20, "rgb");
Expect(doc.Elements.OfType<Material>().Count() == 4, "rolled back");
"""),
    ("ensure_family_type",
     [dict(category="OST_Doors", name="D1000", family="Door", seed_type="900", set={"Width": 1000, "Rough Width": 1100}),
      dict(category="Doors", name="900", family="Door"),
      dict(category="OST_Walls", name="X"),
      dict(category="OST_Doors", name="D2", seed_type="900"),
      dict(category="Doors", name="D3", family="Sliding"),
      dict(category="Doors", name="D4", family="Sliding", set={"Height": 2100})],
     """
Expect(failed.Count == 4 && failed[0].StartsWith("1:exists:") && failed[1].StartsWith("2:exception:No seed type")
    && failed[2].StartsWith("3:exception:Several families"), "failed");
// Task book 31 M4: a common name resolves by category; an unknown one lists the writable names with built-in names.
Expect(failed[3].StartsWith("5:set:Height: No such parameter. Writable: Rough Width (FAMILY_ROUGH_WIDTH_PARAM), Width."), "names");
var d = (FamilySymbol)created[0];
Expect(created.Count == 2 && d.Name == "D1000" && d.FamilyName == "Door" && (double)d.P["Width"].Value == 1000 / 304.8, "type and set");
Expect((double)d.P["FAMILY_ROUGH_WIDTH_PARAM"].Value == 1100 / 304.8, "common name");
Expect(((FamilySymbol)created[1]).FamilyName == "Sliding", "family seed");
"""),
    ("ensure_layered_type",
     [dict(kind="wall", seed_type="Generic", name="W1", layers="Finish1, Plaster, 15; Structure, Concrete, 200"),
      dict(kind="floor", seed_type="Generic", name="F1", layers="Structure, Concrete, 200"),
      dict(kind="Wall", seed_type="Generic", name="W2", layers="Bogus, Plaster, 10"),
      dict(kind="wall", seed_type="Generic", name="generic", layers="Structure, Concrete, 200")],
     """
Expect(failed.Count == 3 && failed[0].StartsWith("1:exception:No floor type") && failed[1].StartsWith("2:exception:Give each layer")
    && failed[2].StartsWith("3:exists:"), "failed");
var w = (WallType)created.Single();
var s = w.Structure;
Expect(w.Name == "W1" && s.LayerCount == 2 && s.StructuralMaterialIndex == 1 && s.Shells.Values.All(n => n == 0), "layers");
Expect(s.Layers[0].Width == 15 / 304.8 && s.Layers[0].Function == MaterialFunctionAssignment.Finish1, "first layer");
Expect(doc.Elements.OfType<WallType>().First(t => t.Name == "Generic").Structure.LayerCount == 1, "seed unchanged");
"""),
]


def test_harness_row_tools_on_standins(tmp_path):
    from revit_harness.read_client import callback
    # Each generated callback needs its own row class and a fresh seeded document.
    template = Path(__file__).with_name("ensure_standins.cs").read_text(encoding="utf-8")
    setup, runner, types = template.split("// SHARED")
    calls, programs = [], []
    for i, (name, rows, checks) in enumerate(ENSURE_CASES):
        body = callback(source.program(builtin_rows.HARNESS[name].method, rows), elements=True)
        if name == "ensure_material" and len(rows) > 1:
            # Rows this session wrote earlier are left out; the others keep their index.
            left = callback(written_elements.skip_rows(source.program(builtin_rows.HARNESS[name].method, rows), {0, 3}), elements=True)
            calls.append("{\n" + setup.replace("Runner.Execute", "RunnerSkip.Execute").replace("// CHECKS", (
                'Expect(created.Single().Name == "Steel" && failed.Single().StartsWith("1:exists:"), "skipped");')) + "}")
            programs.append(runner.replace("class Runner", "class RunnerSkip").replace("// BODY", left))
        calls.append("{\n" + setup.replace("Runner.Execute", f"Runner{i}.Execute").replace("// CHECKS", checks) + "}")
        programs.append(runner.replace("class Runner", f"class Runner{i}").replace("// BODY", body))
    compile_standins(tmp_path, PRELUDE + "\n".join(calls + programs) + types)
