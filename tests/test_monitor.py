"""The monitor only supplies structured judgements. All writes still pass the MCP approval gate."""
import json

import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import cli, doctor
from tests.fake_model import FAKE_KEY, text_turn, tool_turn
from tests.fake_revit import WALL, model_handler
from tests.test_clients import CONVERSATION, GRID_CALL
from tests.test_grants_and_review import REASON, accepting, identities
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_project_grants import URI, choose, designer
from tests.test_tool_search import pack
from tests.test_write_batch import card_ids, entries, floors
from tests.test_write_code import ARGS, DELETING, LEVELS_UNCHANGED, call, compiling, level_counts, ran

pytestmark = pytest.mark.anyio
APPROVE = {"verdict": "approve", "reason": REASON}
REJECT = {"verdict": "reject", "reason": "The dimensions do not match the designer's request."}
DERIVED = {**GRID_CALL, "derived": ["start_x"]}
REVIEW = {"review": "approve", "review_reason": REASON}
IDENTITY = "monitor:mcp-review"


@pytest.fixture
def monitored(server, tmp_path, model):
    path = tmp_path / "roles.yml"
    path.write_text("""
models:
  main: {base_url: https://fake.example/v1, model: planner, api_key_env: LLM_API_KEY}
  flash: {base_url: https://fake.example/v1, model: deepseek-flash, api_key_env: LLM_API_KEY}
roles: {planner: main, monitor: flash}
""", encoding="utf-8")

    def make(**kwargs):
        return server(models=path, **kwargs)

    return make


def reply(**data):
    return tool_turn(("monitor", data), usage={"prompt_tokens": 60, "completion_tokens": 20})


def brief(request):
    assert request["model"] == "deepseek-flash"
    assert [t["function"]["name"] for t in request["tools"]] == ["monitor"]
    assert FAKE_KEY not in json.dumps(request)
    return json.loads(request["messages"][-1]["content"])


async def test_roles_budget_first_derived_and_plain_write(monitored, model, tmp_path, revit):
    trace = tmp_path / "trace.jsonl"
    host = monitored(trace=trace)
    info = doctor.model_report(tmp_path / "roles.yml", False)
    assert info["ok"] and info["roles"]["monitor"]["key"] == "set"
    async with connect(host) as client:
        status = await call(client, "status")
        assert status["roles"] == info["roles"]
        card = await call(client, "call", **DERIVED)
        assert [o["decision"] for o in card["ask_options"]] == ["once", "conversation", "decline"]
        assert (await call(client, "confirm", **card_ids(card), **CONVERSATION))["chat_approved"]
        assert (await call(client, "call", tool="create_wall", params=WALL))["granted"]
        assert not model.requests and host.granted_runs == 1
        revit.handler = model_handler()  # Fresh count delta for the second grid.
        model.turns.append(reply(**APPROVE))
        done = await call(client, "call", **DERIVED, task="创建轴网 " + FAKE_KEY)
        assert done["execution"]["success"] and done["monitor_reviewed"] and host.granted_runs == 2
        assert "agent_reviewed" not in done
        row, = done["usage"]
        assert row["role"] == "monitor" and row["input"] == 60 and row["ms"] >= 0
        request, = model.requests
        data = brief(request)
        assert data["operation"] == "review" and "创建轴网" in data["task"]
        mark = next(p for p in data["parameters"] if p["name"] == "start_x")
        assert mark["source"] == "agent" and mark["evidence"] == "agent:derived"
        history, = (await call(client, "status"))["monitor_reviewed"]
        assert history["reason"] == REASON and history["success"] and history["session_id"] == done["session_id"]
        assert identities() == [IDENTITY, "designer:mcp-call-grant", "designer:mcp-chat"]
    rows = [json.loads(s) for s in trace.read_text(encoding="utf-8").splitlines()]
    usage, timing = [r for r in rows if r.get("role") == "monitor"]
    assert usage["route"] == timing["route"] == "direct" and "ms" in usage
    assert timing["event"] == "harness_call" and "创建轴网" not in str(rows)
    for value in ("-1", "0", "nan", "inf"):
        assert cli.main(["mcp", "--print-instructions", "--monitor-budget", value]) == 2


@pytest.mark.parametrize("args", [ARGS, DELETING])
async def test_review_whole_code(monitored, model, level_counts, args):
    host = monitored()
    host.grants.add("*")
    model.turns.append(reply(**APPROVE))
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **args, expect=LEVELS_UNCHANGED)
        assert done["monitor_reviewed"] and identities() == [IDENTITY]
        data = brief(model.requests[0])
        assert data["code"][-1].startswith("  3: return") and len(data["code"]) == 3
        assert data["expect"] == LEVELS_UNCHANGED and data["tool"] == args["name"]
        if args == DELETING:
            assert data["flagged"] == [{"line": 2, "why": ["deletes"]}]
        else:
            assert data["parameters"][0]["source"] == "default"


