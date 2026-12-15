"""Contracts shared by all three clients."""
import ast
import asyncio
import json
import threading
from contextlib import aclosing
from contextvars import ContextVar
from importlib.util import resolve_name
from pathlib import Path

import pytest
import revit_harness
from anyio import CancelScope
from revit_bridge.capabilities import ToolStore
from revit_bridge.evidence.ledger import Ledger
from revit_bridge.spec.gate import GateError
from revit_bridge.spec.models import projection_hash

from revit_harness import ports
from revit_harness.cards import csharp_lines
from revit_harness.errors import ApiError, TURN_ERROR_CODES
from revit_harness.read_client import callback
from revit_harness.service import CANCEL_RETRY_SECONDS, Approvals, Service
from tests.fake_model import text_turn, tool_turn
from tests.test_command_line import cli, writes
from tests.test_engine import harness
from tests.test_lean import ASK, BRIEF, PARAMS, counts, run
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
    client = h.ports.revit.client

    async def hold_client():
        issued.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            swallowed.set()
        return await client()

    async def exercise():
        sid = (await service.thread_start())["thread_id"]
        card = [f async for f in service.turn_start(sid, BRIEF)][-1]["data"]["card"]

        async def approve():
            return [f async for f in service.approval_respond(sid, "approve")]

        with monkeypatch.context() as patch:
            patch.setattr(h.ports.revit, "client", hold_client)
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
async def test_fractional_float_for_integer_mcp(server, revit):
    async with connect(server("client")) as client:
        result = await call(client, "call", tool="delete_elements_by_category", params={"category": "OST_Walls", "delta": 3.5})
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


def test_app_person_host_rechecks_card_after_invalid_spec(harness, runner, revit, monkeypatch):
    """Mutation: give the app host the delegate's standing engine refusals."""
    service = Service(harness(), Approvals.app("person", "test"))

    def invalid(*args):
        raise ApiError(422, "invalid_spec")

    async def exercise():
        card = await completed(service.call("create_wall", PARAMS, dry_run=True))
        sid = card["session_id"]
        with monkeypatch.context() as patch:
            patch.setattr("revit_harness.engine._validate_card", invalid)
            assert (await completed(service.approval_respond(sid, "approve")))["code"] == "invalid_spec"
        assert (await service.thread_status(sid))["card"]["confirm"] == {"allowed": True}
        assert (await completed(service.approval_respond(sid, "approve")))["execution"]["success"]
        assert len(writes(revit)) == 1

    runner.run(exercise())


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


def test_unattended_service_refuses_a_pending_derived_write_before_engine_confirm(harness, runner, revit):
    """M2d: let a pending derived card pass the service's unattended approval decision."""
    service = Service(harness(), Approvals("person"))

    async def exercise():
        result = await completed(service.call("create_level", {"name": "L3", "elevation": 6000},
                                              derived=["elevation"], dry_run=True))
        sid = result["session_id"]
        revit.requests.clear()
        service.unattended = True
        decision = {"allowed": False, "reason": "lean_needs_person"}
        assert (await service.thread_status(sid))["card"]["confirm"] == decision
        assert (await completed(service.approval_respond(sid, "approve")))["confirm"] == decision
        assert service.has_pending_card(sid) and not revit.requests and not Ledger().recent()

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


async def completed(stream):
    frames = [f async for f in stream]
    assert frames[-1]["event"] == "turn_completed"
    return frames[-1]["data"]


@pytest.mark.parametrize("change", ["reordered", "ids", "document", "empty"])
def test_selection_bound_before_token(harness, runner, model, revit, selection, change):
    h = harness()
    service = Service(h, "person")
    sid = runner.run(service.thread_start())["thread_id"]
    model.script("planner", tool_turn(run({}, "delete_selected")))
    proposed = runner.run(completed(service.turn_start(sid, "Delete the selected elements.")))
    card = proposed["card"]
    assert card["selection_count"] == 2 and "Selected elements: 2" in card["card"]
    assert card["card_id"] == projection_hash(card["spec"])
    selection.update({
        "reordered": {"ids": ["43", "42"]}, "ids": {"ids": ["42", "44"]},
        "document": {"document_id": "doc-2"}, "empty": {"ids": [], "count": 0},
    }[change])
    result = runner.run(completed(service.approval_respond(sid, "approve", card["card_id"])))
    deletes = [r for r in revit.requests if "document.Delete(selected)" in r.get("params", {}).get("code", "")]
    if change == "reordered":
        assert result["execution"]["success"] and len(deletes) == 1
    else:
        assert result["code"] == "selection_changed" and result["code"] in TURN_ERROR_CODES
        assert "execution" not in result and not deletes and not Ledger().recent()
        assert not h.ports.revit.gate._tokens
    assert "card" not in runner.run(service.thread_status(sid))
    assert runner.run(completed(service.approval_respond(sid, "approve")))["code"] == "not_ready"
    with pytest.raises(ApiError) as repeat:
        runner.run(h.collect(h.confirm, h.find_session(sid)))
    assert repeat.value.payload["error"] == "not_ready"


