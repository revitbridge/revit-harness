"""Source reads through the fake add-in and typed tables through a connected MCP client."""
import argparse
from collections import Counter
import json
from pathlib import Path

import pytest

from revit_harness import cli, reply_budgets
from tests.fake_revit import WALL, SNAPSHOT_RESULT
from tests.test_element_rows import LEVEL, Rows
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_write_code import call, compiling

pytestmark = pytest.mark.anyio
ADVICE = ("Do not type element data. Name the source: grids, levels, lines, CAD layers and blocks, regions, room edges, "
          "existing elements, or a table copied as text or given as a file.")
GUIDE = (ADVICE + " Map its fields to the tool's fields with rows_from. The write returns the count. "
         "Type rows by hand only for the few elements no source describes.")
COLUMNS = dict(source="grid_intersections", cross=dict(source="levels", pairs=True),
               map=dict(x="x", y="y", baseLevel="level", top="next_level", label={"value": "KZ"}),
               set={"备注": {"concat": ["grid_a", "-", "grid_b"]}})
COLUMN_CODE = dict(name="build_column", task="Columns", code="return Level.Create(document, x + y);",
                   parameters=[dict(name=k, type="double" if k in ("x", "y") else "string")
                               for k in COLUMNS["map"]])
LEVEL_CODE = {k: v for k, v in LEVEL.items() if k != "rows"}


class Drawing(Rows):
    def __init__(self, revit):
        super().__init__(revit)
        self.queries = []
        self.grids = [dict(name=str(i + 1), a=[i * 20, -1], b=[i * 20, 61]) for i in range(6)]
        self.grids += [dict(name=name, a=[101, i * 20], b=[-1, i * 20]) for i, name in enumerate("ABCD")]
        self.grids += [dict(name="arc", reason="curved_grid")]
        self.levels = [dict(name="L" + str(i + 1), z=i * 10) for i in range(4)]
        self.items = {}

    def handle(self, request):
        params = request.get("params", {})
        code = params.get("code", "")
        if "CategoryNames" in code or "return levels;" in code:
            levels = [dict(Id=i + 1, Name=r["name"], ElevationMm=r["z"] * 304.8) for i, r in enumerate(self.levels)]
            payload = dict(SNAPSHOT_RESULT, Levels=levels) if "CategoryNames" in code else levels
            return self.revit.code_result(request["id"], payload)
        if code.startswith("// revit-harness: row source"):
            key, offset, *args, document = params["parameters"]
            self.queries.append((key, args, document, code))
            items = {"grids": self.grids, "levels": self.levels, **self.items}.get(key, [])
            # Two pages, in collector order. Projection and ordering belong to the harness.
            data = list(reversed(items))
            end = len(data) if offset else min(3, len(data))
            return self.revit.code_result(request["id"], dict(items=data[offset:end], skipped={},
                                                              next=end if end < len(data) else None))
        return super().handle(request)


async def source(host, **spec):
    from revit_harness import row_sources
    from revit_harness.document_changes import document_state
    skipped = Counter()
    async with host.h.bound():
        ports = host.h.ports
        state = await document_state(await ports.revit.client(), ports.writes)
        rows = await row_sources.read(spec, state, (), skipped)
    return rows, dict(skipped)


async def test_grid_and_level_sources(server, revit):
    doc = Drawing(revit)
    host = server()
    points, skipped = await source(host, source="grid_intersections")
    assert points == [dict(x=i * 6096, y=j * 6096, grid_a=str(i + 1), grid_b=name)
                      for i in range(6) for j, name in enumerate("ABCD")]
    assert skipped == {"curved_grid": 1}
    lines, skipped = await source(host, source="grid_segments")
    assert len(lines) == 38 and skipped == {"curved_grid": 1}
    assert lines[0] == dict(grid="1", start_x=0, start_y=0, end_x=0, end_y=6096, length=6096)
    assert lines[-1] == dict(grid="D", start_x=24384, start_y=18288, end_x=30480, end_y=18288, length=6096)
    outline, skipped = await source(host, source="grid_outline")
    assert outline == [dict(min_x=0, min_y=0, max_x=30480, max_y=18288,
                            points=[[0, 0], [30480, 0], [30480, 18288], [0, 18288]])]
    assert skipped == {"curved_grid": 1}
    assert await source(host, source="grid_intersections", grids=["A", "1"]) == ([points[0]], {})
    levels, skipped = await source(host, source="levels", pairs=True)
    # Task book 32 N3: level_number is the last number in the name.
    assert levels == [dict(level=f"L{i}", next_level=f"L{i+1}", height=3048, level_number=i) for i in range(1, 4)]
    assert not skipped
    assert await source(host, source="levels", names=["L3"]) == ([dict(level="L3", elevation=6096, level_number=3)], {})
    assert all(document == "doc-1" for _, _, document, _ in doc.queries)
    assert len({code for key, _, _, code in doc.queries if key == "grids"}) == 1


