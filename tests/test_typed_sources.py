"""Large tables through both MCP entry points, using only the fake drawing."""
import asyncio
from collections import Counter

import pytest

from revit_harness import row_mapping, source_reads
from revit_harness.document_changes import document_state
from tests.fake_revit import WALL
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, monitored, reply
from tests.test_row_sources import COLUMN_CODE, Drawing
from tests.test_write_code import call, compiling

pytestmark = pytest.mark.anyio
COLUMNS = [dict(x=i*6096, y=j*6096, baseLevel=f"L{k}", top=f"L{k+1}", label="KZ")
           for i in range(6) for j in range(4) for k in range(1, 4)]
REASON = "These positions were specified by the designer."


async def expand(host, result):
    assert result.get("code") == "use_source" and result["status"] == 422, result
    async with host.h.bound():
        ports = host.h.ports
        stamp = await document_state(await ports.revit.client(), ports.writes)
        rows, _ = await row_mapping.generate(result["rows_from"], stamp, ())
    assert result["rows"] == len(rows)
    return rows


@pytest.mark.parametrize("n", [72, 66])
async def test_columns_replaced_by_grid_and_level_pairs(server, revit, model, n):
    doc = Drawing(revit)
    host = server()
    async with connect(host, accepting([])) as client:
        rows = COLUMNS[:n]
        result = await call(client, "code", **COLUMN_CODE, rows=rows)
        assert await expand(host, result) == rows
        source = result["rows_from"]
        assert source["source"] == "grid_intersections" and source["cross"]["pairs"]
        assert source["map"]["label"] == {"value": "KZ"} and not source.get("plus")
        assert n == 72 or source.get("skip") or source.get("where")
        assert not doc.writes and not model.requests
        reads = list(doc.queries)
        done = await call(client, "code", **COLUMN_CODE, rows_from=source)
        assert done["ok"] == n and done["state"] == "done"
        assert reads == doc.queries


async def test_typed_segments_cache_and_exception_rows(server, revit):
    doc = Drawing(revit)
    host = server()
    rows = [dict(WALL, start_x=i*6096, end_x=i*6096, start_y=j*6096, end_y=(j+1)*6096)
            for i in range(6) for j in range(3)]
    rows += [dict(WALL, start_y=0, end_y=0, start_x=i*6096, end_x=(i+1)*6096) for i in range(4)]
    typed = [dict(rows[0], start_x=1), *rows[1:], rows[2], dict(rows[-1], end_y=1.01)]
    async with connect(host, accepting([])) as client:
        for _ in range(2):
            result = await call(client, "call", tool="create_wall", rows=typed)
            assert result.get("code") == "use_source", result
            assert result["rows_from"]["source"] == "grid_segments"
            assert result["rows_from"]["plus"] == typed[-2:]
        assert Counter(q[0] for q in doc.queries)["grids"] == 2  # two pages, once
        revit.outside_edit(modified=[41])
        again = await call(client, "call", tool="create_wall", rows=typed)
        assert Counter(q[0] for q in doc.queries)["grids"] == 4
        assert await expand(host, again) == rows + typed[-2:]
        assert not doc.writes
        below = await call(client, "call", tool="create_wall", rows=typed + [rows[0]])
        assert below["ok"] == 25 and below["rows_typed"]


async def test_free_types_and_reason(monitored, model, revit):
    doc = Drawing(revit)
    doc.category = "OST_Walls"
    host = monitored()
    model.turns.extend([reply(**APPROVE), reply(**APPROVE)])
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        args = dict(task="Create types", name="duplicate_type", parameters=[dict(name="label", type="string")],
                    code="return new FilteredElementCollector(document).OfClass(typeof(WallType)).Cast<WallType>().First().Duplicate(label);")
        # Free data has no spatial fields and needs no source read.
        free = await call(client, "code", **args, rows=[dict(label=f"W{i}") for i in range(25)])
        assert free.get("ok") == 25 and free["rows_typed"] and not doc.queries, free
        denied = await call(client, "code", **COLUMN_CODE, rows=COLUMNS, typed_rows_reason="  too short  ")
        assert denied["state"] == "error" and len(doc.writes) == 1
        done = await call(client, "code", **COLUMN_CODE, rows=COLUMNS, typed_rows_reason=REASON)
        assert done.get("ok") == 72 and len(doc.writes) == 2, done
        report = (await call(client, "status", report="full"))["unattended_report"]
        assert report["runs"][-1]["typed_rows_reason"] == REASON


