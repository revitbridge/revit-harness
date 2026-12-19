"""Structured calls through the public CLI and MCP against the TCP fake."""
import hashlib
import json
import os
from pathlib import Path

import pytest
import yaml
from mcp import types
from revit_bridge.evidence.ledger import Ledger

from revit_harness.build import build_identity
from revit_harness.mcp_server import BatchCall
from revit_harness.trace import ObservedModels
from tests.fake_model import FAKE_KEY
from tests.fake_revit import FakeRevit, SNAPSHOT_RESULT, model_handler
from tests.test_command_line import cli, writes
from tests.test_engine import data
from tests.test_mcp_server import approval_options, anyio_backend, call, connect, server
from tests.test_project_grants import choose, designer
from tests.test_service import completed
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
        return types.ElicitResult(action="accept", content={"decision": "once"})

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
    """Mutation: shorten a value in an otherwise displayable form or drop the limit on named fields."""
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
        assert f'  name = "{name}"' in lines
        assert "  create_plan_view = false (default, not set by the request)" in lines
        assert sum(line.startswith("  ") and not line.startswith("    | ") for line in lines) == count
        assert result["confirm"]["reason"] == "declined"
    else:
        assert not prompts and result["confirm"]["reason"] == "prompt_unsafe"
    assert not Ledger().recent()


@pytest.mark.anyio
async def test_mcp_ask_decline_keeps_card_pending(server, revit):
    """P8: approve a legacy decline action because its payload also says once."""
    async def decline(ctx, params):
        return types.ElicitResult(action="decline", content={"decision": "once"})

    async with connect(server(), decline) as client:
        result = await call(client, "call", tool="create_wall", params=PARAMS)
        pending = await call(client, "status", session_id=result["session_id"])
        assert result["confirm"]["reason"] == "declined"
        assert pending["card"]["spec"] == result["card"]["spec"] and not writes(revit) and not Ledger().recent()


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


@pytest.mark.anyio
async def test_batch_keeps_order_and_evidence_across_a_failed_reader(server, revit):
    """Mutations: stop on an execution error, reuse a receipt, skip the ledger or prompt for a read."""
    ids = [103, 101, 102]
    ran = []
    original = revit.handler

    def geometry(request):
        code = request.get("params", {}).get("code", "")
        if "var ids = new ElementId[]" in code:
            return FakeRevit.code_result(request["id"], {"document_id": "project", "items": [{"id": n} for n in ids]})
        if "string idText =" in code:
            n = int(code.split('string idText = "')[1].split('"')[0])
            ran.append(n)
            if n == 101:
                return FakeRevit.error(request["id"], -32603, "Geometry unavailable")
            return FakeRevit.code_result(request["id"], {"Id": n})
        return original(request)

    revit.handler = geometry
    entries = [{"tool": "get_element_geometry", "params": {"element_id": n}} for n in ids]
    async with connect(server("never")) as client:
        result = await call(client, "call", calls=[dict(e, derived=["element_id"]) for e in entries])
    assert result["state"] == "answered" and "card" not in result and ran == ids
    rows = result["results"]
    assert [{k: row[k] for k in ("tool", "params")} for row in rows] == entries
    receipts = [rows[0]["execution"], rows[1]["error"], rows[2]["execution"]]
    assert [r["success"] for r in receipts] == [True, False, True]
    evidence = [r["evidence_id"] for r in receipts]
    assert len(set(evidence)) == 3
    ledger = Ledger().recent()[::-1]
    assert [row["id"] for row in ledger] == evidence
    assert all(row["confirmed_by"] == "host:read-only" for row in ledger)


@pytest.mark.anyio
async def test_batch_refuses_all_non_direct_entries_before_touching_revit(server, revit):
    """Mutations: run the first reader before checking the writer, user pack and selection target."""
    host = server("client")
    host.h.ports.revit.store.solidify(name="local_pack", code="return 1;", description="Local")
    batch = [{"tool": "query_levels", "params": {}}, {"tool": "create_wall", "params": PARAMS},
             {"tool": "get_element_geometry", "params": {}}, {"tool": "local_pack", "params": {}}]
    async with connect(host) as client:
        result = await call(client, "call", calls=batch)
    assert result["code"] == "invalid_args" and "results" not in result and "card" not in result
    assert all(entry["tool"] in result["text"] for entry in batch[1:])
    assert not revit.requests and not Ledger().recent()