async def test_storeys_selects_bases_after_pairing(server, revit):
    from revit_harness.errors import ApiError
    doc = Drawing(revit)
    doc.levels = [dict(name=f"F{i}", z=z) for i, z in enumerate([0, 15, 27, 38], 1)]
    host = server()
    pairs = dict(source="levels", pairs=True)
    f2 = dict(level="F2", next_level="F3", height=3657.6, level_number=2)
    f3 = dict(level="F3", next_level="F4", height=3352.8, level_number=3)
    assert await source(host, **pairs, names=["F2", "F3"]) == ([f2], {})
    assert await source(host, **pairs, storeys=["F3", "F2"]) == ([f2, f3], {})
    assert await source(host, **pairs, storeys=["F2", "F4"]) == ([f2], {"no_next_level": 1})
    assert await source(host, **pairs, storeys=["F2", "F9"]) == ([f2], {"unknown_storey": 1})
    with pytest.raises(ApiError) as caught:
        await source(host, **pairs, storeys=["F4"])
    assert caught.value.payload["skipped"] == {"no_next_level": 1}
    for args in ({}, dict(pairs=False), dict(pairs=True, names=["F3"])):
        with pytest.raises(ValueError, match="storeys"):
            await source(host, source="levels", storeys=["F2"], **args)
    for invalid in ("F2", [""], ["F2", "F2"], [2]):
        with pytest.raises(ValueError, match="storeys"):
            await source(host, **pairs, storeys=invalid)


async def test_grid_catalogue_l_plan_crossed_with_named_storeys(server, revit):
    doc = Drawing(revit)
    async with connect(server()) as client:
        item, = (await call(client, "tools", kind="sources", names=["grid_intersections"]))["tools"]
        example = item["example"]
        spec = example["rows_from"]
        spec["cross"] = dict(source="levels", pairs=True, storeys=["L1", "L3"])
        spec["map"].update(level_name="level", type_name={"value": "OST_Columns-TypeA"})
        result = await call(client, "call", **example, count_by=["level_name", "grid_a"])
        assert result.get("rows") == 16 and result["skipped"] == {"skip": 2}, result
        assert result["by"] == {"level_name": {"L1": 8, "L3": 8}, "grid_a": {"1": 6, "2": 6, "3": 4}}
        assert not doc.writes


async def test_line_sources_and_filters(server, revit):
    kind = "cad"
    doc = Drawing(revit)
    doc.items["lines"] = [dict(id=1, a=[0, 0, 0], b=[3, 4, 0], layer="W", level="L1"),
                          dict(id=2, a=[1, 2, 0], b=[4, 2, 0], layer="X", level="L1"),
                          dict(id=3, reason="curved_line", layer="W", level="L1")]
    args = {"import_id": 51} if kind == "cad" else {}
    rows, skipped = await source(server(), source="lines", kind=kind, layer="W", level="L1", **args)
    assert rows == [dict(start_x=0, start_y=0, end_x=914.4, end_y=1219.2, length=1524, layer="W")]
    assert skipped == {"curved_line": 1} and kind in doc.queries[0][1]


async def test_blocks_elements_and_room_edges(server, revit):
    doc = Drawing(revit)
    host = server()
    doc.items["cad_blocks"] = [dict(id=51, point=[1, 2], rotation=90, block="Door", layer="W"),
                               dict(id=52, reason="unreadable_geometry")]
    rows, skipped = await source(host, source="cad_blocks", import_name="west.dwg", block="Door")
    assert rows == [dict(x=304.8, y=609.6, rotation=90, block="Door", layer="W")]
    assert skipped == {"unreadable_geometry": 1}
    doc.items["elements"] = [dict(id=5, type_name="A", level="L1", point=[1, 2], values={"Code": "001"}),
                             dict(id=9, type_name="B", level="L1", a=[0, 0], b=[1, 1], values={"Code": "002"}),
                             dict(id=7, level="L1", reason="no_location")]
    rows, skipped = await source(host, source="elements", category="OST_Doors", parameters=["Code"], level="L1")
    assert rows == [dict(id=5, type_name="A", level="L1", x=304.8, y=609.6, Code="001"),
                    dict(id=9, type_name="B", level="L1", start_x=0, start_y=0, end_x=304.8, end_y=304.8, Code="002")]
    assert skipped == {"no_location": 1}
    edge = dict(id=1, level="L1", phase=1, room_name="West", room_number="01", wall_id=7,
                point=[1, 0], wall_point=[1, 50/304.8], offset_along_wall=3, length=2, span=[0, 0.5, 1])
    doc.items["room_edges"] = [edge, dict(edge, id=2, room_number="02", room_name="East"),
                               dict(edge, id=3, room_number="03", span=[2, 2.5, 3]),
                               dict(id=4, level="L1", reason="no_boundary")]
    rows, skipped = await source(host, source="room_edges", level="L1")
    assert rows[0] == dict(level="L1", room_number="01", room_name="West", wall_id=7, mid_x=304.8, mid_y=0,
                           wall_x=304.8, wall_y=50, offset_along_wall=914.4,
                           length=609.6, exterior=False, neighbour_number="02", neighbour_name="East")
    assert rows[1]["neighbour_number"] == "01" and rows[2]["exterior"] and rows[2]["neighbour_number"] is None
    assert skipped == {"no_boundary": 1}
    for key, args, document, body in doc.queries:
        assert "Transaction" not in body and "west.dwg" not in body and "parameters[" in body
        assert document == "doc-1"
    assert "west.dwg" in doc.queries[0][1]


def corridor(revit):
    doc = Drawing(revit)
    doc.current[42] = [42, "OST_Walls", "wall", None]
    edge = dict(id=1, level="L1", phase=1, room_name="Office", room_number="01", wall_id=42,
                point=[1500/304.8, 5950/304.8], wall_point=[1500/304.8, 6000/304.8],
                offset_along_wall=4500/304.8, length=2000/304.8, span=[1, 2, 3])
    doc.items["room_edges"] = [edge, dict(edge, id=2, room_name="走廊", room_number="02"),
                               dict(edge, id=3, wall_id=43)]
    return doc