@pytest.mark.parametrize("state,code", [
    ({"ids": [], "count": 0}, "selection_changed"), ({"failed": True}, "revit_unreachable"),
    ({"ids": None, "count": 5001}, "selection_changed"),
], ids=["empty", "failed", "oversized"])
def test_selection_must_be_read_at_proposal(harness, runner, model, selection, state, code):
    service = Service(harness(), "person")
    sid = runner.run(service.thread_start())["thread_id"]
    model.script("planner", tool_turn(run({"x": 50, "y": 0, "z": 0}, "move_elements")))
    selection.update(state)
    result = runner.run(completed(service.turn_start(sid, "Move the current selection.")))
    assert result["code"] == code and not service.has_pending_card(sid)


@pytest.mark.parametrize("failure", ["exception", "failed_reply", "partial_reply"])
def test_selection_read_failure_keeps_card(harness, runner, model, selection, monkeypatch, failure):
    service = Service(harness(), "person")
    device = service.harness.ports.revit
    sid = runner.run(service.thread_start())["thread_id"]
    model.script("planner", tool_turn(run({}, "delete_selected")))
    card = runner.run(completed(service.turn_start(sid, "Delete the selection.")))["card"]

    async def offline():
        raise ConnectionError("connection lost")

    with monkeypatch.context() as patch:
        if failure == "exception":
            patch.setattr(device, "client", offline)
        elif failure == "failed_reply":
            patch.setitem(selection, "failed", True)
        else:
            patch.setitem(selection, "ids", ["42"])
        result = runner.run(completed(service.approval_respond(sid, "approve", card["card_id"])))
    assert (result["status"], result["code"]) == (503, "revit_unreachable")
    assert not device.gate._tokens and not Ledger().recent()
    assert runner.run(service.thread_status(sid))["card"] == card
    assert runner.run(completed(service.approval_respond(sid, "approve", card["card_id"])))["execution"]["success"]


@pytest.mark.parametrize("empty", [{}, {"element_ids": ""}])
def test_move_binds_selection_through_dispatch(harness, runner, model, revit, selection, empty):
    """Mutation: send the current selection at dispatch in place of the IDs bound to the approved card."""
    h = harness()
    s = h.session()
    params = {"x": 50, "y": 0, "z": 0}
    model.script("planner", tool_turn(run(params | empty, "move_elements")))
    events = runner.run(h.collect(h.message, s, "Move the current selection 50 mm."))
    card, = [e.data for e in events if e.name == "spec"]
    binding, = [b for b in card["spec"]["parameters"] if b["name"] == "element_ids"]
    assert binding["value"] == "42,43" and binding["source"] == "tool"
    assert '"42,43" (from the current selection)' in card["card"] and 'element_ids=""' not in card["card"]
    assert card["card_id"] == projection_hash(card["spec"])

    events = runner.run(h.collect(h.confirm, s, expected=card["card_id"],
                                  on_write_start=lambda: selection.update(ids=["90"], count=1)))
    assert any(e.name == "execution" and e.data["success"] for e in events)
    issued, = h.ports.revit.gate._tokens.values()
    assert issued.spec_hash == card["card_id"]
    assert issued.projection_hash == projection_hash({"kind": "run_tool", "tool": "move_elements",
                                                      "params": params | {"element_ids": "42,43"}})
    assert "Selected elements: 2" in issued.card.splitlines()
    rendered = h.ports.revit.store.render_code("move_elements", params | {"element_ids": "42,43"})
    assert rendered
    expected = callback(rendered, expected=card["spec"]["snapshot_document_id"])
    assert any(r.get("params", {}).get("code") == expected for r in revit.requests)


