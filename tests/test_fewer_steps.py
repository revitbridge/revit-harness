"""Task book 31 M5: fewer steps around the work. A read batch with an unknown name says the name is unknown, a write
reply carries what harness_state was polled for, the unattended full status carries the tool-review rows, and
typed tables of one tool add up across calls for the source check."""
import json

import pytest

from revit_harness import guides, row_forms, start_pack
from revit_harness.cards import compact
from tests.fake_revit import WALL
from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_clients import GRID_CALL
from tests.test_grants_and_review import accepting, seed
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, monitored, reply
from tests.test_probe import dry_runs
from tests.test_repeated_storeys import walls
from tests.test_row_sources import COLUMN_CODE, Drawing
from tests.test_typed_sources import COLUMNS
from tests.test_write_code import call, compiling

pytestmark = pytest.mark.anyio
GATES = ("repairs_open", "grant_left", "builtin_left", "pending_tools")
VERTICAL = [dict(WALL, start_x=i*6096, end_x=i*6096, start_y=j*6096, end_y=(j+1)*6096)
            for i in range(6) for j in range(3)]
HORIZONTAL = [dict(WALL, start_y=0, end_y=0, start_x=i*6096, end_x=(i+1)*6096) for i in range(4)]


async def test_unknown_name_in_a_read_batch_is_unknown_not_mixed(server):
    """dsh sent level_elements (the LevelElements helper) with two reads and heard "Mixed batch"."""
    async with connect(server(), accepting([])) as client:
        reads = [dict(tool="query_levels", params={}), dict(tool="list_types", params={"category": "OST_Walls"})]
        result = await call(client, "call", calls=[*reads, dict(tool="level_elements", params={})])
        assert result.get("code") == "invalid_args" and "Mixed batch" not in result["text"], result
        assert "unknown tool level_elements" in result["text"]
        assert "LevelElements is a helper for code" in result["text"], result["text"]


async def test_a_write_reply_carries_what_harness_state_was_polled_for(monitored, model):
    model.turns.append(reply(**APPROVE))
    host = monitored()
    seed(host, "tool_a")
    async with connect(host) as client:
        await unattended(client)
        read = await call(client, "call", tool="query_levels", params={})
        assert not set(GATES) & read.keys(), read
        first = unattended_card(await call(client, "call", **GRID_CALL))
        assert not set(GATES) & first.keys(), first
        results = []
        for write in (lambda: call(client, "confirm", **first, **AUTO),
                      lambda: call(client, "call", **dict(GRID_CALL, params=dict(GRID_CALL["params"], name="G2")))):
            results.append(result := await write())
            assert "execution" in result, result
            gates = {key: result[key] for key in GATES}
            assert gates["repairs_open"] == 0 and gates["pending_tools"] == 1 and gates["grant_left"] > 0, gates
            assert len(json.dumps(gates)) < 400
            state = (await call(client, "state"))["gates"]
            assert {key: state[key] for key in ("grant_left", "builtin_left")} == {
                key: gates[key] for key in ("grant_left", "builtin_left")}
        done, again = results
        assert again["builtin_left"] == done["builtin_left"] - 1 and "monitor_reviewed" in done


async def test_unattended_full_status_carries_the_review_rows(monitored, model):
    host = monitored()
    seed(host, "tool_a", "tool_b")
    async with connect(host) as client:
        asking = await call(client, "status", report="full")
        assert "review_tools_included" not in asking and "tool_review" not in asking
        await unattended(client)
        status = await call(client, "status", report="full")
        review = await call(client, "review_tools")
        assert status["review_tools_included"] is True, status
        listed = status["tool_review"]
        assert listed["tools_to_review"] == review["tools_to_review"] and len(listed["tools_to_review"]) == 2
        assert listed["still_pending"] == review["still_pending"] and listed["next"] == review["next"]
        assert "review_tools_included" not in await call(client, "status")  # brief stays brief
        assert host.h.ports.revit.new_tools.pending() and not host.h.ports.revit.new_tools.kept()


async def test_typed_tables_of_one_tool_add_up_for_the_source_check(server, revit):
    """Rooms went as tables of 12, 16 and 16 rows, each under the 20-row check."""
    doc = Drawing(revit)
    async with connect(server(), accepting([])) as client:
        first = await call(client, "call", tool="create_wall", rows=HORIZONTAL)
        assert first.get("ok") == 4 and "rows_typed" not in first, first
        second = await call(client, "call", tool="create_wall", rows=VERTICAL)
        assert second.get("code") == "use_source", second
        assert second["rows_from"]["source"] == "grid_segments" and second["rows"] == len(VERTICAL)
        assert len(doc.writes) == 1
    async with connect(server(), accepting([])) as client:
        alone = await call(client, "call", tool="create_wall", rows=VERTICAL)
        assert alone.get("ok") == len(VERTICAL) and "rows_typed" not in alone, alone