async def test_room_edge_door_example_resolves_host(server, revit):
    doc = corridor(revit)
    async with connect(server(), accepting([])) as client:
        item, = (await call(client, "tools", kind="sources", names=["room_edges"]))["tools"]
        assert {"wall_x", "wall_y", "offset_along_wall"} <= set(item["fields"])
        example = item["example"]
        spec = example["rows_from"]
        assert example["tool"] == "create_door_on_wall" and "neighbour_name" in spec["where"]
        spec["map"]["type_name"] = {"value": "OST_Doors-TypeA"}
        spec["where"]["neighbour_name"] = {"eq": "走廊"}
        preview = await call(client, "call", **example, count_by=["neighbour_name", "type_name"])
        assert preview.get("first") == [dict(x=1500, y=6000, type_name="OST_Doors-TypeA", level_name="L1")], preview
        assert preview["by"] == {"neighbour_name": {"走廊": 1}, "type_name": {"OST_Doors-TypeA": 1}}
        assert preview["skipped"] == {"where": 2} and not doc.writes
        done = await call(client, "call", tool=example["tool"], rows_from=spec, rows_ticket=preview["rows_ticket"])
        assert done.get("ok") == 1 and done["rows_ok"] and done["by"] == preview["by"], done
        assert "Y = 6000" in doc.writes[0] and "curve.ComputeNormalizedParameter(hit.Parameter)" in doc.writes[0]


async def test_regions_interior_points_and_room_preview(server, revit, model):
    doc = Drawing(revit)
    host = server()
    # Both vacant points round to the same millimetre in Y. Sort that pair by X.
    vacant = dict(level="L1", has_room=False, point=[2, 1.001], area=100, side_count=4)
    circuits = doc.items["regions"] = [vacant, dict(vacant, point=[3, 1], side_count=5),
                                       dict(vacant, point=[4, -1], has_room=True, area=30)]
    # Task book 29 K2 added region, the interior point as a lookup key.
    expected = [dict(x=609.6, y=305.1, area_m2=9.29, has_room=False, side_count=4, region="609.6,305.1"),
                dict(x=914.4, y=304.8, area_m2=9.29, has_room=False, side_count=5, region="914.4,304.8")]
    assert await source(host, source="regions", level="L1") == (expected, {})
    occupied = dict(x=1219.2, y=-304.8, area_m2=2.79, has_room=True, side_count=4, region="1219.2,-304.8")
    assert await source(host, source="regions", level="L1", phase="Phase A",
                        without_room=False) == ([occupied, *expected], {})
    assert "Phase A" in doc.queries[-1][1]
    circuits.append(dict(vacant, point=None))
    assert await source(host, source="regions", level="L1", without_room=True) == (expected, {"no_point": 1})
    for _, args, document, body in doc.queries:
        assert document == "doc-1" and "L1" in args and "Phase A" not in body
        assert not any(token in body for token in ("Transaction", "NewRoom", ".Delete(", ".Create."))
    async with connect(host) as client:
        listing = await call(client, "tools", kind="sources", names=["regions"])
        assert "unavailable" not in listing["text"]
        item, = listing["tools"]
        assert item["fields"] == ["x", "y", "area_m2", "has_room", "side_count", "region"]
        assert item["example"]["tool"] == "create_room"
        preview = await call(client, "call", **item["example"])
        assert preview.get("first") == [dict(x=r["x"], y=r["y"], level_name="L1") for r in expected], preview
        assert preview["skipped"] == {"no_point": 1}
    assert not doc.writes and not model.requests


async def test_regions_require_level_and_typed_filters(server, revit):
    doc = Drawing(revit)
    host = server()
    for spec, field in [({}, "level"), (dict(level=" "), "level"), (dict(level="L1", phase=1), "phase"),
                        (dict(level="L1", without_room=1), "without_room")]:
        with pytest.raises(ValueError, match=field):
            await source(host, source="regions", **spec)
    assert not doc.queries and not doc.writes


async def test_preview_cross_and_ticket(server, revit, model):
    doc = Drawing(revit)
    doc.category = "OST_Levels"
    approvals = []
    async with connect(server(), accepting(approvals)) as client:
        args = dict(COLUMN_CODE, rows_from=COLUMNS)
        result = await call(client, "code", preview=True, count_by=["baseLevel"], **args)
        assert result.get("rows") == 72, result
        assert result["by"] == {"baseLevel": {"L1": 24, "L2": 24, "L3": 24}}
        assert result["skipped"] == {"curved_grid": 1}
        assert result["first"][0] == dict(x=0, y=0, baseLevel="L1", top="L2", label="KZ", set={"备注": "1-A"})
        assert len(result["first"]) == len(result["last"]) == 2 and result["last"][-1]["top"] == "L4"
        assert not doc.writes and not approvals and not model.requests
        doc.queries.clear()
        doc.grids.clear()
        revit.change_selection(41)
        done = await call(client, "code", rows_ticket=result["rows_ticket"], **args)
        assert done["state"] == "done" and done["count_ok"], done
        for k in ("first", "last", "rows", "by", "skipped"):
            assert done[k] == result[k]
        assert len(doc.writes) == 1 and "6-D" in doc.writes[0] and not doc.queries


