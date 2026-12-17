"""Unattended built-in creating tools retain validation, grant accounting and evidence."""
from pathlib import Path

import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import mcp_server
from revit_harness.mcp_server import MAX_GRANTED_RUNS
from revit_harness.project_grants import project_from_roots
from tests.fake_revit import WALL
from tests.test_autonomy import AUTO, IDENTITY, unattended, unattended_card
from tests.test_clients import GRID_CALL
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, DERIVED, brief, monitored, reply
from tests.test_project_grants import URI, designer
from tests.test_template_review import CALL, approve_code
from tests.test_write_code import LEVELS_UNCHANGED, call, compiling, level_counts


pytestmark = pytest.mark.anyio


def test_builtin_review_and_planning_contracts_are_documented():
    for name in ("CLAUDE.md", "README.md", "CHANGELOG.md"):
        text = (Path(__file__).resolve().parents[1] / name).read_text(encoding="utf-8")
        for term in ('monitor: "builtin"', "1-50", "review_waited_s", "write_s_per_entry", "judged: false",
                     "dependency_failed", "expect_mismatch"):
            assert term in text, (name, term)
        if name != "CHANGELOG.md":
            assert "built-in creating tools" in text and "CREATING_BUILTINS" in text and "mcp_server.py" in text


def test_creating_builtins_match_pinned_bridge(local):
    installed = {p.name for p in local.store.list_tools() if local.pack_origin(p.name)[0] == "builtin"}
    creating = mcp_server.CREATING_BUILTINS
    assert len(creating) == 24 and creating <= installed
    assert creating == {name for name in installed if name.startswith("create_")} | {"place_family_instance"}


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


async def test_ordinary_walls_spend_grant_and_keep_entry_evidence(monitored, model, revit):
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
        assert "monitor_reviewed" not in result and host.granted_runs == MAX_GRANTED_RUNS == 20
        assert all("agent:derived" in str(e["lines"]) for e in result["card"]["entries"])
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
                    *(e["execution"] for e in result["results"])]:
            assert row["monitor"] == "builtin" and row["derived_unreviewed"] == ["start_y", "end_y"]
        renewal = unattended_card(await call(client, "call", calls=calls[:2]))
        assert (await call(client, "confirm", **renewal, **AUTO))["monitor_reviewed"]
        assert [len(brief(r)["entries"]) for r in model.requests] == [1, 2]
        assert not host.granted_runs


@pytest.fixture
def wall_by_id(revit):
    original = revit.handler

    def by_id(request):
        if "var ids = new ElementId[]" in request.get("params", {}).get("code", ""):
            wall = {"id": 42, "category": "OST_Walls", "is_type": False}
            return revit.code_result(request["id"], {"document_id": "doc-1", "items": [wall]})
        return original(request)

    revit.handler = by_id


@pytest.mark.parametrize("kind", ["careful", "user", "owner"])
async def test_whole_unattended_batch_review(monitored, model, level_counts, wall_by_id, kind):
    host = monitored(review_every_call=kind == "owner")
    async with connect(host) as client:
        await approve_code(client, model, autonomy=True)
        entry = dict(tool="set_parameter", params=dict(parameter_name="Comments", value="Checked", element_ids="42"))
        calls = [DERIVED, {"careful": entry, "user": CALL, "owner": GRID_CALL}[kind]]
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


async def test_kept_user_pack_with_creating_name_requires_review(monitored, model, level_counts):
    host = monitored()
    port = host.h.ports.revit
    port.store.solidify(name="create_wall", code="return 1;", description="A user pack.")
    port.new_tools.trust(port.store, "create_wall")
    model.turns.extend([reply(**APPROVE)] * 2)
    async with connect(host) as client:
        await unattended(client)
        first = unattended_card(await call(client, "call", **GRID_CALL))
        assert (await call(client, "confirm", **first, **AUTO))["monitor_reviewed"]
        done = await call(client, "call", tool="create_wall", params={}, expect=LEVELS_UNCHANGED)
        assert done.get("monitor_reviewed") and len(model.requests) == 2, done
        assert (await call(client, "status"))["monitor"]["builtin"] == 0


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
