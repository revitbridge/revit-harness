"""Unattended built-in creating tools retain validation, grant accounting and evidence."""
import argparse
import json
from dataclasses import replace
from pathlib import Path

import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import cli, helpers, mcp_server
from tests.test_element_rows import Rows
from revit_harness.mcp_server import MAX_GRANTED_RUNS
from revit_harness.project_grants import project_from_roots
from tests.fake_revit import WALL
from tests.test_after_review import CODE, walls
from tests.test_async_calls import collect
from tests.test_autonomy import AUTO, COPY_WALL, IDENTITY, unattended, unattended_card, wall_by_id
from tests.test_clients import GRID_CALL
from tests.test_grants_and_review import accepting
from tests.test_late_forms import conversations
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, DERIVED, brief, monitored, reply
from tests.test_project_grants import URI, designer
from tests.test_template_review import CALL, approve_code
from tests.test_write_batch import batch_evidence, card_ids
from tests.test_write_code import LEVELS_UNCHANGED, call, compiling, level_counts


pytestmark = pytest.mark.anyio


def test_builtin_review_and_planning_contracts_are_documented():
    for name in ("CLAUDE.md", "README.md", "CHANGELOG.md"):
        text = (Path(__file__).resolve().parents[1] / name).read_text(encoding="utf-8")
        for term in ('monitor: "builtin"', "1-50", "review_waited_s", "write_s_per_entry", "judged: false",
                     "dependency_failed", "expect_mismatch", "grant_left", "builtin_left", "500"):
            assert term in text, (name, term)
        if name != "CHANGELOG.md":
            assert "built-in creating tools" in text and "CREATING_BUILTINS" in text and "mcp_server.py" in text
        for term in ("harness_code", "rows_from", "HostWallAt", "--no-code", "counts", "ids"):
            assert term in text, (name, term)


def test_creating_tool_notice_and_instructions():
    assert "Built-in creating tools and approved templates can skip review." in mcp_server.MODE_NOTICE
    for term in ("built-in creating tools", "grant", "500"):
        assert term in mcp_server.INSTRUCTIONS.lower()
    assert "built-in creating tools" not in mcp_server.INSTRUCTIONS_020.lower()


def test_loop_advice_on_both_run_once_routes():
    sentence = "Split the task by kind of element. Send one kind per call: the tool and a rows table with what varies (type, position, levels)."
    for route in ("direct", "delegate"):
        instructions = mcp_server.instructions_for(route)
        assert instructions.count(sentence) == 1 and len(instructions) < 2500
    assert sentence not in mcp_server.instructions_for("direct", False)


def test_creating_builtins_match_pinned_bridge(local):
    installed = {p.name for p in local.store.list_tools() if local.pack_origin(p.name)[0] == "builtin"}
    creating = mcp_server.CREATING_BUILTINS
    assert len(creating) == 24 and creating <= installed
    assert creating == {name for name in installed if name.startswith("create_")} | {"place_family_instance"}


async def test_element_guide_shows_overload_and_run_once(monitored):
    async with connect(monitored()) as client:
        guide, = (await call(client, "tools", kind="guides", names=["code"]))["tools"]
        example = guide["example"]
        assert all(s in example for s in ("parameters:", "rows:", "PlaceBeam(", "KL-300x600",
                                          "StructuralType.Beam", "TypeByName<FamilySymbol>", "TryEach("))
        assert guide["signatures"]["IsCreated"] == "bool IsCreated(Element e)"
        assert example.count("name: place_beam") == example.count("parameters:") == example.count("rows:") == 2


def wall_calls(revit, count):
    original = revit.handler
    walls = 0

    def handle(request):
        nonlocal walls
        code = request.get("params", {}).get("code", "")
        if "GetElementCount" in code and "Enum.Parse(typeof(BuiltInCategory)" in code:
            return revit.code_result(request["id"], walls)
        if "Wall.Create(" in code:
            walls += 1
        return original(request)

    revit.handler = handle
    return [dict(tool="create_wall", params=dict(WALL, start_y=i * 1000, end_y=i * 1000),
                 derived=["start_y", "end_y"]) for i in range(count)]