async def test_builtin_columns_and_change_at_dispatch(server, revit):
    from revit_bridge.execution import DOCUMENT_PROBE
    doc = Drawing(revit)
    doc.category = "OST_StructuralColumns"
    mapping = dict(x="x", y="y", level_name="level", top_level_name="next_level",
                   type_name={"value": "OST_StructuralColumns-TypeA"})
    args = dict(tool="create_structural_column", rows_from=dict(COLUMNS, map=mapping))
    async with connect(server(), accepting([])) as client:
        preview = await call(client, "call", **args, preview=True, count_by=["level_name"])
        assert preview.get("rows") == 72 and preview["first"][0]["top_level_name"] == "L2", preview
        done = await call(client, "call", **args, rows_ticket=preview["rows_ticket"])
        assert done.get("count_ok") and done["by"] == preview["by"] and len(doc.writes) == 1, done
        args["rows_from"]["map"]["top_offset"] = {"value": 100}  # new rows, so the write is dispatched
        preview = await call(client, "call", **args, preview=True)
        handle = revit.handler

        def edit_at_probe(req):
            reply = handle(req)
            if req.get("params", {}).get("code") == DOCUMENT_PROBE and len(doc.grids) == 11:
                doc.grids.pop(0)
                revit.outside_edit(deleted=[1])
            return reply

        revit.handler = edit_at_probe
        changed = await call(client, "call", **args, rows_ticket=preview["rows_ticket"])
        assert changed.get("rows_changed") and changed["rows"] == 60 and len(doc.writes) == 1, changed


async def test_bounded_source_chunks_and_legacy_preview(server, revit):
    doc = Drawing(revit)
    doc.category = "OST_Levels"
    args = dict(LEVEL_CODE, rows_from=dict(source="levels", cross={"each": {"offset": list(range(80))}},
                                          map=dict(height="offset")))
    async with connect(server(), accepting([])) as client:
        result = await call(client, "code", **args)
        assert result.get("rows") == 320 and result["count_ok"], result
        assert len(doc.writes) >= 3 and all(s.count("new MakeStoreyRow {") <= 128 for s in doc.writes)
        old = dict(tool="make_storey", rows_from={"each": {"height": [11, 22, 33]}})
        preview = await call(client, "call", preview=True, **old)
        done = await call(client, "call", rows_ticket=preview["rows_ticket"], **old)
        assert done["rows"] == 3 and done["last"] == preview["last"]


async def test_ticket_changed_and_invalid(server, revit):
    doc = Drawing(revit)
    args = dict(tool="create_wall", rows_from=dict(source="levels", map={
        **{k: {"value": v} for k, v in WALL.items()}, "height": {"add": ["elevation", 1000]}}))
    host = server()
    async with connect(host, accepting([])) as client:
        preview = await call(client, "call", **args, preview=True)
        assert preview.get("rows") == 4, preview
        ticket = preview["rows_ticket"]
        bad = dict(args, rows_from=dict(args["rows_from"], names=["L1"]))
        assert (await call(client, "call", **bad, rows_ticket=ticket))["state"] == "error"
        doc.levels.pop()
        revit.outside_edit(modified=[41])
        changed = await call(client, "call", **args, rows_ticket=ticket)
        assert changed["rows_changed"] and changed["rows"] == 3 and not doc.writes
        assert "rows_ticket" not in changed
        another = await call(client, "call", **args, preview=True)
    async with connect(host, accepting([])) as client:
        invalid = await call(client, "call", **args, rows_ticket=another["rows_ticket"])
        assert invalid["state"] == "error" and not doc.writes


async def test_join_filters_and_mapping(server, revit):
    Drawing(revit)
    spec = dict(source="table", text="k,a,b\nA,0,20\nB,0,30\nC,30,40\nD,40,50\nE,5,6",
                join=dict(source=dict(source="table", text="id,tag\nA,ok\nC,c\nC,d\nD,ok\nE,no"), on={"k": "id"}),
                cross={"each": {"lane": [1, 2]}},
                where={"tag": {"eq": "ok"}, "lane": {"gte": 1, "lte": 2}, "k": {"not_in": ["X"]}},
                map={"height": {"mid": ["a", "b"]}, "label": {"lookup": {"key": "k", "table": {"A": "One", "D": "Four"}}}},
                skip=[dict(height=45)], plus=[dict(height=7, label="added")])
    args = dict(LEVEL_CODE, parameters=[*LEVEL_CODE["parameters"], dict(name="label", type="string")])
    async with connect(server()) as client:
        result = await call(client, "code", preview=True, rows_from=spec, **args)
        assert result.get("rows") == 3, result
        assert result["skipped"]["join_none"] == result["skipped"]["join_many"] == 2
        assert result["last"] == [dict(height=10, label="One"), dict(height=7, label="added")]
        filtered = dict(COLUMNS, where=dict(grid_a={"in": ["1", "2", "3"]}, grid_b={"contains": "A"}))
        assert (await call(client, "code", preview=True, rows_from=filtered, **COLUMN_CODE))["rows"] == 9


@pytest.mark.parametrize("op,target", [("contains", "走廊")])
def test_where_null_field(op, target):
    from revit_harness.row_mapping import matches
    assert matches({"name": None}, {"name": {op: target}}) is (op == "not_in")


@pytest.mark.parametrize("op,target", [("not_in", None)])
def test_where_null_still_validates_conditions(op, target):
    from revit_harness.row_mapping import matches
    with pytest.raises(ValueError, match=op):
        matches({"name": None}, {"name": {"eq": "x", op: target}})


