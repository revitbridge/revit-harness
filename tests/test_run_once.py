"""One-off writes, unit counts, and the public MCP contract."""
from pathlib import Path

import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import guides, new_tools
from tests.test_after_review import CODE as WALL_CODE, begin_autonomy, waiting_monitor, walls
from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_grants_and_review import accepting
from tests.test_late_forms import conversations
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, REJECT, brief, monitored, reply
from tests.test_parameterize import param
from tests.test_extraction import idle
from tests.test_write_code import (
    ARGS, LEVEL_DELETED, LEVELS_UNCHANGED, call, checked, compiling, level_counts, publication, ran,
)


pytestmark = pytest.mark.anyio
BODY = "// LabelMarker\nvar p = new XYZ(1200, 2200, 3300);\nreturn p.X;"
ONCE = dict(ARGS, code=BODY, parameters=[], expect=LEVELS_UNCHANGED)


@pytest.mark.parametrize("name", ["place_columns", "pending_columns", "create_wall", "LevelByName", "levelbyname"])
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


async def test_run_once_keeps_installed_failure_and_review(monitored, model, level_counts, revit):
    host = monitored()
    host.grants.add("*")
    name = "place_columns"
    entry = dict(tool=name, params={}, expect=LEVELS_UNCHANGED)
    async with connect(host, accepting([])) as client:
        host.h.ports.revit.store.solidify(name=name, code=ARGS["code"], parameters=ARGS["parameters"],
                                         description=ARGS["description"])
        host.h.ports.revit.new_tools.add(name=name, code=ARGS["code"], task=ARGS["task"],
                                        description=ARGS["description"])
        model.turns.append(reply(**APPROVE))
        assert (await call(client, "call", **entry))["monitor_reviewed"]
        failed = await call(client, "call", **dict(entry, expect=LEVEL_DELETED))
        assert failed["code"] == "expect_mismatch" and failed["monitor"] == "tool_approved"  # task book 29 K6
        original = host.previous_failures[name, revit.document_id]
        model.turns.extend([reply(**APPROVE), reply(match=None, why="Different action."), reply(**APPROVE)])
        once = await call(client, "code", **dict(ONCE, single_use=True, name="stage_one",
                          considered=[*ARGS["considered"], "place_columns: This checks a different point."]))
        assert once.get("execution", {}).get("success"), once
        assert host.previous_failures[name, revit.document_id] == original
        row = (await call(client, "status"))["unattended_report"]["runs"][-1]
        review = brief(model.requests[1])
        assert row["tool"].startswith("run_once_") and row["label"] == "stage_one"
        assert review["tool"] == row["tool"] and "stage_one" not in str(review)
        await idle(host)
        reviewed = await call(client, "call", **entry)
        assert reviewed["monitor_reviewed"] and brief(model.requests[-1])["previous_failure"]


@pytest.mark.parametrize("reject", [False, True])
async def test_run_once_label_only_on_card_and_report(monitored, model, level_counts, revit, conversations, reject):
    host = monitored()
    model.turns.append(reply(**(REJECT if reject else APPROVE)))
    async with connect(host) as client:
        await unattended(client)
        card = await call(client, "code", **dict(ONCE, name="stage_one", expect=LEVEL_DELETED, single_use=True))
        spec = card["card"]["spec"]
        identity = "run_once_" + new_tools.code_digest(spec["action"]["code"])[:12]
        assert spec["save"]["name"] == identity and spec["label"] == "stage_one"
        assert "stage_one" in card["card"]["card"]
        result = await call(client, "confirm", **unattended_card(card), **AUTO)
        assert brief(model.requests[-1])["tool"] == identity
        state = conversations[-1]
        if reject:
            assert result["code"] == "monitor_rejected"
            assert identity in state.code_rejections and "stage_one" not in state.code_rejections
            assert "stage_one" not in state.template_revocations and not host.previous_failures
        else:
            assert result["code"] == "expect_mismatch"
            assert set(host.previous_failures) == {(identity, revit.document_id)}
            assert (await call(client, "status"))["unattended_report"]["runs"][-1]["label"] == "stage_one"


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