async def test_five_entries_run_without_refusal(monitored, model, revit):
    doc = Rows(revit)
    async with connect(monitored(), accepting([])) as client:
        batch = await call(client, "call", calls=[dict(tool="create_wall", params=WALL)] * 5)
        assert batch["state"] == "done" and batch["rows"] == 5
        assert "loop_declined" not in batch and "loop_instead" not in await call(client, "status")
        assert len(doc.writes) == 1 and not model.requests
        reads = await call(client, "call", calls=[dict(tool="query_levels", params={})] * 10)
        assert reads["text"] == "Processed 10 reads." and all("execution" in r for r in reads["results"])


@pytest.mark.parametrize("scope", ["ask", "tool", "conversation", "project", "profile", "no_code", "addin"])
async def test_table_calls_do_not_require_run_once_code(monitored, model, revit, scope, monkeypatch):
    options = {}
    if scope == "no_code":
        parser = argparse.ArgumentParser()
        cli._driving_options(parser.add_subparsers(dest="command"))
        args = parser.parse_args(["mcp", "--no-code", "--planner-code"])
        assert not cli.BuildOptions.from_cli(args).planner_code
        options["no_code"] = args.no_code
    host = monitored(**options)
    if scope == "project":
        host.project_grants.allow(project_from_roots([URI], str), "Fake designer")
    elif scope != "ask":
        host.grants.add("create_wall" if scope == "tool" else "*")
    if scope == "profile":
        host.h.profile = replace(host.h.profile, write_code=False)
    if scope == "addin":
        async def unsupported():
            return False
        monkeypatch.setattr(host.h.ports.revit, "code_supported", unsupported)
    doc = Rows(revit)
    calls = [dict(tool="create_wall", params=WALL)] * 5
    prompts = []
    async with designer(host, accepting(prompts), uris=[URI]) as client:
        if scope == "no_code":
            assert "harness_code" not in {t.name for t in (await client.list_tools()).tools}
        batch = await call(client, "call", calls=calls)
        if "card" in batch:
            batch = await call(client, "confirm", **card_ids(batch))
        assert batch["state"] == "done" and len(doc.writes) == 1, batch
        assert not model.requests


@pytest.mark.usefixtures("individual_entries")
async def test_loop_ignores_user_pack_shadowing_a_creator(monitored, level_counts):
    host = monitored()
    host.grants.add("*")
    port = host.h.ports.revit
    port.store.solidify(name="create_wall", code="return 1;", description="A user pack.")
    port.new_tools.trust(port.store, "create_wall")
    async with connect(host, accepting([])) as client:
        batch = await call(client, "call", calls=[dict(tool="create_wall", params={}, expect=LEVELS_UNCHANGED)] * 5)
        done = await call(client, "confirm", **card_ids(batch))
        assert done["state"] == "answered" and len(done["results"]) == 5
        assert "loop_declined" not in done and "loop_instead" not in await call(client, "status")


