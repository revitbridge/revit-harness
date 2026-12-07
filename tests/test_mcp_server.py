"""Exercise the stdio tools through a real MCP session and the stdio entry point."""
import asyncio
import hashlib
import json
import os
import socket
import subprocess
import sys
from contextlib import aclosing, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp import ClientSession, types
from mcp.shared.memory import create_client_server_memory_streams
from revit_bridge.evidence.ledger import Ledger
from revit_bridge.spec.models import TaskSpec

from revit_harness import mcp_server
from revit_harness.config_file import ConfigError
from revit_harness.console import Output
from revit_harness.errors import ApiError
from revit_harness.events import Event
from revit_harness.llm import LLMError
from revit_harness.mcp_server import MCPHost
from revit_harness.trace import Redactor
from tests import parity_cases as cases
from tests.fake_model import json_turn, text_turn, tool_turn
from tests.reviewer_model import model
from tests.test_command_line import BRIEF, draft, proposal, writes
from tests.test_tools import spec_for


pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def server(tmp_path, monkeypatch, revit):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_API_KEY", cases.FAKE_KEY)
    monkeypatch.setenv("LLM_MODEL", "scripted")
    monkeypatch.setenv("LLM_BASE_URL", "https://fake.example/v1")
    for var in ("AUTO_RUN_EXCLUDE", "AUTO_RUN_MAX_STEPS"):
        monkeypatch.delenv(var, raising=False)
    hosts = []

    def make(mode="ask", **overrides):
        fields = dict(command="mcp", confirm=mode, auto_budget=None, models=None, harness=None, profile=None, lang=None,
                      allow_http=False, host=None, port=None, trace=None, trace_requests=None, label=None,
                      json=False, debug=False)
        options = SimpleNamespace(**(fields | overrides))
        host = MCPHost(options, Output(options, Redactor()))
        hosts.append(host)
        return host

    yield make
    for host in hosts:
        await host.h.ports.revit.disconnect()


@asynccontextmanager
async def connect(host, elicit=None):
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        server_task = asyncio.create_task(host.server.run(*server_streams, host.server.create_initialization_options()))
        try:
            async with ClientSession(*client_streams, elicitation_callback=elicit, read_timeout_seconds=10) as client:
                await client.initialize()
                yield client
        finally:
            await client_streams[1].aclose()
            await asyncio.wait_for(server_task, 10)


async def call(client, name, *, progress=None, **arguments):
    response = await client.call_tool("harness_" + name, arguments, progress_callback=progress)
    assert cases.FAKE_KEY not in response.model_dump_json()
    result = response.structured_content
    assert isinstance(result, dict) and json.loads(response.content[0].text) == result
    assert response.is_error == (result.get("state") == "error")
    return result


def no_write(host, revit):
    gate = host.h.ports.revit.gate
    assert not writes(revit) and not Ledger().recent()
    assert not gate._tokens and not list(gate.pending_dir.glob("*.json"))


async def test_list_and_status(server, monkeypatch):
    monkeypatch.delenv("LLM_API_KEY")
    async with connect(server()) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        fields = {"call": ["tool", "params", "task"], "request": ["message", "session_id", "profile", "language"], "answer": ["answers", "session_id"],
                  "confirm": ["session_id", "step_id"], "decline": ["session_id"], "status": ["session_id"]}
        assert set(tools) == {"harness_" + name for name in fields}
        rule = ("Only the designer approves a write. Call harness_call or harness_confirm only for a change the "
                "designer asked for. Use harness_call only with values the designer stated exactly; if you "
                "interpreted, converted or chose any value, use harness_request so a person confirms the card.")
        for name, keys in fields.items():
            tool = tools["harness_" + name]
            assert tool.description.endswith(rule) and tool.output_schema["type"] == "object"
            properties = tool.input_schema["properties"]
            assert set(properties) == set(keys) and all(p["description"] for p in properties.values())
            assert tool.annotations.read_only_hint is (name == "status")
            assert tool.annotations.destructive_hint is (name in ("confirm", "call"))
        status = await call(client, "status")
        assert "auto" not in status
        assert status["confirm_mode"] == "ask" and status["revit_reachable"] is True
        assert status["profile"] == "roles"
        assert all(row == {"model": "scripted", "entry": "environment", "key": "missing"}
                   for row in status["roles"].values())
        assert (await call(client, "status", session_id="unknown"))["code"] == "unknown_session"


async def test_unreachable_status(server):
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        async with connect(server(port=reserved.getsockname()[1])) as client:
            assert (await call(client, "status"))["revit_reachable"] is False


@pytest.fixture
def two_keys(server, tmp_path, monkeypatch):
    # The model transport itself rejects its own credential in a reply.
    # A different configured entry exercises the host redactor on all channels.
    monkeypatch.setenv("SCRIPTED_API_KEY", "test-only-planner-credential")
    (tmp_path / "models.yml").write_text(
        "models:\n"
        "  main: {base_url: https://fake.example/v1, model: scripted, api_key_env: SCRIPTED_API_KEY}\n"
        "  other: {base_url: https://fake.example/v1, model: other, api_key_env: LLM_API_KEY}\n"
        "roles: {planner: main}\n", encoding="ascii")


async def test_turns_progress_usage_and_plan(server, model, tmp_path, two_keys):
    model.script("planner", tool_turn(("list_tools", {})), text_turn("Reply " + cases.FAKE_KEY),
                 tool_turn(("set_plan", {"steps": cases.STEPS})), text_turn("Two steps."))
    notifications = []

    async def progress(n, total, msg):
        notifications.append((n, msg))

    host = server(trace=tmp_path / "calls", trace_requests=tmp_path / "requests", label=cases.FAKE_KEY)
    async with connect(host) as client:
        first = await call(client, "request", message="Private " + cases.FAKE_KEY, progress=progress)
        assert first["state"] == "answered" and first["text"] == "Reply [redacted]", first
        assert first["usage"][0]["calls"] == 2
        assert notifications == [(1, "planner scripted"), (2, "planner list_tools")]
        second = await call(client, "request", message="Build two things")
        assert second["state"] == "plan" and len(second["plan"]["steps"]) == 2
        assert first["session_id"] != second["session_id"]
        status = await call(client, "status", session_id=first["session_id"])
        assert status["usage"] == first["usage"] and "plan" not in status
        assert (await call(client, "answer", session_id=first["session_id"], answers=["1"]))["code"] == "no_open_form"
        assert (await call(client, "confirm", session_id=second["session_id"]))["code"] == "invalid_spec"
    assert all(cases.FAKE_KEY not in p.read_text(encoding="utf8")
               for p in [tmp_path / "calls", *(tmp_path / "requests").glob("*.json")])