async def test_reason_on_personal_approval(server, revit):
    from tests.test_write_batch import card_ids
    Drawing(revit)
    async with connect(server()) as client:
        card = await call(client, "code", **COLUMN_CODE, rows=COLUMNS, typed_rows_reason=REASON)
        done = await call(client, "confirm", **card_ids(card), designer_decision="once", designer_reply="Once")
        assert done["ok"] == 72
        report = await call(client, "status", report="full")
        assert report["chat_approved"][-1]["typed_rows_reason"] == REASON


@pytest.mark.parametrize("slow", [False, True])
async def test_source_failure_or_timeout_runs_typed_rows(server, revit, monkeypatch, slow):
    doc = Drawing(revit)
    started = []
    async def read(*args):
        started.append(True)
        if slow:
            await asyncio.sleep(2)
        raise OSError("offline")

    monkeypatch.setattr(source_reads, "primitives", read)
    async with connect(server(), accepting([])) as client:
        async with asyncio.timeout(1.8):
            result = await call(client, "code", **COLUMN_CODE, rows=COLUMNS)
        assert started and result.get("ok") == 72 and result["rows_typed"] and doc.writes


@pytest.mark.parametrize("kind", ["regions", "room_edges", "lines"])
async def test_non_grid_sources_and_mm_names(server, revit, kind):
    doc = Drawing(revit)
    host = server()
    common = dict(level="L1", has_room=False, area=1, side_count=4, phase=1, span=[0, 1], length=1,
                  room_name="Office", room_number="1", layer="A")
    doc.items[kind] = [dict(common, id=i, wall_id=i, point=[i, 1], wall_point=[i, 1.1], offset_along_wall=i,
                            a=[i, 1], b=[i, 2]) for i in range(1, 22)]
    rows = [dict(xMm=round(i*304.8, 1), yMm=304.8, levelName="L1") for i in range(1, 22)]
    if kind == "lines":
        rows = [dict(levelName="L1", x1Mm=r["xMm"], y1Mm=r["yMm"], x2Mm=r["xMm"], y2Mm=609.6) for r in rows]
    args = dict(COLUMN_CODE, parameters=[dict(name=k, type="string" if k == "levelName" else "double") for k in rows[0]],
                code="return Level.Create(document, 0);")
    async with connect(host, accepting([])) as client:
        result = await call(client, "code", **args, rows=rows)
        assert await expand(host, result) == rows
        assert result["rows_from"]["source"] == kind and not doc.writes


async def test_level_elevations_and_overlapping_tolerance(server, revit):
    doc = Drawing(revit)
    host = server()
    doc.levels = [dict(name=f"L{i}", z=i / 304.8) for i in range(21)]
    # The first fits 0 or 1, the second fits only 0. Use an augmenting path.
    rows = [dict(elevationMm=h) for h in [0, -1, *range(2, 21)]]
    args = dict(name="copy_level", task="Levels", parameters=[dict(name="elevationMm", type="double")],
                code="return Level.Create(document, elevationMm / 304.8);")
    async with connect(host, accepting([])) as client:
        result = await call(client, "code", **args, rows=rows)
        assert await expand(host, result) == [dict(elevationMm=i) for i in range(21)]
        assert result["rows_from"] == dict(source="levels", map=dict(elevationMm="elevation"))