@pytest.mark.parametrize("chat", [True, False])
async def test_rejection_persists_until_designer_approves_once(monitored, model, chat, revit):
    host = monitored()
    prompts = []
    model.turns.extend([reply(**REJECT), reply(**APPROVE)])
    async with connect(host, None if chat else accepting(prompts)) as client:
        if chat:
            first = await call(client, "call", **DERIVED)
            assert (await call(client, "confirm", **card_ids(first), **CONVERSATION))["chat_approved"]
        else:
            host.grants.add("*")
        before = identities()
        revit.handler = model_handler()
        refused = await call(client, "call", **DERIVED)
        assert refused["code"] == "monitor_rejected" and refused["reason"] == REJECT["reason"]
        assert "own loop" in refused["next"] and "designer" in refused["next"]
        ids = card_ids(refused)
        again = await call(client, "confirm", **ids, **REVIEW)
        assert again["code"] == "monitor_rejected" and identities() == before and not prompts
        answer = await call(client, "confirm", **ids)
        if chat:
            assert [o["decision"] for o in answer["ask_options"]] == ["once", "decline"]
            answer = await call(client, "confirm", **ids, designer_reply="Just once")
            assert answer["chat_approved"]
        else:
            assert len(prompts) == 1
        assert answer["execution"]["success"] and len(model.requests) == 1 and not host.granted_runs
        assert identities()[0] == ("designer:mcp-chat" if chat else "designer:mcp-call")


@pytest.mark.parametrize("bad,cause", [
    (text_turn(json.dumps(APPROVE)), "malformed"),
    (reply(verdict="approve", reason="short"), "malformed"),
    (reply(verdict="approve", reason="x" * 301), "malformed"),
    (reply(**APPROVE, grant=True), "malformed"),
    (tool_turn(("monitor", APPROVE), ("monitor", APPROVE)), "malformed"),
    ({"tool_calls": [{"name": "monitor", "raw": '{"verdict":'}]}, "malformed"),
    ({"tool_calls": [{"name": "monitor", "raw": '{"verdict":"reject","verdict":"approve","reason":"' + REASON + '"}'}]},
     "malformed"),
    ({**reply(**APPROVE), "finish": "length"}, "output_cut"),
    ({**reply(**APPROVE), "hang": True}, "timeout"),
    (None, "provider_error"),
])
async def test_unavailable_needs_separate_review(monitored, model, bad, cause):
    host = monitored(monitor_budget=.08 if cause == "timeout" else 20)
    host.grants.add("*")
    if bad:
        model.turns.append(bad)
    async with connect(host, accepting([])) as client:
        held = await call(client, "call", **DERIVED)
        assert held["code"] == "agent_review_required" and not identities() and not host.granted_runs
        assert held["monitor"] == "unavailable" and held["monitor_cause"] == cause
        ids = card_ids(held)
        assert (await call(client, "confirm", **ids))["code"] == "agent_review_required"
        done = await call(client, "confirm", **ids, **REVIEW)
        assert done["agent_reviewed"] and identities() == ["agent:mcp-review"] and host.granted_runs == 1
        assert len(model.requests) == 1


async def test_project_review_batch_and_no_http_retry(monitored, model, revit):
    floors(revit)
    host = monitored()
    async with designer(host, choose([], 2), uris=[URI]) as client:
        assert (await call(client, "call", **GRID_CALL))["granted"]
        model.turns.append(reply(**APPROVE))
        calls = entries()
        calls[1]["derived"] = ["width"]
        done = await call(client, "call", calls=calls, task="Two floors")
        assert done["monitor_reviewed"] and len(done["results"]) == 2 and host.granted_runs == 3
        assert len(brief(model.requests[0])["entries"]) == 2 and identities()[:2] == [IDENTITY, IDENTITY]
        model.refuse_usage_option = True
        held = await call(client, "call", **DERIVED)
        assert held["monitor_cause"] == "provider_error" and held["code"] == "agent_review_required"
        assert len(model.refused) == 1 and len(model.requests) == 1


async def test_selection_is_catalogue_only(monitored, model, revit):
    host = monitored()
    task = "创建一面墙"
    model.turns.extend([reply(picks=[{"name": "create_wall", "why": "Creates a wall"},
                                     {"name": "not_installed", "why": "Missing"}], none_fit=False),
                        text_turn("Not structured"), reply(picks=[], none_fit=True)])
    async with connect(host) as client:
        assert (await call(client, "tools", query="wall"))["picked_by"] == "lexical" and not model.requests
        picked = await call(client, "tools", task=task, detail="brief")
        assert picked["picked_by"] == "monitor" and not picked["none_fit"]
        tool, = picked["tools"]
        assert tool["name"] == "create_wall" and tool["parameters"] and len(picked["picks"]) == 1
        data = brief(model.requests[0])
        assert data["task"] == task and all("params" in row and "parameters" not in row for row in data["catalogue"])
        fallback = await call(client, "tools", task="create wall")
        assert fallback["picked_by"] == "lexical" and fallback["tools"][0]["name"] == "create_wall"
        empty = await call(client, "tools", task=task)
        assert not empty["tools"] and empty["none_fit"] and empty["picked_by"] == "monitor"
        assert (await call(client, "tools", task="x" * 601))["code"] == "invalid_arguments"
    assert not revit.requests and not host.service.threads and not Ledger().recent()


async def test_large_selection_uses_top_80(monitored, monkeypatch, model):
    host = monitored()
    installed = [pack(f"test_{i:03}", description="x" * 300) for i in range(130)]
    installed.extend([pack("zebra", description="Make a wall"), pack("bad", description="wall", failure_count=2)])
    monkeypatch.setattr(host.h.ports.revit.store, "list_tools", lambda: installed)
    model.turns.append(reply(picks=[], none_fit=True))
    async with connect(host) as client:
        await call(client, "tools", task="wall")
    rows = brief(model.requests[0])["catalogue"]
    assert len(rows) == 80 and rows[0]["name"] == "zebra" and all(r["name"] != "bad" for r in rows)
