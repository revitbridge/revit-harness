"""Task book 32 N3: room edges carry their level, and storeys that repeat typed rows are sent once."""
import json
from types import SimpleNamespace

import pytest

from revit_harness import repeated_storeys, row_forms
from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import monitored
from tests.test_row_sources import Drawing
from tests.test_write_code import call
pytestmark = pytest.mark.anyio
LEVELS = [dict(level=f"F{i}", elevation=3600 * (i - 1), level_number=i) for i in range(1, 6)]


def walls(storeys=(("L2", "L3"), ("L3", "L4")), count=12):
    """Partition walls off the grid, the same on every storey, with a mark that names the storey."""
    rows = []
    for base, top in storeys:
        for i in range(count):
            rows.append(dict(level_name=base, top_level_name=top, start_x=1234 + 1500 * i, start_y=777,
                             end_x=1234 + 1500 * i, end_y=4321, set={"Mark": f"{base}-P{i:02d}"}))
    return rows


def test_the_two_patterns():
    rows = []
    for base, top in (("F2", "F3"), ("F3", "F4"), ("F4", "F5")):
        number = base[1:]
        for i in range(10):
            rows.append(dict(level_name=base, top_level_name=top, x=1000.0 * i, y=500, room_number=f"{number}{i:02d}",
                             name=f"Room {i}", storey=int(number) + 10, set={"Mark": f"P{i}-{base}", "Comments": "c"}))
    query, count = repeated_storeys.propose(rows, LEVELS)
    assert count == 30 and query["cross"] == dict(source="levels", storeys=["F2", "F3", "F4"], pairs=True)
    assert query["map"]["top_level_name"] == "next_level"
    # concat with the level's number in front, concat with the level's name behind, and add on its number.
    assert query["map"]["room_number"] == {"concat": ["level_number", "room_number"]}
    assert query["set"]["Mark"] == {"concat": ["set.Mark", "level"]}
    assert query["map"]["storey"] == {"add": ["level_number", 10]}
    assert query["set"]["Comments"] == {"value": "c"} and query["map"]["name"] == "name"
    # A whole-number room number is not text: a concat gives text, which a number field refuses.
    assert repeated_storeys.propose([dict(r, room_number=int(r["room_number"])) for r in rows], LEVELS) is None


def test_isolated_matches_and_non_adjacent_tops():
    rows = walls([("F1", "F2"), ("F3", "F4")])
    query, count = repeated_storeys.propose(rows, LEVELS)
    assert count == len(rows) and query["cross"] == dict(source="levels", pairs=True, storeys=["F1", "F3"])
    rows = walls([("F1", "F3"), ("F3", "F5")])
    query, count = repeated_storeys.propose(rows, LEVELS)
    assert query["cross"] == dict(source="levels", names=["F1", "F3"])
    assert query["map"]["top_level_name"]["lookup"]["table"] == {"F1": "F3", "F3": "F5"}


async def test_separate_calls_show_only_the_matching_plan(server, revit):
    doc = Drawing(revit)
    doc.levels.append(dict(name="L5", z=40))
    async with connect(server(), accepting([])) as client:
        async def write(i, x):
            return await call(client, "call", tool="create_wall", rows=[
                dict(level_name=f"L{i}", top_level_name=f"L{i+1}", start_x=x, start_y=0, end_x=x, end_y=4321)])

        for i, x in [(1, 300), (2, 600)]:
            result = await write(i, x)
            assert result.get("ok") == 1 and row_forms.PER_STOREY not in result.get("next", ""), result
        for i, x in [(3, 300), (4, 600)]:
            result = await write(i, x)
            query = json.loads(result["next"].split("rows_from ")[-1].removesuffix("."))
            assert f"L{i-2}, L{i} written. {row_forms.PER_STOREY}" in result["next"]
            assert query["cross"] == dict(source="levels", storeys=[], pairs=True)
            assert query["source"] == "table" and "plus" not in query
            # Sent back as shown it writes nothing, so the two storeys cannot be built twice.
            replay = await call(client, "call", tool="create_wall", rows_from=query)
            assert replay.get("code") == "no_rows" and len(doc.writes) == i, replay
            query["cross"]["storeys"] = ["L1"]
            preview = await call(client, "call", tool="create_wall", rows_from=query, preview=True)
            assert preview["rows"] == 1 and all(r["start_x"] == x for r in preview["first"])
        assert len(doc.writes) == 4


@pytest.mark.parametrize("second", ["L2", "L4"])
async def test_unattended_advice_replayed_as_shown_writes_nothing(monitored, revit, second):
    """L4 is the top level: beams there have no pair, and the form is names instead of storeys."""
    doc = Drawing(revit)
    doc.category = "OST_StructuralFraming"

    def beams(level):
        return [dict(type_name=doc.category + "-TypeA", level_name=level, start_x=0, start_y=i * 6000, end_x=6000,
                     end_y=i * 6000) for i in range(4)]
    async with connect(monitored()) as client:
        await unattended(client)
        card = await call(client, "call", tool="create_beam", rows=beams("L1"))
        await call(client, "confirm", **unattended_card(card), **AUTO)
        advice = (await call(client, "call", tool="create_beam", rows=beams(second)))["next"]
        assert f"L1, {second} written. {row_forms.PER_STOREY}" in advice
        cross = json.loads(advice.split(" cross ")[-1].split("}")[0] + "}")
        assert cross == (dict(source="levels", names=[]) if second == "L4" else
                         dict(source="levels", pairs=True, storeys=[]))
        shown = dict(source="table", text="x,y\n0,0", cross=cross, map=dict(
            type_name={"value": doc.category + "-TypeA"}, level_name="level", start_x="x", start_y="y",
            end_x={"value": 6000}, end_y="y"))
        replay = await call(client, "call", tool="create_beam", rows_from=shown)
        assert replay.get("code") == "no_rows" and len(doc.writes) == 2, replay


async def test_ready_proposal_names_the_storeys(server, revit):
    Drawing(revit)
    async with connect(server()) as client:
        result = await call(client, "call", tool="create_wall", rows=walls())
        assert result.get("code") == "use_levels", result
        assert result["rows_from"]["cross"] == dict(source="levels", pairs=True, storeys=["L2", "L3"])
        assert "plus" not in result["rows_from"]


def test_advice_is_bounded_and_needs_adjacent_levels():
    levels = [SimpleNamespace(name=f"F{i}", elevation_mm=3600 * i) for i in range(1, 5)]
    snapshot = SimpleNamespace(levels=levels, document={"document_id": "d"})

    def advise(tops, count=66, brief=True):
        seen, advised = {}, set()
        return [row_forms.per_level_advice(seen, advised, dict(tool="create_wall", rows=[
            dict(level_name=base, top_level_name=top, start_x=i) for i in range(count)]), brief=brief, snapshot=snapshot)
            for base, top in tops]

    for options in (dict(), dict(brief=False), dict(brief=False, count=40)):
        first, advice, third = advise([("F2", "F3"), ("F3", "F4"), ("F1", "F2")], **options)
        assert first is third is None and "F2, F3 written." in advice and '"storeys":[]' in advice, advice
        assert len(advice) <= row_forms.QUERY_CHARS + 100 and ("rows_from" in advice) == (options.get("count") == 40)
    # A table whose top is not the next level is another plan: next_level would move its tops.
    assert advise([("F1", "F3"), ("F2", "F4")]) == [None, None]
