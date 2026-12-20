"""Task book 32 N3: room edges carry their level, and storeys that repeat typed rows are sent once."""
import pytest

from revit_harness import repeated_storeys
from tests.test_mcp_server import anyio_backend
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
    assert count == 30 and query["cross"]["names"] == ["F2", "F3", "F4", "F5"] and query["cross"]["pairs"]
    # concat with the level's number in front, concat with the level's name behind, and add on its number.
    assert query["map"]["room_number"] == {"concat": ["level_number", "room_number"]}
    assert query["set"]["Mark"] == {"concat": ["set.Mark", "level"]}
    assert query["map"]["storey"] == {"add": ["level_number", 10]}
    assert query["set"]["Comments"] == {"value": "c"} and query["map"]["name"] == "name"
    # A whole-number room number is not text: a concat gives text, which a number field refuses.
    assert repeated_storeys.propose([dict(r, room_number=int(r["room_number"])) for r in rows], LEVELS) is None