def test_bound_move_rechecks_selection(harness, runner, model, selection):
    h = harness()
    s = h.session()
    model.script("planner", tool_turn(run({"x": 50, "y": 0, "z": 0}, "move_elements")))
    runner.run(h.collect(h.message, s, "Move the current selection 50 mm."))
    selection.update(ids=["72"], count=1)
    with pytest.raises(ApiError) as exc:
        runner.run(h.collect(h.confirm, s))
    assert exc.value.payload["error"] == "selection_changed" and not h.pending(s)
    assert not h.ports.revit.gate._tokens


def test_large_selection_card_and_execution(harness, runner, model, revit, selection):
    """Mutation: measure the two full ID copies or hash, ticket and dispatch only the 20 shown IDs."""
    h = harness()
    session = h.session()
    tool = "zoom_to_elements"
    ids = [*range(1000001, 1000022), *range(1000023, 1005002)]
    preview = ", ".join(map(str, ids[:20])) + " (+4,980 more; 5,000 from the current selection)"

    def propose():
        selection.update(ids=list(map(str, ids)), count=len(ids))
        model.script("planner", tool_turn(run({}, tool)))
        events = runner.run(h.collect(h.message, session, "Zoom to the current selection."))
        return next(e.data for e in events if e.name == "spec")

    first = propose()
    ids[20] = 1000022
    card = propose()
    assert preview in card["card"] and len(card["card"].encode("utf-8")) < 2048
    assert first["card"] == card["card"] and first["card_id"] != card["card_id"]
    binding, = card["spec"]["parameters"]
    params = {"element_ids": ",".join(map(str, ids))}
    assert binding["name"] == "element_ids" and binding["value"] == params["element_ids"]
    assert card["spec"]["selection"]["element_ids"] == ids

    gate = h.ports.revit.gate

    def check_persisted_card():
        path, = gate.pending_dir.glob("*.json")
        stored = json.loads(path.read_text(encoding="utf-8"))
        assert preview in stored["card"] and len(stored["card"].encode("utf-8")) < 2048

    events = runner.run(h.collect(h.confirm, session, expected=card["card_id"], on_write_start=check_persisted_card))
    assert any(e.name == "execution" and e.data["success"] for e in events)
    issued, = gate._tokens.values()
    assert preview in issued.card and len(issued.card.encode("utf-8")) < 2048
    row, = Ledger().recent()
    assert row["spec_hash"] == issued.spec_hash == card["card_id"] == projection_hash(card["spec"])
    projection = {"kind": "run_tool", "tool": tool, "params": params}
    assert row["projection_hash"] == issued.projection_hash == projection_hash(projection)
    assert row["params"] == params
    # The bridge escapes commas in the C# string literal as Unicode escapes.
    prefix = "string idText = "
    id_literal, = [line.strip().removeprefix(prefix).removesuffix(";") for r in revit.requests
                   for line in csharp_lines(r.get("params", {}).get("code", "")) if line.strip().startswith(prefix)]
    assert json.loads(id_literal) == params["element_ids"]


ID_LIST_PICKERS = [
    ("change_type", {"category": "OST_Walls", "type_id": 42}),
    ("change_type_by_name", {"category": "OST_Walls", "type_name": "OST_Walls-TypeA"}),
    ("copy_elements", {"x": 10, "y": 0, "z": 0}),
    ("mirror_elements", {"axis_start_x": 0, "axis_start_y": 0, "axis_end_x": 100, "axis_end_y": 0}),
    ("move_elements", {"x": 10, "y": 0, "z": 0}),
    ("rotate_elements", {"angle": 90}),
    ("set_parameter", {"parameter_name": "Comments", "value": "Checked"}),
    ("zoom_to_elements", {}),
]


def test_structured_selection_requires_explicit_opt_in(harness, runner, revit):
    """Mutation: let an embedding caller bind a selection without opting into card review."""
    h = harness()
    with pytest.raises(ApiError) as refusal:
        runner.run(h.collect(h.prepare_call, h.session(), "zoom_to_elements", {}))
    assert refusal.value.payload["error"] == "selection_target" and not revit.requests


def test_reviewed_direct_call_refuses_scalar_picker(harness, runner, revit):
    """Mutation: allow a structured call with an element_id picker to bind the selection."""
    result = runner.run(completed(Service(harness(), "person").call("get_element_geometry", {}, dry_run=True)))
    assert result["code"] == "selection_target" and not revit.requests