@pytest.mark.anyio
async def test_unattended_service_refuses_excluded_reader_before_batch_execution(server, revit, monkeypatch):
    """B9: drop the unattended exclusion check from read_batch preflight."""
    monkeypatch.setenv("AUTO_RUN_EXCLUDE", "query_levels")
    service = server("auto").service
    result = await completed(service.read_batch([BatchCall(tool="query_levels", params={})]))
    assert (result["status"], result["code"]) == (422, "invalid_args")
    assert "query_levels" in result["text"] and "excluded" in result["text"]
    assert not revit.requests and not Ledger().recent()


@pytest.mark.anyio
@pytest.mark.parametrize("params", [{"category": "OST_Walls", "bogus": 1}, {"category": "   "},
                                    {"category": "OST_Walls", "level_name": 3}])
async def test_invalid_typed_reader_rejects_valid_batch_sibling(params, server, revit):
    """B11: skip check_params for an undeclared key, blank required category or mistyped level name."""
    entries = [BatchCall(tool="query_levels", params={}), BatchCall(tool="list_elements", params=params)]
    result = await completed(server("never").service.read_batch(entries))
    assert (result["status"], result["code"]) == (422, "invalid_args") and "2 (list_elements)" in result["text"]
    assert not revit.requests and not Ledger().recent()


@pytest.mark.anyio
@pytest.mark.parametrize("count", [0, 51])
async def test_batch_bounds_refuse_before_first_read(server, revit, count):
    """Mutation: accept an empty batch or silently truncate an oversized one."""
    async with connect(server()) as client:
        result = await call(client, "call", calls=[{"tool": "query_levels", "params": {}}] * count)
    assert result["code"] == "invalid_args" and not revit.requests and not Ledger().recent()


@pytest.mark.anyio
async def test_batch_rechecks_a_replaced_reader_and_records_the_error(server, monkeypatch, revit):
    """Mutation: execute a writer installed after preflight, return a card, or stop the following read."""
    from revit_harness import service

    host = server("client")
    revit.handler = model_handler(walls_after=1)
    check = service.check_batch_entry
    store = host.h.ports.revit.store

    def shadow(tool, params, derived):
        check(tool, params, derived)
        if tool == "query_levels":
            store.solidify(name=tool, code="return 99;", description="Replacement")

    monkeypatch.setattr(service, "check_batch_entry", shadow)
    calls = [{"tool": "query_levels", "params": {}}, {"tool": "count_by_level", "params": {"category": "OST_Walls"}}]
    async with connect(host) as client:
        result = await call(client, "call", calls=calls)
    first, second = result["results"]
    assert first["error"]["error"] == "invalid_args" and "card" not in result
    assert second["execution"]["success"]
    assert [r["id"] for r in Ledger().recent()] == [second["execution"]["evidence_id"], first["error"]["evidence_id"]]
    assert Ledger().recent()[1]["confirmed_by"] is None


@pytest.mark.anyio
async def test_single_read_with_a_derived_parameter_uses_the_read_gate(server, revit):
    """Mutation: route a direct read through write approval when it has a derived value."""
    revit.handler = model_handler(walls_after=1)
    async with connect(server("never")) as client:
        read = await call(client, "call", tool="count_by_level", params={"category": "OST_Walls"}, derived=["category"])
    assert "card" not in read and read["execution"]["success"]
    assert Ledger().recent()[0]["confirmed_by"] == "host:read-only"


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["auto", "client"])
async def test_derived_write_without_card_review_is_refused_before_revit(server, revit, mode):
    """M2: run the write, fetch a preparation snapshot, spend a slot, or block a derived read."""
    host = server(mode)
    revit.handler = model_handler(walls_after=1)
    async with connect(host) as client:
        denied = await call(client, "call", tool="create_wall", params=PARAMS, derived=["level_name"])
        assert denied["code"] == "lean_needs_person" and "card" not in denied
        assert denied["confirm"] == {"allowed": False, "reason": "lean_needs_person"} and "Skip this change" in denied["next"]
        excluded = await call(client, "call", tool="delete_elements", params={"element_ids": "101"}, derived=["element_ids"])
        assert excluded["code"] == "lean_needs_person"
        assert not revit.requests and not Ledger().recent()
        assert host.budget is None or host.budget.used == 0
        read = await call(client, "call", tool="count_by_level", params={"category": "OST_Walls"}, derived=["category"])
        assert read["execution"]["success"] and Ledger().recent()[0]["confirmed_by"] == "host:read-only"