async def test_count_by_source_and_tool_after_filters(server, revit):
    doc = Drawing(revit)
    doc.category = "OST_Levels"
    spec = dict(source="levels", cross={"each": {"lane": [1, 2]}},
                join=dict(source=dict(source="table", text="id,zone,height\nL1,A,1\nL2,B,2\nL3,A,3"), on={"level": "id"}),
                where={"lane": {"eq": 1}}, skip=[{"level": "L2"}], map={"height": "elevation"},
                plus=[{"height": 7}])
    args = dict(LEVEL_CODE, rows_from=spec)
    async with connect(server(), accepting([])) as client:
        preview = await call(client, "code", **args, preview=True, count_by=["zone", "height", "lane"])
        assert preview.get("by") == {"zone": {"A": 2, "null": 1}, "height": {"0.0": 1, "6096.0": 1, "7": 1},
                                     "lane": {"1": 2, "null": 1}}, preview
        assert preview["skipped"] == {"join_none": 2, "where": 3, "skip": 1}
        assert preview["first"] == [{"height": 0}, {"height": 6096}]
        doc.queries.clear()
        done = await call(client, "code", **args, rows_ticket=preview["rows_ticket"], count_by=["level", "height"])
        assert done.get("ok") == 3 and not doc.queries, done
        assert done["by"] == {"level": {"L1": 1, "L3": 1, "null": 1}, "height": preview["by"]["height"]}


async def test_count_by_unknown_lists_both_sets(server, revit):
    doc = Drawing(revit)
    spec = dict(source="levels", map={"height": "elevation"})
    async with connect(server(), accepting([])) as client:
        result = await call(client, "code", **LEVEL_CODE, rows_from=spec, count_by=["missing"])
        assert result.get("code") == "invalid_args" and not doc.writes
        assert all(k in result["text"] for k in ("missing", "level", "elevation", "height")), result


async def test_room_neighbour_counts_without_preview(server, revit):
    doc = corridor(revit)
    doc.category = "OST_Levels"
    spec = dict(source="room_edges", where={"neighbour_name": {"contains": "走廊"}},
                map={"height": "length"})
    async with connect(server(), accepting([])) as client:
        done = await call(client, "code", **LEVEL_CODE, rows_from=spec, count_by=["neighbour_name"])
        assert done.get("by") == {"neighbour_name": {"走廊": 1}} and done["skipped"] == {"where": 2}, done
        assert done["ok"] == 1 and done["first"] == [{"height": 2000}]


@pytest.mark.parametrize("delta,term", [({"where": {"unknown": {"eq": 0}}}, "unknown")])
async def test_invalid_mapping_before_write(server, revit, delta, term):
    doc = Drawing(revit)
    spec = dict(source="levels", map={"height": "elevation"})
    async with connect(server(), accepting([])) as client:
        result = await call(client, "code", rows_from={**spec, **delta}, **LEVEL_CODE)
        assert result.get("code") == "invalid_args" and term in result["text"], result
        assert not doc.writes


async def test_no_rows_and_typed_notice(server, revit):
    doc = Drawing(revit)
    async with connect(server(), accepting([])) as client:
        spec = dict(source="levels", names=["absent"], map=dict(height="elevation"))
        result = await call(client, "code", rows_from=spec, **LEVEL_CODE)
        assert result["code"] == "no_rows" and "levels" in result["text"] and "absent" in result["text"]
        for count in (20, 21):
            result = await call(client, "call", tool="create_wall", rows=[WALL] * count)
            assert result["rows"] == count and ("rows_typed" in result) == (count > 20)
        assert result["rows_typed"].startswith("20+ rows were typed.") and "grid_segments" in result["rows_typed"]
        assert len(doc.writes) == 2


async def test_markdown_and_csv_cells(server, revit):
    Drawing(revit)
    spec = dict(source="table", text="| Name | Span | z |\n|:---|---:|---|\n|001|0 到 7200|12.5|\n|002|-3--1|5|",
                map=dict(height="Span_to", label="Name"), set={"Comments": "z"})
    args = dict(LEVEL_CODE, parameters=[*LEVEL_CODE["parameters"], dict(name="label", type="string")])
    async with connect(server()) as client:
        result = await call(client, "code", preview=True, rows_from=spec, **args)
        assert result.get("first") == [dict(height=7200, label="001", set={"Comments": "12.5"}),
                                      dict(height=-1, label="002", set={"Comments": "5"})], result
        csv = dict(source="table", text='Span,z\n0-7200,"a,b"', map=dict(height="Span_from", label="z"))
        assert (await call(client, "code", preview=True, rows_from=csv, **args))["first"] == [dict(height=0, label="a,b")]