@pytest.mark.parametrize("fields", [{}, {"single_use": False}, {"single_use": True}])
async def test_new_code_runs_once_by_default(monitored, level_counts, model, fields):
    host = monitored()
    async with connect(host, accepting([])) as client:
        request = {k: v for k, v in ONCE.items() if k != "name"}
        done = await call(client, "code", **request, **fields)
        assert done.get("execution", {}).get("success") and "saved_tool" not in done["execution"], done
        assert not host.h.ports.revit.new_tools.pending() and not host.saves.active and not model.requests
        assert (await call(client, "code", task="Inspect", code=BODY, probe=True, single_use=True,
                           replaces="ignored"))["rolled_back"]


@pytest.mark.parametrize("field", ["prepare", "replaces"])
async def test_single_use_does_not_override_saves(monitored, field, compiling):
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        error = await call(client, "code", **ONCE, single_use=True, **{field: True if field == "prepare" else "other"})
        if field == "prepare":
            error = await call(client, "result", id=error["id"], wait_s=3)
        assert error["code"] == "scene_literal" and "single_use" not in error["text"], error


@pytest.mark.parametrize("single_use", [False, True])
async def test_legacy_code_saves_without_discovery(monitored, model, level_counts, single_use):
    host = monitored(no_chat_approval=True)
    async with connect(host, accepting([])) as client:
        if single_use:
            request = {k: v for k, v in ONCE.items() if k != "name"}
            result = await call(client, "code", **request, single_use=True)
            assert result.get("execution", {}).get("success"), result
            assert "saved_tool" not in result["execution"] and not host.h.ports.revit.new_tools.pending()
            refused = await call(client, "code", **ONCE, single_use=True, replaces="other")
            assert refused["code"] == "invalid_args" and "single_use and replaces" in refused["text"]
        else:
            result = await call(client, "code", **ARGS, single_use=False)
            assert (await publication(client, result))["saved"]
    assert not model.requests and not host.h.ports.revit.new_tools.file.path.with_name("run_history.jsonl").exists()


async def test_run_once_still_checks_installed_body(monitored, model, compiling):
    host = monitored()
    host.h.ports.revit.store.solidify(name="already_installed", code=BODY, description=ARGS["description"])
    async with connect(host) as client:
        refused = await call(client, "code", **ONCE, single_use=True)
        assert refused["code"] == "duplicate_code" and not model.requests


STRUCTURE_TASKS = [
    "Create 72 structural columns, 114 beams, 4 floor slabs, and 4 floor openings",
    "Correct all structural column top offsets to 0 mm",
    "Correct KZ-500x500 column top offsets to 0 mm",
]


@pytest.mark.parametrize("task", STRUCTURE_TASKS)
async def test_run_once_builtin_matches_are_advisory(server, compiling, task):
    host = server()
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", task=task, description=task + ".", code=BODY, considered=[])
        assert done.get("execution", {}).get("success"), done
        names = done["builtin_alternatives"]
        assert 1 <= len(names) <= 3 and len(names) == len(set(names))
        assert all(host.h.ports.revit.pack_origin(n)[0] == "builtin" for n in names)


@pytest.mark.parametrize("pending", [False, True])
async def test_run_once_user_match_still_refused(server, compiling, pending):
    host = server()
    port = host.h.ports.revit
    task = STRUCTURE_TASKS[1]
    tool = dict(name="fix_column_offsets", description=task + ".", code="return 42;")
    port.store.solidify(**tool)
    if pending:
        port.new_tools.add(**tool, task=task)
    async with connect(host) as client:
        refused = await call(client, "code", task=task, description=task + ".", code=BODY, considered=[])
        assert refused["code"] == "similar_tools" and refused["text"].startswith("Call it with harness_call")
        assert [t["name"] for t in refused["errors"][0]["candidates"]] == [tool["name"]]
        for reason in ("", "  ", "fix_column_offsets: "):
            assert (await call(client, "code", task=task, code=BODY, considered=[reason]))["code"] == "similar_tools"
        for reason in ("curves", "fix_column_offsets: x", "why: curves"):
            allowed = await call(client, "code", task=task, code=BODY, considered=[reason])
            assert allowed["code"] == "ask_in_chat"


