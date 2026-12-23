"""Task book 33. The stage map uses existing observations and never reads for itself."""
import pytest

from revit_harness.cards import compact
from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_built import Project
from tests.test_element_rows import ROWS
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_model_summary import Summarized, page
from tests.test_monitor import monitored
from tests.test_write_code import call

pytestmark = pytest.mark.anyio
COLUMN = dict(type_name="OST_StructuralColumns-TypeA", level_name="L1", x=100, y=200)
DOOR = dict(level_name="L1", type_name="OST_Doors-TypeA", x=2500, y=0)


async def test_initial_map_and_ask_is_unchanged(monitored, revit):
    doc = Project(revit)
    async with connect(monitored(), settle=False) as client:
        question = await call(client, "status")
        settled = await call(client, "mode", mode="unattended", mode_ticket=question["mode_ticket"])
        assert "harness_state.stages" in settled["start"]["text"]
        assert len(compact(settled["start"])) <= 6000
        view = (await call(client, "state"))["stages"]
        # Nothing is planned, built or observed, so no stage is suggested before the closing check.
        assert view == dict(done=[], open=["closing"], next="closing", call={"harness_status": {"report": "full"}})
        view = (await call(client, "state", plan=[{"stage": "levels"}]))["stages"]
        assert view["next"] == "levels" and view["call"]["tool"] == "create_level"
        assert view["call"]["rows_from"]["map"]["name"] and len(compact(view)) <= 600
        assert not doc.checks and not doc.writes
        guide, = (await call(client, "tools", kind="guides", names=["stages"]))["tools"]
        assert guide["stages"][0]["id"] == "levels"
        assert guide["source_needs"]["grid_intersections"] == ["grids"]
    async with connect(monitored()) as client:
        assert "stages" not in await call(client, "state")
        assert (await call(client, "tools", kind="guides", names=["stages"]))["unknown"] == ["stages"]


async def test_plan_counts_and_resume(monitored, revit):
    doc = Project(revit)
    doc.category = "OST_StructuralColumns"
    host = monitored()
    async with connect(host) as client:
        ticket = (await call(client, "status"))["mode_ticket"]
        plan = [{"kind": "OST_StructuralColumns", "count": 2}, {"stage": "beams"}]
        settled = await call(client, "mode", mode="unattended", mode_ticket=ticket, plan=plan)
        assert settled.get("mode") == "unattended", settled
        view = (await call(client, "state"))["stages"]
        assert view["open"] == ["columns", "beams"] and view["next"] == "columns"
        card = await call(client, "call", tool="create_structural_column", rows=[COLUMN])
        first = await call(client, "confirm", **unattended_card(card), **AUTO)
        assert first.get("stage_next") == "columns" and first["ok"] == 1, first
        another = dict(tool="create_structural_column", rows=[dict(COLUMN, x=300)])
        second = await call(client, "call", **another)
        assert second.get("stage_next") == "beams" and len(compact(second)) <= 900, second
    async with connect(host) as client:
        await unattended(client)
        view = (await call(client, "state"))["stages"]
        assert view["done"] == ["columns"] and view["next"] == "beams"
        assert view["call"]["rows_from"]["source"] == "grid_segments"
        assert (await call(client, "call", **another)).get("already_ran") and len(doc.writes) == 2
        replaced = (await call(client, "state", plan=[{"kind": "wall"}]))["stages"]
        assert replaced["open"] == ["walls"] and not replaced["done"]
        assert (await call(client, "state", plan=[]))["stages"]["next"] is None


async def test_without_a_plan_only_what_the_document_shows_is_a_stage(monitored, revit):
    doc = Project(revit)
    async with connect(monitored()) as client:
        await unattended(client)
        card = await call(client, "call", tool="create_wall", rows=ROWS[:2])
        first = await call(client, "confirm", **unattended_card(card), **AUTO)
        assert first["ok"] == 2 and "stage_next" not in first, first  # more may follow this table
        view = (await call(client, "state"))["stages"]
        assert (view["done"], view["open"], view["next"]) == (["walls"], ["closing"], "closing")
        doc.category = "OST_StructuralColumns"
        doc.fail = {0: "exception"}  # nothing was created, and the failed table still shows the stage
        failed = await call(client, "call", tool="create_structural_column", rows=[COLUMN])
        assert failed["stage_next"] == "columns" and failed["repairs_open"] == 1, failed
        view = (await call(client, "state"))["stages"]
        assert (view["done"], view["open"]) == (["walls"], ["columns", "closing"])
        assert view["call"]["tool"] == "create_structural_column"
        # A plan decides alone.
        assert (await call(client, "state", plan=[{"stage": "rooms"}]))["stages"]["open"] == ["rooms"]