@pytest.mark.parametrize("suffix,text", [("json", '[{"h":1000},{"h":"2000"}]')])
async def test_owner_directories_and_frozen_file(server, revit, tmp_path, suffix, text):
    doc = Drawing(revit)
    doc.category = "OST_Levels"
    directory = tmp_path / "data"
    directory.mkdir()
    path = directory / ("levels." + suffix)
    path.write_text(text, encoding="utf-8")
    outside = tmp_path / "levels.csv"
    outside.write_text("h\n7", encoding="utf-8")
    spec = dict(source="table", path=str(path), map=dict(height="h"))
    async with connect(server()) as client:
        denied = await call(client, "code", rows_from=spec, preview=True, **LEVEL_CODE)
        assert "--data-dir" in denied["text"]
    parser = argparse.ArgumentParser()
    cli._driving_options(parser.add_subparsers(dest="command"))
    opts = parser.parse_args(["mcp", "--data-dir", str(tmp_path / "other"), "--data-dir", str(directory)])
    async with connect(server(**vars(opts)), accepting([])) as client:
        # The refusal names the folders. A relative path starts there, never in the server's working folder.
        for location in (outside, directory / ".." / outside.name, "../levels.csv", "missing.csv", "C:levels.csv"):
            for tool, args in (("code", LEVEL_CODE), ("call", dict(tool="create_level"))):
                denied = await call(client, tool, rows_from=dict(spec, path=str(location)), preview=True, **args)
                assert denied["state"] == "error" and str(directory) in denied["text"] and "table.text" in denied["text"], denied
                assert denied["errors"][0]["field"] == "table.path" and len(json.dumps(reply_budgets.error_reply(denied))) <= reply_budgets.ERROR
        named = await call(client, "code", rows_from=dict(spec, path=path.name), preview=True, **LEVEL_CODE)
        assert named["rows"] == 2, named
        (tmp_path / "other").mkdir()
        (tmp_path / "other" / path.name).write_text(text, encoding="utf-8")
        twice = await call(client, "code", rows_from=dict(spec, path=path.name), preview=True, **LEVEL_CODE)
        assert "several data folders" in twice["text"], twice
        result = await call(client, "code", rows_from=spec, preview=True, **LEVEL_CODE)
        assert result["rows"] == 2, result
        path.write_text("", encoding="utf-8")
        done = await call(client, "code", rows_from=spec, rows_ticket=result["rows_ticket"], **LEVEL_CODE)
        assert done.get("rows") == 2 and done["count_ok"] and "Height = 2000" in doc.writes[-1], done


async def test_a_named_reference_beside_map_is_refused_with_its_form(server, revit):
    Drawing(revit)
    spec = dict(source="table", text="h\n1000", map=dict(height="h"), set={"STRUCTURAL_MATERIAL_PARAM": {"material": "C35"}})
    async with connect(server()) as client:
        denied = await call(client, "code", rows_from=spec, preview=True, **LEVEL_CODE)
        assert 'Send {"value": {"material": "C35"}}.' in denied["text"], denied
        spec["set"] = {"STRUCTURAL_MATERIAL_PARAM": {"value": {"material": "C35"}}}
        named = await call(client, "code", rows_from=spec, preview=True, **LEVEL_CODE)
        assert named["first"][0]["set"] == {"STRUCTURAL_MATERIAL_PARAM": {"material": "C35"}}, named


async def test_source_count_and_pending_change(server, revit):
    doc = Drawing(revit)
    args = dict(tool="create_wall", rows_from=dict(source="table", text="h\n3000\n4000", map={
        **{k: {"value": v} for k, v in WALL.items()}, "height": "h"}))
    async with connect(server(), accepting([])) as client:
        doc.fail[1] = "exception"
        result = await call(client, "call", **args, count_by=["level_name"])
        assert result.get("by") == {"level_name": {"L1": 2}} and result["count_ok"], result
        assert result["state"] == "partial" and not result["rows_ok"]
        assert result["rows"] == 2 and result["ok"] == 1
    async with connect(server()) as client:
        preview = await call(client, "call", **args, preview=True)
        card = await call(client, "call", **args, rows_ticket=preview["rows_ticket"])
        revit.outside_edit(modified=[41])
        result = await call(client, "confirm", session_id=card["session_id"], card_id=card["card"]["card_id"],
                            designer_decision="once", designer_reply="Yes")
        assert result["state"] == "error" and len(doc.writes) == 1, result
        assert result["rows_changed"] and result["rows"] == 2 and "preview" in result["next"].lower()


async def test_outline_as_tool_points_and_cross_pairs(server, revit):
    Drawing(revit)
    rows = dict(source="grid_outline", cross={"pairs": dict(fields=["fromZ", "toZ"], along=[0, 1, 3])},
                map=dict(points="points", height={"mid": ["fromZ", "toZ"]}))
    args = dict(LEVEL_CODE, parameters=[*LEVEL_CODE["parameters"], dict(name="points", type="string")])
    async with connect(server()) as client:
        result = await call(client, "code", preview=True, rows_from=rows, **args)
        assert result.get("rows") == 2 and result["first"][1]["height"] == 2, result
        coords = result["first"][0]["points"].split(";")
        assert [[float(n) for n in p.split(",")] for p in coords] == [[0, 0], [30480, 0], [30480, 18288], [0, 18288]]


async def test_empty_and_changed_during_paging(server, revit):
    doc = Drawing(revit)
    args = dict(LEVEL_CODE, rows_from=dict(source="levels", map=dict(height="elevation")))
    async with connect(server(), accepting([])) as client:
        preview = await call(client, "code", preview=True, **args)
        revit.outside_edit(modified=[41])
        levels, doc.levels = doc.levels, []
        result = await call(client, "code", rows_ticket=preview["rows_ticket"], **args)
        assert result["code"] == "no_rows" and result["rows_changed"] and result["rows"] == 0
        doc.levels = levels
        handle = revit.handler

        def change(req):
            reply = handle(req)
            if req.get("params", {}).get("code", "").startswith("// revit-harness: row source"):
                revit.outside_edit(modified=[41])
            return reply

        revit.handler = change
        blocked = await call(client, "code", **args)
        assert blocked["code"] == "rows_changed" and blocked["rows_changed"] and not doc.writes


async def test_recount_precedes_choice_validation(server, revit):
    doc = Drawing(revit)
    data = dict(source="table", text="name\nL4", map={
        **{k: {"value": v} for k, v in WALL.items()}, "level_name": "name"})
    async with connect(server(), accepting([])) as client:
        args = dict(tool="create_wall", rows_from=data)
        preview = await call(client, "call", **args, preview=True)
        assert preview.get("rows") == 1, preview
        doc.levels.pop()
        revit.outside_edit(deleted=[4])
        stale = await call(client, "call", **args, rows_ticket=preview["rows_ticket"])
        assert stale.get("rows_changed") and stale["rows"] == 1 and not doc.writes, stale
        invalid = await call(client, "call", **args, preview=True)
        assert invalid["state"] == "error" and "level_name" in invalid["text"]