async def test_grid_payload_exceptions_and_sparse_selection(server, revit):
    Drawing(revit)
    host = server()
    rows = [dict(r, set={"Mark": "A", "Target": r["top"]}) for r in COLUMNS[:30]]
    rows[7]["set"]["Mark"] = "B"
    async with connect(host, accepting([])) as client:
        result = await call(client, "code", **COLUMN_CODE, rows=rows)
        assert await expand(host, result) == rows[:7] + rows[8:] + [rows[7]]
        assert result["rows_from"]["plus"] == [rows[7]]
        assert "where" in result["rows_from"]


async def test_unmatched_segments_read_each_line_kind_together(server, revit):
    doc = Drawing(revit)
    async with connect(server(), accepting([])) as client:
        result = await call(client, "call", tool="create_wall", rows=[WALL]*21)
        assert result["ok"] == 21 and result["rows_typed"]
        assert [k for k, *_ in doc.queries].count("lines") == 1


async def test_integer_replay(server, revit):
    doc = Drawing(revit)
    host = server()
    async with connect(host, accepting([])) as client:
        fields = [dict(p, type="int") if p["name"] in ("x", "y") else p for p in COLUMN_CODE["parameters"]]
        args = dict(COLUMN_CODE, parameters=fields)
        source = await call(client, "code", rows=COLUMNS, **args)
        done = await call(client, "code", rows_from=source["rows_from"], **args)
        assert done.get("ok") == 72, done


@pytest.mark.parametrize("shift", [0.3, 1.0])
async def test_fractional_source_for_integer_parameters(server, revit, shift):
    doc = Drawing(revit)
    for grid in doc.grids[:6]:
        for end in ("a", "b"):
            grid[end][0] += shift / 304.8
    fields = [dict(p, type="int") if p["name"] in ("x", "y") else p for p in COLUMN_CODE["parameters"]]
    args = dict(COLUMN_CODE, parameters=fields)
    async with connect(server(), accepting([])) as client:
        source = await call(client, "code", rows=COLUMNS, **args)
        assert source.get("code") == "use_source", source
        done = await call(client, "code", rows_from=source["rows_from"], **args)
        assert done.get("ok") == 72, done


async def test_matched_typed_preview(server, revit):
    doc = Drawing(revit)
    rows = [dict(WALL, start_x=0, end_x=6096, start_y=0, end_y=0)]*21
    async with connect(server(), accepting([])) as client:
        assert (await call(client, "code", **COLUMN_CODE, rows=COLUMNS[:1]))["ok"] == 1
        result = await call(client, "call", tool=COLUMN_CODE["name"], rows=COLUMNS, preview=True)
        assert result.get("code") == "use_source" and len(doc.writes) == 1
        assert "rows_typed" in await call(client, "call", tool="create_wall", rows=rows, preview=True)


async def test_return_to_unchanged_drawing_reuses_sources(server, revit):
    doc = Drawing(revit)
    async with connect(server(), accepting([])) as client:
        for name in ("doc-1", "doc-2", "doc-1"):
            revit.document_id = name
            result = await call(client, "code", **COLUMN_CODE, rows=COLUMNS)
            assert result["code"] == "use_source"
        assert Counter(d for key, _, d, _ in doc.queries if key == "grids") == {"doc-1": 2, "doc-2": 2}


async def test_distinct_payloads_with_no_shared_default(server, revit, monkeypatch):
    from revit_harness import typed_sources
    # This proposal is longer than 60% of the typed rows, so task book 29 runs them typed. Lift that
    # rule here to keep checking how residual values are chosen.
    monkeypatch.setattr(typed_sources, "SHORTER", 10)
    Drawing(revit)
    host = server()
    # The most frequent values of different fields need not occur together.
    rows = [dict(r, label=str(i) if i % 2 else "A", set={"Mark": "B" if i % 2 else str(i)})
            for i, r in enumerate(COLUMNS)]
    async with connect(host, accepting([])) as client:
        result = await call(client, "code", **COLUMN_CODE, rows=rows)
        projected = await expand(host, result)
        assert len(projected) == len(rows) and all(r in projected for r in rows)
        assert len(result["rows_from"].get("plus", [])) < len(rows)