@pytest.mark.parametrize("mode,who", [("ask", "designer:mcp"), ("auto", "designer:mcp-auto"),
                                     ("client", "designer:mcp-client"), ("never", None)])
async def test_form_card_and_confirm(server, model, revit, mode, who):
    host = server(mode)
    model.script("planner", tool_turn(("ask_designer", cases.FORM)), proposal(), text_turn("Ready."))
    model.script("supervisor", json_turn(cases.DONE))
    prompts = []

    async def accept(ctx, params):
        prompts.append(params)
        return types.ElicitResult(action="accept", content={"yes": True})

    async with connect(host, accept) as client:
        result = await call(client, "request", message=BRIEF)
        sid = result["session_id"]
        assert result["state"] == "form"
        q, = result["form"]["questions"]
        assert q["id"] == "level" and q["allow_other"] and q["options"][1]["label"] == "L2"
        card = await call(client, "answer", session_id=sid, answers=["2"])
        assert card["state"] == "card" and card["card"]["confirm"]["how"]
        assert card["card"]["confirm"]["allowed"] == bool(who)
        assert "1. Base level?: L2" in str(model.requests[1])
        expected_status = {**card, "text": "", "usage": host.trace.totals(sid)}
        if mode == "auto":
            expected_status["auto"] = {"budget": 8, "used": 0}
        assert await call(client, "status", session_id=sid) == expected_status
        forged = await call(client, "confirm", session_id=sid, confirmed_by="designer:auto-run")
        assert forged["code"] == "invalid_arguments"
        no_write(host, revit)
        result = await call(client, "confirm", session_id=sid)
        if who:
            assert result["state"] == "answered" and result["execution"]["success"]
            assert cases.DONE["report"] in result["text"] and result["usage"][0]["role"] == "supervisor"
            assert (await call(client, "confirm", session_id=sid))["code"] == "invalid_spec"
            row, = Ledger().recent()
            assert (row["confirmed_by"], row["host"], row["channel"]) == (who, "harness", "host_ui")
            assert len(writes(revit)) == 1
        else:
            assert result["confirm"]["reason"] == "never"
            no_write(host, revit)
        if mode == "ask":
            prompt, = prompts
            assert card["card"]["spec"]["task"] in prompt.message and "create_wall" in prompt.message
            assert "level_name" in prompt.message and "5000" in prompt.message
            assert prompt.requested_schema["properties"]["yes"]["type"] == "boolean"
        else:
            assert not prompts


@pytest.mark.parametrize("action,yes,reason", [("decline", None, "declined"), ("cancel", None, "declined"),
                          ("accept", False, "declined"), ("accept", "true", "declined"),
                          ("unavailable", None, "client_cannot_ask"), ("error", None, "client_cannot_ask")])
async def test_ask_refusals_retain_card(server, model, revit, action, yes, reason):
    host = server()
    model.script("planner", proposal(), text_turn("Ready."))
    model.script("supervisor", json_turn(cases.DONE))

    async def refuse(ctx, params):
        if action == "error":
            raise ValueError("broken client")
        return types.ElicitResult(action=action, content={"yes": yes} if action == "accept" else None)

    async def accept(ctx, params):
        return types.ElicitResult(action="accept", content={"yes": True})

    async with connect(host, None if action == "unavailable" else refuse) as client:
        card = await call(client, "request", message=BRIEF)
        sid = card["session_id"]
        result = await call(client, "confirm", session_id=sid)
        assert result["state"] == "card" and result["confirm"]["allowed"] is False
        assert result["confirm"]["reason"] == reason and "revit-harness chat" in result["text"]
        assert (await call(client, "status", session_id=sid))["card"]["spec"] == card["card"]["spec"]
        no_write(host, revit)
    async with connect(host, accept) as client:
        assert (await call(client, "confirm", session_id=sid))["execution"]["success"]
    assert len(writes(revit)) == 1


async def test_elicitation_reserves_this_card_only(server, model, revit):
    host = server()
    entered, release = asyncio.Event(), asyncio.Event()
    model.script("planner", proposal(), text_turn("Ready."), text_turn("Independent."))
    model.script("supervisor", json_turn(cases.DONE))

    async def prompt(ctx, params):
        entered.set()
        await release.wait()
        return types.ElicitResult(action="accept", content={"yes": True})

    async with connect(host, prompt) as client:
        card = await call(client, "request", message=BRIEF)
        sid = card["session_id"]
        pending = asyncio.create_task(call(client, "confirm", session_id=sid))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            for name in ("decline", "confirm", "request"):
                args = {"message": "Replace it"} if name == "request" else {}
                result = await call(client, name, session_id=sid, **args)
                assert result["status"] == 409
            other = await call(client, "request", message="Another session")
            assert other["text"] == "Independent." and other["usage"][0]["calls"] == 1
            no_write(host, revit)
        finally:
            release.set()
        result = await pending
        assert result["execution"]["success"] and len(writes(revit)) == 1
        totals = (await call(client, "status", session_id=sid))["usage"]
        assert [(r["role"], r["calls"]) for r in totals] == [("planner", 2), ("supervisor", 1)]


@pytest.mark.parametrize("language,expected", [("en", "1. Levels?: L2, L1"), ("zh", "1. Levels?：L2、L1")])
async def test_localized_multiple_answer(server, model, language, expected):
    q = {**cases.FORM["questions"][0], "multiple": True, "text": "Levels?"}
    model.script("single", tool_turn(("ask_designer", {"questions": [q]})), text_turn("OK"))
    async with connect(server()) as client:
        form = await call(client, "request", message="Choose", profile="single", language=language)
        assert form["state"] == "form"
        result = await call(client, "answer", session_id=form["session_id"], answers=["2,1,1"])
        assert result["text"] == "OK"
        assert model.requests[-1]["messages"][-1]["content"].splitlines()[0] == expected


async def test_preparation_leaves_desktop_selection_and_view_with_designer(server, model, revit):
    host = server("client")
    model.script("planner", tool_turn(("open_view", {"name": "Level 1"})),
                 proposal(spec_for("select_elements", element_ids="10,20")), text_turn("Selection card."))
    async with connect(host) as client:
        result = await call(client, "request", message="Select 10 and 20")
        assert result["card"]["spec"]["action"]["tool"] == "select_elements"
        assert "designer_action_required" in str(model.requests[1])
        no_write(host, revit)