async def test_missing_walls_advise_but_the_host_lookup_decides_each_row(monitored, revit):
    empty = dict(page(), by_level={}, by_type={}, walls={})
    doc = Summarized(revit, {0: empty})
    async with connect(monitored()) as client:
        await unattended(client)
        card = await call(client, "call", tool="create_level", rows=[dict(name="L4", elevation=9900)])
        await call(client, "confirm", **unattended_card(card), **AUTO)
        assert (await call(client, "status"))["summary"]["walls"] == []
        request = dict(tool="create_door_on_wall", rows=[DOOR])
        result = await call(client, "call", **request)
        assert "code" not in result and len(doc.writes) == 2, result
        assert result["failed"][0]["check"] == "no_host" and result["ok"] == 0
        assert "walls" in result["stage_note"] and len(doc.summaries) == 1
        await call(client, "status")
        note = await call(client, "call", tool="create_room", rows=[dict(level_name="L1", x=500, y=500)])
        assert "walls" in note.get("stage_note", "") and len(doc.writes) == 3, note
        revit.outside_edit(modified=[41])
        again = await call(client, "call", **request)
        assert "stage_note" not in again and len(doc.writes) == 4 and len(doc.summaries) == 2


async def test_failed_checks_keep_stage_open_and_next_does_not_repeat(monitored, revit):
    doc = Project(revit)
    doc.fail = {1: "exception"}
    async with connect(monitored()) as client:
        await unattended(client)
        await call(client, "state", plan=[{"stage": "walls"}])
        card = await call(client, "call", tool="create_wall", rows=ROWS[:2])
        first = await call(client, "confirm", **unattended_card(card), **AUTO)
        assert first["stage_next"] == "walls" and first["repairs_open"] == 1
        doc.fail.clear()
        again = await call(client, "call", tool="create_wall", rows=ROWS[2:4])
        assert "stage_next" not in again
        assert (await call(client, "state"))["stages"]["open"] == ["walls"]


async def test_each_stage_has_a_bounded_example_and_explicit_default(monitored, revit):
    from revit_harness import stages
    from revit_harness.cards import line_json
    Project(revit)
    async with connect(monitored()) as client:
        await unattended(client)
        for name, stage in stages.MAP.items():
            view = (await call(client, "state", plan=[{"stage": name}]))["stages"]
            assert len(line_json(view)) <= 600 and view["next"] == name
            if name == "closing":
                assert view["call"] == {"harness_status": {"report": "full"}}
                continue
            example = view["call"]
            listing = await call(client, "tools", names=[example["tool"]], detail="full")
            row, = listing["tools"]
            assert row["creates"] in stage.categories and row["from"] == "default"
            assert example == row["example"] and example["rows_from"]["source"] == (stage.source or "table")
            assert set(example["rows_from"]["map"]) <= {f.rstrip("?") for f in row["row_fields"]}


async def test_async_result_only_announces_next_once(monitored, revit):
    Project(revit)
    async with connect(monitored()) as client:
        await unattended(client)
        await call(client, "state", plan=[{"stage": "walls", "count": 2}, {"stage": "rooms"}])
        card = await call(client, "call", tool="create_wall", rows=ROWS[:1])
        await call(client, "confirm", **unattended_card(card), **AUTO)
        accepted = await call(client, "call", tool="create_wall", rows=ROWS[1:2], wait=False)
        first = await call(client, "result", id=accepted["id"], wait_s=15)
        assert first["stage_next"] == "rooms"
        assert "stage_next" not in await call(client, "result", id=accepted["id"])


async def test_skipped_wall_data_and_an_outside_edit_never_block(monitored, revit):
    empty = dict(page(), by_level={}, by_type={}, walls={}, skipped={"walls": 1})
    doc = Summarized(revit, {0: empty})
    async with connect(monitored()) as client:
        await unattended(client)
        card = await call(client, "call", tool="create_level", rows=[dict(name="L4", elevation=9900)])
        await call(client, "confirm", **unattended_card(card), **AUTO)
        await call(client, "status")
        request = dict(tool="create_door_on_wall", rows=[DOOR])
        assert (await call(client, "call", **request)).get("rows") == 1
        empty["skipped"] = {}
        assert (await call(client, "status"))["summary"]["walls"] == []
        revit.outside_edit(added=[818])
        assert (await call(client, "call", **request)).get("rows") == 1
        assert len(doc.writes) == 3
