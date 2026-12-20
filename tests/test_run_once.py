"""One-off writes, unit counts, and the public MCP contract."""
import pytest
from revit_bridge.evidence.ledger import Ledger

from tests.test_run_first import CODE as WALL_CODE, begin_autonomy, waiting_monitor, walls
from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_grants_and_review import accepting
from tests.test_late_forms import conversations
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, REJECT, brief, monitored, reply
from tests.test_parameterize import param
from tests.test_write_code import ARGS, LEVELS_UNCHANGED, call, checked, compiling, level_counts, publication, ran


pytestmark = pytest.mark.anyio
BODY = "// LabelMarker\nvar p = new XYZ(1200, 2200, 3300);\nreturn p.X;"
ONCE = dict(ARGS, code=BODY, parameters=[], expect=LEVELS_UNCHANGED)


@pytest.mark.parametrize("name", ["create_wall", "pending_columns", "levelbyname"])
async def test_run_once_refuses_reserved_labels(monitored, model, name):
    host = monitored(hide_tools=["create_wall"])
    port = host.h.ports.revit
    port.store.solidify(name="place_columns", code="return 17;", description="Place columns.")
    port.new_tools.add(name="pending_columns", code="return 1;", task="Place columns", description="Place columns.")
    async with connect(host) as client:
        done = await call(client, "code", **dict(ONCE, single_use=True, name=name))
        assert done.get("code") == "name_taken" and not model.requests, done
        if name == "create_wall":
            assert done["text"] == f"The name {name} is not available. Call harness_code with another name."
        else:
            assert done["text"] == f"The name {name} is not available for a single_use write. Omit name or use another."


async def test_deferred_rejection_uses_only_run_once_identity(monitored, walls, monkeypatch, conversations):
    host = monitored()
    label = "stage_one"
    host.excluded = {label}
    _, release = waiting_monitor(monkeypatch, REJECT)
    async with connect(host) as client:
        await begin_autonomy(client, monkeypatch)
        try:
            done = await call(client, "code", **dict(WALL_CODE, single_use=True, name=label))
            assert done.get("monitor") == "after", done
        finally:
            release.set()
        await call(client, "review_tools")
        status = await call(client, "status")
        row = status["unattended_report"]["runs"][-1]
        assert row["label"] == label and row["tool"].startswith("run_once_")
        assert status["ran_before_review"][0]["tool"] == row["tool"]
        state = conversations[-1]
        assert label not in state.template_revocations and label not in state.code_rejections
        assert row["tool"] not in state.board.tools and label not in state.board.tools


async def test_run_once_keeps_review_and_evidence_only(monitored, model, revit, level_counts):
    host = monitored()
    port = host.h.ports.revit
    port.store.solidify(name="another_stage", code="return 42;", description=ARGS["description"])
    port.new_tools.add(name="another_stage", code="return 42;", task=ARGS["task"], description=ARGS["description"])
    files = {p: p.read_bytes() for p in port.store.user_dir.iterdir()}
    registry = port.new_tools.file.path.read_bytes()
    request = {k: v for k, v in ONCE.items() if k != "name"}
    request["considered"] = [*ARGS["considered"], "another_stage: This reads a different point entirely.",
                             "delete_elements: No elements are deleted here."]
    model.turns.extend([reply(**APPROVE), reply(match=None, why="Different action.")])
    async with connect(host) as client:
        await unattended(client)
        card = await call(client, "code", **request, single_use=True)
        assert card["state"] == "card", str(card)
        assert "Save as tool" not in str(card) and "Run once" in str(card), card
        done = await call(client, "confirm", **unattended_card(card), **AUTO)
        receipt = done["execution"]
        assert receipt["success"] and receipt["checks"][0]["passed"] and "saved_tool" not in receipt
        assert "Run once and not saved." in done["text"] and "new_tools" not in done
        assert Ledger().get(receipt["evidence_id"])["success"] and checked(revit) and len(ran(revit)) == 1
        status = await call(client, "status")
        row, = status["unattended_report"]["runs"]
        assert row["task"] == ARGS["task"] and row["checks"] == receipt["checks"]
        assert [r["name"] for r in status["tools_to_review"]] == ["another_stage"]
        assert not status["tool_changes"] and not host.saves.active
    review = brief(model.requests[0])
    assert all(brief(r)["operation"] == "compare" for r in model.requests[1:])
    assert review["operation"] == "review" and not review["saving_as_tool"] and not review["single_use"]
    assert port.new_tools.file.path.read_bytes() == registry
    assert {p: p.read_bytes() for p in port.store.user_dir.iterdir()} == files


async def test_fixed_units_on_publication(monitored, model, compiling):
    declared = True
    host = monitored(no_chat_approval=True)
    names = [f"floor_{i}_height" for i in range(1, 4)]
    params = [dict(name=n, type="int", default=200 + i) for i, n in enumerate(names)]
    values = ["{" + n + "}" for n in names] if declared else [str(p["default"]) for p in params]
    code = "// LabelMarker\nreturn new XYZ(" + ", ".join(values) + ");"
    async with connect(host, accepting([])) as client:
        result = await call(client, "code", **dict(ARGS, code=code, parameters=params if declared else []))
        assert "execution" in result, result["text"]
        saved = await publication(client, result)
        assert saved["saved"] and host.h.ports.revit.new_tools.pending()[0].get("fixed_units") == "floor_N_height", str(saved)
        change = (await call(client, "status"))["tool_changes"][0]
        assert change["note"] == ("This tool fixes the number of floor_N_height units. For a model with another "
                                  "number it cannot be used; a tool for one unit, called once per unit, can.")
        for query in (dict(names=[ARGS["name"]]), dict(query="label", detail="brief"), dict(query="label")):
            rows = (await call(client, "tools", **query))["tools"]
            assert next(r for r in rows if r["name"] == ARGS["name"])["fixed_units"] == "floor_N_height"
