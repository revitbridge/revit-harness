"""Structured calls through the public CLI and MCP against the TCP fake."""
import hashlib
import json
import os
import yaml

import pytest
from mcp import types
from revit_bridge.evidence.ledger import Ledger

from revit_harness.mcp_server import BatchCall
from revit_harness.trace import ObservedModels
from tests.fake_revit import FakeRevit, model_handler
from tests.test_command_line import cli, writes
from tests.test_engine import data
from tests.test_mcp_server import anyio_backend, call, connect, server
from tests.test_service import completed
from tests.fake_revit import WALL


PARAMS = {**WALL, "type_name": "OST_Walls-TypeA"}


@pytest.fixture(autouse=True)
def no_models(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("A structured call touched the model port")

    for method in ("resolve", "resolve_entry", "stream"):
        monkeypatch.setattr(ObservedModels, method, unexpected)


def test_structured_box_call_with_explicit_corners(cli):
    tool = "select_in_box"
    corners = {"corner1_mm": "0,0,0", "corner2_mm": "900,900,900"}
    out = cli("call", tool, "--params-json", "-", "--json", stdin=json.dumps(corners))
    assert out.code == 0, out.err
    assert data(out.events, "execution")[0]["success"]
    row, = Ledger().recent()
    assert row["tool"] == tool and corners.items() <= row["params"].items()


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
async def test_unattended_service_refuses_excluded_reader_before_batch_execution(server, revit, monkeypatch):
    """B9: drop the unattended exclusion check from read_batch preflight."""
    monkeypatch.setenv("AUTO_RUN_EXCLUDE", "query_levels")
    service = server("auto").service
    result = await completed(service.read_batch([BatchCall(tool="query_levels", params={})]))
    assert (result["status"], result["code"]) == (422, "invalid_args")
    assert "query_levels" in result["text"] and "excluded" in result["text"]
    assert not revit.requests and not Ledger().recent()


@pytest.mark.anyio
async def test_derived_write_without_card_review_is_refused_before_revit(server, revit):
    """M2: run the write, fetch a preparation snapshot, spend a slot, or block a derived read."""
    mode = "auto"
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


def test_batch_retention_evicts_only_oldest_matching_full_copies(tmp_path, monkeypatch):
    """Mutation: ignore either cap, prune newest first, or delete a ledger, directory or filename lookalike."""
    from revit_harness import batch_results

    assert batch_results.BATCH_FILES == 200 and batch_results.BATCH_BYTES == 50_000_000
    ledger = Ledger(tmp_path)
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