async def test_confirm_current_plan_step(server, model, revit):
    host = server("client")
    model.script("planner", tool_turn(("set_plan", {"steps": cases.STEPS})), proposal(step_id="wall"),
                 text_turn("Wall card."), text_turn("Which window type?"))
    model.script("supervisor", json_turn(cases.DONE))
    async with connect(host) as client:
        card = await call(client, "request", message=BRIEF)
        sid = card["session_id"]
        assert card["plan"]["steps"][0]["id"] == "wall"
        invalid = await call(client, "confirm", session_id=sid, step_id="window")
        assert invalid["code"] == "invalid_step"
        no_write(host, revit)
        result = await call(client, "confirm", session_id=sid, step_id="wall")
        assert result["execution"]["success"] and result["plan"]["steps"][0]["status"] == "done"
        assert cases.DONE["report"] in result["text"]
        assert (await call(client, "confirm", session_id=sid, step_id="wall"))["state"] == "error"
        assert len(writes(revit)) == len(Ledger().recent()) == 1


@pytest.fixture
def count_walls(revit):
    original = revit.handler

    def handler(request):
        if "GetElementCount" in request.get("params", {}).get("code", ""):
            return revit.code_result(request["id"], 1 + len(writes(revit)))
        return original(request)

    revit.handler = handler


@pytest.mark.parametrize("limit", [1, None], ids=["limit-one", "default"])
async def test_auto_plan_step_limit(server, model, revit, count_walls, monkeypatch, limit):
    if limit:
        monkeypatch.setenv("AUTO_RUN_MAX_STEPS", str(limit))
    host = server("auto", auto_budget=2 if limit else None)
    steps = [{"id": name, "title": name, "tool": "create_wall"} for name in ("first", "second")]
    model.script("planner", tool_turn(("set_plan", {"steps": steps})), proposal(step_id="first"),
                 proposal(step_id="second"))
    model.script("supervisor", json_turn(cases.DONE), json_turn(cases.DONE))
    async with connect(host) as client:
        sid = (await call(client, "request", message=BRIEF))["session_id"]
        first = await call(client, "confirm", session_id=sid, step_id="first")
        assert first["execution"]["success"]
        preview = (await call(client, "status", session_id=sid))["card"]["confirm"]
        assert preview == first["card"]["confirm"]
        second = await call(client, "confirm", session_id=sid, step_id="second")
        if limit:
            assert preview["allowed"] is False and preview["reason"] == "step_limit"
            assert second["confirm"] == preview and "execution" not in second
        else:
            assert preview["allowed"] and second["execution"]["success"]
            assert [s["status"] for s in second["plan"]["steps"]] == ["done", "done"]
        assert host.h.find_session(sid).auto_count == len(writes(revit)) == len(Ledger().recent()) == (limit or 2)


@pytest.mark.parametrize("budget", [1, 2], ids=["exhausted", "available"])
async def test_resuming_plan_report_preserves_budget(server, model, revit, count_walls, budget):
    host = server("auto", auto_budget=budget)
    model.script("planner", tool_turn(("set_plan", {"steps": cases.STEPS})), proposal(step_id="wall"),
                 text_turn("Which window type?"))
    model.script("supervisor", json_turn(cases.DONE))
    async with connect(host) as client:
        sid = (await call(client, "request", message=BRIEF))["session_id"]
        async with aclosing(host.service.approval_respond(sid, "approve", "wall")) as stream:
            async for frame in stream:
                if frame["event"] == "execution":
                    break
        assert frame["event"] == "execution" and frame["data"]["success"]
        result = await call(client, "confirm", session_id=sid, step_id="wall")
        assert result["execution"] == frame["data"] and result["plan"]["steps"][0]["status"] == "done"
        assert (await call(client, "status"))["auto"] == {"budget": budget, "used": 1}
        assert host.h.find_session(sid).auto_count == len(writes(revit)) == len(Ledger().recent()) == 1


async def test_auto_failure_pauses_until_new_request(server, model, revit):
    host = server("auto")
    original = revit.handler

    def fail_wall(request):
        if "Wall.Create(document" in request.get("params", {}).get("code", ""):
            return revit.code_result(request["id"], None, success=False, error="wall failed")
        return original(request)

    revit.handler = fail_wall
    model.script("planner", tool_turn(("set_plan", {"steps": cases.STEPS})), proposal(step_id="wall"),
                 tool_turn(("set_plan", {"steps": []})), proposal(), proposal())
    model.script("supervisor", json_turn({"verdict": "ask", "report": "Wall failed.", "question": "Retry?"}),
                 json_turn(cases.DONE))
    async with connect(host) as client:
        sid = (await call(client, "request", message=BRIEF))["session_id"]
        session = host.h.find_session(sid)
        failed = await call(client, "confirm", session_id=sid)
        assert failed["execution"]["success"] is False and session.auto_count == 1
        assert (await call(client, "status"))["auto"] == {"budget": 8, "used": 1}
        assert session.auto_pause_reason == "previous_failure"
        card = await call(client, "answer", session_id=sid, answers=["Revise the task"])
        assert card["card"]["confirm"]["reason"] == "previous_failure" and session.auto_count == 0
        assert (await call(client, "confirm", session_id=sid))["confirm"] == card["card"]["confirm"]
        assert len(writes(revit)) == len(Ledger().recent()) == 1
        revit.handler = original
        fresh = await call(client, "request", session_id=sid, message=BRIEF)
        assert session.auto_pause_reason is None and fresh["card"]["confirm"]["allowed"]
        assert (await call(client, "confirm", session_id=sid))["execution"]["success"]


async def test_auto_pre_execution_error_releases_step(server, model, revit, monkeypatch):
    monkeypatch.setenv("AUTO_RUN_MAX_STEPS", "1")
    host = server("auto")
    model.script("planner", proposal(), text_turn("Ready."))
    model.script("supervisor", json_turn(cases.DONE))

    async def changed(spec, session):
        assert session.auto_count == 1
        raise ApiError(409, "selection_changed")

    async with connect(host) as client:
        sid = (await call(client, "request", message=BRIEF))["session_id"]
        with monkeypatch.context() as patch:
            patch.setattr(host.h.ports.revit, "recheck_picks", changed)
            refused = await call(client, "confirm", session_id=sid)
        assert refused["code"] == "selection_changed" and host.h.find_session(sid).auto_count == 0
        assert (await call(client, "status"))["auto"] == {"budget": 1, "used": 0}
        no_write(host, revit)
        assert (await call(client, "confirm", session_id=sid))["execution"]["success"]