@pytest.mark.parametrize("failure", [None, 47])
@pytest.mark.usefixtures("individual_entries")
async def test_compact_column_batch_preserves_ids_and_evidence(monitored, model, revit, failure):
    original = revit.handler
    ids = []

    def columns(request):
        code = request.get("params", {}).get("code", "")
        if "StructuralType.Column" in code:
            ids.append(1234500 + len(ids))
            if len(ids) == failure:
                return revit.code_result(request["id"], None, success=False, error="Column failed")
            return revit.code_result(request["id"], {"Status": "Created", "ElementId": ids[-1]})
        if "Exists = exists" in code:
            return revit.code_result(request["id"], [dict(Id=ids[-1], Exists=True, Matches=True, Category="Columns")])
        return original(request)

    revit.handler = columns
    model.turns.append(reply(**APPROVE))
    calls = [dict(tool="create_structural_column", params=dict(
        type_name="OST_StructuralColumns-TypeA", level_name="L1", x=i * 5000, y=0)) for i in range(48)]
    async with connect(monitored()) as client:
        await unattended(client)
        first = unattended_card(await call(client, "call", **GRID_CALL))
        await call(client, "confirm", **first, **AUTO)
        wire = await client.call_tool("harness_call", dict(calls=calls, task="Place 48 columns"))
        done = wire.structured_content
        assert done["state"] == ("partial" if failure else "answered"), done["text"]
        assert done["monitor"] == "builtin" and len(model.requests) == 1
        assert json.loads(wire.content[0].text) == done
        n = failure - 1 if failure else 48
        assert len(done["results"]) == 48 and len(ids) == (failure or 48)
        assert done["results"][:n] == [dict(index=i, ids=[eid]) for i, eid in enumerate(ids[:n], 1)]
        assert done["counts"] == {"OST_StructuralColumns": n} and "card" not in done
        assert done["text"] == f"Completed {n} of 48 writes." + (" Failed: 47." if failure else "")
        if failure:
            failed, skipped = done["results"][-2:]
            assert failed["status"] == "failed" and failed["index"] == 47 and "Column failed" in str(failed["error"])
            assert failed["tool"] == calls[46]["tool"] and failed["params"] == calls[46]["params"]
            assert skipped == dict(index=48, status="not_run", **calls[47])
        else:
            assert len(wire.content[0].text) < 3000
        board = await call(client, "state")
        assert board["done"][-1]["ok"] is (failure is None)
        ledger = Ledger()
        rows = list(reversed(ledger.recent(len(ids))))
        for i, (row, entry) in enumerate(zip(rows, calls), 1):
            assert row["batch"]["index"] == i
            assert entry["params"].items() <= row["params"].items()
            if i <= n:
                full = batch_evidence(row)
                assert full["params"] == entry["params"] and full["status"] == "done"
                assert full["execution"]["result"]["ElementId"] == ids[i - 1]


@pytest.mark.usefixtures("individual_entries")
async def test_creating_walls_keep_grant_and_entry_evidence(monitored, model, revit):
    host = monitored()
    model.turns.extend([reply(**APPROVE)] * 3)
    async with connect(host) as client:
        await unattended(client)
        calls = wall_calls(revit, 20)
        first = unattended_card(await call(client, "call", calls=calls[:1]))
        assert (await call(client, "confirm", **first, **AUTO))["monitor_reviewed"]
        result = await call(client, "call", calls=calls)
        assert result.get("monitor") == "builtin" and len(model.requests) == 1, result
        assert "review_waited_s" not in result
        assert "monitor_reviewed" not in result and not host.granted_runs
        assert result["counts"] == {"OST_Walls": 20} and "card" not in result
        assert result["results"] == [dict(index=i, ids=[4242]) for i in range(1, 21)]
        status = await call(client, "status")
        assert status["monitor"]["builtin"] == 1 and status["monitor"]["skipped"] == 0
        report = status["unattended_report"]
        assert report["builtin_derived_unreviewed"] == (
            "20 built-in writes with derived values; checked by the harness's own checks only")
        assert "derived_unreviewed" not in report
        rows = Ledger().recent(20)
        assert len(rows) == 20 and all(r["confirmed_by"] == IDENTITY for r in rows)
        assert all(r["parameter_evidence"] == {"start_y": "agent:derived", "end_y": "agent:derived"} for r in rows)
        for row in [result, status["autonomy_runs"][-1], *rows, *report["runs"][-20:],
                    *(batch_evidence(r)["execution"] for r in rows)]:
            assert row["monitor"] == "builtin" and row["derived_unreviewed"] == ["start_y", "end_y"]
        host.granted_runs = MAX_GRANTED_RUNS
        renewal = unattended_card(await call(client, "call", calls=calls[:2]))
        assert (await call(client, "confirm", **renewal, **AUTO))["monitor_reviewed"]
        assert [len(brief(r)["entries"]) for r in model.requests] == [1, 2]
        assert not host.granted_runs


