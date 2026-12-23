"""Fixed outcome scoring and example selection, with no model or project data in the file."""
import json
import time

import pytest

from revit_harness import cli, new_tools
from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_element_rows import ROWS, Rows
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import monitored
from tests.test_write_code import call, compiling

pytestmark = pytest.mark.anyio


def path():
    return new_tools.default_path().with_name("experience.jsonl")


async def train(host, x, twice=False):
    async with connect(host) as client:
        await unattended(client)
        for n in range(2 if twice else 1):
            request = dict(tool="create_wall", rows=[dict(ROWS[0], start_x=x+n)], task="Private-building")
            result = await call(client, "call", **request)
            if "card" in result:
                result = await call(client, "confirm", **unattended_card(result), **AUTO)
            assert result.get("ok") == 1, result


async def test_two_connections_change_examples_and_digest_resets(monitored, revit, monkeypatch, capsys):
    from revit_harness import experience
    Rows(revit)
    host = monitored()
    await train(host, 172813, twice=True)
    assert not experience.winners(host.h.ports.revit)
    await train(host, 172815)
    lines = path().read_text().splitlines()
    assert len(lines) == 3
    for line in lines:
        row = json.loads(line)
        assert row["rows"] == row["passed"] == 1 and row["request"] > 80 and row["reply"] > 80
        assert row["form"] == "typed" and row["repairs_open"] == 0
        assert not {"id", "session_id", "task", "params", "values", "ids", "document", "connection"} & row.keys()
        assert "Private-building" not in line and "L1" not in line and "start_x" not in line
    assert cli.main(["experience"]) == 0
    text = capsys.readouterr().out
    assert text.isascii() and "winner" in text and "typed" in text and "OST_Walls" in text
    async with connect(monitored(), settle=False) as client:
        ticket = (await call(client, "status"))["mode_ticket"]
        start = (await call(client, "mode", mode_ticket=ticket, mode="unattended"))["start"]
        # A typed winner never replaces the start answer's table example. The stage and tool views still show it.
        example = next(e["harness_call"] for e in start["examples"] if e["harness_call"].get("tool") == "create_wall")
        assert "rows" not in example and example["rows_from"]["source"] == "table"
        view = (await call(client, "state", plan=[{"stage": "walls"}]))["stages"]
        assert view["call"]["rows"] and "from" not in view["call"]
        listing = await call(client, "tools", names=["create_wall"], detail="full")
        item, = listing["tools"]
        assert item["from"] == "experience" and item["example"] == view["call"]
        for _ in range(2):
            error = await call(client, "call", tool="create_wall", rows=[{"unknown": True}])
        assert error.get("repeat") == 2 and error["example"] == view["call"], error
    monkeypatch.setattr("revit_harness.repeat_builds.tool_digest", lambda *a: "builtin:changed")
    assert not experience.winners(host.h.ports.revit)


async def test_refusals_avoid_and_failed_row_outcomes(monitored, revit, capsys):
    doc = Rows(revit)
    async with connect(monitored()) as client:
        await unattended(client)
        for _ in range(2):
            refused = await call(client, "call", tool="create_wall", rows=[{"unknown": True}])
            assert refused["state"] == "error"
        doc.fail[1] = "exception"
        card = await call(client, "call", tool="create_wall", rows=ROWS[:2])
        result = await call(client, "confirm", **unattended_card(card), **AUTO)
        assert result["repairs_open"] == 1
        assert path().exists()
        doc.fail.clear()
        await call(client, "call", tool="create_wall", rows=ROWS[1:2])
    row, fixed = map(json.loads, path().read_text().splitlines())
    assert row["refusals"][refused["code"]] == 2 and row["repeats"] == 1
    assert row["passed"] == 1 and row["repairs"] == 1 and row["repairs_open"] == 0
    assert fixed["refusals"] == {}
    assert cli.main(["experience"]) == 0
    text = capsys.readouterr().out
    assert "avoid" in text and refused["code"] in text


async def test_switch_age_version_and_limit(monitored, revit, monkeypatch):
    from revit_harness import experience
    Rows(revit)
    host = monitored()
    monkeypatch.setenv("REVIT_HARNESS_EXPERIENCE", "off")
    await train(host, 20)
    assert not path().exists()
    monkeypatch.delenv("REVIT_HARNESS_EXPERIENCE")
    await train(host, 30)
    line = path().read_text()
    path().write_text(line * 5000)
    await train(host, 40)
    assert len(path().read_text().splitlines()) == 5000
    latest = json.loads(path().read_text().splitlines()[-1])
    path().write_text("\n".join(json.dumps(r) for r in (latest, dict(latest, version=-1),
                                                        dict(latest, time=time.time_ns() - 31 * 86400 * 10**9))))
    assert not experience.winners(host.h.ports.revit)
    monkeypatch.setenv("REVIT_HARNESS_EXPERIENCE", "off")
    assert not experience.winners(host.h.ports.revit)


