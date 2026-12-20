"""Task book 32 N3: room edges carry their level, and storeys that repeat typed rows are sent once."""
import json

import pytest

from revit_harness import repeated_storeys, row_mapping, row_table, source_reads, typed_sources
from revit_harness.document_changes import document_state
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_row_sources import Drawing, source
from tests.test_write_code import call

pytestmark = pytest.mark.anyio
FT = 304.8
LEVELS = [dict(level=f"F{i}", elevation=3600 * (i - 1), level_number=i) for i in range(1, 6)]


def walls(storeys=(("L2", "L3"), ("L3", "L4")), count=12):
    """Partition walls off the grid, the same on every storey, with a mark that names the storey."""
    rows = []
    for base, top in storeys:
        for i in range(count):
            rows.append(dict(level_name=base, top_level_name=top, start_x=1234 + 1500 * i, start_y=777,
                             end_x=1234 + 1500 * i, end_y=4321, set={"Mark": f"{base}-P{i:02d}"}))
    return rows


def plain(row):
    """A generated row with its table cells bound as the write binds them."""
    out = {k: row_table.numeric(v) if isinstance(v, row_table.Cell) else v for k, v in row.items() if k != "set"}
    if "set" in row:
        out["set"] = dict(row["set"])
    return out


def same(generated, typed):
    key = lambda row: json.dumps(row, sort_keys=True)
    return sorted(map(plain, generated), key=key) == sorted(typed, key=key)


async def expand(host, result):
    assert result.get("code") == "use_levels" and result["status"] == 422, result
    async with host.h.bound():
        ports = host.h.ports
        stamp = await document_state(await ports.revit.client(), ports.writes)
        rows, _ = await row_mapping.generate(result["rows_from"], stamp, ())
    assert result["rows"] == len(rows)
    return rows


def test_the_room_edges_reader_reads_the_level_elevation():
    assert "level_z = (document.GetElement(e.LevelId) as Level)?.Elevation" in source_reads.ROOMS


async def test_room_edges_carry_level_in_level_order(server, revit):
    doc = Drawing(revit)
    edge = dict(phase=1, room_name="West", room_number="01", wall_id=7, point=[1, 0], wall_point=[1, 0],
                offset_along_wall=1, length=2, span=[0, 0.5, 1])
    # Collector order puts the upper level first; the harness orders by elevation, unknown last.
    doc.items["room_edges"] = [dict(edge, id=1, level="L2", level_z=10, room_number="21"),
                               dict(edge, id=2, level="Roof", room_number="R1"),
                               dict(edge, id=3, level="L1", level_z=0, room_number="11")]
    rows, _ = await source(server(), source="room_edges")
    assert [(r["level"], r["room_number"]) for r in rows] == [("L1", "11"), ("L2", "21"), ("Roof", "R1")]
    only, _ = await source(server(), source="room_edges", level="L2")
    assert [r["level"] for r in only] == ["L2"]


async def test_door_table_over_two_levels_pairs_each_row_with_its_own_level(server, revit):
    doc = Drawing(revit)
    items = []
    for n, level in enumerate(("L1", "L2")):
        for k in range(12):
            items.append(dict(id=100 * n + k, level=level, level_z=10 * n, phase=1, room_name="Office",
                              room_number=f"{n + 1}{k:02d}", wall_id=1000 * (n + 1) + k, length=10,
                              span=[0, 10], point=[10 * k + 5, 0.1], wall_point=[10 * k + 5, 0],
                              offset_along_wall=5))
    doc.items["room_edges"] = items
    host = server()
    typed = [dict(x=round((10 * k + 5) * FT, 1), y=round(.1 * FT, 1), level_name=level, type_name="OST_Doors-TypeA")
             for level in ("L1", "L2") for k in range(12)]
    async with connect(host, accepting([])) as client:
        result = await call(client, "call", tool="create_door_on_wall", rows=typed)
    assert result.get("code") == "use_source", result
    spec = result["rows_from"]
    assert spec["source"] == "room_edges" and "level" not in spec and "cross" not in spec
    assert spec["map"]["level_name"] == "level"
    async with host.h.bound():
        ports = host.h.ports
        stamp = await document_state(await ports.revit.client(), ports.writes)
        generated, _ = await row_mapping.generate(spec, stamp, ())
    assert same(generated, typed) and not doc.writes