async def check_remaining(client, grant, builtin):
    for counts in ((await call(client, "state"))["gates"], await call(client, "status")):
        assert (counts["grant_left"], counts["builtin_left"]) == (grant, builtin)


@pytest.mark.usefixtures("individual_entries")
async def test_three_large_creating_batches_use_no_grant(monitored, model, revit):
    host = monitored()
    model.turns.append(reply(**APPROVE))
    calls = wall_calls(revit, 50)
    async with connect(host) as client:
        await unattended(client)
        first = unattended_card(await call(client, "call", **GRID_CALL))
        assert (await call(client, "confirm", **first, **AUTO))["monitor_reviewed"]
        for i in range(1, 4):
            batch = calls if i != 2 else [dict(e, derived=[]) for e in calls]
            result = await call(client, "call", calls=batch)
            assert result.get("monitor") == "builtin" and "code" not in result, result["text"]
            assert result["results"] == [dict(index=j, ids=[4242]) for j in range(1, 51)]
            assert len(model.requests) == 1 and not host.granted_runs
            await check_remaining(client, 20, 500 - i * 50)
        report = (await call(client, "status"))["unattended_report"]
        assert "150 built-in writes" in report["builtin_derived_unreviewed"]
        assert "100 with derived values" in report["builtin_derived_unreviewed"]


@pytest.mark.parametrize("left", [0, 1])
@pytest.mark.usefixtures("individual_entries")
async def test_builtin_limit_reviews_the_whole_crossing_card(monitored, model, revit, conversations, left):
    host = monitored()
    calls = wall_calls(revit, 3)
    model.turns.extend([reply(**APPROVE)] * 2)
    async with connect(host) as client, connect(host) as other:
        await unattended(client)
        await check_remaining(client, 0, 500)
        first = unattended_card(await call(client, "call", **GRID_CALL))
        await call(client, "confirm", **first, **AUTO)
        conversations[0].builtin_since_review = 497 - left
        assert (await call(client, "call", calls=calls))["monitor"] == "builtin"
        await check_remaining(client, 20, left)
        await check_remaining(other, 0, 500)
        crossed = await call(client, "call", calls=calls)
        assert crossed["monitor_reviewed"] and "monitor" not in crossed
        assert len(model.requests) == 2 and len(brief(model.requests[-1])["entries"]) == 3
        await check_remaining(client, 17, 500)
        assert (await call(client, "call", calls=calls))["monitor"] == "builtin"
        await check_remaining(client, 17, 497)
        assert len(model.requests) == 2


@pytest.mark.usefixtures("individual_entries")
async def test_concurrent_creating_batches_check_limit_in_write_order(monitored, model, revit, conversations):
    calls = wall_calls(revit, 2)
    model.turns.extend([reply(**APPROVE)] * 2)
    async with connect(monitored()) as client:
        await unattended(client)
        first = unattended_card(await call(client, "call", **GRID_CALL))
        await call(client, "confirm", **first, **AUTO)
        state, = conversations
        state.builtin_since_review = 498
        predecessor = state.order.reserve(state.write_lock)
        try:
            a = await call(client, "call", calls=calls, wait=False)
            b = await call(client, "call", calls=calls, wait=False)
            assert a["accepted"] and b["accepted"] and len(model.requests) == 1
        finally:
            state.order.retire(predecessor)
        assert (await collect(client, a))["monitor"] == "builtin"
        assert (await collect(client, b))["monitor_reviewed"]
        assert len(model.requests) == 2
        await check_remaining(client, 18, 500)


