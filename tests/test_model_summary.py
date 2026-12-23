"""The closing summary: one fixed paged read, its cache, its cut and the probes it answers."""
import json
from pathlib import Path

import pytest

from revit_harness import model_summary
from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_built import Project, WALLS
from tests.test_element_rows import GRIDS, LEVEL, ROWS
from tests.test_grants_and_review import accepting
from tests.test_helpers import compile_standins
from tests.test_mcp_server import anyio_backend, connect, server, status_entries
from tests.test_monitor import monitored
from tests.test_probe import dry_runs
from tests.test_write_code import call, compiling


PRELUDE = """using System;
using System.IO;
using System.Linq;
using System.Collections.Generic;
using System.Text.Json;
"""


def merged(pages):
    summary = model_summary.Pages()
    for i, data in enumerate(pages):
        summary.add(model_summary._page(data, i == 0), i == 0)
    return summary.summary(True)


def test_summary_program_reads_a_model_in_pages(tmp_path):
    """Mutations: count annotation or view-specific elements, drop a part, lose a page, or read a type as an instance.
    Count a view, a line, an unlocated zone or a category without level or type; count an opening by its own level."""
    standins = (Path(__file__).parent / "summary_standins.cs").read_text(encoding="utf-8")
    compile_standins(tmp_path, PRELUDE + standins.replace("// BODY", model_summary.CODE))
    pages = json.loads((tmp_path / "pages.json").read_text(encoding="utf-8"))
    assert len(pages) >= 2 and all(p["levels"] is None for p in pages[1:])
    summary = merged(pages)
    assert summary["levels"] == [dict(name="L1", elevation_mm=0.0), dict(name="L2", elevation_mm=3500.0)]
    assert summary["grids"] == ["A", "B"] and summary["grid_count"] == 2
    categories = {row["category"]: row for row in summary["categories"]}
    assert set(categories) == {"OST_Walls", "OST_Floors", "OST_Rooms", "OST_StructuralColumns", "OST_Doors",
                               "OST_SWallRectOpening", "OST_Areas"}
    assert categories["OST_Walls"] == dict(category="OST_Walls", count=3, by_level={"L1": 2, "L2": 1},
                                           by_type={"Generic 200": 3})
    assert categories["OST_StructuralColumns"]["by_level"] == {"L2": 1}
    assert categories["OST_SWallRectOpening"]["by_level"] == {"L1": 1, "L2": 1}
    assert categories["OST_Areas"]["by_level"] == {"L2": 1}
    assert summary["rooms"] == [dict(number="101", name="Office", level="L1", area_m2=12.5, finish={"floor": "Tile"})]
    assert summary["rooms_by_level"] == {"L1": 1}
    assert summary["walls"] == [dict(level="L1", type="Generic 200", length_mm=8000),
                                dict(level="L2", type="Generic 200", length_mm=4000)]
    assert summary["floors"] == [dict(level="L1", type="Slab 150", area_m2=20.0)]
    assert summary["openings"] == {"L1": 1, "L2": 1}
    assert summary["structure"] == [dict(category="OST_StructuralColumns", level="L2", type="Concrete Column: 300x300",
                                         material="Concrete C30", count=1)]
    assert summary["doors_windows"] == [dict(category="OST_Doors", level="L1", type="Single Door: 900x2100", count=2)]
    assert summary["sills"] == [dict(category="OST_Doors", type="Single Door: 900x2100", sill_mm=[0.0])]
    assert summary["materials_created"] == ["Concrete C30"]
    assert summary["types_created"] == [dict(category="Walls", name="Generic 200")]
    assert summary["warnings"] == dict(count=1, first=["Wall overlaps another wall."])
    assert summary["skipped"] == {"categories": 1} and "reasons" not in summary


# -- the summary in status and state, its cache and the reads it answers ----------------------------

SQ_FT = 1 / 0.09290304
MATERIAL = dict(task="Add a material", description="Creates one material.",
                code='// LabelMarker\nreturn Material.Create(document, "Concrete C30").Value;')


def room(i, level="L1"):
    return dict(number=f"{i:03}", name=f"Room {i}", level=level, area=10 * SQ_FT, finish={"floor": "Tile"})


def page(next=None, rooms=(), first=True):
    """One page as the summary program returns it."""
    fixed = dict(levels=[dict(name="L1", elevation_mm=0.0), dict(name="L2", elevation_mm=3500.0)],
                 grids=["A", "B", "C"], warnings=dict(count=1, first=["Wall overlaps another wall."]),
                 created=dict(materials=["Concrete C30"], types=[dict(category="Walls", name="Generic 200")]))
    return dict(dict.fromkeys(fixed) if not first else fixed,
                by_level={"OST_Walls\nL1": 3, "OST_Rooms\nL1": len(rooms)} if first else {"OST_Rooms\nL1": len(rooms)},
                by_type={"OST_Walls\nGeneric 200": 3, "OST_Rooms\n": len(rooms)} if first else {"OST_Rooms\n": len(rooms)},
                rooms=list(rooms), walls={"L1\nGeneric 200": 15000 / 304.8} if first else {}, floors={},
                openings={}, structure={}, doors_windows={}, sills={}, reasons={}, skipped={}, next=next)


