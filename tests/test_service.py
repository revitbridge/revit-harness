"""Contracts shared by all three clients."""
import ast
import asyncio
import json
import threading
from contextlib import aclosing
from importlib.util import resolve_name
from pathlib import Path

import pytest
import revit_harness
from anyio import CancelScope
from revit_bridge.evidence.ledger import Ledger

from revit_harness import ports
from revit_harness.errors import ApiError
from revit_harness.service import CANCEL_RETRY_SECONDS, Approvals, Service
from tests.fake_model import text_turn, tool_turn
from tests.test_command_line import cli, writes
from tests.test_engine import harness
from tests.test_lean import BRIEF, PARAMS, counts, run
from tests.test_mcp_server import anyio_backend, call, connect, server


def test_adapters_import_only_public_turn_operations():
    root = Path(revit_harness.__file__).parent
    blocked = {"engine", "auto", "lean", "lean_spec", "lean_context"}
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


def test_approval_refuses_replaced_ready_card(harness, runner, model, revit):
    h = harness()
    service = Service(h, "person")
    model.script("planner", tool_turn(run()))

    async def exercise():
        sid = (await service.thread_start())["thread_id"]
        frames = [frame async for frame in service.turn_start(sid, BRIEF)]
        card = frames[-1]["data"]["card"]
        assert card["confirm"]["allowed"]
        session = h.find_session(sid)
        scope, spec = session.ready_card
        assert spec == card["spec"]
        session.ready_card = scope, {**spec, "task": "A different wall"}
        frames = [frame async for frame in service.approval_respond(sid, "approve")]
        assert frames[-1]["data"]["refusal"] == "not_ready"
        assert all(frame["event"] != "execution" for frame in frames)
        assert not writes(revit) and not Ledger().recent()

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


def test_closing_stream_retries_swallowed_cancel(harness, runner, monkeypatch):
    service = Service(harness("lean"))
    entered, swallowed, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def held_model(*args, **kwargs):
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            swallowed.set()
            await release.wait()
        yield "Released"

    monkeypatch.setattr(ports.FileModels, "stream", staticmethod(held_model))

    async def exercise():
        sid = (await service.thread_start())["thread_id"]
        async with aclosing(service.turn_start(sid, "Wait here.")) as stream:
            assert (await anext(stream))["event"] == "stage"
            reading = asyncio.create_task(anext(stream))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                reading.cancel()
                done, _ = await asyncio.wait([reading], timeout=2)
                assert reading in done and reading.cancelled() and swallowed.is_set()
                assert (await service.thread_status(sid))["state"] == "answered"
            finally:
                release.set()
                await asyncio.gather(reading, return_exceptions=True)

    runner.run(exercise())


def test_interrupted_approval_refuses_late_gate_token(harness, runner, model, revit, monkeypatch):
    h = harness()
    service = Service(h, "person")
    model.script("planner", tool_turn(run()))
    issued, swallowed = asyncio.Event(), asyncio.Event()
    to_thread = asyncio.to_thread

    async def hold_token(fn, *args, **kwargs):
        result = await to_thread(fn, *args, **kwargs)
        if fn == h.ports.revit.gate.issue:
            issued.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                swallowed.set()
        return result

    async def exercise():
        sid = (await service.thread_start())["thread_id"]
        card = [f async for f in service.turn_start(sid, BRIEF)][-1]["data"]["card"]

        async def approve():
            return [f async for f in service.approval_respond(sid, "approve")]

        with monkeypatch.context() as patch:
            patch.setattr(asyncio, "to_thread", hold_token)
            # Isolate the write-start check from the timer that retries a lost cancel.
            patch.setattr("revit_harness.service.CANCEL_RETRY_SECONDS", 10)
            task = asyncio.create_task(approve())
            async with asyncio.timeout(5):
                await issued.wait()
                assert service.cancel_turn(sid)
                frames = await task
        assert swallowed.is_set() and frames[-1]["data"]["code"] == "turn_interrupted"
        assert not writes(revit) and not Ledger().recent()
        assert all(f["event"] != "execution" for f in frames)
        assert (await service.thread_status(sid))["card"] == card

    runner.run(exercise())


@pytest.mark.parametrize("cancel_close", ["task", "scope"])
def test_closing_stream_during_write_keeps_receipt(harness, runner, model, revit, cancel_close):
    service = Service(harness("lean"), "person")
    model.script("planner", tool_turn(run()))
    received, release = threading.Event(), threading.Event()
    original = revit.handler

    def hold_write(request):
        if "Wall.Create(document" in request.get("params", {}).get("code", ""):
            received.set()
            assert release.wait(5)
        return original(request)

    revit.handler = hold_write

    async def exercise():
        sid = (await service.thread_start())["thread_id"]
        card = [frame async for frame in service.turn_start(sid, BRIEF)]
        assert card[-1]["data"]["state"] == "card"
        async with aclosing(service.approval_respond(sid, "approve")) as stream:
            scope = CancelScope()

            async def read():
                with scope:
                    return await anext(stream)

            reading = asyncio.create_task(read())
            try:
                assert await asyncio.to_thread(received.wait, 3)
                worker = service.threads[sid].active.worker
                reading.cancel()
                done, _ = await asyncio.wait([reading], timeout=2 * CANCEL_RETRY_SECONDS)
                assert not done and not worker.done()
                if cancel_close == "task":
                    reading.cancel()
                else:
                    cancels = reading.cancelling()
                    scope.cancel()
                    await asyncio.sleep(0)
                    assert reading.cancelling() == cancels
                await asyncio.sleep(0)
                assert not reading.done()
            finally:
                release.set()
                await asyncio.gather(reading, return_exceptions=True)
            assert reading.cancelled()
            receipt = worker.result()["execution"]
        row, = Ledger().recent()
        assert receipt["success"] and receipt["evidence_id"] == row["id"]
        assert len(writes(revit)) == 1

    runner.run(exercise())