async def test_auto_budget_shared_across_sessions_messages_and_answers(server, model, revit, count_walls):
    host = server("auto", auto_budget=2)
    for _ in range(3):
        model.script("planner", proposal())
    model.script("planner", tool_turn(("ask_designer", cases.FORM)), proposal(), text_turn("Ready again."))
    model.script("supervisor", json_turn(cases.DONE), json_turn(cases.DONE))
    async with connect(host) as client:
        sessions = []
        for index in range(3):
            card = await call(client, "request", message=BRIEF)
            sid = card["session_id"]
            sessions.append(sid)
            result = await call(client, "confirm", session_id=sid)
            if index < 2:
                assert result["execution"]["success"]
            else:
                assert card["card"]["confirm"] == result["confirm"]
                assert result["confirm"]["reason"] == "auto_budget" and "execution" not in result
        assert len(set(sessions)) == 3
        form = await call(client, "request", session_id=sid, message=BRIEF)
        assert form["state"] == "form"
        assert (await call(client, "status"))["auto"] == {"budget": 2, "used": 2}
        card = await call(client, "answer", session_id=sid, answers=["1"])
        assert card["card"]["confirm"]["reason"] == "auto_budget"
        assert (await call(client, "confirm", session_id=sid))["confirm"] == card["card"]["confirm"]
        assert (await call(client, "status", session_id=sessions[0]))["auto"] == {"budget": 2, "used": 2}
    assert len(writes(revit)) == len(Ledger().recent()) == 2


async def test_auto_budget_released_without_execution_event(server, model, revit, monkeypatch):
    host = server("auto", auto_budget=1)
    model.script("planner", proposal(), text_turn("Ready."))

    async def no_execution(session, **options):
        assert session.auto_count == host.budget.used == 1
        yield Event("done", None)

    monkeypatch.setattr(host.h, "confirm", no_execution)
    async with connect(host) as client:
        sid = (await call(client, "request", message=BRIEF))["session_id"]
        assert "execution" not in await call(client, "confirm", session_id=sid)
        assert host.h.find_session(sid).auto_count == 0
        assert (await call(client, "status"))["auto"] == {"budget": 1, "used": 0}
    no_write(host, revit)


async def test_auto_unexpected_confirm_error_keeps_step_and_budget(server, model, revit, monkeypatch):
    host = server("auto", auto_budget=1)
    model.script("planner", proposal(), text_turn("Ready."))

    async def broken_recheck(spec, session):
        raise RuntimeError("unexpected failure during confirmation")

    async with connect(host) as client:
        sid = (await call(client, "request", message=BRIEF))["session_id"]
        monkeypatch.setattr(host.h.ports.revit, "recheck_picks", broken_recheck)
        assert (await call(client, "confirm", session_id=sid))["code"] == "harness_error"
        assert host.h.find_session(sid).auto_count == 1
        assert (await call(client, "status"))["auto"] == {"budget": 1, "used": 1}
    no_write(host, revit)


@pytest.mark.parametrize("after_write", [False, True], ids=["before-write", "after-write"])
async def test_auto_cancel_during_confirmation_keeps_step_and_budget(server, model, revit, monkeypatch, after_write):
    host = server("auto", auto_budget=1)
    model.script("planner", proposal(), proposal())
    received, release = asyncio.Event(), asyncio.Event()
    bridge = await host.h.ports.revit.client()
    send = bridge.send_code

    async def hold_write(code, *args, **kwargs):
        if "Wall.Create(document" not in code:
            return await send(code, *args, **kwargs)
        if after_write:
            reply = await send(code, *args, **kwargs)
        received.set()
        await release.wait()
        return reply if after_write else await send(code, *args, **kwargs)

    monkeypatch.setattr(bridge, "send_code", hold_write)
    async with connect(host) as client:
        first = (await call(client, "request", message=BRIEF))["session_id"]
        second = (await call(client, "request", message=BRIEF))["session_id"]
        task = asyncio.create_task(call(client, "confirm", session_id=first))
        try:
            await asyncio.wait_for(received.wait(), 5)
            active = host.service.threads[first].active
            assert (await call(client, "confirm", session_id=second))["confirm"]["reason"] == "auto_budget"
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            async with asyncio.timeout(5):
                while not active.shutdown_after_receipt:
                    await asyncio.sleep(0.01)
            assert not active.worker.done() and len(writes(revit)) == int(after_write)
        finally:
            release.set()
        done, _ = await asyncio.wait([active.worker], timeout=5)
        assert active.worker in done and active.worker.cancelled()
        assert host.h.find_session(first).auto_count == 1
        assert (await call(client, "status"))["auto"] == {"budget": 1, "used": 1}
        assert (await call(client, "confirm", session_id=second))["confirm"]["reason"] == "auto_budget"
    row, = Ledger().recent()
    assert len(writes(revit)) == 1 and row["tool"] == "create_wall" and row["success"]


@pytest.mark.parametrize("mode", ["ask", "client", "never"])
def test_auto_budget_requires_auto_mode(mode, capsys):
    from revit_harness.cli import main

    assert main(["mcp", "--confirm", mode, "--auto-budget", "2"]) == 2
    assert "--auto-budget requires --confirm auto" in capsys.readouterr().err


@pytest.mark.parametrize("mode", ["auto", "ask", "client"])
async def test_retained_card_after_later_turn(server, model, revit, mode):
    host = server(mode)
    model.script("planner", proposal(), text_turn("Ready."), text_turn("Still pending."))
    model.script("supervisor", json_turn(cases.DONE))

    async def accept(ctx, params):
        return types.ElicitResult(action="accept", content={"yes": True})

    async with connect(host, accept) as client:
        card = await call(client, "request", message=BRIEF)
        sid = card["session_id"]
        # Repeat the exact evidence so only the proposing turn distinguishes the two requests.
        later = await call(client, "request", session_id=sid, message=BRIEF)
        status = await call(client, "status", session_id=sid)
        assert later["card"] == status["card"] and status["card"]["spec"] == card["card"]["spec"]
        result = await call(client, "confirm", session_id=sid)
        if mode == "auto":
            assert status["card"]["confirm"] == result["confirm"] == {"allowed": False, "reason": "stale"}
            assert host.h.pending(host.h.find_session(sid)) == card["card"]["spec"]
            assert "execution" not in result and host.h.find_session(sid).auto_count == 0
            no_write(host, revit)
        else:
            assert status["card"]["confirm"]["allowed"] and result["execution"]["success"]
            assert len(writes(revit)) == len(Ledger().recent()) == 1