@pytest.mark.parametrize("tool,params", ID_LIST_PICKERS)
def test_reviewed_direct_call_keeps_5000_live_ids(harness, runner, selection, tool, params):
    """Mutation: count the ID record or its bound parameter against the card at proposal or status."""
    ids = list(range(1000000, 1005000))
    selection.update(ids=list(map(str, ids)), count=len(ids))
    service = Service(harness(), "person")
    result = runner.run(completed(service.call(tool, params, dry_run=True)))
    card = result["card"]
    assert card["selection_count"] == 5000 and card["spec"]["selection"]["element_ids"] == ids
    binding, = [p for p in card["spec"]["parameters"] if p["name"] == "element_ids"]
    assert binding["evidence"] == "tool:current_selection" and binding["value"] == ",".join(map(str, ids))
    assert "4,980 more; 5,000 from the current selection" in card["card"]
    assert card["card_id"] == projection_hash(card["spec"])
    assert runner.run(service.thread_status(result["session_id"]))["card"] == card
    h = service.harness
    with pytest.raises(ApiError) as refused:
        runner.run(h.collect(h.confirm, h.find_session(result["session_id"]), unattended=True))
    assert refused.value.payload["error"] == "lean_needs_person" and not h.ports.revit.gate._tokens


@pytest.mark.parametrize("tool,params", [
    *ID_LIST_PICKERS, ("select_elements", {}), ("delete_elements", {}), ("select_in_box", {}), ("set_section_box", {}),
])
def test_all_id_list_tools_charge_typed_ids(harness, runner, revit, tool, params):
    """Mutation: exempt caller-supplied values based on the parameter name or ID-list spelling."""
    service = Service(harness(), "person")
    ids = ",".join(map(str, range(1000000, 1005000)))
    for derived in ([], ["element_ids"]):
        result = runner.run(completed(service.call(tool, params | {"element_ids": ids}, derived=derived, dry_run=True)))
        assert result["code"] == "invalid_args" and "element_ids has 40001 characters" in result["text"]
        assert not service.has_pending_card(result["session_id"]) and not revit.requests


@pytest.fixture
def element_filter(local):
    def install(picker):
        param = {"name": "element_ids", "type": "string", "source": "designer",
                 "default": "", "required": False, "description": "An empty filter means all elements."}
        if picker:
            param["choices_from"] = "elements"
        return local.store.solidify("filter_elements", 'var ids = "{element_ids}";\nreturn ids.Length == 0 ? "all" : ids;',
                                    description="Filter elements by ID.", parameters=[param])
    return install


@pytest.mark.parametrize("origin,picker,params", [
    pytest.param("user", False, {}, id="user-default-without-picker"),
    pytest.param("user", False, {"element_ids": ""}, id="user-explicit-empty-means-all"),
    pytest.param("user", True, {}, id="user-picker-empty-means-all"),
    pytest.param("builtin", False, {}, id="builtin-without-picker"),
])
def test_empty_element_filter_keeps_pack_semantics(harness, runner, model, revit, selection, local, tmp_path,
                                                   element_filter, origin, picker, params):
    pack = element_filter(picker)
    if origin == "builtin":
        local.store = ToolStore(user_dir=tmp_path / "user", builtin_dir=local.store.user_dir)
    h = harness()
    session = h.session()
    model.script("planner", tool_turn(run(params, pack.name)))
    events = runner.run(h.collect(h.message, session, "Run the element filter."))
    card, = [e.data for e in events if e.name == "spec"]
    assert card["selection_count"] == 2
    events = runner.run(h.collect(h.confirm, session, expected=card["card_id"]))
    assert any(e.name == "execution" and e.data["success"] for e in events)
    assert any('var ids = "";' in r.get("params", {}).get("code", "") for r in revit.requests)


@pytest.mark.parametrize("ids", [["42"], ["42", "43"]])
def test_geometry_scalar_binds_only_a_single_id(harness, runner, model, selection, ids):
    service = Service(harness(), "person")
    sid = runner.run(service.thread_start())["thread_id"]
    selection.update(ids=ids, count=len(ids))
    model.script("planner", tool_turn(run({"element_id": ""}, "get_element_geometry")))
    card = runner.run(completed(service.turn_start(sid, "Read selected geometry.")))["card"]
    assert card["selection_count"] == len(ids)
    assert [p["value"] for p in card["spec"]["parameters"] if p["name"] == "element_id"] == (
        [42] if len(ids) == 1 else [])
    # Mutation: always drop the picker's default, even when it could not be bound.
    if len(ids) == 1:
        assert "element_id" not in card["spec"]["omitted_defaults"]
    else:
        assert card["spec"]["omitted_defaults"]["element_id"] == ""
        assert 'element_id=""' in card["card"]


