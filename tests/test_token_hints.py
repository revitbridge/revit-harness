"""Task book 29 K5: known facts from fixed token rules instead of trial probes. Hints, never refusals."""
import pytest

from revit_harness import api_hints
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_probe import TITLE
from tests.test_write_code import call, compiling

MEASURING = ("var wall = Wall.Create(document, Line.CreateBound(new XYZ(0, 0, 0), new XYZ(1, 0, 0)), "
             "new ElementId(1L), false);\nvar box = wall.get_BoundingBox(null);\nreturn box.Max.X;")
REGENERATE = ("var p = document.GetElement(new ElementId(1L)).LookupParameter(\"Comments\");\np.Set(\"A\");\n"
              "document.Regenerate();\nreturn p.AsString();")
ROOMS = ("return new FilteredElementCollector(document).OfCategory(BuiltInCategory.OST_Rooms)"
         ".Cast<Room>().Count(r => r.Name == \"Office 101\");")
BOX_INDEXER = "var e = document.GetElement(new ElementId(1L));\nreturn e.BoundingBox[document.ActiveView].Max.X;"
PLAIN = "return new FilteredElementCollector(document).OfClass(typeof(Level)).GetElementCount();"
BOX_PARAMETER = 'e.LookupParameter("Comments").Set("A"); return e.get_BoundingBox(null);'


def test_rules_match_tokens_only():
    assert [rule for rule, _ in api_hints.token_hints(MEASURING)] == ["measure"]
    assert [rule for rule, _ in api_hints.token_hints(REGENERATE)] == ["measure"]
    assert [rule for rule, _ in api_hints.token_hints(ROOMS)] == ["room_name"]
    assert [rule for rule, _ in api_hints.token_hints(BOX_INDEXER)] == ["bounding_box"]
    assert api_hints.token_hints(PLAIN) == []
    # Comments, strings, a name assignment and another element's name are not matches.
    assert api_hints.token_hints('// wall.get_BoundingBox(null); r.Name\nreturn "BoundingBox[v]";') == []
    assert api_hints.token_hints("var r = document.Create.NewRoom(level, uv);\nr.Name = name;\nreturn r;") == []
    assert api_hints.token_hints("var l = LevelByName(document, n);\nif (l.Name == \"x\") return null;\n"
                                 "return document.Create.NewRoom(l, uv);") == []
    assert api_hints.token_hints("document.Regenerate();\nreturn 1;") == []
    for code, message in (("CS1546", "Property, indexer, or event 'Element.BoundingBox[View]' is not supported by "
                                     "the language; try directly calling accessor method 'Element.get_BoundingBox(View)'"),
                          ("CS0122", "'Element.getBoundingBox(View)' is inaccessible due to its protection level")):
        assert api_hints.action(dict(id=code, message=message)) == api_hints.BOX
    assert "get_BoundingBox(view)" in api_hints.BOX
    assert all(word in api_hints.BOX for word in ("clash", "transforms", "parameters", "Location"))
    code = "rows[i].Wall.get_BoundingBox(null); return rows[i].Wall.get_Parameter(id).AsDouble();"
    assert api_hints.token_hints(code) == [("bounding_box", api_hints.BOX)]
    assert not api_hints.token_hints(code.replace("rows[i]", "rows[j]", 1))


@pytest.mark.anyio
@pytest.mark.parametrize("code,text", [(MEASURING, api_hints.MEASURE), (REGENERATE, api_hints.MEASURE),
                                       (ROOMS, api_hints.ROOM_NAME), (BOX_INDEXER, api_hints.BOX),
                                       (BOX_PARAMETER, api_hints.BOX)])
async def test_each_hint_once_per_connection(server, code, text):
    async with connect(server()) as client:
        first = await call(client, "code", **dict(TITLE, code=code))
        assert text in first.get("hint", ""), first
        second = await call(client, "code", **dict(TITLE, code=code))
        assert text not in second.get("hint", "")
        plain = await call(client, "code", **dict(TITLE, code=PLAIN))
        assert "hint" not in plain and plain["state"] != "error"
    async with connect(server()) as client:
        again = await call(client, "code", **dict(TITLE, code=code))
        assert text in again.get("hint", "")


@pytest.mark.anyio
async def test_frozen_protocol_gets_no_token_hints(server):
    async with connect(server(no_chat_approval=True)) as client:
        for code in (MEASURING, ROOMS, BOX_INDEXER):
            result = await call(client, "code", **dict(TITLE, code=code))
            assert "hint" not in result, result