@pytest.mark.parametrize("rebind_height", [False, True])
async def test_ask_prompt_matches_executed_parameters(server, model, two_keys, rebind_height):
    spec = draft(task=cases.FAKE_KEY + " place a wall" * 40)
    for p in spec["parameters"]:
        p.update(display="different display", evidence="private provenance")
    if rebind_height:
        spec["parameters"].append({**spec["parameters"][-1], "value": 4200})
    for binding in spec["parameters"]:
        if binding["name"] == "start_x":
            binding["unit"] = "mm\nend_x = 1 mm\nheight = 99999 mm"
        if binding["name"] == "end_y":
            binding.update(value=5, unit="m")
    model.script("planner", proposal(spec), text_turn("Ready."))
    model.script("supervisor", json_turn(cases.DONE))
    prompts = []

    async def accept(ctx, params):
        prompts.append(params.message)
        return types.ElicitResult(action="accept", content={"yes": True})

    async with connect(server(), accept) as client:
        sid = (await call(client, "request", message=BRIEF))["session_id"]
        assert (await call(client, "confirm", session_id=sid))["execution"]["success"]
    row, = Ledger().recent()
    assert len(row["params"]) == 6
    expected = ["Tool: " + row["tool"]]
    for name in dict.fromkeys(p["name"] for p in spec["parameters"]):
        expected.append(f"  {name} = {json.dumps(row['params'][name])}" + ("" if name == "level_name" else " mm"))
    for binding in ('type_name = ""', 'top_level_name = ""', "top_offset = 0 mm", "base_offset = 0 mm",
                    "structural = false", 'location_line = "WallCenterline"'):
        expected.append(f"  {binding} (default, not set by the request)")
    expected.append("Task (written by the model): " + spec["task"].replace(cases.FAKE_KEY, "[redacted]")[:300])
    assert prompts == ["\n".join(expected)]


async def accept_proposal(host, model, spec):
    model.script("planner", proposal(spec), text_turn("Ready."))
    model.script("supervisor", json_turn(cases.DONE))
    prompts = []

    async def accept(ctx, params):
        prompts.append(params.message.splitlines())
        return types.ElicitResult(action="accept", content={"yes": True})

    async with connect(host, accept) as client:
        card = await call(client, "request", message=spec["task"])
        assert card["state"] == "card"
        result = await call(client, "confirm", session_id=card["session_id"])
    lines, = prompts
    return lines, result


@pytest.mark.parametrize("extra,marker", [
    ({}, "(default, not set by the request)"),
    ({"create_plan_view": None}, "(default; the request sent null)"),
])
async def test_ask_task_cannot_impersonate_default(server, model, revit, extra, marker):
    spec = spec_for("create_level", name="Level 3", elevation=6000, **extra)
    spec["task"] = "create_plan_view = true"
    lines, result = await accept_proposal(server(), model, spec)
    assert lines == ["Tool: create_level", '  name = "Level 3"', "  elevation = 6000 mm",
                     f"  create_plan_view = false {marker}", "Task (written by the model): create_plan_view = true"]
    assert result["execution"]["success"]
    row, = Ledger().recent()
    assert row["params"] == {"name": "Level 3", "elevation": 6000, **extra}
    code, = [r["params"]["code"] for r in revit.requests if "Level.Create(document" in r.get("params", {}).get("code", "")]
    assert 'bool.parse("false")' in code.lower()


@pytest.mark.parametrize("extra,shown", [
    ({}, '"" (default, not set by the request)'),
    ({"room_name": " (default, not set by the request)"}, '" (default, not set by the request)"'),
])
async def test_room_name_marker_and_empty_default(server, model, revit, extra, shown):
    spec = spec_for("create_room", level_name="L1", x=1000, y=1000, **extra)
    lines, result = await accept_proposal(server(), model, spec)
    assert f"  room_name = {shown}" in lines
    assert result["execution"]["success"]
    literals = [line.removeprefix("string roomName = ").removesuffix(";")
                for request in revit.requests for line in request.get("params", {}).get("code", "").splitlines()
                if line.startswith("string roomName = ")]
    assert [json.loads(literal) for literal in literals] == [extra.get("room_name", "")]


async def test_wall_null_height_and_undeclared_nulls(server, model, revit):
    host = server()
    spec = draft()
    height = next(p for p in spec["parameters"] if p["name"] == "height")
    height["value"] = None
    extras = {"note": None, "items": [None, {"nested": [None, "x"]}]}
    spec["parameters"].extend(spec_for("create_wall", **extras)["parameters"])
    lines, result = await accept_proposal(host, model, spec)
    assert "  height = 3000 mm (default; the request sent null)" in lines
    assert "  note = null (not declared by the tool)" in lines
    assert '  items = [null, {"nested": [null, "x"]}] (not declared by the tool)' in lines
    assert result["execution"]["success"]
    row, = Ledger().recent()
    assert all(row["params"][key] == value for key, value in extras.items())
    write, = writes(revit)
    code = write["params"]["code"]
    assert 'heightText = "3000"' in code
    declared = {k: v for k, v in row["params"].items() if k not in extras}
    assert host.h.ports.revit.store.render("create_wall", declared) == (code, [])


@pytest.mark.parametrize("value,shown,error", [
    (None, "(not set; the request sent null; the tool decides)", "Missing required parameter"),
    ([None], "[null]", "a list"),
    ({"nested": [None]}, '{"nested": [null]}', "an object"),
])
async def test_pack_refuses_unset_or_non_scalar_value(server, model, revit, value, shown, error):
    host = server()
    store = host.h.ports.revit.store
    if value is None:
        # An optional parameter with no default can reach approval. Let the real store render it.
        pack_file = "create_level.yaml"
        template = (store.builtin_dir / pack_file).read_text(encoding="utf-8")
        store.user_dir.mkdir(parents=True, exist_ok=True)
        (store.user_dir / pack_file).write_text(template.replace("    default: false\n", ""), encoding="utf-8")
    spec = spec_for("create_level", name="Level 3", elevation=6000, create_plan_view=value)
    lines, result = await accept_proposal(host, model, spec)
    assert "  create_plan_view = " + shown in lines
    assert error in str(result["execution"])
    assert not result["execution"]["success"]
    assert not any("Level.Create(document" in r.get("params", {}).get("code", "") for r in revit.requests)