def test_integer_picker_cannot_bind_multiple_ids(harness, runner, model, selection, local, tmp_path):
    """Mutation: treat a scalar integer picker named element_ids as a structured ID list."""
    h = harness()
    pack = local.store.solidify(
        "element_picker", 'return "{element_ids}" == "" ? new UIDocument(document).Selection.GetElementIds().Count : 1;',
        description="Count the target elements.",
        parameters=[{"name": "element_ids", "type": "integer", "source": "default",
                     "choices_from": "elements", "required": False, "default": "",
                     "description": "Omit to use the current selection."}])
    local.store = ToolStore(user_dir=tmp_path / "user", builtin_dir=local.store.user_dir)
    refusal = runner.run(completed(Service(h, "person").call(pack.name, {}, dry_run=True)))
    assert refusal["code"] == "selection_target"
    model.script("planner", tool_turn(run({}, pack.name)))
    events = runner.run(h.collect(h.message, h.session(), "Use the current selection."))
    card, = [e.data for e in events if e.name == "spec"]
    assert card["selection_count"] == 2 and not card["spec"]["parameters"]


@pytest.mark.parametrize("tool", ["select_in_box", "set_section_box"])
def test_box_corners_do_not_bind_selection(harness, runner, model, tool):
    service = Service(harness(), "person")
    sid = runner.run(service.thread_start())["thread_id"]
    model.script("planner", tool_turn(run({"corner1_mm": "0,0,0", "corner2_mm": "900,900,900"}, tool)))
    card = runner.run(completed(service.turn_start(sid, "Use the box corners.")))["card"]
    assert "selection" not in card["spec"]
    assert all(p["name"] != "element_ids" for p in card["spec"]["parameters"])


def test_connect_failure_retires_token_and_allows_retry(harness, runner, revit, monkeypatch):
    h = harness()
    service = Service(h, "person")
    card = runner.run(completed(service.call("create_wall", PARAMS, dry_run=True)))
    sid, device = card["session_id"], h.ports.revit

    async def unavailable():
        raise ApiError(503, "revit_unreachable")

    with monkeypatch.context() as patch:
        patch.setattr(device, "client", unavailable)
        result = runner.run(completed(service.approval_respond(sid, "approve")))
    assert result["code"] == "revit_unreachable" and not writes(revit)
    token, = device.gate._tokens
    with pytest.raises(GateError, match="already redeemed"):
        device.gate.verify(token)
    assert (runner.run(service.thread_status(sid)))["card"] == card["card"]
    assert runner.run(completed(service.approval_respond(sid, "approve")))["execution"]["success"]
    assert len(writes(revit)) == 1


def test_cancel_during_gate_issue_retires_late_token(harness, runner, monkeypatch, revit):
    service = Service(harness(), "person")
    gate = service.harness.ports.revit.gate
    issue = gate.issue
    issuing, release, issued = threading.Event(), threading.Event(), threading.Event()

    def delayed(*args, **kwargs):
        issuing.set()
        assert release.wait(5)
        confirmation = issue(*args, **kwargs)
        issued.set()
        return confirmation

    async def exercise():
        sid = (await completed(service.call("create_wall", PARAMS, dry_run=True)))["session_id"]
        monkeypatch.setattr(gate, "issue", delayed)
        worker = asyncio.create_task(completed(service.approval_respond(sid, "approve")))
        try:
            assert await asyncio.to_thread(issuing.wait, 3)
            assert service.cancel_turn(sid)
            await asyncio.sleep(2 * CANCEL_RETRY_SECONDS)
        finally:
            release.set()
        assert (await worker)["code"] == "turn_interrupted"
        assert service.has_pending_card(sid) and not writes(revit)

    runner.run(exercise())
    assert issued.wait(3)
    token, = gate._tokens
    with pytest.raises(GateError, match="already redeemed"):
        gate.verify(token)


