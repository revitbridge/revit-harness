"""Task book 29 K2: rooms by region, openings on room edges, whole-span walls and the 60% rule."""
import pytest

from revit_harness import typed_sources
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_row_sources import Drawing
from tests.test_typed_sources import expand
from tests.test_write_code import call, compiling

pytestmark = pytest.mark.anyio
FT = 304.8
DOOR = "OST_Doors-TypeA"


def regions(doc):
    doc.items["regions"] = [dict(level="L1", has_room=False, point=[10 * i + 3, 10 * j + 4], area=100, side_count=4)
                            for j in range(4) for i in range(6)]


def rooms(**varying):
    """One typed room per region, 400 mm right of and 250 mm below its interior point."""
    rows = []
    for k, (j, i) in enumerate((j, i) for j in range(4) for i in range(6)):
        row = dict(x=round((10 * i + 3) * FT + 400), y=round((10 * j + 4) * FT - 250), level_name="L1",
                   room_name=varying.get("room_name", lambda k: "Office")(k), set={"ROOM_NUMBER": str(101 + k)})
        for name, value in varying.items():
            if name != "room_name":
                row["set"][name] = value(k)
        rows.append(row)
    return rows


async def test_rooms_by_region_with_numbers_by_lookup(server, revit):
    doc = Drawing(revit)
    regions(doc)
    host = server()
    typed = rooms()
    async with connect(host, accepting([])) as client:
        result = await call(client, "call", tool="create_room", rows=typed)
        generated = await expand(host, result)
    source = result["rows_from"]
    assert source["source"] == "regions" and source["level"] == "L1"
    assert source["map"]["x"] == "x" and source["map"]["room_name"] == {"value": "Office"}
    assert source["set"]["ROOM_NUMBER"]["lookup"]["key"] == "region"
    assert not doc.writes and len(generated) == len(typed)
    # x and y come from each region's interior point, the rest from the typed row.
    for row, made in zip(typed, generated):
        assert {k: v for k, v in made.items() if k not in "xy"} == {k: v for k, v in row.items() if k not in "xy"}
        assert abs(made["x"] - (row["x"] - 400)) <= .5 and abs(made["y"] - (row["y"] + 250)) <= .5


async def test_proposal_over_sixty_percent_keeps_typed_rows(server, revit):
    doc = Drawing(revit)
    regions(doc)
    long = dict(room_name=lambda k: f"Consulting room number {k} on the north side",
                ROOM_FINISH_FLOOR=lambda k: f"Floor finish {k} oak", ROOM_FINISH_WALL=lambda k: f"Wall paint {k}")
    async with connect(server(), accepting([])) as client:
        result = await call(client, "call", tool="create_room", rows=rooms(**long))
    assert result.get("code") != "use_source" and result["ok"] == 24 and result["rows_typed"], result


def test_sixty_percent_rule():
    rows = [dict(x=i, name="a" * 10) for i in range(10)]
    size = len('[' + ','.join('{"x":%d,"name":"aaaaaaaaaa"}' % i for i in range(10)) + ']')
    assert typed_sources.shorter({"text": "b" * (int(size * .6) - 11)}, rows)
    assert not typed_sources.shorter({"text": "b" * (int(size * .6) - 9)}, rows)


def corridor_edges(doc):
    """Eleven walls on y = 10 ft, each with two rooms on one side and the corridor on the other.
    The corridor's edges see two rooms each, so the source skips them. Each room also has an exterior edge."""
    items, n = [], 0
    for k in range(11):
        for half in (0, 1):
            room = 2 * k + half
            common = dict(phase=1, level="L1", room_number=str(101 + room), room_name="Office", length=10)
            items.append(dict(common, id=n, wall_id=1000 + k, span=[20 * k + 10 * half, 20 * k + 10 * half + 10],
                              point=[20 * k + 10 * half + 5, 9.9], wall_point=[20 * k + 10 * half + 5, 10],
                              offset_along_wall=10 * half + 5))
            items.append(dict(common, id=n + 1, wall_id=2000 + room, span=[0, 10], point=[20 * k + 10 * half + 5, 0.1],
                              wall_point=[20 * k + 10 * half + 5, 0], offset_along_wall=5))
            n += 2
        items.append(dict(phase=1, level="L1", room_number="200", room_name="走廊", length=20, id=500 + k,
                          wall_id=1000 + k, span=[20 * k, 20 * k + 20], point=[20 * k + 10, 10.1],
                          wall_point=[20 * k + 10, 10], offset_along_wall=10))
    doc.items["room_edges"] = items


@pytest.mark.parametrize("shift", [600, 0])
async def test_doors_on_corridor_edges(server, revit, shift):
    doc = Drawing(revit)
    corridor_edges(doc)
    host = server()
    typed = [dict(x=round((10 * r + 5) * FT + shift, 1), y=10 * FT, level_name="L1", type_name=DOOR) for r in range(22)]
    async with connect(host, accepting([])) as client:
        result = await call(client, "call", tool="create_door_on_wall", rows=typed)
        generated = await expand(host, result)
    source = result["rows_from"]
    assert source["source"] == "room_edges" and source["where"] == {"neighbour_name": {"eq": "走廊"}}, source
    assert not doc.writes
    if shift:
        # Not the midpoint: the wall and the distance along it from the wall's start.
        assert source["map"]["wall_id"] == "wall_id"
        assert source["map"]["offset_along_wall"] == {"add": ["offset_along_wall", 600]}
        assert [(r["wall_id"], r["offset_along_wall"]) for r in generated] == [
            (1000 + r // 2, round((10 * (r % 2) + 5) * FT + 600, 1)) for r in range(22)]
    else:
        assert source["map"]["x"] == "wall_x" and source["map"]["y"] == "wall_y"
        assert generated == typed


async def test_whole_span_walls_on_grid_segments(server, revit):
    doc = Drawing(revit)
    doc.grids = [dict(name=f"V{i}", a=[20 * i, -1], b=[20 * i, 61]) for i in range(22)]
    doc.grids += [dict(name=name, a=[441, 20 * j], b=[-1, 20 * j]) for j, name in enumerate("ABC")]
    host = server()
    typed = [dict(level_name="L1", start_x=i * 6096, start_y=0, end_x=i * 6096, end_y=12192, height=3000)
             for i in range(22)]
    async with connect(host, accepting([])) as client:
        result = await call(client, "call", tool="create_wall", rows=typed)
        generated = await expand(host, result)
        assert result["rows_from"]["source"] == "grid_segments", result
        assert result["rows_from"]["grids"] == sorted([*(f"V{i}" for i in range(22)), "A", "C"])
        assert result["rows_from"]["where"] == {"grid": {"in": sorted(f"V{i}" for i in range(22))}}
        key = lambda row: (row["start_x"], row["start_y"])
        assert sorted(generated, key=key) == sorted(typed, key=key) and not doc.writes
        # One wall ends at B, between A and C: the span is not whole, so the rows stay typed.
        broken = [*typed[:-1], dict(typed[-1], end_y=6096)]
        kept = await call(client, "call", tool="create_wall", rows=broken)
        assert kept.get("code") != "use_source" and kept["rows_typed"], kept