def test_lowest_median_per_row_then_time():
    from revit_harness import experience
    def entry(form, cost, ms):
        return dict(kind="OST_Walls", tool="create_wall", digest="builtin:abc", form=form, rows=2,
                    passed=2, request=cost, reply=100, ms=ms, credit=True, repairs_open=0, refusals={})
    rows = [entry("typed", cost, 100) for cost in (100, 100, 9999)]
    rows += [entry("grid_segments", 100, 50)] * 2 + [entry("table", 110, 20)] * 2
    best, = [r for r in experience.score(rows) if r["winner"]]
    assert best["form"] == "grid_segments" and best["chars_per_row"] == 100


async def test_switching_form_marks_the_refused_form_only(monitored, revit):
    from revit_harness import experience
    Rows(revit)
    host = monitored()
    async with connect(host) as client:
        await unattended(client)
        for _ in range(2):
            error = await call(client, "call", tool="create_wall",
                               rows_from={"source": "grid_segments", "map": "level"})
            assert error["state"] == "error"
        card = await call(client, "call", tool="create_wall", rows=ROWS[:1])
        await call(client, "confirm", **unattended_card(card), **AUTO)
    scores = {r["form"]: r for r in experience.table(host.h.ports.revit)}
    assert scores["typed"]["avoid"] == []
    assert scores["grid_segments"]["avoid"] == [error["code"]]


async def test_unsaved_own_function_and_ask_are_distinct(monitored, revit, model, compiling):
    from tests.test_element_rows import LEVEL
    from tests.test_monitor import APPROVE, reply
    doc = Rows(revit)
    doc.category = "OST_Levels"
    doc.fail = {0: "exception"}
    async with connect(monitored()) as client:
        assert not path().exists()
        await unattended(client)
        model.turns.append(reply(**APPROVE))
        card = await call(client, "code", **LEVEL)
        result = await call(client, "confirm", **unattended_card(card), **AUTO)
        assert result.get("ok") == 0, result
    row = json.loads(path().read_text())
    assert row["tool"] == "own function" and LEVEL["name"] not in str(row)
    assert row["passed"] == 0 and not row["credit"] and row["repairs_open"] == 1


async def test_generated_example_and_unreadable_file_are_advisory(monitored, revit):
    from revit_harness import experience
    Rows(revit)
    host = monitored()
    await train(host, 700)
    row = json.loads(path().read_text())
    row.pop("checks")
    path().write_text(json.dumps(row) + "\n{bad\n")
    assert not experience.read()
    path().unlink()
    path().mkdir()
    await train(host, 905)


async def test_executed_failure_repeat_and_async_wire_size(monitored, revit):
    doc = Rows(revit)
    doc.fail[0] = "exception"
    async with connect(monitored()) as client:
        await unattended(client)
        request = dict(tool="create_wall", rows=ROWS[:1])
        card = await call(client, "call", **request)
        await call(client, "confirm", **unattended_card(card), **AUTO)
        for _ in range(2):
            result = await call(client, "call", **request)
        assert result["repeat"] >= 2
        doc.fail.clear()
        accepted = await call(client, "call", **request, wait=False)
        wire = await client.call_tool("harness_result", dict(id=accepted["id"], wait_s=15))
        assert wire.structured_content["ok"] == 1
    rows = list(map(json.loads, path().read_text().splitlines()))
    assert len(rows) == 4 and rows[2]["repeats"] >= 1
    assert rows[-1]["reply"] == len(wire.content[0].text)
    assert not any(row["credit"] for row in rows)


async def test_checked_one_off_creation_is_measured_without_learning_code(monitored, revit, model):
    from tests.test_monitor import APPROVE, reply
    from tests.test_write_journal import Model, PLACE
    Model(revit)
    model.turns.append(reply(**APPROVE))
    async with connect(monitored()) as client:
        await unattended(client)
        card = await call(client, "code", **PLACE)
        written = await call(client, "confirm", **unattended_card(card), **AUTO)
        assert written["execution"]["success"], written
    data = path().read_text()
    row = json.loads(data)
    assert row["tool"] == "own function" and row["kind"] == "OST_Doors" and row["passed"] == 1
    assert "LabelMarker" not in data and "run_once" not in data


async def test_ask_writes_do_not_train(server, revit):
    from tests.test_grants_and_review import accepting
    Rows(revit)
    async with connect(server(), accepting([])) as client:
        assert (await call(client, "call", tool="create_wall", rows=ROWS[:1]))["ok"] == 1
    assert not path().exists()


def test_shapes_use_fresh_fields_and_never_copy_a_callers_values():
    from revit_harness import stages
    catalogue = {"create_wall": ("OST_Walls", ["level_name", "start_x", "end_x", "start_y", "end_y"])}
    for form in ("single", "typed", "generated", "table crossed", "grid_segments"):
        call, origin = stages.example(catalogue, "create_wall", {"OST_Walls": dict(form=form, tool="create_wall")})
        assert origin == "experience" and call["tool"] == "create_wall"
        if form == "table crossed":
            assert call["rows_from"]["cross"]["source"] == "levels"
        if form == "single":
            assert call["params"]["level_name"] == "L1"