@pytest.mark.parametrize("prepare", [False, True])
async def test_preparation_and_after_review_restart_builtin_count(monitored, model, walls, prepare):
    model.turns.extend([reply(**APPROVE)] * 2)
    async with connect(monitored()) as client:
        await unattended(client)
        first = unattended_card(await call(client, "call", **GRID_CALL))
        await call(client, "confirm", **first, **AUTO)
        assert (await call(client, "call", **DERIVED))["monitor"] == "builtin"
        await check_remaining(client, 20, 499)
        result = await call(client, "code", **CODE, prepare=prepare)
        if prepare:
            assert (await collect(client, result))["prepared"]
        else:
            assert result["monitor"] == "after"
            await call(client, "review_tools")
        await check_remaining(client, 20 if prepare else 19, 500)


@pytest.mark.usefixtures("individual_entries")
async def test_intervening_review_restarts_builtin_count_only(monitored, model, revit, wall_by_id):
    host = monitored()
    calls = wall_calls(revit, 2)
    model.turns.extend([reply(**APPROVE)] * 2)
    async with connect(host) as client:
        await unattended(client)
        first = unattended_card(await call(client, "call", **GRID_CALL))
        await call(client, "confirm", **first, **AUTO)
        assert (await call(client, "call", **calls[0]))["monitor"] == "builtin"
        await check_remaining(client, 20, 499)
        assert (await call(client, "call", **COPY_WALL))["monitor_reviewed"]
        await check_remaining(client, 19, 500)
        host.granted_runs = 19
        assert (await call(client, "call", calls=calls))["monitor"] == "builtin"
        await check_remaining(client, 1, 498)
        report = (await call(client, "status"))["unattended_report"]
        assert report["builtin_derived_unreviewed"].startswith("3 built-in writes")


@pytest.mark.usefixtures("individual_entries")
async def test_large_batch_with_one_noncreating_write_still_renews(monitored, model, revit, wall_by_id):
    model.turns.extend([reply(**APPROVE)] * 2)
    async with connect(monitored()) as client:
        await unattended(client)
        first = unattended_card(await call(client, "call", **GRID_CALL))
        await call(client, "confirm", **first, **AUTO)
        batch = [*wall_calls(revit, 49), COPY_WALL]
        renewal = unattended_card(await call(client, "call", calls=batch))
        assert len(model.requests) == 1
        result = await call(client, "confirm", **renewal, **AUTO)
        assert result["monitor_reviewed"] and len(brief(model.requests[-1])["entries"]) == 50
        assert len(model.requests) == 2 and result["results"] == [dict(index=i, ids=[4242]) for i in range(1, 51)]
        await check_remaining(client, 20, 500)


async def test_careful_builtin_refused_in_unattended_batch(monitored, model, wall_by_id):
    model.turns.append(reply(**APPROVE))
    async with connect(monitored()) as client:
        await unattended(client)
        first = unattended_card(await call(client, "call", **GRID_CALL))
        await call(client, "confirm", **first, **AUTO)
        # Task book 31 M7: set_parameter on named ids is no longer careful; change_type still is.
        entry = dict(tool="change_type", params=dict(category="OST_Walls", type_id=42))
        result = await call(client, "call", calls=[DERIVED, entry])
        assert result.get("code") == "invalid_args" and "2 (change_type)" in result["text"]
        assert "card" not in result and len(model.requests) == 1 and len(Ledger().recent()) == 1


@pytest.mark.parametrize("kind", ["user", "owner"])
@pytest.mark.usefixtures("saving_cards")
@pytest.mark.usefixtures("individual_entries")
async def test_whole_unattended_batch_review(monitored, model, level_counts, kind):
    host = monitored(review_every_call=kind == "owner")
    async with connect(host) as client:
        await approve_code(client, model, autonomy=True)
        calls = [DERIVED, CALL if kind == "user" else GRID_CALL]
        model.turns.append(reply(**APPROVE))
        result = await call(client, "call", calls=calls)
        assert result.get("monitor_reviewed") and "derived_unreviewed" not in result, result["text"]
        assert len(model.requests) == 2 and len(brief(model.requests[-1])["entries"]) == 2
        assert (await call(client, "status"))["monitor"]["builtin"] == 0


