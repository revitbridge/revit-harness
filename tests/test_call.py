"""Structured calls through the public CLI and MCP against the TCP fake."""
import hashlib
import json
from pathlib import Path

import pytest
import yaml
from mcp import types
from revit_bridge.evidence.ledger import Ledger

from revit_harness.trace import ObservedModels
from tests.fake_revit import FakeRevit, SNAPSHOT_RESULT, model_handler
from tests.test_command_line import cli, writes
from tests.test_engine import data
from tests.test_mcp_server import anyio_backend, call, connect, server
from tests.fake_revit import WALL


PARAMS = {**WALL, "type_name": "OST_Walls-TypeA"}


@pytest.fixture(autouse=True)
def no_models(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("A structured call touched the model port")

    for method in ("resolve", "resolve_entry", "stream"):
        monkeypatch.setattr(ObservedModels, method, unexpected)


def test_cli_call(cli, revit, monkeypatch):
    monkeypatch.delenv("LLM_API_KEY")
    arguments = [arg for key, value in PARAMS.items() for arg in ("--param", f"{key}={value}")]
    out = cli("call", "create_wall", *arguments, "--task", "One wall", "--json")
    assert out.code == 0, out.err
    card, = data(out.events, "spec")
    bindings = {b["name"]: b for b in card["spec"]["parameters"]}
    assert bindings["height"]["source"] == "designer" and bindings["height"]["evidence"] == "call:height=3000"
    assert bindings["type_name"]["evidence"].startswith("result:") and "call:type_name=" in card["card"]
    assert data(out.events, "execution")[0]["validation"]["passed"] and not data(out.events, "usage")
    report = "".join(data(out.events, "token"))
    assert "4242" in report
    assert [line for line in report.splitlines() if line.startswith("count_delta:")] == [
        "count_delta: passed - OST_Walls: before 1, after 2, delta 1, expected 1"]
    row, = Ledger().recent()
    assert row["confirmed_by"] == "designer:cli-call" and row["params"] == {k: b["value"] for k, b in bindings.items()}
    assert "top_level_name" not in row["params"]
    assert len(writes(revit)) == 1


@pytest.mark.parametrize("tool,params,code,detail", [
    ("unknown", {}, 2, "unknown tool"), ("create_wall", {}, 2, "missing required"),
    ("create_wall", {**PARAMS, "other": 0}, 2, "undeclared"),
    ("create_wall", {**PARAMS, "height": "3000"}, 2, "expects double"),
    ("create_wall", {**PARAMS, "height": True}, 2, "expects double"),
    ("create_wall", {**PARAMS, "level_name": "Missing"}, 3, '["L1","L2"]'),
    ("move_elements", {"x": 50, "y": 0, "z": 0}, 6, "explicit element IDs"),
    ("delete_selected", {}, 6, "explicit element IDs"),
])
def test_cli_rejects_before_issue(cli, revit, tool, params, code, detail):
    out = cli("call", tool, "--params-json", "-", "--json", stdin=json.dumps(params))
    assert out.code == code and detail in out.err
    if code == 2:
        assert "Declared parameters:" in out.err
    assert not writes(revit) and not Ledger().recent()


def test_normalize_fresh_choice_and_dry_run(cli, revit, tmp_path):
    path = tmp_path / "params.json"
    path.write_text(json.dumps({**PARAMS, "level_name": "l 1"}), encoding="utf-8")
    out = cli("call", "create_wall", "--params-json", str(path), "--dry-run", "--json")
    card, = data(out.events, "spec")
    level = next(b for b in card["spec"]["parameters"] if b["name"] == "level_name")
    assert out.code == 0 and level["value"] == "L1" and "l 1" in card["card"]
    assert card["inputs"]["level_name"] == {"value": "l 1", "source": "designer", "evidence": "call:level_name=l 1"}
    assert level["evidence"].startswith("result:") and not writes(revit) and not Ledger().recent()


@pytest.mark.parametrize("tool", ["select_in_box", "set_section_box"])
def test_structured_box_call_with_explicit_corners(cli, tool):
    corners = {"corner1_mm": "0,0,0", "corner2_mm": "900,900,900"}
    out = cli("call", tool, "--params-json", "-", "--json", stdin=json.dumps(corners))
    assert out.code == 0, out.err
    assert data(out.events, "execution")[0]["success"]
    row, = Ledger().recent()
    assert row["tool"] == tool and corners.items() <= row["params"].items()


def test_changelog_records_box_call_fix():
    changelog = (Path(__file__).resolve().parents[1] / "CHANGELOG.md").read_text(encoding="utf-8")
    fixes = "\n".join(section.split("\n##", 1)[0] for section in changelog.split("### Fixed\n")[1:])
    assert any(all(term in entry for term in ("`call`", "`select_in_box`", "`set_section_box`", "corners"))
               for entry in fixes.split("\n- "))
    assert "Selection receipts lack" not in fixes


def test_ambiguous_choice_lists_twenty_and_exact_wins(cli, revit):
    original = revit.handler
    names = ["L1", "l1", *(f"Other{i}" for i in range(25))]

    def levels(request):
        if "CategoryNames" in request.get("params", {}).get("code", ""):
            rows = [{"Name": n, "Id": i, "ElevationMm": i * 100} for i, n in enumerate(names, 1)]
            return FakeRevit.code_result(request["id"], {**SNAPSHOT_RESULT, "Levels": rows})
        return original(request)

    revit.handler = levels
    args = ("call", "create_wall", "--params-json", "-", "--dry-run")
    ambiguous = cli(*args, stdin=json.dumps({**PARAMS, "level_name": "l 1"}))
    assert ambiguous.code == 3 and "ambiguous" in ambiguous.err
    assert json.loads(ambiguous.err.split("Valid values: ")[1]) == names[:20]
    exact = cli(*args, stdin=json.dumps(PARAMS))
    assert exact.code == 0 and not writes(revit)


def test_cli_typed_flags_and_explicit_ids(cli, revit):
    out = cli("call", "create_level", "--param", "name=002", "--param", "elevation=+3.5",
              "--param", "create_plan_view=false", "--dry-run", "--json")
    values = {b["name"]: b["value"] for b in data(out.events, "spec")[0]["spec"]["parameters"]}
    assert values == {"name": "002", "elevation": 3.5, "create_plan_view": False}
    original = revit.handler

    def by_id(request):
        if "var ids = new ElementId[]" in request.get("params", {}).get("code", ""):
            return FakeRevit.code_result(request["id"], {"document_id": "project", "items": [{"id": 101}, {"id": 102}]})
        return original(request)

    revit.handler = by_id
    out = cli("call", "move_elements", "--params-json", "-", "--dry-run", "--json",
              stdin=json.dumps({"x": 1, "y": 0, "z": 0, "element_ids": "101,102"}))
    assert out.code == 0 and "call:element_ids=101,102" in out.out
    unknown = cli("call", "move_elements", "--params-json", "-", stdin=json.dumps({
        "x": 1, "y": 0, "z": 0, "element_ids": "101,999"}))
    assert unknown.code == 3 and "Valid values:" in unknown.err


def test_cli_deletion_with_and_without_dry_run(cli, revit):
    revit.handler = model_handler(walls_after=0, result={"Status": "Deleted", "Count": 1})
    args = ("call", "delete_elements_by_category", "--param", "category=OST_Walls", "--param", "delta=-1", "--json")
    preview = cli(*args, "--dry-run")
    assert preview.code == 0 and not data(preview.events, "execution") and not Ledger().recent()
    result = cli(*args)
    assert result.code == 0 and data(result.events, "execution")[0]["success"]
    row, = Ledger().recent()
    assert row["confirmed_by"] == "designer:cli-call" and row["params"]["delta"] == -1


@pytest.mark.parametrize("raw", ["1e3", "1_000", "\u0661", "inf", "-Infinity", "nan", "0x10", ".5", "1.", " 3"])
def test_cli_rejects_non_decimal_flag(raw, cli, revit):
    out = cli("call", "create_level", "--param", "name=L3", "--param", "elevation=" + raw)
    assert out.code == 2 and "plain ASCII decimal" in out.err
    assert not revit.requests and not Ledger().recent()


@pytest.mark.parametrize("token,reason", [
    ("1e3", "plain ASCII decimal"), ("NaN", "plain ASCII decimal"),
    ('12, "elevation": 34', "Duplicate parameter 'elevation'"),
])
def test_cli_rejects_invalid_json_params_file(token, reason, cli, tmp_path, revit):
    path = tmp_path / "params.json"
    path.write_text('{"name":"L3","elevation":' + token + '}', encoding="utf-8")
    out = cli("call", "create_level", "--params-json", str(path))
    assert out.code == 2 and reason in out.err
    assert not revit.requests and not Ledger().recent()


def test_read_only_and_failed_validation(cli, revit):
    out = cli("call", "query_levels", "--dry-run", "--json")
    assert out.code == 0 and data(out.events, "execution")[0]["result"][1]["Name"] == "L2"
    assert not data(out.events, "spec") and not writes(revit)
    revit.handler = model_handler(walls_after=1)
    out = cli("call", "create_wall", "--params-json", "-", stdin=json.dumps(PARAMS))
    assert out.code == 4 and "count_delta: failed" in out.out and len(writes(revit)) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("mode,who", [("ask", "designer:mcp-call"), ("auto", "designer:mcp-call-auto"),
                                     ("client", "designer:mcp-call-client"), ("never", None)])
async def test_mcp_call(server, revit, monkeypatch, mode, who):
    prompts = []
    if mode in ("ask", "client"):
        monkeypatch.setenv("AUTO_RUN_EXCLUDE", "create_wall")

    async def accept(ctx, params):
        prompts.append(params.message)
        return types.ElicitResult(action="accept", content={"yes": True})

    async with connect(server(mode), accept) as client:
        result = await call(client, "call", tool="create_wall", params=PARAMS, task="One wall")
        assert result["usage"] == [] and result["card"]["spec"]["task"] == "One wall"
        if who:
            assert result["execution"]["success"] and "4242" in result["text"]
            assert len(writes(revit)) == 1 and Ledger().recent()[0]["confirmed_by"] == who
        else:
            assert result["confirm"]["reason"] == "never" and not writes(revit) and not Ledger().recent()
        if mode == "ask":
            prompt, = prompts
            lines = prompt.splitlines()
            assert '  level_name = "L1"' in lines and "  height = 3000 mm" in lines and "Task: One wall" in lines
            assert "  structural = false (default, not set by the request)" in lines
            assert '  top_level_name = "" (default, not set by the request)' in lines
        else:
            assert not prompts


@pytest.mark.anyio
@pytest.mark.parametrize("tool,params", [
    ("delete_elements", {"element_ids": "101"}), ("delete_selected", {}),
    ("delete_elements_by_category", {"category": "OST_Walls", "delta": -1}),
    ("create_wall", PARAMS), ("CREATE_WALL", PARAMS),
])
async def test_mcp_auto_excludes_before_revit(tool, params, server, monkeypatch, revit):
    monkeypatch.setenv("AUTO_RUN_EXCLUDE", "Create_Wall")
    host = server("auto")
    async with connect(host) as client:
        result = await call(client, "call", tool=tool, params=params)
    assert result["confirm"] == {"allowed": False, "reason": "excluded_tool"}
    assert not revit.requests and not Ledger().recent() and host.budget.used == 0


@pytest.mark.anyio
@pytest.mark.parametrize("count", [60, 61])
async def test_mcp_call_ask_prompt_limits(count, server):
    host = server()
    store = host.h.ports.revit.store
    path = store.path_of("create_level")
    pack = yaml.safe_load(path.read_text(encoding="utf-8"))
    parameters = pack["parameters"]
    parameters.extend({"name": f"p{i}", "type": "string", "default": "abc"}
                      for i in range(count - len(parameters)))
    store.user_dir.mkdir(parents=True, exist_ok=True)
    (store.user_dir / path.name).write_text(yaml.safe_dump(pack), encoding="utf-8")
    name = "a" * 201
    prompts = []

    async def decline(ctx, params):
        prompts.append(params.message.splitlines())
        return types.ElicitResult(action="decline")

    async with connect(host, decline) as client:
        result = await call(client, "call", tool="create_level", params={"name": name, "elevation": 6000})
    if count == 60:
        lines, = prompts
        digest = hashlib.sha256(name.encode()).hexdigest()[:8]
        assert f'  name = "{name[:200]}" ... (201 characters, sha256 {digest})' in lines
        assert "  create_plan_view = false (default, not set by the request)" in lines
        assert sum(line.startswith("  ") for line in lines) == count
        assert result["confirm"]["reason"] == "declined"
    else:
        assert not prompts and result["confirm"]["reason"] == "prompt_unsafe"
    assert not Ledger().recent()


@pytest.mark.anyio
async def test_mcp_ask_decline_keeps_card_pending(server, revit):
    async def decline(ctx, params):
        return types.ElicitResult(action="decline")

    async with connect(server(), decline) as client:
        result = await call(client, "call", tool="create_wall", params=PARAMS)
        pending = await call(client, "status", session_id=result["session_id"])
        assert result["confirm"]["reason"] == "declined"
        assert pending["card"]["spec"] == result["card"]["spec"] and not writes(revit)


@pytest.mark.anyio
async def test_mcp_call_budget(server, revit):
    async with connect(server("auto", auto_budget=1)) as client:
        bad = await call(client, "call", tool="create_wall", params={**PARAMS, "level_name": "Missing"})
        assert bad["code"] == "invalid_choice"
        read = await call(client, "call", tool="query_levels", params={})
        assert read["execution"]["success"] and read["usage"] == []
        assert (await call(client, "status"))["auto"]["used"] == 0
        assert (await call(client, "call", tool="create_wall", params=PARAMS))["execution"]["success"]
        denied = await call(client, "call", tool="create_wall", params=PARAMS)
        assert denied["confirm"]["reason"] == "auto_budget"
        assert (await call(client, "status"))["auto"] == {"budget": 1, "used": 1}
        assert len(writes(revit)) == 1