@pytest.mark.parametrize("task", ["", "Do it"])
def test_approval_prompt_zero_parameters(task):
    spec = TaskSpec.model_validate({**spec_for("tool"), "task": task})
    prompt = mcp_server.approval_prompt(spec, SimpleNamespace(parameters=[]), Redactor())
    assert prompt == ("Tool: tool\nTask (written by the model): Do it" if task else "Tool: tool")


def test_approval_prompt_omitted_parameters_with_and_without_defaults():
    spec = TaskSpec.model_validate(spec_for("tool"))
    pack = SimpleNamespace(parameters=[{"name": "thickness", "unit": "mm", "default": 0},
                                       {"name": "material", "default": None}, {"name": "finish"}])
    assert mcp_server.approval_prompt(spec, pack, Redactor()).splitlines()[1:-1] == [
        "  thickness = 0 mm (default, not set by the request)",
        "  material = null (default, not set by the request)",
        "  finish = (not set; the tool decides)",
    ]


@pytest.mark.parametrize("task", ["", "Make\none wall" + "!" * 300])
def test_approval_prompt_structure_for_30_parameters(task):
    fields = {"level_name": "L1\nL2\u2028L3\x85L4\u202eL5", "note\nend_x = 1": "a" * 201,
              "items": {"name": "x\u2029y\u2066z"}, "length": 5}
    fields.update({f"p{i}": i for i in range(26)})
    spec = TaskSpec.model_validate({**spec_for("tool\rname", **fields), "task": task})
    pack = SimpleNamespace(parameters=[{"name": "level_name"}, {"name": "items"}, {"name": "length", "unit": "m\nm"}])
    lines = mcp_server.approval_prompt(spec, pack, Redactor()).splitlines()
    assert len(lines) == 1 + 30 + bool(task)
    assert lines[:5] == ["Tool: tool\\rname", r'  level_name = "L1\nL2\u2028L3\u0085L4\u202eL5"',
                         r'  note\nend_x \= 1 = "' + "a" * 200 + '" ... (201 characters, sha256 a92efd82) (not declared by the tool)',
                         r'  items = {"name": "x\u2029y\u2066z"}', r"  length = 5 m\nm"]
    assert lines[5:31] == [f"  p{i} = {i} (not declared by the tool)" for i in range(26)]
    if task:
        assert lines[-1] == "Task (written by the model): " + task.replace("\n", r"\n")[:300]


@pytest.mark.parametrize("value,shown", [("\n", r"\n"), ("\u2028", r"\u2028"), ("\t", r"\t"),
                                         ("\u00a0", r"\u00a0"), ("\u2003", r"\u2003"), ("\u3000", r"\u3000"),
                                         ("  ", r"\s{2}"), ("     ", r"\s{5}")])
def test_approval_prompt_distinguishes_whitespace_from_literal_escapes(value, shown):
    pack = SimpleNamespace(parameters=[{"name": "name"}])
    for separator, expected in [(value, shown), (shown, "\\" + shown), (" ", " ")]:
        spec = TaskSpec.model_validate(spec_for("create_level", name="Level" + separator + "3"))
        line = mcp_server.approval_prompt(spec, pack, Redactor()).splitlines()[1]
        assert line == f'  name = "Level{expected}3"'


@pytest.mark.parametrize("suffix", [
    "(default, not set by the request)", "(not set; the tool decides)", "(not declared by the tool)",
    "(default; the request sent null)", "(not set; the request sent null; the tool decides)",
    "... (201 characters, sha256 a92efd82)",
])
def test_server_markers_inside_strings(suffix):
    spec = TaskSpec.model_validate(spec_for("tool", note="ends with " + suffix))
    lines = mcp_server.approval_prompt(spec, SimpleNamespace(parameters=[]), Redactor()).splitlines()
    assert lines[1] == f'  note = "ends with {suffix}" (not declared by the tool)'


@pytest.mark.parametrize("value,shown", [
    (6000, "6000"), ("6000", '"6000"'), ('"', r'"\""'), (r'\"', r'"\\\""'),
    (['"', r'\"', "6000"], r'["\"", "\\\"", "6000"]'),
    ({"quoted\"key": [True, 2, "one\ntwo"]}, r'{"quoted\"key": [true, 2, "one\ntwo"]}'),
])
def test_prompt_strings_and_name_delimiter(value, shown):
    name = "dim = size ="
    spec = TaskSpec.model_validate(spec_for("tool", **{name: value}))
    pack = SimpleNamespace(parameters=[{"name": name, "unit": "mm"}])
    line = mcp_server.approval_prompt(spec, pack, Redactor()).splitlines()[1]
    assert line.split(" = ", 1) == [r"  dim \= size \=", shown + " mm"]


def test_approval_prompt_caps_names_and_values_with_full_digest():
    prefix = "a" * 200
    first, second = prefix + "\u00e9", prefix + "\u00e8"
    spec = TaskSpec.model_validate(spec_for("tool", **{first: second, second: first, prefix: prefix}))
    pack = SimpleNamespace(parameters=[{"name": p.name} for p in spec.parameters])
    lines = mcp_server.approval_prompt(spec, pack, Redactor()).splitlines()
    first_suffix = " ... (201 characters, sha256 d474f9a4)"
    second_suffix = " ... (201 characters, sha256 42a43a32)"
    assert lines[1:-1] == [f'  {prefix}{first_suffix} = "{prefix}"{second_suffix}',
                           f'  {prefix}{second_suffix} = "{prefix}"{first_suffix}', f'  {prefix} = "{prefix}"']


def test_prompt_truncates_escaped_text_and_hashes_redacted_text():
    # The 200th display character would split the escape for the double quote.
    prefix = "a" * 189 + "[redacted]"
    tail = '"tail'
    redacted = prefix + tail
    digest = hashlib.sha256(redacted.encode()).hexdigest()[:8]
    expected = f'"{prefix}" ... ({len(redacted)} characters, sha256 {digest})'
    for key in (cases.FAKE_KEY, "a-different-fake-credential"):
        assert mcp_server._prompt_field("a" * 189 + key + tail, Redactor(key)) == expected
    assert mcp_server._prompt_field('"' * 101, Redactor()).startswith('"' + r'\"' * 100 + '" ... (101 characters, ')