@pytest.mark.parametrize("tool,params", [
    ("move_elements", dict(element_ids="42", x=100, y=0, z=0)),
    ("set_wall_constraints", dict(element_id=42, height=3600)),
    ("copy_elements", dict(element_ids="42", x=100, y=0, z=0)),
])
async def test_noncreating_writes_require_review(monitored, model, wall_by_id, revit, tool, params):
    model.turns.extend([reply(**APPROVE)] * 2)
    async with connect(monitored()) as client:
        await unattended(client)
        first = unattended_card(await call(client, "call", **GRID_CALL))
        assert (await call(client, "confirm", **first, **AUTO))["monitor_reviewed"]
        entry = dict(tool=tool, params=params)
        if tool == "copy_elements":
            result = await call(client, "call", calls=[*wall_calls(revit, 1), entry])
        else:
            result = await call(client, "call", **entry)
        assert result.get("monitor_reviewed") and len(model.requests) == 2, result["text"]
        if tool == "copy_elements":
            assert len(brief(model.requests[-1])["entries"]) == 2
        assert (await call(client, "status"))["monitor"]["builtin"] == 0


@pytest.mark.parametrize("kept", [True, False])
async def test_kept_user_pack_with_creating_name_requires_review(monitored, model, level_counts, kept):
    host = monitored()
    port = host.h.ports.revit
    port.store.solidify(name="create_wall", code="return 1;", description="A user pack.")
    if kept:
        port.new_tools.trust(port.store, "create_wall")
    model.turns.extend([reply(**APPROVE)] * 2)
    async with connect(host) as client:
        await unattended(client)
        first = unattended_card(await call(client, "call", **GRID_CALL))
        assert (await call(client, "confirm", **first, **AUTO))["monitor_reviewed"]
        done = await call(client, "call", tool="create_wall", params={}, expect=LEVELS_UNCHANGED)
        status = await call(client, "status")
        assert status["monitor"]["builtin"] == 0
        if kept:
            # Task book 29 K6: the designer's keep is an approval of these bytes, never a built-in.
            assert done["monitor"] == "tool_approved" and done["monitor_evidence_id"] == "designer:kept", done
            assert len(model.requests) == 1 and status["monitor"]["tool_approved"] == 1
        else:
            assert done.get("monitor_reviewed") and len(model.requests) == 2, done
            assert status["monitor"]["tool_approved"] == 0


async def test_current_selection_still_requires_review(monitored, selection, model):
    model.turns.extend([reply(**APPROVE)] * 2)
    async with connect(monitored()) as client:
        await unattended(client)
        first = unattended_card(await call(client, "call", **GRID_CALL))
        assert (await call(client, "confirm", **first, **AUTO))["monitor_reviewed"]
        result = await call(client, "call", tool="move_elements", params=dict(x=10, y=0, z=0))
        assert result.get("monitor_reviewed") and len(model.requests) == 2, result["text"]
        assert (await call(client, "status"))["monitor"]["builtin"] == 0


async def test_project_grant_still_reviews_derived_builtins(monitored, model):
    host = monitored()
    host.project_grants.allow(project_from_roots([URI], str), "Designer")
    model.turns.append(reply(**APPROVE))
    async with designer(host, accepting([]), uris=[URI]) as client:
        assert (await call(client, "call", **GRID_CALL))["granted"] and not model.requests
        assert (await call(client, "call", **DERIVED))["monitor_reviewed"] and len(model.requests) == 1
        assert (await call(client, "status"))["monitor"]["builtin"] == 0
