"""Task book 32 P1: an unattended chat reply carries what the next step needs, within a measured budget."""
import json

import pytest

from revit_harness import reply_budgets, row_forms
from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_element_rows import LEVEL, ROWS, Rows
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, monitored, reply
from tests.test_row_sources import Drawing
from tests.test_write_code import call, compiling

pytestmark = pytest.mark.anyio
GENERATED = {"each": {"start_y": list(range(100, 124))},
             "with": {"level_name": "L1", "start_x": 0, "end_x": 5000, "end_y": 0, "height": 3000}}


async def measured(client, tool, /, **arguments):
    response = await client.call_tool("harness_" + tool, arguments)
    result = response.structured_content
    assert json.loads(response.content[0].text) == result
    return result, len(response.content[0].text)


async def representative_run(host, doc, model):
    """One unattended run through every reply kind. Returns {kind: (reply, wire characters)}."""
    replies = {}
    model.turns.extend([reply(**APPROVE), reply(**APPROVE), reply(**APPROVE)])
    async with connect(host, accepting([])) as client:
        await unattended(client)
        card = await call(client, "call", tool="create_wall", rows=ROWS[:24])
        replies["confirm table"] = await measured(client, "confirm", **unattended_card(card), **AUTO)
        replies["call table"] = await measured(client, "call", tool="create_wall", rows=ROWS[24:48])
        replies["generated table"] = await measured(client, "call", tool="create_wall", rows_from=GENERATED)
        doc.fail = {i: "exception" for i in range(7)}
        replies["call table, 7 failed"] = await measured(client, "call", tool="create_wall",
                                                         rows=[dict(r, start_x=5) for r in ROWS[:12]])
        doc.fail = {}
        replies["code rows"] = await measured(client, "code", **dict(
            LEVEL, expect=[{"category": "OST_Levels", "added": 2}], rows=[dict(height=h) for h in (3000, 6000)]))
        accepted = await call(client, "call", tool="create_wall", rows=[dict(r, start_x=9) for r in ROWS[:6]], wait=False)
        replies["result table"] = await measured(client, "result", id=accepted["id"], wait_s=30)
        replies["error"] = await measured(client, "call", tool="create_wall",
                                          rows_from={"with": {"height": 3000}, "map": {"level_name": "storey"}})
        replies["tools list"] = await measured(client, "tools")
        replies["tools names"] = await measured(client, "tools", names=["create_wall", "set_parameter"])
        replies["status full"] = await measured(client, "status", report="full")
    return replies


async def test_replies_without_the_budgets_exceed_them(monitored, model, revit, compiling, monkeypatch):
    """The same run before task book 32 P1: the table replies and the plain list are over budget."""
    monkeypatch.setattr(reply_budgets, "ENABLED", False)
    replies = await representative_run(monitored(), Rows(revit), model)
    print("BEFORE", json.dumps({kind: size for kind, (_, size) in replies.items()}))
    over = {kind for kind, (result, size) in replies.items() if size > reply_budgets.budget(kind, result)}
    assert {"confirm table", "call table", "code rows", "result table", "error", "tools list"} <= over, over