def test_receipt_error_after_write_consumes_card(harness, runner, revit, monkeypatch):
    h = harness()
    service = Service(h, "person")
    sid = runner.run(completed(service.call("create_wall", PARAMS, dry_run=True)))["session_id"]

    def broken(result):
        raise ApiError(500, "receipt_unavailable")

    monkeypatch.setattr(h.ports.revit, "execution_payload", broken)
    assert runner.run(completed(service.approval_respond(sid, "approve")))["code"] == "receipt_unavailable"
    assert runner.run(completed(service.approval_respond(sid, "approve")))["code"] == "not_ready"
    assert len(writes(revit)) == 1


def test_worker_inherits_first_iterators_context(harness, runner, monkeypatch):
    value = ContextVar("host_request", default="unset")
    service = Service(harness())

    async def model_stream(*args, **kwargs):
        yield value.get()

    monkeypatch.setattr(ports.FileModels, "stream", staticmethod(model_stream))

    async def exercise():
        value.set("creator")
        sid = (await service.thread_start())["thread_id"]
        stream = service.turn_start(sid, "Hello")

        async def iterate():
            value.set("first iterator")
            return await completed(stream)

        assert (await asyncio.create_task(iterate()))["text"] == "first iterator"

    runner.run(exercise())


def test_card_rechecked_after_host_prompt(harness, runner, model, revit):
    h = harness()
    model.script("planner", tool_turn(run()), tool_turn(run({**PARAMS, "end_x": 7000})))

    async def prompt(*args):
        # A co-located host can also use Harness directly while its person prompt waits.
        await h.collect(h.message, h.find_session(sid), "Change the wall length to 7000 mm.")

    service = Service(h, Approvals("person", prompt=prompt))
    sid = runner.run(service.thread_start())["thread_id"]
    card = runner.run(completed(service.turn_start(sid, BRIEF)))["card"]
    failed = runner.run(completed(service.approval_respond(sid, "approve", expected=card["card_id"])))
    assert failed["code"] == "card_changed" and not writes(revit)
    pending = h.pending(h.find_session(sid))
    assert pending and projection_hash(pending) != card["card_id"]


def test_active_approval_prompt_keeps_its_slot(harness, runner, model, monkeypatch):
    monkeypatch.setattr("revit_harness.session.MAX_SESSIONS", 1)
    entered, release = asyncio.Event(), asyncio.Event()

    async def prompt(*args):
        entered.set()
        await release.wait()
        return "declined"

    service = Service(harness(), Approvals("person", prompt=prompt))
    model.script("planner", tool_turn(run()))

    async def exercise():
        sid = (await service.thread_start())["thread_id"]
        await completed(service.turn_start(sid, BRIEF))
        worker = asyncio.create_task(completed(service.approval_respond(sid, "approve")))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            assert service.has_thread(sid)
            with pytest.raises(ApiError) as full:
                await service.thread_start()
            assert (full.value.status, full.value.payload["error"]) == (503, "sessions_full")
        finally:
            release.set()
            denied = await worker
        assert denied["code"] == "declined" and service.has_pending_card(sid)

    runner.run(exercise())


def test_has_thread_does_not_touch_create_or_resurrect(harness, runner, monkeypatch):
    h = harness()
    service = Service(h)
    monkeypatch.setattr("revit_harness.session.MAX_SESSIONS", 1)
    sid = runner.run(service.thread_start())["thread_id"]
    session = h.find_session(sid)
    session.last_active -= 10
    before = session.last_active
    assert service.has_thread(sid) and session.last_active == before
    assert not service.has_thread("missing") and len(h._sessions._sessions) == 1
    runner.run(service.thread_start())
    assert not service.has_thread(sid)  # The evicted session still has a strong reference here.
    sid = runner.run(service.thread_start())["thread_id"]
    h.find_session(sid).last_active = 0
    assert not service.has_thread(sid)


def test_awaiting_designer_tracks_ready_cards_and_open_forms(harness, runner, model):
    service = Service(harness())
    form_id = runner.run(service.thread_start())["thread_id"]
    card_id = runner.run(service.thread_start())["thread_id"]
    assert not service.any_awaiting_designer()
    model.script("planner", tool_turn(run()), tool_turn(ASK), text_turn("Thanks."))
    runner.run(completed(service.turn_start(card_id, BRIEF)))
    assert service.awaiting_designer(card_id) and not service.awaiting_designer(form_id)
    assert service.any_awaiting_designer()
    runner.run(completed(service.turn_start(form_id, "Choose a level.")))
    runner.run(service.dismiss(card_id))
    assert service.awaiting_designer(form_id) and not service.awaiting_designer(card_id)
    assert service.any_awaiting_designer()
    runner.run(completed(service.turn_answer(form_id, ["1"])))
    assert not service.awaiting_designer(form_id) and not service.any_awaiting_designer()