async def test_unreadable_pages_and_bad_files(server, revit, tmp_path):
    doc = Drawing(revit)
    root = tmp_path / "files"
    root.mkdir()
    async with connect(server(data_dir=[root])) as client:
        for name, data in (("notes.txt", "a\n1"), ("invalid.json", '[{"a":1,"a":2}]'),
                           ("duplicate.csv", "a,a\n1,2"), ("range.csv", "a,a_from\n1-2,3")):
            path = root / name
            path.write_text(data, encoding="utf-8")
            rows = dict(source="table", path=str(path), map=dict(height="a"))
            result = await call(client, "code", rows_from=rows, **LEVEL_CODE)
            assert result["code"] == "invalid_args" and not doc.writes
        handle = revit.handler

        def invalid_page(req):
            if req.get("params", {}).get("code", "").startswith("// revit-harness: row source"):
                return revit.code_result(req["id"], dict(items=[{}], next=None, skipped={}))
            return handle(req)

        revit.handler = invalid_page
        rows = dict(source="levels", names=["L1"], map=dict(height="elevation"))
        result = await call(client, "code", rows_from=rows, **LEVEL_CODE)
        assert result["code"] == "source_read_failed" and not doc.writes


async def test_filtered_mapping_syntax_and_int_cells(server, revit):
    Drawing(revit)
    async with connect(server()) as client:
        data = dict(source="table", text="h\n1000.0", map=dict(height="h"))
        args = dict(LEVEL_CODE, parameters=[dict(name="height", type="int")])
        result = await call(client, "code", rows_from=data, preview=True, **args)
        assert result.get("first") == [{"height": 1000}] and type(result["first"][0]["height"]) is int, result
        for bad in ({"eval": "h"}, {"mid": ["h"]}, {"lookup": {"key": "h", "table": []}}):
            spec = dict(data, map=dict(height=bad), where={"h": {"eq": "not present"}})
            result = await call(client, "code", rows_from=spec, preview=True, **args)
            assert result["code"] == "invalid_args" and "height" in result["text"], result


async def test_level_filter_and_ambiguous_wall(server, revit):
    doc = Drawing(revit)
    base = dict(id=1, level="L1", phase=1, room_name="West", room_number="01", wall_id=7,
                point=[1, 0], wall_point=[1, 0], offset_along_wall=1, length=2, span=[0, 0.5, 1])
    doc.items["room_edges"] = [base, dict(base, id=2, room_number="02", span=[0, 0.1, 0.2]),
                               dict(base, id=3, room_number="03", span=[0.2, 0.6, 1]),
                               dict(base, id=4, room_number="04", level="L2")]
    rows, skipped = await source(server(), source="room_edges", level="L1")
    assert skipped == {"ambiguous_neighbour": 1}
    assert [r["room_number"] for r in rows] == ["02", "03"]
    assert [r["neighbour_number"] for r in rows] == ["01", "01"]


async def test_table_denied_without_watch_and_unreadable_import(server, revit, tmp_path):
    async with connect(server()) as client:
        spec = dict(source="table", path=str(tmp_path / "private.csv"), map={"height": "x"})
        denied = await call(client, "code", rows_from=spec, preview=True, **LEVEL_CODE)
        assert "--data-dir" in denied["text"]
        doc = Drawing(revit)
        doc.items["lines"] = [dict(id=71, reason="unreadable_geometry")]
        spec = dict(source="lines", kind="cad", import_name="missing.dwg", level="L1", layer="Wall", map={"height": "length"})
        refused = await call(client, "code", rows_from=spec, preview=True, **LEVEL_CODE)
        assert refused["code"] == "no_rows" and refused["skipped"] == {"unreadable_geometry": 1}


async def test_source_reference_validation_and_typed_ticket(server, revit):
    doc = Drawing(revit)
    async with connect(server(), accepting([])) as client:
        for spec, field in [
            (dict(source="levels", map={"height": "missing"}, where={"level": {"eq": "absent"}}), "missing"),
            (dict(source="levels", map={"height": {"add": ["level", 1]}}), "level"),
            (dict(source="levels", map={"height": "elevation"}, where={"level": {"like": "L"}}), "like"),
            (dict(source="levels", map={"height": "elevation"}, cross={"source": "levels"}), "elevation"),
            (dict(source="levels", map={"height": "elevation"}, set={"Comments": {"concat": ["missing", "-"]}}), "missing"),
        ]:
            result = await call(client, "code", **LEVEL_CODE, rows_from=spec)
            assert result["code"] == "invalid_args" and field in result["text"], result
        args = dict(tool="create_wall", rows=[WALL] * 21)
        preview = await call(client, "call", preview=True, **args)
        assert preview["rows_typed"] and not doc.writes
        done = await call(client, "call", rows_ticket=preview["rows_ticket"], **args)
        assert done["rows"] == 21 and done["rows_typed"] == preview["rows_typed"]


def test_fixed_source_bodies_against_standins(tmp_path):
    from revit_bridge.revit import sandbox
    from revit_harness import source_reads
    from revit_harness.read_client import callback
    from tests.test_helpers import compile_standins
    code = Path(__file__).with_name("row_standins.cs").read_text(encoding="utf-8")
    for name, body in source_reads.BODIES.items():
        guarded = callback(body, expected="doc", guard_parameter=True)
        assert sandbox.review(guarded)[0] and "Transaction" not in body
        code = code.replace("/*" + name + "*/", guarded)
    compile_standins(tmp_path, code)