async def test_each_reply_kind_stays_within_its_budget(monitored, model, revit, compiling):
    replies = await representative_run(monitored(), Rows(revit), model)
    print("AFTER", json.dumps({kind: size for kind, (_, size) in replies.items()}))
    for kind, (result, size) in replies.items():
        assert size <= reply_budgets.budget(kind, result), (kind, size, result)
    for kind in ("confirm table", "call table", "generated table", "result table"):
        result, _ = replies[kind]
        assert result["state"] == "done" and "autonomy_policy" not in result and "classes" not in result, kind
        assert result["row_checks"] == dict.fromkeys(reply_budgets.CHECKS, True) and "rows_ok" not in result
        assert result["usage"] == [] and "seconds" not in result and "mode_by" not in result
    confirmed, _ = replies["confirm table"]
    assert confirmed["ids"] == [42, 43, 44, 45, 62, 63, 64, 65] and confirmed["ids_total"] == 24
    assert "rows_sample" not in confirmed and confirmed["rows_typed"] and confirmed["next"]  # typed by the caller
    second, _ = replies["call table"]
    assert "rows_typed" not in second and "next" not in second and "rows_sample" not in second  # said already
    generated, _ = replies["generated table"]
    assert len(generated["rows_sample"]) == 2  # rows the caller has not seen
    failed, _ = replies["call table, 7 failed"]
    group, = failed["failed"]
    assert (group["index"], group["count"], group["indexes"]) == (0, 7, "0-6") and failed["state"] == "partial"
    code, _ = replies["code rows"]
    assert (code["monitor"], code["review_state"]) == ("after", "pending") and "monitor_reason" not in code and code["row_checks"]["verifier"] is False
    result, _ = replies["result table"]
    assert "rows_sample" not in result and len(result["ids"]) == 6
    error, _ = replies["error"]
    first, = error["errors"]
    assert "message" not in first and first["field"] and first["expected"] and first["example"]
    assert error["text"] not in error.get("next", "")
    listed, _ = replies["tools list"]
    assert listed["tools"] == [] and "create_wall" in listed["names"] and "creating" not in listed
    status, _ = replies["status full"]
    report = status["unattended_report"]
    for container, key in [*((status, key) for key in ("autonomy_runs", "monitor_reviewed")),
                           *((report, key) for key in ("runs", "repairs"))]:
        assert len(json.dumps(container.get(key, []), ensure_ascii=False, separators=(",", ":"))) <= 2000, key
    cut = report["runs_section"]
    assert cut["page"] == "history" and cut["count"] >= 5 and len(cut["newest"]) == 5
    assert all(isinstance(line, str) and len(line) <= 120 for line in cut["newest"])
    built = [dict(name=f"{'tool' * 16}{i}", rows=12, ok=12, present=12, checks=checks, pad="x" * 500)
             for i in range(3) for checks in ([], ["created", "verify", "offsets"])]
    place = dict(rows=built)
    reply_budgets.cut_sections([(place, "rows", "built", 6)])
    lines = place["rows_section"]["newest"]
    assert lines[0].endswith("... 12/12 present 12 checks created,verify,offsets") and lines[1].endswith("present 12 checks none")
    assert len(json.dumps(place)) <= 2000


@pytest.mark.parametrize("tool, count, first, before", [
    ("create_beam", 12, "F1", 945), ("create_structural_column", 12, "F1", 945),
    ("create_structural_column", 12, "Level 1 - Ground", 945), ("create_structural_column", 40, "F1", 891),
    ("create_beam", 40, "Level 1 - Ground", 891), ("create_wall", 40, "F1", 879)])
async def test_reuse_advice_and_typed_notice_fit_one_wire_reply(monitored, revit, tool, count, first, before):
    """before: the same reply's length at 5f0c3a7. Over 900 it may not grow."""
    doc = Drawing(revit)
    doc.category = {"create_beam": "OST_StructuralFraming", "create_wall": "OST_Walls"}.get(tool, "OST_StructuralColumns")
    names = [first, "F2" if first == "F1" else "Level 2 - Office", "Level 3 - Office"]
    doc.levels = [dict(name=name, z=i * 10) for i, name in enumerate(names)]

    def table(i):
        shared = dict(level_name=names[i], **({} if tool == "create_wall" else {"type_name": doc.category + "-TypeA"}),
                      **({} if tool == "create_beam" else {"top_level_name": names[i + 1]}))
        return [dict(shared, **(dict(x=k * 6000, y=0) if tool == "create_structural_column" else dict(
            start_x=0, start_y=k * 6000, end_x=6000, end_y=k * 6000))) for k in range(count)]
    async with connect(monitored(), accepting([])) as client:
        await unattended(client)
        card = await call(client, "call", tool=tool, rows=table(0))
        _, size = await measured(client, "confirm", **unattended_card(card), **AUTO)
        assert size <= reply_budgets.WRITE
        result, size = await measured(client, "call", tool=tool, rows=table(1))
        assert row_forms.PER_STOREY in result["next"] and ("rows_typed" in result) == (count == 12)
        assert size <= max(before, reply_budgets.WRITE), (size, result)


async def test_ask_mode_replies_keep_every_field(server, revit):
    doc = Rows(revit)
    host = server()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        result = await call(client, "call", tool="create_wall", rows=ROWS[:24])
        if result["state"] == "card":
            result = await call(client, "confirm", session_id=result["session_id"], card_id=result["card"]["card_id"])
        assert result["state"] == "done" and len(result["ids"]) == 24 and "ids_total" not in result, result
        assert result["rows_ok"] is True and "row_checks" not in result and "seconds" in result
        assert len(doc.writes) == 1