async def test_unattended_typed_tables_run_without_source_or_level_reads(monitored, revit):
    doc = Drawing(revit)
    async with connect(monitored()) as client:
        await unattended(client)
        card = await call(client, "call", tool="create_wall", rows=HORIZONTAL)
        assert (await call(client, "confirm", **unattended_card(card), **AUTO))["ok"] == 4
        segments = await call(client, "call", tool="create_wall", rows=VERTICAL)
        assert segments.get("ok") == len(VERTICAL) and segments["rows_typed"], segments
        repeated = await call(client, "call", tool="create_wall", rows=walls())
        assert repeated.get("ok") == 24 and len(doc.writes) == 3, repeated
        assert not doc.queries and not dry_runs(revit)


@pytest.mark.parametrize("size", [12, 22])
async def test_unattended_typed_preview_and_ignored_reason(monitored, revit, size):
    doc = Drawing(revit)
    async with connect(monitored()) as client:
        await unattended(client)
        args = dict(tool="create_wall", rows=(HORIZONTAL + VERTICAL)[:size])
        preview = await call(client, "call", **args, preview=True)
        assert preview.get("rows_ticket") and not doc.writes, preview
        card = await call(client, "call", **args, rows_ticket=preview["rows_ticket"], typed_rows_reason="legacy")
        assert card.get("ignored") == ["typed_rows_reason"], card
        done = await call(client, "confirm", **unattended_card(card), **AUTO)
        assert done["ok"] == size and ("rows_typed" in done) == (size > 20) and len(doc.writes) == 1
        again = await call(client, "call", tool="create_wall", rows=[dict(row, level_name="L2") for row in args["rows"]])
        assert again["ok"] == size and row_forms.PER_STOREY in again["next"], again
        assert ("rows_typed" in again) == (size <= 20) and len(compact(again)) <= 900
        assert not doc.queries and not dry_runs(revit)


async def test_one_reason_field_answers_every_refusal_that_takes_one(server, monitored, revit):
    doc = Drawing(revit)
    reason = "The designer moved these elements off the grid by hand."
    typed = dict(COLUMN_CODE, code="return Level.Create(document, x);", rows=COLUMNS)
    async with connect(server(), accepting([])) as client:
        for sent, code in ((dict(keep_reason=" " * 20 + "short reason" + " " * 20), "invalid_arguments"),
                           (dict(keep_reason="x" * 501), "invalid_arguments"), ({}, "use_source")):
            assert (await call(client, "code", **typed, **sent)).get("code") == code
        done = await call(client, "code", **typed, keep_reason=reason)
        assert done["ok"] == len(COLUMNS) and "ignored" not in done, done
        wall = dict(tool="create_wall", rows=VERTICAL + HORIZONTAL)
        assert (await call(client, "call", **wall))["code"] == "use_source"
        kept = await call(client, "call", **wall, keep_reason=reason)
        assert kept["ok"] == len(wall["rows"]) and "ignored" not in kept, kept
        # Generated rows and single calls have nothing to explain.
        single = await call(client, "call", tool="create_wall", params=dict(VERTICAL[0], start_x=9), keep_reason=reason)
        assert single["ignored"] == ["keep_reason"], single
    assert len(doc.writes) == 2
    async with connect(monitored()) as client:
        await unattended(client)
        card = await call(client, "call", tool="create_wall", rows=HORIZONTAL, keep_reason=reason)
        assert card["ignored"] == ["keep_reason"], card
        # The function's reason is recorded. One sent under its own name wins.
        await call(client, "confirm", **unattended_card(card), **AUTO)
        own = "Each column gets its own label."
        for i, (sent, kept) in enumerate(((dict(keep_reason=reason), reason),
                                          (dict(keep_reason=reason, own_function_reason=own), own))):
            result = await call(client, "code", **dict(typed, name=f"build_{i}", rows=COLUMNS[i:i + 1]), **sent)
            assert result.get("ok") == 1, result
            row = (await call(client, "status", report="full"))["unattended_report"]["runs"][-1]
            assert row["own_function_reason"] == kept, row


async def test_unattended_code_keeps_typed_rows_and_monitor_review(monitored, model, revit, compiling):
    doc = Drawing(revit)
    model.turns.append(reply(**APPROVE))
    async with connect(monitored()) as client:
        await unattended(client)
        card = await call(client, "code", **COLUMN_CODE, rows=COLUMNS)
        done = await call(client, "confirm", **unattended_card(card), **AUTO)
        assert done["ok"] == len(COLUMNS) and done["review_state"] == "pending" and done["rows_typed"], done
        assert len(doc.writes) == len(dry_runs(revit)) == 1 and not doc.queries
        assert not (await call(client, "review_tools")).get("ran_before_review") and len(model.requests) == 1


def test_start_pack_says_no_polling_and_one_closing_status():
    text = start_pack.TEXT
    assert "need no harness_state polling" in text and all(key in text for key in GATES)
    short = guides.catalogue["planning"].short
    assert short[-1] == "Last: one harness_status, report full; read back only unchecked tools."
    assert not any("Poll harness_state" in rule for rule in short)