def test_interrupted_turn_delivers_each_open_stage_end(harness, runner, model):
    service = Service(harness("lean"))
    model.script("planner", tool_turn(run()))

    async def exercise():
        sid = (await service.thread_start())["thread_id"]
        stages = []
        async for frame in service.turn_start(sid, "Build a wall."):
            if frame["event"] == "stage":
                data = frame["data"]
                stages.append((data["role"], data["model"], data["status"]))
                if data["role"] == "planner" and data["status"] == "start":
                    assert service.cancel_turn(sid)
                if data["role"] == "planner" and data["status"] == "end":
                    # Hold the acknowledgement while cancellation retries.
                    await asyncio.sleep(3 * CANCEL_RETRY_SECONDS)
        assert stages == [("planner", "main-model", "start"), ("planner", "main-model", "end")]
        assert frame["event"] == "turn_completed" and frame["data"]["code"] == "turn_interrupted"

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


def test_failed_structured_approval_preserves_card_and_budget(harness, runner, revit, monkeypatch):
    h = harness()
    service = Service(h, Approvals("unattended", budget=1))

    async def exercise():
        frames = [f async for f in service.call("create_level", {"name": "L3", "elevation": 6000}, dry_run=True)]
        sid = frames[-1]["thread_id"]
        card = frames[-1]["data"]["card"]["spec"]
        with monkeypatch.context() as patch:
            def unavailable(*args, **kwargs):
                raise ApiError(503, "revit_unreachable", "Try again")
            patch.setattr(h.ports.revit, "pack_for", unavailable)
            failed = [f async for f in service.approval_respond(sid, "approve")]
        assert failed[-1]["data"]["code"] == "revit_unreachable" and service.budget.used == 0
        assert (await service.thread_status(sid))["card"]["spec"] == card
        result = [f async for f in service.approval_respond(sid, "approve")]
        assert result[-1]["data"]["execution"]["success"] and service.budget.used == 1
        assert len(Ledger().recent()) == 1
    runner.run(exercise())


@pytest.mark.parametrize("retry", [0, 1], ids=["stale-snapshot", "budget-refusal"])
def test_exhausted_budget_in_status_and_retry_after_release(harness, runner, revit, monkeypatch, retry):
    h = harness()
    service = Service(h, Approvals("unattended", budget=1))
    reserved, release = asyncio.Event(), asyncio.Event()

    async def stale(**kwargs):
        reserved.set()
        await release.wait()
        raise ApiError(409, "stale_snapshot", "Snapshot changed before execution.")

    async def approve(sid):
        return [f async for f in service.approval_respond(sid, "approve")]

    async def exercise():
        cards = []
        for task in ("First wall", "Second wall"):
            preview = [f async for f in service.call("create_wall", PARAMS, task, dry_run=True)]
            cards.append(preview[-1]["data"])
        first, second = cards
        sid = second["session_id"]
        with monkeypatch.context() as patch:
            patch.setattr(h.ports.revit, "run_pack", stale)
            pending = asyncio.create_task(approve(first["session_id"]))
            try:
                await asyncio.wait_for(reserved.wait(), 3)
                status = await service.thread_status(sid)
                assert status["card"]["confirm"] == {"allowed": False, "reason": "auto_budget"}
                denied = await approve(sid)
                assert denied[-1]["data"]["refusal"] == "auto_budget"
                assert not any(f["event"] == "execution" for f in denied)
            finally:
                release.set()
                failed = await pending
        assert failed[-1]["data"]["code"] == "stale_snapshot"
        assert not any(f["event"] == "execution" for f in failed)
        assert not writes(revit) and not Ledger().recent()
        for preview in cards:
            assert (await service.thread_status(preview["session_id"]))["card"] == preview["card"]
        done = await approve(cards[retry]["session_id"])
        assert done[-1]["data"]["execution"]["success"]
        assert len(writes(revit)) == len(Ledger().recent()) == 1

    runner.run(exercise())


def test_unattended_call_reports_selection_target(harness, runner, revit):
    service = Service(harness(), "unattended")

    async def exercise():
        frames = [f async for f in service.call("move_elements", {"x": 50, "y": 0, "z": 0})]
        result = frames[-1]["data"]
        assert result["code"] == "selection_target"
        assert result["refusal"] == "selection_target"
        assert not revit.requests and not Ledger().recent()

    runner.run(exercise())