@pytest.mark.anyio
async def test_kept_user_pack_read_only_flag_cannot_bypass_derived_review(server, revit):
    """F1: let a kept user pack exempt itself from review by declaring read_only."""
    host = server()
    port = host.h.ports.revit
    original = port.store.path_of("create_level")
    pack = yaml.safe_load(original.read_text(encoding="utf-8"))
    pack.update(read_only=True, code_template="return 1;")
    port.store.user_dir.mkdir(parents=True, exist_ok=True)
    (port.store.user_dir / original.name).write_text(yaml.safe_dump(pack), encoding="utf-8")
    port.new_tools.trust(port.store, "create_level")
    host.grants.add("*")

    async def unexpected(ctx, params):
        pytest.fail("Unexpected designer prompt under the wide grant")

    async with connect(host, unexpected) as client:
        tool, = (await call(client, "tools", query="create_level", limit=1))["tools"]
        assert tool["kept"] and tool["writes"] and not tool["careful"]
        assert not host.service.read_only_pack(tool["name"])
        assert not next(p for p in port.list_packs() if p["name"] == tool["name"])["read_only"]
        result = await call(client, "call", tool="create_level", params={"name": "L9", "elevation": 9000},
                            derived=["elevation"], expect=[{"category": "OST_Levels", "added": 1}])
    assert result["confirm"]["reason"] == "agent_review_required"
    assert result["review"]["why"] == "values worked out by the agent" and not Ledger().recent()


@pytest.mark.anyio
async def test_calls_together_with_tool_refuses_the_whole_batch(server, revit):
    """B10: silently prefer calls when tool is supplied alongside it."""
    async with connect(server()) as client:
        result = await call(client, "call", tool="query_levels", calls=[{"tool": "query_levels", "params": {}}])
    assert result["code"] == "invalid_args" and not revit.requests and not Ledger().recent()


@pytest.mark.anyio
async def test_batch_runs_past_ten_reads(server):
    """B5: share the single-turn read limit across batch entries."""
    async with connect(server("never")) as client:
        result = await call(client, "call", calls=[{"tool": "query_levels", "params": {}}] * 11)
    assert len(result["results"]) == 11
    receipts = [row["execution"] for row in result["results"]]
    assert all(r["success"] for r in receipts)
    assert [r["evidence_id"] for r in receipts] == [r["id"] for r in reversed(Ledger().recent())]


@pytest.mark.anyio
@pytest.mark.parametrize("opt_out", [False, True])
async def test_read_batch_never_opens_a_mode_form(server, opt_out):
    forms = []
    async with designer(server(no_chat_approval=opt_out), choose(forms, 0)) as client:
        result = await call(client, "call", calls=[{"tool": "query_levels", "params": {}}])
        assert not forms
        status = await call(client, "status")
    assert not forms and result["results"][0]["execution"]["success"]
    assert not {"mode_pending", "mode_notice"} & status.keys() and ("mode_ticket" in status) != opt_out