class Summarized(Project):
    def __init__(self, revit, pages):
        super().__init__(revit)
        self.pages = pages
        self.summaries = []

    def handle(self, request):
        code = request.get("params", {}).get("code", "")
        if request["method"] == "send_code_to_revit" and code.startswith("// revit-harness: model summary"):
            parameters = request["params"]["parameters"]
            self.summaries.append(parameters)
            return self.revit.code_result(request["id"], self.pages[parameters[0]])
        return super().handle(request)


@pytest.mark.anyio
async def test_summary_after_two_tables_is_cached_by_change_number(server, revit):
    """Mutations: read before the first write, reread without a change, keep a stale summary, or drop created ids."""
    doc = Summarized(revit, {0: page(rooms=[room(1)])})
    async with connect(server(), accepting([])) as client:
        assert "summary" not in await call(client, "status") and not doc.summaries
        assert (await call(client, "call", tool="create_wall", rows=ROWS[:3]))["state"] == "done"
        assert (await call(client, "call", tool="create_grid", rows=GRIDS))["state"] == "done"
        doc.edit(added=[[77, "OST_Materials", "Concrete C30", None]])
        material = await call(client, "code", **MATERIAL)
        assert material.get("state") in ("done", "check"), material
        doc.edit()
        brief = await call(client, "status")
        summary = brief["summary"]
        assert summary["levels"][1] == dict(name="L2", elevation_mm=3500.0) and summary["grid_count"] == 3
        assert summary["walls"] == [dict(level="L1", type="Generic 200", length_mm=15000)]
        assert summary["rooms"] == [dict(number="001", name="Room 1", level="L1", area_m2=10.0, finish={"floor": "Tile"})]
        assert summary["categories"][1] == dict(category="OST_Walls", count=3, by_level={"L1": 3},
                                                by_type={"Generic 200": 3})
        assert summary["materials_created"] == ["Concrete C30"] and summary["warnings"]["count"] == 1
        assert brief["built"]["rows"] and "rooms_more" not in summary
        # Tables are left out of the created ids. The run-once write's journal addition is passed as data.
        assert doc.summaries == [[0, 77, "doc-1"]]
        assert (await call(client, "status", report="full"))["summary"] == summary
        assert (await call(client, "state"))["summary"] == summary
        assert len(doc.summaries) == 1
        revit.outside_edit(modified=[41])
        doc.pages[0] = page(rooms=[room(1), room(2)])
        again = await call(client, "status")
        assert len(doc.summaries) == 2 and len(again["summary"]["rooms"]) == 2
        assert (await call(client, "status"))["summary"] == again["summary"] and len(doc.summaries) == 2
        # A later write makes the remembered summary stale for harness_state until status reads it again.
        assert (await call(client, "call", tool="create_wall", rows=ROWS[3:4]))["state"] == "done"
        assert "summary" not in await call(client, "state")


@pytest.mark.anyio
async def test_summary_cut_and_section_paging(server, revit):
    """Mutations: send more than 60 room rows, lose the count of cut rows, or page from the cut copy."""
    rooms = [room(i, "L1" if i < 50 else "L2") for i in range(75)]
    doc = Summarized(revit, {0: page(next=40, rooms=rooms[:40]), 40: page(rooms=rooms[40:], first=False)})
    async with connect(server(), accepting([])) as client:
        assert (await call(client, "call", tool="create_wall", rows=ROWS[:3]))["state"] == "done"
        for report in ("brief", "full"):
            summary = (await call(client, "status", report=report))["summary"]
            assert len(summary["rooms"]) == 60 and summary["rooms_more"] == 15
            assert summary["rooms_by_level"] == {"L1": 50, "L2": 25} and summary["sections"] == ["summary_rooms"]
            assert len(model_summary.wire(summary)) <= model_summary.CHARS
            assert summary["categories"][0]["count"] == 75
        assert [r[0] for r in doc.summaries] == [0, 40]
        entries = await status_entries(client, "summary_rooms", limit=20)
        assert [r["number"] for r in entries] == [f"{i:03}" for i in range(75)]
        tail = await call(client, "status", section="summary_rooms", offset=60, limit=100)
        assert (tail["total"], len(tail["entries"]), tail["next_offset"]) == (75, 15, None)
        assert len(doc.summaries) == 2