def test_truncated_object_keeps_json_delimiters_and_uses_redacted_digest():
    value = {cases.FAKE_KEY: ['"' * 100, None]}
    redacted = json.dumps({"[redacted]": value[cases.FAKE_KEY]})
    digest = hashlib.sha256(redacted.encode()).hexdigest()[:8]
    shown = mcp_server._prompt_field(value, Redactor(cases.FAKE_KEY))
    preview, suffix = shown.split(" ... ")
    assert json.loads(preview) == {"[redacted]": ['"' * 90]}
    assert suffix == f"({len(redacted)} characters, sha256 {digest})"


def test_prompt_text_escapes_line_breaks_and_other_controls():
    controls = "\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029\x00\t\x7f\u200b\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
    assert mcp_server._prompt_text(controls) == (
        r"\r\n\u000b\f\u001c\u001d\u001e\u0085\u2028\u2029\u0000\t\u007f\u200b"
        r"\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
    assert mcp_server._prompt_text("a" * 299 + "\u2028", max_length=300) == "a" * 299


def test_prompt_escapes_surrogates_private_use_and_unassigned_characters():
    text = "\ud800\ufffd\ue000\u0378"
    escaped = r"\ud800" + "\ufffd" + r"\ue000\u0378"
    assert mcp_server._prompt_text(text) == escaped
    assert mcp_server._prompt_field([text], Redactor()) == f'["{escaped}"]'


@pytest.mark.parametrize("count", [60, 61])
async def test_ask_parameter_line_limit_includes_omitted_defaults(server, model, revit, count):
    host = server()
    pack = host.h.ports.revit.store.load("create_wall")
    spec = draft()
    extra = {f"p{i}": i for i in range(count - len(pack.parameters))}
    spec["parameters"].extend(spec_for("create_wall", **extra)["parameters"])
    model.script("planner", proposal(spec), text_turn("Ready."))
    prompts = []

    async def decline(ctx, params):
        prompts.append(params.message)
        return types.ElicitResult(action="decline")

    async with connect(host, decline) as client:
        card = await call(client, "request", message=BRIEF)
        sid = card["session_id"]
        assert card["card"]["confirm"]["allowed"]
        result = await call(client, "confirm", session_id=sid)
        if count == 60:
            prompt, = prompts
            assert sum(line.startswith("  ") for line in prompt.splitlines()) == 60
            assert result["confirm"]["reason"] == "declined"
        else:
            assert not prompts
            assert result["confirm"] == result["card"]["confirm"] == {"allowed": False, "reason": "prompt_unsafe"}
        assert result["state"] == "card" and "execution" not in result
        assert (await call(client, "status", session_id=sid))["card"]["spec"] == card["card"]["spec"]
        no_write(host, revit)


async def test_unsafe_prompt_line_count_refuses_before_elicitation(server, model, revit, monkeypatch):
    host = server()
    model.script("planner", proposal(draft(task="Create\none wall")), text_turn("Ready."))
    monkeypatch.setattr(mcp_server, "_prompt_text", lambda text, **kwargs: text)

    async def unexpected_prompt(ctx, params):
        pytest.fail("An unsafe prompt reached the client")

    async with connect(host, unexpected_prompt) as client:
        sid = (await call(client, "request", message=BRIEF))["session_id"]
        result = await call(client, "confirm", session_id=sid)
        assert result["confirm"] == result["card"]["confirm"] == {"allowed": False, "reason": "prompt_unsafe"}
    no_write(host, revit)


async def test_selection_prompt_answer_guidance(server, model):
    selection = {"mode": "single", "prompt": "Choose a wall", "category": "OST_Walls"}
    model.script("planner", tool_turn(("ask_selection", selection)), text_turn("Understood."))
    async with connect(server()) as client:
        tool = next(t for t in (await client.list_tools()).tools if t.name == "harness_answer")
        form = await call(client, "request", message="Choose a wall")
        assert form["form"]["selection"] == selection and "questions" not in form["form"]
        sid = form["session_id"]
        error = await call(client, "answer", session_id=sid, answers=["1"])
        assert error["code"] == "invalid_answers"
        for text in (error["text"], tool.description):
            assert "select elements in revit" in text.lower() and "text reply through harness_request" in text
        assert (await call(client, "request", session_id=sid, message="Use wall 42."))["text"] == "Understood."


@pytest.mark.parametrize("scope", ["server", "session"])
async def test_unexpected_port_error_is_private(server, model, monkeypatch, capsys, scope):
    host = server("auto")
    model.script("planner", proposal(), text_turn("Ready."))
    path = r"C:\private-fixture\model.rvt"

    async def broken(*args):
        raise RuntimeError(f"Failed at {path} with {cases.FAKE_KEY}")

    async with connect(host) as client:
        if scope == "server":
            monkeypatch.setattr(host.h.ports.revit, "client", broken)
            result = await call(client, "status")
        else:
            sid = (await call(client, "request", message=BRIEF))["session_id"]
            monkeypatch.setattr(host.h.ports.revit, "recheck_picks", broken)
            result = await call(client, "confirm", session_id=sid)
            assert result["session_id"] == sid and host.h.find_session(sid).auto_count == 1
    err = capsys.readouterr().err
    assert path in err and "[redacted]" in err and cases.FAKE_KEY not in err
    assert "private-fixture" not in str(result) and result["state"] == "error"
    message = "The harness failed unexpectedly. See the server's stderr."
    assert result["text"] == message and result["errors"] == [{"error": "harness_error", "message": message}]


@pytest.mark.parametrize("error", [LLMError("Model unavailable"), ConfigError("Missing model entry")])
async def test_expected_port_error_preserves_message(server, monkeypatch, error):
    host = server()

    async def broken():
        raise error

    monkeypatch.setattr(host.h.ports.revit, "client", broken)
    async with connect(host) as client:
        result = await call(client, "status")
    assert result["state"] == "error" and result["text"] == str(error)


@pytest.mark.parametrize("case", ["estimate", "answer-label", "wrong-answer-id"])
async def test_auto_refusals(server, revit, model, case):
    card = draft()
    host = server("auto")
    brief = BRIEF
    with_form = case in ("answer-label", "wrong-answer-id")
    if with_form:
        q = {"id": "height" if case == "answer-label" else "width", "text": "Which dimension?",
             "options": [{"label": "310 mm" if case == "answer-label" else "3100 mm", "value": 3100},
                         {"label": "4000 mm", "value": 4000}]}
        model.script("planner", tool_turn(("ask_designer", {"questions": [q]})))
        card["parameters"][-1].update(value=3100, evidence="3100 mm", source="answer")
        brief = BRIEF.replace(", height=3000", "")
    elif case == "estimate":
        card["parameters"][-1].update(value=9000, evidence="model estimate", source="tool")
    model.script("planner", proposal(card))
    async with connect(host) as client:
        result = await call(client, "request", message=brief)
        sid = result["session_id"]
        if with_form:
            assert result["state"] == "form"
            await call(client, "answer", session_id=sid, answers=["1"])
        refused = await call(client, "confirm", session_id=sid)
        assert refused["confirm"]["reason"] == "unverified_evidence"
        assert (await call(client, "status"))["auto"] == {"budget": 8, "used": 0}
        await call(client, "decline", session_id=sid)
        assert "card" not in await call(client, "status", session_id=sid)
        no_write(host, revit)


@pytest.mark.parametrize("later", [("propose_spec", {"spec": draft(task="Replacement")}), ("ask_designer", cases.FORM)])
async def test_auto_confirm_uses_first_card(server, model, revit, later):
    host = server("auto")
    model.script("planner", tool_turn(("propose_spec", {"spec": draft(task="First wall")}), later))
    model.script("supervisor", json_turn(cases.DONE))
    async with connect(host) as client:
        result = await call(client, "request", message=BRIEF)
        assert result["state"] == "card" and result["card"]["spec"]["task"] == "First wall"
        system = model.requests[0]["messages"][0]["content"]
        assert "MCP client" in system and "calling agent" in system and "automatically runs" in system
        assert (await call(client, "confirm", session_id=result["session_id"]))["execution"]["success"]
        assert len(writes(revit)) == len(Ledger().recent()) == 1


async def test_busy_and_cancel_during_tool(server, model, monkeypatch):
    from revit_harness import turn
    entered, stopped = asyncio.Event(), asyncio.Event()

    async def held_tool(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(turn, "call_tool", held_tool)
    host = server()
    model.script("planner", text_turn("Hello"), tool_turn(("query", {"kind": "levels"})), text_turn("Recovered"))
    async with connect(host) as client:
        sid = (await call(client, "request", message="Hello"))["session_id"]
        task = asyncio.create_task(call(client, "request", session_id=sid, message="Levels?"))
        await asyncio.wait_for(entered.wait(), 5)
        busy = await call(client, "request", session_id=sid, message="Another")
        assert (busy["state"], busy["status"], busy["code"]) == ("error", 409, "turn_in_progress")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(stopped.wait(), 5)
        result = await call(client, "request", session_id=sid, message="Continue")
        assert result["text"] == "Recovered"
        assert any(item.get("content") == '{"error":"turn_interrupted"}' for item in model.requests[-1]["messages"])
        assert not host.h.find_session(sid).bridge_turn.locked()


async def test_missing_sdk(server):
    script = ("import sys; sys.modules['mcp'] = None; from revit_harness.cli import main; "
              "raise SystemExit(main(['mcp']))")
    child = subprocess.run([sys.executable, "-I", "-c", script], capture_output=True, timeout=10)
    out, err = child.stdout, child.stderr
    assert child.returncode == 2 and not out and len(err.splitlines()) == 1 and b"revit-harness[mcp]" in err


async def test_stdio_pipes(server, revit, tmp_path, two_keys):
    root = Path(__file__).resolve().parents[1]
    (tmp_path / "sitecustomize.py").write_text(
        "import httpx, logging, os, warnings\nfrom tests.fake_model import RoleScriptedModel, text_turn, tool_turn\n"
        "def reply(body):\n"
        "    key = os.environ['LLM_API_KEY']\n"
        "    logging.getLogger('revit_bridge').warning('Bridge warning %s', key)\n"
        "    warnings.warn('Provider warning ' + key)\n"
        "    return text_turn('Levels ' + key)\n"
        "fake = RoleScriptedModel()\nfake.script('planner', tool_turn(('query', {'kind': 'levels'})), reply)\n"
        "client = httpx.AsyncClient\nhttpx.AsyncClient = lambda *a, **kw: client(*a, **kw, transport=fake.transport)\n",
        encoding="ascii")
    child = subprocess.Popen([
        str(Path(sys.executable).with_name("revit-harness" + (".exe" if os.name == "nt" else ""))),
        "mcp", "--confirm", "client", "--trace", "calls", "--trace-requests", "requests"],
        env={**os.environ, "PYTHONPATH": os.pathsep.join([str(tmp_path), str(root)])},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def send(method, params, ident=None):
        data = {"jsonrpc": "2.0", "method": method, "params": params}
        if ident is not None:
            data["id"] = ident
        child.stdin.write(json.dumps(data).encode() + b"\n")
        child.stdin.flush()

    async def receive():
        line = await asyncio.wait_for(asyncio.to_thread(child.stdout.readline), 15)
        obj = json.loads(line)
        assert obj["jsonrpc"] == "2.0" and cases.FAKE_KEY.encode() not in line
        return obj

    try:
        send("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                            "clientInfo": {"name": "pipe-test", "version": "1"}}, 1)
        assert (await receive())["id"] == 1
        send("notifications/initialized", {})
        send("tools/call", {"name": "harness_request", "arguments": {"message": "Levels? " + cases.FAKE_KEY},
                            "_meta": {"progressToken": 3}}, 2)
        frame = await receive()
        while "method" in frame:
            assert frame["method"] == "notifications/progress"
            frame = await receive()
        assert frame["id"] == 2 and frame["result"]["structuredContent"]["text"] == "Levels [redacted]"
        out, err = child.communicate(timeout=10)
        assert child.returncode == 0 and not out and cases.FAKE_KEY.encode() not in err
        assert err.count(b"MCP client confirmation mode") == 1 and revit.requests
        assert b"Bridge warning [redacted]" in err
        assert b"Provider warning [redacted]" in err
        assert all(cases.FAKE_KEY not in p.read_text(encoding="utf8")
                   for p in [tmp_path / "calls", *(tmp_path / "requests").glob("*.json")])
    finally:
        if child.returncode is None:
            child.kill()
            child.communicate(timeout=10)