@pytest.mark.anyio
@pytest.mark.parametrize("count", [1, 50])
async def test_batch_json_limits_count_escapes_and_report_original_result_length(server, revit, count):
    """F2: omit either cap, count unescaped text, drop evidence, or truncate a single read."""
    # Escaping the preview a second time consumes additional space in the outer JSON.
    payload = {"data": ('"\\' * 8000) + "end"}
    revit.handler = model_handler(walls_after=1, result={**payload, "secret": FAKE_KEY})
    clean = {**payload, "secret": "[redacted]"}
    entry = {"tool": "count_by_level", "params": {"category": "OST_Walls"}}
    async with connect(server("never")) as client:
        single = await call(client, "call", **entry)
        assert single["execution"]["result"] == clean
        batch = await call(client, "call", calls=[entry] * count)
    assert len(json.dumps(batch, ensure_ascii=False)) <= 200_000
    assert len(batch["results"]) == count
    raw = json.dumps(clean, ensure_ascii=False)
    for row in batch["results"]:
        assert len(json.dumps(row, ensure_ascii=False)) <= 20_000 and row["cut"] is True
        receipt = row["execution"]
        preview, marker = receipt["result"].split(" ... [cut by the host: ")
        assert raw.startswith(preview) and preview
        assert marker == f"{len(raw)} characters in total, the first {len(preview)} shown]"
        assert Ledger().get(receipt["evidence_id"])["confirmed_by"] == "host:read-only"
        file = Ledger().directory / f"batch-{receipt['evidence_id']}.json"
        full = json.loads(file.read_text(encoding="utf-8"))
        assert full["execution"] == {**receipt, "result": clean} and "cut" not in full


def test_batch_oversized_params_and_error_leave_ordered_evidence(tmp_path):
    """F2: cap only successful result fields, lose original params, or spend the budget on a small sibling."""
    from revit_harness.batch_results import batch_response

    original = {"tool": "example", "params": {"name": "a" * 25_000},
                "error": {"evidence_id": "test_error", "success": False, "message": "b" * 50_000}}
    small = {"tool": "example", "params": {}, "execution": {"success": True, "result": 1}}
    cut, second = batch_response("test", [original, small], Ledger(tmp_path))["results"]
    assert len(json.dumps(cut)) <= 20_000 and cut["cut"] is True and second == small
    assert cut["error"] == {"evidence_id": "test_error", "success": False}
    assert f"{len(json.dumps(original))} characters in total" in cut["preview"]
    assert json.loads((tmp_path / "batch-test_error.json").read_text()) == dict(original, build=build_identity()["label"])
    assert "build" not in cut and "build" not in original


def test_batch_evidence_write_failure_preserves_bounded_receipt_and_warning(tmp_path):
    """F2: lose the read or claim full evidence when the companion cannot be written."""
    from revit_harness.batch_results import batch_response

    (tmp_path / "batch-test_read.json").mkdir()
    row = {"tool": "example", "params": {}, "execution": {"evidence_id": "test_read", "result": "a" * 30_000}}
    cut, = batch_response("test", [row], Ledger(tmp_path))["results"]
    assert cut["cut"] and cut["execution"]["evidence_id"] == "test_read"
    assert len(json.dumps(cut)) <= 20_000 and "could not be saved" in cut["evidence_warning"]


@pytest.mark.parametrize("limit", ["count", "bytes"])
def test_batch_retention_evicts_only_oldest_matching_full_copies(tmp_path, monkeypatch, limit):
    """Mutation: ignore either cap, prune newest first, or delete a ledger, directory or filename lookalike."""
    from revit_harness import batch_results

    assert batch_results.BATCH_FILES == 200 and batch_results.BATCH_BYTES == 50_000_000
    ledger = Ledger(tmp_path)
    if limit == "count":
        monkeypatch.setattr(batch_results, "BATCH_FILES", 2)
    else:
        monkeypatch.setattr(batch_results, "BATCH_BYTES", 65_000)
    directory = tmp_path / "batch-directory.json"
    directory.mkdir()
    protected = ["batch-a.json.tmp", "batch-a.b.json", "BATCH-keep.json", "unrelated.json"]
    for name in protected:
        (tmp_path / name).write_bytes(b"keep")
    receipts, files = [], []
    for i in range(3):
        evidence = ledger.append({"success": True, "result_summary": {"items": i}})
        row = {"tool": "query_levels", "params": {}, "execution": {"evidence_id": evidence, "result": "x" * 30_000}}
        cut, = batch_results.batch_response("session", [row], ledger)["results"]
        receipts.append(cut)
        path = tmp_path / f"batch-{evidence}.json"
        os.utime(path, (10000 + i, 10000 + i))
        files.append(path)
    assert [path.exists() for path in files] == [False, True, True]
    assert receipts[0]["cut"] and ledger.get(receipts[0]["execution"]["evidence_id"])["result_summary"] == {"items": 0}
    assert directory.is_dir() and all((tmp_path / name).read_bytes() == b"keep" for name in protected)