def test_awaiting_designer_is_a_live_service_scoped_peek(harness, runner):
    h = harness()
    service = Service(h)
    foreign = Service(h)
    card = runner.run(completed(service.call("create_wall", PARAMS, dry_run=True)))
    sid = card["session_id"]
    session = h.find_session(sid)
    session.last_active -= 10
    before = session.last_active
    with session.bridge_turn:
        assert service.awaiting_designer(sid) and service.any_awaiting_designer()
    assert session.last_active == before
    assert not foreign.awaiting_designer(sid) and not foreign.any_awaiting_designer()
    assert not service.awaiting_designer("unknown") and len(h._sessions._sessions) == 1
    session.last_active = 0
    assert not service.awaiting_designer(sid) and not service.any_awaiting_designer()


def test_awaiting_designer_ignores_card_for_another_device(harness, runner, monkeypatch):
    h = harness()
    service = Service(h)
    card = runner.run(completed(service.call("create_wall", PARAMS, dry_run=True)))
    sid = card["session_id"]
    assert service.awaiting_designer(sid)
    monkeypatch.setattr(h.ports.revit, "scope", "other-device")
    assert not service.awaiting_designer(sid) and not service.any_awaiting_designer()


@pytest.mark.parametrize("path,code", [
    ("policy", "lean_needs_person"), ("multiple", "lean_unsupported"), ("unexpected", "turn_error"),
    ("port", "host_device_offline"),
])
def test_completed_failure_codes(harness, runner, model, monkeypatch, path, code):
    class HostFailure(ApiError):
        pass

    h = harness()
    service = Service(h, "unattended" if path == "policy" else "person")
    sid = runner.run(service.thread_start())["thread_id"]
    model.script("planner", tool_turn(run(), run()) if path == "multiple" else tool_turn(run()))
    if path in ("unexpected", "port"):
        async def unavailable(*args, **kwargs):
            if path == "port":
                raise HostFailure(503, code, "Device unavailable.")
            raise RuntimeError("private failure detail")
        monkeypatch.setattr(h.ports.revit, "snapshot_now", unavailable)
    result = runner.run(completed(service.turn_start(sid, BRIEF)))
    assert result["code"] == code and (path == "port" or code in TURN_ERROR_CODES)
    assert "private failure detail" not in str(result)


def test_turn_error_logs_traceback_without_payload(harness, runner, monkeypatch, caplog):
    service = Service(harness())
    sid = runner.run(service.thread_start())["thread_id"]
    request, key, image = "private designer request", "fake-test-key", "ZmFrZS1pbWFnZQ=="

    async def broken(*args, **kwargs):
        raise RuntimeError(" ".join((request, key, image)))

    monkeypatch.setattr(service.harness.ports.revit, "snapshot_now", broken)
    result = runner.run(completed(service.turn_start(sid, request)))
    assert result["code"] == "turn_error"
    record, = [r for r in caplog.records if r.name == "revit_harness.service"]
    assert record.levelname == "ERROR" and record.exc_info and "in broken" in caplog.text
    assert all(private not in caplog.text for private in (request, key, image))


def test_a_prompt_can_only_name_an_identity_the_owner_listed(harness, runner, model, revit):
    """Mutation: record whatever name the prompt returns, so a prompt could write any identity
    into the ledger."""
    from revit_harness.service import Approved

    names = ["x", "designer:listed"]

    async def prompt(*args):
        return Approved(names[0])

    h = harness()
    model.script("planner", tool_turn(run()))
    service = Service(h, Approvals("person", "designer:test", prompt=prompt,
                                   identities=frozenset({"designer:listed"})))
    sid = runner.run(service.thread_start())["thread_id"]
    runner.run(completed(service.turn_start(sid, BRIEF)))
    failed = runner.run(completed(service.approval_respond(sid, "approve")))
    assert (failed["code"], failed["status"]) == ("approval_misconfigured", 500)
    assert not writes(revit) and not Ledger().recent() and service.has_pending_card(sid)
    names.pop(0)
    done = runner.run(completed(service.approval_respond(sid, "approve")))
    assert done["execution"]["success"] and len(writes(revit)) == 1
    assert [row["confirmed_by"] for row in Ledger().recent()] == ["designer:listed"]
