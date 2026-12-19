"""Task book 30 L2 and L4: accepted spellings, refusals with a filled example, and one call for every storey."""
import pytest

from revit_harness import row_forms
from tests.test_element_rows import LEVEL, Rows
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_probe import TITLE
from tests.test_row_sources import COLUMNS, Drawing
from tests.test_write_code import ARGS, call, compiling

pytestmark = pytest.mark.anyio
COLUMN_TYPE = "OST_StructuralColumns-TypeA"
WALL_MAP = dict(start_x="start_x", start_y="start_y", end_x="end_x", end_y="end_y")


def column_call(**mapping):
    rows_from = dict(COLUMNS, map=dict(x="x", y="y", level_name="level", top_level_name="next_level", **mapping))
    rows_from.pop("set")
    return dict(tool="create_structural_column", rows_from=rows_from)


async def test_a_bare_word_in_map_suggests_the_constant_form(server, revit):
    doc = Drawing(revit)
    async with connect(server(), accepting([])) as client:
        result = await call(client, "call", preview=True, **column_call(type_name=COLUMN_TYPE))
        assert result["code"] == "invalid_args" and "Unknown source field" in result["text"], result
        error, = result["errors"]
        assert error["did_you_mean"] == {"type_name": {"value": COLUMN_TYPE}}
        assert {"x", "y", "grid_a", "level", "next_level"} <= set(error["fields"])
        assert error["field"] == "map" and error["expected"] == row_forms.FORMS["map"][0]
        assert error["example"] == row_forms.FORMS["map"][1] and not doc.writes


@pytest.mark.parametrize("alias", row_forms.VALUE_ALIASES)
async def test_constant_aliases_are_accepted_and_reported(server, revit, alias):
    doc = Drawing(revit)
    async with connect(server(), accepting([])) as client:
        result = await call(client, "call", preview=True, **column_call(type_name={alias: COLUMN_TYPE}))
        assert result.get("rows") == 72 and result["first"][0]["type_name"] == COLUMN_TYPE, result
        assert result["normalized"] == [f"rows_from.map.type_name: {alias} -> value"] and not doc.writes


async def test_expect_on_a_row_write_is_ignored(server, revit):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    async with connect(server(), accepting([])) as client:
        result = await call(client, "code", **dict(LEVEL, expect=[{"category": "OST_Levels", "added": 1}]))
        assert result["state"] == "done" and result["ignored"] == ["expect"] and len(doc.writes) == 1, result
        probe = await call(client, "code", **dict(LEVEL, probe=True))
        assert probe["code"] == "invalid_args" and "probe" in probe["text"]


async def test_reason_is_the_context_without_abandon(server, revit):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    reason = "The designer asked for one more storey above the roof."
    async with connect(server(), accepting([])) as client:
        result = await call(client, "code", **dict(LEVEL, reason=reason))
        assert result["state"] == "done" and result["normalized"] == ["reason -> context"], result
        call_reason = await call(client, "call", tool=LEVEL["name"], rows=[dict(height=2000)], reason=reason)
        assert call_reason["state"] == "done" and call_reason["normalized"] == ["reason -> context"], call_reason
        alone = await call(client, "call", reason=reason)  # still the abandon shape, not a context
        assert alone["code"] == "invalid_args" and "normalized" not in alone


async def test_parameter_description_falls_back_to_its_name(server, revit):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    text = "标高的高度"
    args = dict(LEVEL, parameters=[dict(name="height", type="double", description=text)])
    async with connect(server(), accepting([])) as client:
        result = await call(client, "code", **args)
        assert result["state"] == "done" and result["source_description"] == {"height": text}, result
        assert result["normalized"] == ["parameters.height.description -> name"]
        tool, = (await call(client, "tools", names=[LEVEL["name"]]))["tools"]
        assert [p.get("description") for p in tool["parameters"] if p["name"] == "height"] == ["height"]
        # The tool description keeps the English rule.
        chinese = dict(ARGS, description="统计标高并加标签", parameters=[dict(ARGS["parameters"][0], description=text)])
        refused = await call(client, "code", **chinese)
        assert refused["state"] == "error" and "Write description in English" in refused["text"], refused
        assert "description of parameter" not in refused["text"]
        assert refused["normalized"] == ["parameters.prefix.description -> name"]


@pytest.mark.parametrize("context,task", [("Read the title before naming the sheet", "Read the title before naming "
                                                                                       "the sheet"), (None, "probe")])
async def test_probe_task_defaults_to_the_context(server, revit, context, task):
    args = {k: v for k, v in TITLE.items() if k != "task"}
    if context:
        args["context"] = context
    async with connect(server()) as client:
        result = await call(client, "code", **args)
        assert result["state"] == "answered" and result["probe"] and result["description"] == task, result
        assert result["normalized"] == ["task <- " + ("context" if context else '"probe"')]