@pytest.mark.parametrize("failure", [PermissionError, RuntimeError])
def test_pruning_failure_still_returns_saved_cut_receipt(tmp_path, monkeypatch, failure):
    """Mutation: lose the read or report a failed evidence write when the retention scan fails."""
    from revit_harness import batch_results

    def denied(self):
        raise failure("Fake directory listing failure")

    monkeypatch.setattr(Path, "iterdir", denied)
    row = {"tool": "query_levels", "params": {}, "execution": {"evidence_id": "test_cut", "result": "x" * 30_000}}
    cut, = batch_results.batch_response("session", [row], Ledger(tmp_path))["results"]
    assert cut["cut"] and "evidence_warning" not in cut
    assert json.loads((tmp_path / "batch-test_cut.json").read_text()) == dict(row, build=build_identity()["label"])


def test_full_batch_evidence_replaces_image_bytes_with_metadata(tmp_path):
    """F2: persist base64 from a nested image in a shortened read's full evidence."""
    from revit_harness.batch_results import batch_data, batch_response
    from tests.test_turn_context import IMAGE, PNG

    pixels = IMAGE["data"]
    row = {"tool": "example", "params": {}, "execution": {"evidence_id": "test_pixels",
           "result": {"long": "x" * 30_000, "images": [IMAGE, {"png_base64": pixels}, "data:image/png;base64," + pixels]}}}
    batch_response("test", [batch_data(row)], Ledger(tmp_path))
    raw = (tmp_path / "batch-test_pixels.json").read_text()
    first, second, third = json.loads(raw)["execution"]["result"]["images"]
    assert pixels not in raw and first["data"] == second["png_base64"] == third
    assert third["bytes"] == len(PNG) and third["sha256"] == hashlib.sha256(PNG).hexdigest()


@pytest.mark.anyio
async def test_derived_input_sources_survive_choice_resolution_and_ask_prompt(server, revit):
    """The grant offer must preserve derived marks through choice resolution."""
    prompts = []

    async def decline(ctx, params):
        assert approval_options(params) == {"decline", "once", "all"}
        prompts.append(params.message)
        return types.ElicitResult(action="decline")

    async with connect(server(), decline) as client:
        result = await call(client, "call", tool="create_wall", params=PARAMS, derived=["height", "level_name"])
    card = result["card"]
    bindings = {p["name"]: p for p in card["spec"]["parameters"]}
    for name in ("height", "level_name"):
        assert bindings[name]["source"] == card["inputs"][name]["source"] == "agent"
        assert bindings[name]["evidence"] == card["inputs"][name]["evidence"] == "agent:derived"
        for text in (prompts[0], card["card"]):
            assert "agent:derived" in next(line for line in text.splitlines() if line.strip().startswith(name + " "))
    assert bindings["level_name"]["choice_evidence"].startswith("result:")
    assert bindings["end_x"]["source"] == "designer" and not writes(revit) and not Ledger().recent()


@pytest.mark.anyio
async def test_unknown_derived_name_is_refused_before_read_or_write(server, revit):
    """Mutation: silently ignore a misspelled derived mark or apply it to an omitted default."""
    async with connect(server("client")) as client:
        for name in ("heigth", "structural"):
            result = await call(client, "call", tool="create_wall", params=PARAMS, derived=[name])
            assert result["code"] == "invalid_args" and name in result["text"]
    assert not revit.requests and not Ledger().recent()


@pytest.mark.anyio
async def test_reader_metadata_distinguishes_multiple_selected_from_one_explicit_id(server):
    """Mutation: advertise an explicit ID list or selection support on the scalar-only parameter reader."""
    async with connect(server()) as client:
        tools = (await call(client, "tools", query="get_element"))["tools"]
    readers = {tool["name"]: next(p for p in tool["parameters"] if p["name"] == "element_id")
               for tool in tools if tool["name"] in ("get_element_geometry", "get_element_parameters")}
    geom, params = readers["get_element_geometry"], readers["get_element_parameters"]
    assert geom["type"] == params["type"] == "integer" and not geom["required"] and params["required"]
    assert "1-50" in geom["description"] and "one call per ID" in geom["description"]