async def test_a_previewed_ticket_and_a_repeated_next(monitored, revit):
    Rows(revit)
    async with connect(monitored(), accepting([])) as client:
        await unattended(client)
        preview = await call(client, "call", tool="create_wall", rows_from=GENERATED, preview=True)
        card = await call(client, "call", tool="create_wall", rows_from=GENERATED, rows_ticket=preview["rows_ticket"])
        first = await call(client, "confirm", **unattended_card(card), **AUTO)
        assert first["state"] == "done" and "rows_sample" not in first and first["next"], first
        moved = {**GENERATED, "with": {**GENERATED["with"], "start_x": 7}}
        again = await call(client, "call", tool="create_wall", rows_from=moved)
        assert again["state"] == "done" and len(again["rows_sample"]) == 2 and "next" not in again, again


async def test_detail_restores_the_catalogue_rows(monitored, revit):
    Rows(revit)
    async with connect(monitored(), accepting([])) as client:
        await unattended(client)
        names = await call(client, "tools")
        assert names["tools"] == [] and names["names"]
        brief = await call(client, "tools", detail="brief")
        assert brief["tools"] and "names" not in brief and all("params" in row for row in brief["tools"])
        rows = (await call(client, "tools", names=["create_wall", "LevelByName", "reference-geometry"]))
        assert [row["name"] for row in rows["tools"]] == ["create_wall", "LevelByName", "reference-geometry"]
        assert sum("example" in row for row in rows["tools"]) == 1 and "tool_changes" not in rows


def test_shaping_never_changes_the_stored_result():
    stored = {"session_id": "s", "state": "done", "text": "9 of 9 rows succeeded.", "evidence_id": "ev",
              "ids": list(range(9)), "rows_ok": True, "count_ok": True, "nothing_removed": True, "nothing_moved": True,
              "verified": True, "verifier": True, "monitor_notes": ["n" * 300, "second"], "usage": [{"role": "monitor"}],
              "classes": {"added": 9, "touched": 0, "moved": 0, "removed": 0}, "moved": [], "removed": [],
              "autonomy_policy": "p", "next": "Do this."}
    copy = json.loads(json.dumps(stored))
    memory = reply_budgets.Memory()
    shaped = reply_budgets.shape("harness_call", stored, memory, {})
    assert stored == copy
    assert shaped["ids"] == [0, 1, 2, 3, 5, 6, 7, 8] and shaped["ids_total"] == 9
    assert shaped["monitor_notes_count"] == 2 and shaped["monitor_note"] == "n" * 160 and shaped["usage"] == []
    assert "classes" not in shaped and "moved" not in shaped and "verifier" not in shaped["row_checks"]
    assert "next" not in reply_budgets.shape("harness_call", stored, memory, {})
    moved = dict(stored, classes={"added": 8, "touched": 0, "moved": 1, "removed": 0}, moved=[{"id": 3}])
    kept = reply_budgets.shape("harness_call", moved, memory, {})
    assert kept["moved"] == [{"id": 3}] and kept["classes"]["moved"] == 1
    error = {"state": "error", "text": "Bad map. Fix it.", "next": "Correct this. Bad map. Fix it.",
             "errors": [{"error": "invalid_args", "message": "Bad map.", "field": "map"}, {"error": "x"}]}
    shaped = reply_budgets.shape("harness_call", error, memory, {})
    assert list(shaped["errors"][0]) == ["error", "field", "expected", "example"]
    assert shaped["errors_more"] == 1 and shaped["next"] == "Correct this."


def test_a_try_each_reply_gives_its_failed_rows_once():
    rows = [dict(index=i, row=f"wall {i}", error="No level." if i < 6 else f"bad {i}", check="exception") for i in range(12)]
    stored = dict(state="answered", partial=True, failed=rows, execution=dict(
        success=True, failed=rows, result=dict(created=[41], failed=rows)))
    copy = json.loads(json.dumps(stored))
    shaped = reply_budgets.shape("harness_code", stored, reply_budgets.Memory(), {})
    assert stored == copy and shaped["execution"] == dict(success=True, result=dict(created=[41]))
    assert shaped["failed"] == [dict(rows[0], count=6, indexes="0-5"), *rows[6:10]] and shaped["failed_more"] == 2
