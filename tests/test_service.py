"""Contracts shared by all three clients."""
import ast
import json
from contextlib import aclosing
from importlib.util import resolve_name
from pathlib import Path

import pytest
import revit_harness
from revit_bridge.evidence.ledger import Ledger

from revit_harness import ports
from revit_harness.service import Approvals, Service
from tests.fake_model import text_turn, tool_turn
from tests.test_command_line import cli, writes
from tests.test_engine import harness
from tests.test_lean import BRIEF, counts, run
from tests.test_mcp_server import anyio_backend, call, connect, model, server


def test_adapters_import_only_public_turn_operations():
    root = Path(revit_harness.__file__).parent
    blocked = {"engine", "auto", "lean", "lean_spec", "lean_context", "turn", "handoffs", "tools"}
    for path in (root / "app_server.py", root / "console.py", root / "mcp_server.py",
                 *root.joinpath("bench").glob("*.py")):
        package = ".".join(path.parent.relative_to(root.parent).parts)
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                module = resolve_name("." * node.level + (node.module or ""), package)
                names = [module, *(f"{module}.{alias.name}" for alias in node.names)]
            else:
                continue
            for name in names:
                assert not any(name == f"revit_harness.{m}" or name.startswith(f"revit_harness.{m}.")
                               for m in blocked), (path.name, node.lineno, name)
                assert name != "revit_harness.driver.drive_turn", (path.name, node.lineno)


def test_service_stream_is_detached_from_ports_and_mutable_engine_state(harness, runner, model, revit):
    h = harness("lean")
    service = Service(h, Approvals("person", "designer:test"))
    model.script("planner", tool_turn(run()))

    async def exercise():
        sid = (await service.thread_start(entry="terminal"))["thread_id"]
        frames = []
        async for frame in service.turn_start(sid, BRIEF):
            assert json.loads(json.dumps(frame)) == frame
            with pytest.raises(RuntimeError, match="no ports bound"):
                ports.current()
            frames.append(frame["event"])
            if frame["event"] == "spec":
                frame["data"]["spec"]["task"] = "Modified by client"
        assert frames[-1] == "turn_completed" and frames.count("turn_completed") == 1
        assert "Type /yes" in frame["data"]["card"]["card"]
        assert frame["data"]["card"]["spec"]["task"] == "One wall"
        frame["data"]["card"]["spec"].clear()
        real = (await service.thread_status(sid))["card"]["spec"]
        assert real["action"]["tool"] == "create_wall"
        async for frame in service.approval_respond(sid, "decline"):
            assert frame["event"] == "turn_completed" and frame["data"]["state"] == "answered"
        assert not writes(revit)

    runner.run(exercise())


def test_closing_stream_after_spec_cannot_authorize_partial_turn(harness, runner, model, revit):
    service = Service(harness("lean"), "person")
    model.script("planner", tool_turn(run()), text_turn("Still here."))

    async def exercise():
        sid = (await service.thread_start())["thread_id"]
        async with aclosing(service.turn_start(sid, BRIEF)) as stream:
            async for frame in stream:
                if frame["event"] == "spec":
                    break
        status = await service.thread_status(sid)
        assert "card" not in status and not writes(revit)
        result = [f async for f in service.turn_start(sid, "Another question.")]
        assert result[-1]["data"]["text"] == "Still here."

    runner.run(exercise())


def test_float_for_integer_cli(cli, revit):
    params = {"category": "OST_Walls", "delta": 3.0}
    result = cli("call", "delete_elements_by_category", "--params-json", "-", stdin=json.dumps(params))
    assert result.code == 2 and "delta expects" in result.err and not revit.requests and not Ledger().recent()


@pytest.mark.anyio
async def test_float_for_integer_mcp(server, revit):
    async with connect(server("client")) as client:
        result = await call(client, "call", tool="delete_elements_by_category", params={"category": "OST_Walls", "delta": 3.0})
    assert result["code"] == "invalid_args" and "delta expects" in result["text"]
    assert not revit.requests and not Ledger().recent()


@pytest.mark.anyio
async def test_lean_default_in_human_prompt(server, model):
    from mcp import types

    prompts = []

    async def decline(ctx, params):
        prompts.append(params.message)
        return types.ElicitResult(action="decline")

    model.script("planner", tool_turn(run()))
    async with connect(server(profile="lean"), decline) as client:
        card = await call(client, "request", message=BRIEF)
        await call(client, "confirm", session_id=card["session_id"])
    assert "  structural = false (default, not set by the request)" in prompts[0].splitlines()
    system = model.requests[0]["messages"][0]["content"]
    assert "Do not submit the same proposal twice" in system and "no tool to confirm or execute a card" in system