GRID_WALLS = dict(source="grid_segments", grids=["1", "2", "A", "B"], map=dict(WALL_MAP, level_name="level"),
                  cross=dict(source="levels", pairs=True))


@pytest.mark.parametrize("field,args", [
    ("rows", dict(tool="create_level", rows=[dict(name="L9", elevation="high")])),
    ("rows_from", dict(tool="create_wall", rows_from=dict(source="nowhere", map=WALL_MAP))),
    ("map", dict(tool="create_wall", rows_from=dict(GRID_WALLS, map=dict(WALL_MAP, level_name={"eval": "level"})))),
    ("where", dict(tool="create_wall", rows_from=dict(GRID_WALLS, where={"grid": {"near": "A"}}))),
    ("set", dict(tool="create_wall", rows_from=dict(GRID_WALLS, set={"Comments": {"eval": "grid"}}))),
    ("cross", dict(tool="create_wall", rows_from=dict(GRID_WALLS, cross=dict(source="levels", pairs="yes")))),
    ("join", dict(tool="create_wall", rows_from=dict(GRID_WALLS, join={"on": {"grid": "grid"}}))),
    ("calls", dict(calls=[dict(tool="query_levels", params={}, task="Read")])),
])
async def test_one_field_refusal_carries_expected_and_example(server, revit, field, args):
    Drawing(revit)
    async with connect(server(), accepting([])) as client:
        result = await call(client, "call", preview=True, **args) if "calls" not in args else (
            await call(client, "call", **args))
        assert result["code"] == "invalid_args", result
        error, = result["errors"]
        assert error["field"] == field, result
        assert (error["expected"], error["example"]) == row_forms.FORMS[field]


async def test_second_storey_of_the_same_table_gets_cross_advice_once(server, revit):
    doc = Drawing(revit)
    doc.category = "OST_Walls"
    walls = dict(source="grid_segments", grids=["1", "2", "A", "B"])
    async with connect(server(), accepting([])) as client:
        notes = []
        for level in ("L1", "L2", "L3"):
            result = await call(client, "call", tool="create_wall",
                                rows_from=dict(walls, map=dict(WALL_MAP, level_name={"value": level})))
            assert result.get("count_ok"), result
            notes.append(result.get("next") or "")
        assert row_forms.PER_STOREY not in notes[0] and row_forms.PER_STOREY in notes[1], notes
        assert row_forms.PER_STOREY not in notes[2]  # once per tool and source
        first, last = result["rows_sample"]
        assert first["level_name"] == last["level_name"] == "L3" and first != last
        assert result["rows"] == len(doc.writes[-1].split("new CreateWallRow {")) - 1
        one = await call(client, "call", tool="create_level", rows=[dict(name="L9", elevation=9000)])
        assert one["rows_sample"] == [dict(name="L9", elevation=9000)]


async def test_typed_rows_on_one_storey_hear_about_cross(server, revit):
    doc = Drawing(revit)
    doc.grids = [dict(name=f"V{i}", a=[20 * i, -1], b=[20 * i, 61]) for i in range(22)]
    doc.grids += [dict(name=name, a=[441, 20 * j], b=[-1, 20 * j]) for j, name in enumerate("ABC")]
    typed = [dict(level_name="L1", start_x=i * 6096, start_y=0, end_x=i * 6096, end_y=12192, height=3000)
             for i in range(22)]
    async with connect(server(), accepting([])) as client:
        result = await call(client, "call", tool="create_wall", rows=typed)
        assert result["code"] == "use_source" and row_forms.PER_STOREY in result["next"], result


def test_storey_key_ignores_only_level_values():
    one = dict(tool="create_wall", rows_from=dict(source="grid_segments", map=dict(WALL_MAP, level_name={"value": "L1"})))
    two = dict(tool="create_wall", rows_from=dict(source="grid_segments", map=dict(WALL_MAP, level_name={"value": "L2"})))
    other = dict(tool="create_wall", rows_from=dict(source="grid_segments", where={"grid": {"eq": "A"}},
                                                    map=dict(WALL_MAP, level_name={"value": "L2"})))
    assert row_forms.storey(one)[0] == row_forms.storey(two)[0] != row_forms.storey(other)[0]
    crossed = dict(tool="create_wall", rows_from=dict(GRID_WALLS))
    assert row_forms.storey(crossed) is None
    seen, advised = {}, set()
    assert row_forms.per_level_advice(seen, advised, one) is None
    assert row_forms.per_level_advice(seen, advised, other) is None  # a different table
    assert row_forms.PER_STOREY in row_forms.per_level_advice(seen, advised, two)