def test_cut_keeps_whole_rows_and_counts():
    """Mutations: cut inside a row, lose a count on a second cut, or exceed the budget."""
    big = dict(rooms=[dict(number=str(i), name="x" * 40, level="L1", area_m2=1.0, finish={}) for i in range(500)],
               walls=[dict(level=f"L{i}", type="Basic " + "w" * 30, length_mm=i) for i in range(300)],
               grids=[f"G{i}" for i in range(400)], levels=[], warnings=dict(count=3, first=["a"] * 3),
               categories=[dict(category="OST_Walls", count=15, by_level={"L1": 15}, by_type={f"T{i}": 1 for i in range(15)})])
    once = model_summary.cut(big)
    assert len(model_summary.wire(once)) <= model_summary.CHARS
    walls, = once["categories"]
    assert walls["by_type"] == {f"T{i}": 1 for i in range(10)} and walls["by_type_more"] == 5
    assert "summary_categories" in once["sections"] and big["categories"][0]["by_type"]["T14"] == 1
    for key in ("rooms", "walls", "grids"):
        assert len(once[key]) + once[key + "_more"] == len(big[key])
        assert once[key] == big[key][:len(once[key])]
    twice = model_summary.cut(once, 3000)
    assert len(model_summary.wire(twice)) <= 3000
    for key in ("rooms", "walls", "grids"):
        assert len(twice[key]) + twice[key + "_more"] == len(big[key])
    assert set(twice["sections"]) == {"summary_rooms", "summary_walls", "summary_grids", "summary_categories"}


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["built", "summary", "batch"])
async def test_unattended_probes_and_reads_run_even_when_the_report_covers_them(monitored, revit, kind):
    doc = Summarized(revit, {0: page()})
    async with connect(monitored()) as client:
        await unattended(client)
        card = await call(client, "call", tool="create_wall", rows=ROWS[:2])
        assert (await call(client, "confirm", **unattended_card(card), **AUTO))["ok"] == 2
        if kind != "built":
            status = await call(client, "status")
            assert status["summary"] and status["built"]["rows"]
        if kind == "batch":
            result = await call(client, "call", calls=[dict(tool="query_levels", params={})] * 2)
            assert len(result.get("results", [])) == 2, result
        else:
            result = await call(client, "code", probe=True, task="Count walls", code=f"return {WALLS}.GetElementCount();")
            assert result.get("rolled_back") and len(dry_runs(revit)) == 1, result
        assert "notice" not in result
        assert len(doc.summaries) == len(doc.checks) == int(kind != "built")


@pytest.mark.anyio
async def test_reads_after_the_last_write_are_answered_by_the_summary(server, revit):
    """Mutations: run a read-only probe or read batch, answer a writing probe, or ignore read_anyway or a new write."""
    doc = Summarized(revit, {0: page(rooms=[room(1)])})
    probe = dict(probe=True, task="Read")
    listing = (f"var sb = new System.Text.StringBuilder(); foreach (var w in {WALLS}) "
               '{ var p = w.LookupParameter("Mark"); sb.AppendLine(w.Name + ": " + p?.AsString()); } return sb.ToString();')
    reads = [dict(tool="query_levels", params={})] * 2
    async with connect(server(), accepting([])) as client:
        first = await call(client, "code", code=listing, **probe)
        assert first["rolled_back"], first  # Before any write it runs.
        assert (await call(client, "call", tool="create_wall", rows=ROWS[:3]))["state"] == "done"
        assert (await call(client, "code", code=listing, **probe))["rolled_back"]  # No summary was read yet.
        summary = (await call(client, "status"))["summary"]
        before, requests = len(dry_runs(revit)), len(revit.requests)
        for args in (dict(code=listing, **probe), dict(code=f"return {WALLS}.GetElementCount();", **probe),
                     dict(calls=reads)):
            answer = await call(client, "code" if "code" in args else "call", **args)
            assert answer["notice"] == "in_summary" and answer["summary"] == summary, answer
            assert answer["state"] == "answered" and "read_anyway" in answer["text"]
        assert len(dry_runs(revit)) == before and doc.summaries == [[0, "doc-1"]]
        assert all(r["method"] == "get_document_state" for r in revit.requests[requests:])
        writing = f'foreach (var w in {WALLS}) w.LookupParameter("Mark").Set("A"); return 1;'
        assert (await call(client, "code", code=writing, **probe))["rolled_back"]
        assert (await call(client, "code", code=listing, read_anyway=True, **probe))["rolled_back"]
        assert len(dry_runs(revit)) == before + 2
        batch = await call(client, "call", calls=reads, read_anyway=True)
        assert "notice" not in batch and len(batch["results"]) == 2, batch
        # An outside edit moves the change number: the summary no longer answers.
        revit.outside_edit(modified=[41])
        assert (await call(client, "code", code=listing, **probe))["rolled_back"]
        assert len(dry_runs(revit)) == before + 3
        # The levels ran no check beyond IsCreated, so a read of them runs. Memory still answers for the walls.
        doc.category = "OST_Levels"
        made = await call(client, "code", **LEVEL)
        assert made["ok"] == 1 and (await call(client, "status"))["summary"]
        assert (await call(client, "code", code=listing, **probe))["notice"] == "in_summary"
        levels = "return new FilteredElementCollector(document).OfClass(typeof(Level)).Select(l => l.Name).ToList();"
        by_id = f"return document.GetElement(new ElementId({made['ids'][0]}L)).Name;"
        for code in (levels, by_id):
            assert (await call(client, "code", code=code, **probe))["rolled_back"]