async def test_source_discovery_and_drawing_rule(server, model):
    async with connect(server()) as client:
        instructions = (await client.initialize()).instructions
        assert ADVICE in instructions and len(instructions) < 2500
        guide, = (await call(client, "tools", names=["planning"]))["tools"]
        assert GUIDE in " ".join(guide["rules"])
        sources = (await call(client, "tools", kind="sources"))["tools"]
        assert {s["name"] for s in sources} == {"grid_intersections", "grid_segments", "grid_outline", "levels",
                                               "lines", "cad_blocks", "regions", "room_edges", "elements", "table"}
        for s in sources:
            assert s["arguments"] and s["fields"]
            item, = (await call(client, "tools", kind="sources", names=[s["name"]]))["tools"]
            example = item["example"]["rows_from"]
            assert example["source"] == s["name"] and example["map"]
        assert (await call(client, "tools", names=["cad_blocks"]))["tools"][0]["kind"] == "source"
        assert not model.requests
    text = (Path(__file__).parents[1] / "CLAUDE.md").read_text(encoding="utf-8")
    assert "recogniser" in text and "primitives" in text and "--data-dir" in text
    assert "compiles each" in text and "PlanCircuit" in text
    async with connect(server(no_chat_approval=True)) as client:
        assert ADVICE not in (await client.initialize()).instructions
        assert (await call(client, "tools", kind="sources"))["state"] == "error"


async def test_ticket_binds_product_order_and_rejects_large_group_request(server, revit):
    doc = Drawing(revit)
    spec = dict(each=dict(start_x=[0, 1], start_y=[0, 2]), **{"with": {k: v for k, v in WALL.items()
                                                                      if k not in ("start_x", "start_y")}})
    async with connect(server(), accepting([])) as client:
        result = await call(client, "call", tool="create_wall", rows_from=spec, preview=True)
        assert result.get("rows") == 4, result
        reverse = dict(spec, each=dict(reversed(list(spec["each"].items()))))
        denied = await call(client, "call", tool="create_wall", rows_from=reverse, rows_ticket=result["rows_ticket"])
        assert denied.get("state") == "error" and "rows_ticket" in denied["text"] and not doc.writes, denied
        many = await call(client, "call", tool="create_wall", rows_from=spec, preview=True, count_by=list(WALL)[:4])
        assert many["state"] == "error" and "count_by" in many["text"]


async def test_entry_template_resamples_after_preconditions(server, revit, individual_entries):
    from tests.test_document_changes import FLOOR, floors
    revit.document_changes = True
    floors(revit)
    mapping = {key: {"value": value} for key, value in FLOOR.items()}
    args = dict(tool="create_floor", rows_from=dict(source="table", text="w\n3000", map=dict(mapping, width="w")))
    async with connect(server()) as client:
        preview = await call(client, "call", preview=True, **args)
        card = await call(client, "call", rows_ticket=preview["rows_ticket"], **args)
        assert card["first"] == preview["first"] and card["rows"] == 1
        handle = revit.handler
        edits, writes = [], []

        def edit_at_preconditions(request):
            code = request.get("params", {}).get("code", "")
            if "CategoryNames" in code and not edits:
                edits.append(True)
                revit.outside_edit(modified=[43])
            if "Floor.Create(" in code:
                writes.append(code)
            return handle(request)

        revit.handler = edit_at_preconditions
        result = await call(client, "confirm", session_id=card["session_id"], card_id=card["card"]["card_id"],
                            designer_decision="once", designer_reply="Yes")
        assert edits and not writes and result.get("rows_changed") and result["rows"] == 1, result


async def test_adjacent_intersections_precede_rounding(server, revit):
    doc = Drawing(revit)
    # The last two intersections share a rounded x. Sorting the rounded pairs would reverse that span.
    doc.grids = [dict(name="1", a=[0, 3], b=[0.0003, 0])]
    doc.grids += [dict(name=str(i + 2), a=[-1, i], b=[1, i]) for i in range(4)]
    rows, skipped = await source(server(), source="grid_segments")
    assert not skipped and len(rows) == 3
    assert [r["length"] for r in rows] == [304.8] * 3
    assert [r["start_y"] for r in rows] == [914.4, 609.6, 304.8]


async def test_nested_files_require_owner_roots_before_reads(server, revit):
    async with connect(server()) as client:
        file = dict(source="table", path="private.csv")
        for extra in (dict(cross=file), dict(join=dict(source=file, on={"level": "name"}))):
            spec = dict(source="levels", map=dict(height="elevation"), **extra)
            result = await call(client, "code", rows_from=spec, preview=True, **LEVEL_CODE)
            assert "--data-dir" in result["text"], result


async def test_guard_rejects_switch_between_sources(server, revit):
    doc = Drawing(revit)
    doc.grids = doc.grids[:1] + doc.grids[6:7]
    handle = revit.handler

    def switch(request):
        reply = handle(request)
        if request.get("params", {}).get("code", "").startswith("// revit-harness: row source"):
            revit.switch_document()
        return reply

    revit.handler = switch
    async with connect(server(), accepting([])) as client:
        result = await call(client, "code", rows_from=COLUMNS, **COLUMN_CODE)
        assert result["code"] == "rows_changed" and result.get("rows_changed"), result
        assert len(doc.queries) == 1 and not doc.writes