async def test_equal_storeys_answer_use_levels_and_the_table_writes(server, revit):
    doc = Drawing(revit)
    host = server()
    typed = walls()
    async with connect(host, accepting([])) as client:
        result = await call(client, "call", tool="create_wall", rows=typed)
        generated = await expand(host, result)
        spec = result["rows_from"]
        assert spec["source"] == "table" and spec["text"].count("\n") == 12
        assert spec["cross"] == {"source": "levels", "names": ["L2", "L3", "L4"], "pairs": True}
        assert spec["map"]["level_name"] == "level" and spec["map"]["top_level_name"] == "next_level"
        assert spec["set"] == {"Mark": {"concat": ["level", "set.Mark"]}}
        assert "typed_rows_reason" in result["next"] and not doc.writes
        assert same(generated, typed) and result["rows"] == 24
        # The 60% rule: the proposal is at most 60% of the typed rows' characters.
        compact = lambda value: len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
        assert compact(spec) <= .6 * compact(typed)
        # Rows sent through rows_from are never checked again.
        written = await call(client, "call", tool="create_wall", rows_from=spec)
        assert written.get("code") is None and written["ok"] == 24 and len(doc.writes) == 1, written


async def test_unequal_storeys_and_a_reason_run_typed(server, revit):
    doc = Drawing(revit)
    async with connect(server(), accepting([])) as client:
        typed = walls()
        typed[-1] = dict(typed[-1], end_y=5000)
        kept = await call(client, "call", tool="create_wall", rows=typed)
        assert kept.get("code") is None and kept["ok"] == 24 and kept["rows_typed"], kept
        reason = await call(client, "call", tool="create_wall", rows=walls(),
                            typed_rows_reason="Each storey is typed to match the drawing schedule.")
        assert reason.get("code") is None and reason["ok"] == 24, reason
    assert len(doc.writes) == 2


async def test_a_failing_storey_check_keeps_the_typed_rows(server, revit, monkeypatch):
    doc = Drawing(revit)

    def broken(rows, levels):
        raise RuntimeError("no levels")

    monkeypatch.setattr(repeated_storeys, "propose", broken)
    async with connect(server(), accepting([])) as client:
        result = await call(client, "call", tool="create_wall", rows=walls())
    assert result.get("code") is None and result["ok"] == 24 and len(doc.writes) == 1, result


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


def test_the_largest_family_and_the_rest_as_plus():
    rows = [dict(level_name=level, x=100 * i, y=0) for level in ("F1", "F2", "F3") for i in range(8)]
    rows += [dict(level_name="F4", x=7, y=7)]
    query, count = repeated_storeys.propose(rows, LEVELS)
    assert query["cross"] == {"source": "levels", "names": ["F1", "F2", "F3"]} and count == 25
    assert query["plus"] == [dict(level_name="F4", x=7, y=7)]
    # One storey only, or a value no pattern explains, gives no proposal.
    assert repeated_storeys.propose(rows[:8], LEVELS) is None
    odd = [dict(r, x=r["x"] + (3 if r["level_name"] == "F2" else 0)) for r in rows[:24]]
    assert repeated_storeys.propose(odd[:16], LEVELS) is None
    # F1 and F3 still repeat; F2 goes to plus.
    query, count = repeated_storeys.propose(odd, LEVELS)
    assert query["cross"]["names"] == ["F1", "F3"] and len(query["plus"]) == 8 and count == 24
    # A top level two storeys up is a lookup on the base level.
    tops = [dict(r, top_level_name={"F1": "F3", "F2": "F4", "F3": "F5"}[r["level_name"]]) for r in rows[:24]]
    query, _ = repeated_storeys.propose(tops, LEVELS)
    assert query["map"]["top_level_name"] == {"lookup": {"key": "level", "table": {"F1": "F3", "F2": "F4", "F3": "F5"}}}


def test_level_numbers():
    from revit_harness.row_sources import level_number
    assert [level_number(name) for name in ("F2", "Level 10", "B1-2", "Roof", "")] == [2, 10, 2, None, None]
    assert typed_sources.MATCH_SECONDS == .5