async def test_run_once_alternatives_on_confirmation_only(server, compiling):
    from tests.test_chat_approval import asked

    host = server()
    async with connect(host) as client:
        card = await call(client, "code", task=STRUCTURE_TASKS[0], description="Place the structure.",
                          code=BODY, considered=[])
        assert "builtin_alternatives" not in card
        done = await call(client, "confirm", **asked(card), designer_reply="Yes")
        assert "create_floor" in done["builtin_alternatives"]


def test_run_once_still_refuses_exact_builtin_body(local):
    from revit_harness import written_code

    pack = local.store.load("create_wall")
    result = written_code._guard(local, dict(name="run_once_123", run_once=True, code=pack.code_template,
                                            template=pack.code_template, considered=[], task=STRUCTURE_TASKS[0],
                                            description="Create a wall."), client=True)
    assert result.result["error"] == "duplicate_code"


def test_repeating_unit_advice():
    guide = guides.catalogue["planning"]
    assert ("Split the task by kind of element. Send one kind per call: the tool and a rows table with what varies "
            "(type, position, levels).") in guide.rules
    assert ("No tool for a kind: write harness_code for ONE element with parameters and pass rows. It becomes a "
            "tool. Write a larger body only when one element cannot express the work, and say why in context.") in guide.rules
    assert all(name in " ".join(guide.rules) for name in ("LevelElements", "CopyToLevel", "TopsNotAtALevel"))
    for name in ("CLAUDE.md", "README.md", "CHANGELOG.md"):
        text = (Path(__file__).parents[1] / name).read_text(encoding="utf-8")
        for term in ("run_history.jsonl", "next_tools", "CopyToLevel", "fixed_units", "report: 'full'", "other_documents", "notices"):
            assert term in text, (name, term)


@pytest.mark.parametrize("names,expected", [
    (["LevelF1Name", "LevelF2Name", "LevelF3Name"], "LevelFNName"),
    (["level_2_elevation", "level_3_elevation", "level_4_elevation"], "level_N_elevation"),
    (["bay3_row01", "bay3_row10", "bay3_row11"], "bay3_rowN"),
    (["bay1_row1", "bay2_row2", "bay3_row3"], None),
    (["grid_x_mm", "grid_y_mm"], None),
    (["beam_width", "beam_depth", "door_height"], None),
    (["floor1", "floor2"], None),
])
def test_fixed_units(names, expected):
    assert new_tools.fixed_units([{"name": n} for n in names]) == expected


@pytest.mark.parametrize("declared", [True, False])
async def test_fixed_units_on_publication(monitored, model, compiling, declared):
    host = monitored(no_chat_approval=True)
    names = [f"floor_{i}_height" for i in range(1, 4)]
    params = [dict(name=n, type="int", default=200 + i) for i, n in enumerate(names)]
    values = ["{" + n + "}" for n in names] if declared else [str(p["default"]) for p in params]
    code = "// LabelMarker\nreturn new XYZ(" + ", ".join(values) + ");"
    if not declared:
        model.turns.append(reply(parameters=[param(n, "int", i) for i, n in enumerate(names, 1)], leave=[]))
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


async def test_fixed_units_stay_out_of_select(monitored, model):
    host = monitored()
    params = [dict(name=f"floor{i}", type="int", default=i) for i in range(1, 4)]
    host.h.ports.revit.store.solidify(name="three_floors", description="Build floors.", parameters=params,
                                      code="return new[] { {floor1}, {floor2}, {floor3} };")
    model.turns.append(reply(picks=[dict(name="three_floors", why="This tool creates the requested floors.")]))
    async with connect(host) as client:
        result = await call(client, "tools", task="Build three floors")
        assert result["tools"][0]["fixed_units"] == "floorN"
        catalogue = brief(model.requests[-1])["catalogue"]
        assert "fixed_units" not in next(r for r in catalogue if r["name"] == "three_floors")
