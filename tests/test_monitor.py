"""The monitor only supplies structured judgements. All writes still pass the MCP approval gate."""
import asyncio
import hashlib
import json
from dataclasses import replace
from statistics import median
from types import SimpleNamespace

import httpx
import pytest
from mcp import types
from revit_bridge.evidence.ledger import Ledger

from revit_harness import cards, cli, doctor, monitor
from revit_harness.read_client import callback
from tests.fake_model import FAKE_KEY, text_turn, tool_turn
from tests.fake_revit import WALL, model_handler
from tests.test_clients import CONVERSATION, GRID_CALL
from tests.test_grants_and_review import REASON, accepting, identities
from tests.test_late_forms import conversations
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_project_grants import URI, choose, designer
from tests.test_tool_search import pack
from tests.test_write_batch import batch_evidence, card_ids, entries, floors
from tests.test_write_code import ARGS, DELETING, LEVELS_UNCHANGED, call, checked, compiling, level_counts, ran, publication

pytestmark = pytest.mark.anyio
APPROVE = {"verdict": "approve", "reason": REASON}
REJECT = {"verdict": "reject", "grounds": "mismatch", "reason": "The operation differs from the described task."}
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
    content = request["messages"][-1]["content"]
    data = json.loads(content.split("\n", 1)[0])
    if data["operation"] == "review":
        question = content.split("\n", 1)[1]
        assert question.endswith("?") and question in request["messages"][0]["content"]
    return data


@pytest.mark.parametrize("operation", ["relation", "select", "parameterize"])
async def test_long_monitor_explanations_are_redacted_in_full(monitored, model, operation):
    host = monitored()

    def data(value):
        return {
            "relation": dict(relation="new", tool=None, why=value),
            "select": dict(none_fit=False, picks=[dict(name="levels", why=value)]),
            "parameterize": dict(parameters=[dict(name="height", type="int", unit="", description=value,
                                                   candidates=[1])], leave=[]),
        }[operation]

    crossing = "x" * 490 + FAKE_KEY + "y" * 100
    parsed = monitor.REQUESTS[operation][0].model_validate(data(crossing), context=monitor.Redactor(FAKE_KEY))
    assert parsed.model_dump() == data("x" * 490 + "[redacted]" + "y" * 100)
    model.turns.extend(reply(**data(value)) for value in ("short", "x" * 3000, ""))
    async with host.h.bound():
        for expected in ("short", "x" * 3000):
            answer, cause = await monitor.ask(operation, {"catalogue": []})
            assert cause is None and answer.model_dump() == data(expected)
            assert host.trace.rows[-1]["monitor_reply"] == data(expected)
        assert await monitor.ask(operation, {"catalogue": []}) == (None, "malformed")
    assert not any(r.get("trimmed") for r in host.trace.rows)
    schema = model.requests[0]["tools"][0]["function"]["parameters"]
    if operation != "relation":
        schema = schema["$defs"]["Pick" if operation == "select" else "Parameter"]
    assert "maxLength" not in schema["properties"]["description" if operation == "parameterize" else "why"]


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
@pytest.mark.usefixtures("saving_cards")
async def test_review_whole_code(monitored, model, level_counts, revit, args):
    host = monitored()
    host.grants.add("*")
    model.turns.append(reply(**APPROVE))
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **args, expect=LEVELS_UNCHANGED)
        assert done["monitor_reviewed"] and identities() == [IDENTITY]
        data = brief(model.requests[0])
        assert data["code"] == cards.numbered_code(args["code"]) and "template" not in data
        rendered = checked(revit)[0]["params"]["code"]
        assert ran(revit)[0]["params"]["code"] == callback(rendered, expected="doc-1")
        assert data["rendered_sha256"] == hashlib.sha256(rendered.encode()).hexdigest()
        assert data["expect"] == LEVELS_UNCHANGED and data["tool"] == args["name"]
        if args == DELETING:
            assert data["flagged"] == [{"line": 2, "literals": ["{id}"]}]
            assert data["careful_lines"] == [{"line": 2, "why": ["deletes"]}]
        else:
            assert data["parameters"] == [dict(p, placeholder="{" + p["name"] + "}", unit=None,
                                               source="default", value=p["default"]) for p in args["parameters"]]
            assert 'prefix = "L", count = n * 2' in rendered and not data["flagged"]


async def test_planner_floor_template_and_helper_digest(monitored, model, level_counts, revit):
    from tests.test_autonomy import AUTO, unattended

    host = monitored(planner_code=True)
    walls = {"east": 1663925, "north": 1665800, "west": 1665740, "south": 1665601, "return": 1665678}
    code = "\n".join([
        'Level lvl = LevelByName(document, "{level_name}");',
        'FloorType ft = TypeByName<FloorType>(document, "{type_name}");',
        *(f"Curve c{name[0].upper()} = (ById(document, {{{name}_wall_id}}).Location as LocationCurve).Curve;"
          for name in walls),
        'return new { lvl, ft, cE, cN, cW, cS, cR, offset = Ft({offset_mm}) };'])
    parameters = [dict(name="level_name", type="string", default="L1", description="Level name"),
                  dict(name="type_name", type="string", default="floor-150mm", description="Floor type"),
                  dict(name="offset_mm", type="int", unit="mm", default=100, description="Offset"),
                  *(dict(name=name + "_wall_id", type="int", default=value, description=name + " wall ID")
                    for name, value in walls.items())]
    args = dict(name="survey_slab_edges", task="Survey five slab edges and their offset", considered=[],
                code=code, parameters=parameters, description="Find the five boundary curves and slab inputs.",
                uses=["LevelByName", "TypeByName", "ById", "Ft"], expect=LEVELS_UNCHANGED)
    model.turns.extend([tool_turn(("write_code", args)), reply(**APPROVE)])
    async with connect(host) as client:
        await unattended(client)
        card = await call(client, "request", message=args["task"])
        proposed = await call(client, "confirm", **card_ids(card))
        done = await call(client, "confirm", **card_ids(proposed), **AUTO)
        assert done["monitor_reviewed"]
        data = brief(model.requests[1])
        assert data["designer_request"] == args["task"]
        assert data["code"] == cards.numbered_code(code) and data["single_use"] and data["flagged"]
        assert data["parameters"] == [dict(p, placeholder="{" + p["name"] + "}", unit=p.get("unit"),
                                           source="default", value=p["default"]) for p in parameters]
        rendered = checked(revit)[0]["params"]["code"]
        assert 'ById(document, 1663925)' in rendered and 'LevelByName(document, "L1")' in rendered
        assert data["rendered_sha256"] == hashlib.sha256(rendered.encode()).hexdigest()
        assert ran(revit, "Curve cE")[0]["params"]["code"] == callback(rendered, expected="doc-1")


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
    attempts = 2 if cause in ("timeout", "provider_error", "malformed") else 1
    if bad:
        model.turns.extend([bad] * attempts)
    async with connect(host, accepting([])) as client:
        held = await call(client, "call", **DERIVED)
        assert held["code"] == "agent_review_required" and not identities() and not host.granted_runs
        assert held["monitor"] == "unavailable" and held["monitor_cause"] == cause
        ids = card_ids(held)
        assert (await call(client, "confirm", **ids))["code"] == "agent_review_required"
        done = await call(client, "confirm", **ids, **REVIEW)
        assert done["agent_reviewed"] and identities() == ["agent:mcp-review"] and host.granted_runs == 1
        assert len(model.requests) == attempts
        assert held["usage"][0]["calls"] == attempts


async def test_review_and_parameterize_deadlines_do_not_depend_on_brief_size(monitored, model):
    host = monitored()
    for operation in ("review", "parameterize"):
        assert monitor.deadline_seconds(operation, 1252, 20) == 60
        assert monitor.deadline_seconds(operation, 60_000, 3) == 9
    for operation in ("select", "relation"):
        assert monitor.deadline_seconds(operation, 60_000, 3) == 3
    now = 0
    host.h.ports = replace(host.h.ports, clock=SimpleNamespace(monotonic=lambda: now))

    def slow(request):
        nonlocal now
        now += 5
        return reply(**APPROVE)

    model.turns.extend([slow] * 2)
    async with host.h.bound():
        target = await host.h.ports.models.resolve("monitor")
        overhead = sum(len(m["content"]) for m in monitor._messages("review", {"task": ""}, target))
        for size in (5999, 6000):
            answer, cause = await monitor.ask("review", {"task": "墙" * (size - overhead)}, budget=2)
            assert not cause and answer.verdict == "approve"
    assert [r["brief_chars"] for r in host.trace.rows] == [5999, 6000]


@pytest.mark.parametrize("delta,when,end,approved", [
    ({"reasoning_content": "thinking"}, 19, 27, True),
    ({"content": "text"}, 19, 27, True),
    ({"tool_calls": [{"index": 0, "function": {"arguments": " "}}]}, 19, 27, True),
    ({"content": "stalled"}, 1, 21, False),
    ({"role": "assistant"}, 19, 21, False),
    ({"reasoning_content": "thinking"}, 19, 31, False),
])
@pytest.mark.parametrize("operation", ["review", "parameterize"])
async def test_only_recent_streamed_tokens_extend_once(monitored, model, delta, when, end, approved, operation):
    host = monitored()
    now = 0
    host.h.ports = replace(host.h.ports, clock=SimpleNamespace(monotonic=lambda: now))

    async def chunks():
        nonlocal now
        start = now
        for t in (when, when + .5):
            now = start + t
            yield ('data: ' + json.dumps({"choices": [{"delta": delta}]}) + '\n\n').encode()
        now = start + end
        answer = reply(**APPROVE) if operation == "review" else reply(parameters=[], leave=[])
        yield model._stream(answer, True).encode()

    model.transport = httpx.MockTransport(lambda _: httpx.Response(200, content=chunks()))
    async with host.h.bound():
        answer, cause = await monitor.ask(operation, {"task": "check"}, budget=20 / 3)
    if approved:
        assert (answer.verdict == "approve" if operation == "review" else answer.parameters == [])
        assert not cause and len(host.trace.rows) == 1
    else:
        assert cause == "timeout" and len(host.trace.rows) == 2


@pytest.mark.parametrize("failure", ["timeout", "transport"])
async def test_reask_has_own_usage_and_one_execution(monitored, model, tmp_path, monkeypatch, failure):
    path = tmp_path / "monitor.jsonl"
    host = monitored(trace=path, monitor_budget=.15)
    diagnostics = []
    monkeypatch.setattr(host.output, "diagnostic", diagnostics.append)
    host.grants.add("*")

    def fail(request):
        if failure == "timeout":
            return {"hang": True}
        raise httpx.ReadError("disconnected")

    model.turns.extend([fail, reply(**APPROVE), reply(**REJECT)])
    async with connect(host, accepting([])) as client, connect(host) as other:
        assert (await call(client, "status"))["monitor"] == dict.fromkeys(
            ["calls", "approvals", "rejections", "questions", "timeouts", "reasks", "trimmed", "median_ms", "max_ms",
             "skipped", "after", "after_rejected", "builtin", "tool_approved"], 0)
        done = await call(client, "call", **DERIVED)
        assert done["monitor_reviewed"] and done["execution"]["success"]
        assert done["usage"][0]["calls"] == 2 and done["usage"][0]["output"] is None
        assert model.requests[0] == model.requests[1] and identities() == [IDENTITY]
        rows = map(json.loads, path.read_text(encoding="utf-8").splitlines())
        first, second = [r for r in rows if not r.get("event")]
        assert first["failed"] and first["attempt"] == 1 and first["output"] is None
        assert second["attempt"] == 2 and second["output"] == 20 and second["outcome"] == "approve"
        assert first["brief_chars"] == second["brief_chars"] == sum(len(m["content"]) for m in model.requests[0]["messages"])
        assert sum(f"{first['brief_chars']} characters" in s for s in diagnostics) == int(failure == "timeout")
        assert (await call(client, "call", **DERIVED))["code"] == "monitor_rejected"
        assert len(model.requests) == 3 and identities() == [IDENTITY]
        times = [r["ms"] for r in host.trace.rows]
        expected = dict(calls=3, approvals=1, rejections=1, questions=0, timeouts=int(failure == "timeout"), reasks=1,
                        trimmed=0, median_ms=median(times), max_ms=max(times), skipped=0, after=0, after_rejected=0, builtin=0,
                        tool_approved=0)
        assert (await call(other, "status"))["monitor"] == expected
        assert (await call(client, "status", session_id=done["session_id"]))["monitor"] == expected


async def test_live_chat_stream_reschedules_the_asyncio_timeout(monitored, model):
    host = monitored()

    async def thinking():
        loop = asyncio.get_running_loop()
        end = loop.time() + .60
        while loop.time() < end:
            yield b'data: {"choices":[{"delta":{"reasoning_content":"."}}]}\n\n'
            await asyncio.sleep(.025)
        yield model._stream(reply(**APPROVE), True).encode()

    model.transport = httpx.MockTransport(lambda _: httpx.Response(200, content=thinking()))
    async with host.h.bound():
        answer, cause = await monitor.ask("review", {"task": "check"}, budget=.5 / 3)
    assert not cause and answer.verdict == "approve" and len(host.trace.rows) == 1


@pytest.mark.usefixtures("saving_cards")
async def test_approval_usage_separates_timed_out_save_mapping(monitored, model, level_counts, revit):
    host = monitored(no_generalize=True)
    host.grants.add("*")
    now = 0
    host.h.ports = replace(host.h.ports, clock=SimpleNamespace(monotonic=lambda: now))

    def delayed(request):
        nonlocal now
        if brief(request)["operation"] == "review":
            now += 6
            return reply(**APPROVE)
        now += 20
        raise httpx.ReadTimeout("No usage chunk")

    model.turns.extend([delayed, delayed, delayed])
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **dict(ARGS, parameters=[], code="// LabelMarker\nvar width = 150; return width;"),
                          expect=LEVELS_UNCHANGED)
        assert done["monitor_reviewed"] and len(ran(revit)) == 1
        grouped, = done["usage"]
        assert grouped["calls"] == 1 and grouped["ms"] == 6000 and grouped["output"] == 20
        await publication(client, done)
        grouped, = host.trace.totals(done["session_id"])
        assert grouped["calls"] == 3 and grouped["ms"] == 46_000 and grouped["output"] is None
        assert [(r["operation"], r["outcome"], r["output"]) for r in host.trace.rows] == [
            ("review", "approve", 20), ("parameterize", "timeout", None), ("parameterize", "timeout", None)]
        assert model.requests[1] == model.requests[2]
        assert (await call(client, "status"))["monitor"]["reasks"] == 1


@pytest.mark.usefixtures("individual_entries")
async def test_project_review_batch_and_no_http_retry(monitored, model, revit, conversations):
    floors(revit)
    host = monitored()
    async with designer(host, choose([], 0), uris=[URI]) as client:
        await call(client, "status")
        host.project_grants.allow(conversations[-1].project, "test")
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
        model.turns.append(reply(picks=[], none_fit=True))
        cut = await call(client, "tools", task="x" * 601)
        assert cut["cut"] and cut["picked_by"] == "monitor"
        assert brief(model.requests[-1])["task"] == "x" * 600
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


@pytest.mark.parametrize("route", ["single", "batch", "planner"])
async def test_review_renders_saved_tool_and_inputs(monitored, model, level_counts, revit, route):
    from tests.test_evolution import NAME, install

    host = monitored()
    port, _, _ = install(host)
    host.grants.add("*")
    args = {"tool": NAME, "params": {"prefix": "Z"}, "expect": LEVELS_UNCHANGED}
    if route == "batch":
        port.new_tools.trust(port.store, NAME)
    async with connect(host, accepting([])) as client:
        if route == "planner":
            model.script("planner", tool_turn(("run", {**args, "task": ARGS["task"]})))
            card = await call(client, "request", message=ARGS["task"])
            run = next(t["function"] for t in model.requests[0]["tools"] if t["function"]["name"] == "run")
            assert "expect" in run["parameters"]["properties"]
            model.turns.append(reply(**APPROVE))
            done = await call(client, "confirm", **card_ids(card))
        else:
            model.turns.append(reply(**APPROVE))
            if route == "batch":
                done = await call(client, "call", calls=[{**args, "derived": ["prefix"]}])
            else:
                done = await call(client, "call", **args)
        assert done.get("monitor_reviewed"), done
        data = brief(model.requests[-1])
        if route == "batch":
            data, = data["entries"]
            assert data["expect"] == LEVELS_UNCHANGED and done["counts"] == {"OST_Levels": 0}
            assert batch_evidence(Ledger().recent()[0])["execution"]["checks"][0]["passed"]
        else:
            assert data["expect"] == LEVELS_UNCHANGED and done["checks"][0]["passed"]
        assert data["description"] == ARGS["description"]
        assert "declared_parameters" not in data and "omitted_defaults" not in data
        assert data["code"] == cards.numbered_code(ARGS["code"])
        prefix, factor = data["parameters"]
        assert (prefix["name"], prefix["type"], prefix["unit"], prefix["default"], prefix["value"]) == (
            "prefix", "string", None, "L", "Z")
        assert prefix["source"] == {"single": "designer", "batch": "agent", "planner": "preference"}[route]
        if route == "batch":
            assert prefix["evidence"] == "agent:derived"
        assert factor["default"] == factor["value"] == 2 and factor["source"] == "default"
        rendered, errors = port.store.render(NAME, args["params"])
        assert not errors and 'prefix = "Z", count = n * 2' in rendered
        assert data["rendered_sha256"] == hashlib.sha256(rendered.encode()).hexdigest()
        assert ran(revit)[0]["params"]["code"] == callback(rendered, expected="doc-1")
        assert "owner allows" not in model.requests[-1]["messages"][0]["content"]


async def test_review_keeps_authors_braces_and_marks_only_parameters(monitored, model, level_counts, revit):
    host = monitored()
    host.grants.add("*")
    code = 'var s = "{literal}"; var values = new[]{s};\n' + ARGS["code"]
    model.turns.append(reply(**REJECT))
    async with connect(host, accepting([])) as client:
        held = await call(client, "code", **dict(ARGS, code=code), expect=LEVELS_UNCHANGED)
        review = brief(model.requests[0])
        assert review["code"] == cards.numbered_code(code)
        assert "{literal}" in held["card"]["card"] and "new[]{s}" in held["card"]["card"]
        assert [p["placeholder"] for p in review["parameters"]] == ["{prefix}", "{factor}"]
        rendered = checked(revit)[0]["params"]["code"]
        assert review["rendered_sha256"] == hashlib.sha256(rendered.encode()).hexdigest()


async def test_installed_review_reverses_only_bridge_escapes_and_hashes_rendered_code(monitored, model, level_counts):
    from revit_harness.written_code import shielded
    from tests.test_code_entries import BRACES, BRACE_ARGS

    host = monitored()
    host.grants.add("*")
    port = host.h.ports.revit
    name = BRACE_ARGS["name"]
    code = (r'var literal = "\\u007bslash} { text }"; var verbatim = @"\u007bword}";' + "\n" + BRACES)
    template, problems = shielded(code, {"label", "factor"})
    assert not problems and template != code
    port.store.solidify(name=name, code=template, description=BRACE_ARGS["description"],
                        parameters=BRACE_ARGS["parameters"])
    params = {"label": "Z", "factor": 7}
    rendered, problems = port.store.render(name, params)
    assert not problems and "{ outer }" in rendered
    model.turns.append(reply(**REJECT))
    async with connect(host, accepting([])) as client:
        result = await call(client, "call", tool=name, params=params, expect=LEVELS_UNCHANGED)
        assert result["code"] == "monitor_rejected"
        review = brief(model.requests[0])
        assert review["code"] == cards.numbered_code(code)
        assert [p["placeholder"] for p in review["parameters"]] == ["{label}", "{factor}"]
        assert review["rendered_sha256"] == hashlib.sha256(rendered.encode()).hexdigest()
        assert port.store.load(name).code_template == template


@pytest.mark.usefixtures("individual_entries")
async def test_batch_shares_helper_sources(monitored, model, level_counts):
    host = monitored()
    host.grants.add("*")
    port = host.h.ports.revit
    name = "label_values"
    port.store.solidify(name=name, code=ARGS["code"], description=ARGS["description"],
                        parameters=ARGS["parameters"], uses={"Ft": 1, "Pt": 1})
    port.new_tools.trust(port.store, name)
    model.turns.append(reply(**REJECT))
    async with connect(host, accepting([])) as client:
        await call(client, "call", calls=[dict(tool=name, params={"prefix": label},
                                              derived=["prefix"], expect=LEVELS_UNCHANGED) for label in ("A", "B")])
        data = brief(model.requests[-1])
        assert [h["name"] for h in data["trusted library source"]] == ["Ft", "Pt"]
        assert len(data["entries"]) == 2
        assert all(e["uses"] == {"Ft": 1, "Pt": 1} and "trusted library source" not in e for e in data["entries"])


async def test_installed_template_distinguishes_literal_id_from_inputs(monitored, model, level_counts):
    host = monitored()
    host.grants.add("*")
    port = host.h.ports.revit
    name = "survey_wall_pair"
    code = ('var first = document.GetElement(new ElementId({wall_id}));\r\n'
            'var other = document.GetElement("{unique_id}");\u2028'
            'return document.GetElement(new ElementId(1665800));')
    port.store.solidify(name=name, code=code, description="Find the walls.", parameters=[
        dict(name="wall_id", type="int", description="First wall"),
        dict(name="unique_id", type="string", source="designer", default="abc", description="Other wall")])
    model.turns.append(reply(**REJECT))
    async with connect(host, accepting([])) as client:
        held = await call(client, "call", tool=name, params={"wall_id": 1663925}, expect=LEVELS_UNCHANGED)
        assert held["code"] == "monitor_rejected"
        data = brief(model.requests[0])
        assert data["code"] == cards.numbered_code(code)
        assert data["flagged"] == [{"line": 3, "literals": ["1665800"]}]
        assert "omitted_defaults" not in data
        assert [(p["default"], p["value"], p["source"]) for p in data["parameters"]] == [
            (None, 1663925, "designer"), ("abc", "abc", "default")]


async def test_repeat_rejection_uses_first_reason_per_connection(monitored, model, monkeypatch):
    from revit_harness import mcp_server

    assert mcp_server.MAX_REJECTIONS == 64
    monkeypatch.setattr(mcp_server, "MAX_REJECTIONS", 2)
    host = monitored()
    host.grants.add("*")
    model.turns.extend([reply(**REJECT)] * 3 + [reply(**APPROVE)])
    async with connect(host, accepting([])) as client, connect(host, accepting([])) as other:
        first = await call(client, "call", **DERIVED)
        await call(client, "decline", session_id=first["session_id"])
        again = await call(client, "call", **DERIVED)
        assert again["card"]["card_id"] == first["card"]["card_id"]
        assert again["code"] == "monitor_rejected" and again["reason"] == REJECT["reason"]
        assert not identities() and len(model.requests) == 1
        for task in ("second", "third"):
            assert (await call(client, "call", **DERIVED, task=task))["code"] == "monitor_rejected"
        assert len(model.requests) == 1
        for x in (100, 200):
            changed = {**DERIVED, "params": {**DERIVED["params"], "start_x": x}}
            assert (await call(client, "call", **changed))["code"] == "monitor_rejected"
        assert (await call(other, "call", **DERIVED, task="third"))["monitor_reviewed"]
        assert len(model.requests) == 4
        model.turns.append(reply(**REJECT))
        assert (await call(client, "call", **DERIVED))["code"] == "monitor_rejected"
        assert len(model.requests) == 5


async def test_oversized_card_is_a_rejection_not_agent_review(monitored, model, monkeypatch):
    from revit_harness import monitor

    host = monitored()
    host.grants.add("*")
    monkeypatch.setattr(monitor, "MONITOR_BRIEF_CHARS", 100)
    async with connect(host, accepting([])) as client:
        refused = await call(client, "call", **DERIVED)
        assert refused["code"] == "monitor_rejected" and "monitor_cause" not in refused
        assert refused["reason"] == "The card is too large for the monitor to review."
        assert (await call(client, "confirm", **card_ids(refused), **REVIEW))["code"] == "monitor_rejected"
    assert not model.requests and not identities()


async def test_no_chat_approval_keeps_agent_review_with_configured_monitor(monitored, model):
    host = monitored(no_chat_approval=True)
    host.grants.add("*")
    model.turns.append(reply(**APPROVE))
    async with connect(host, accepting([])) as client:
        held = await call(client, "call", **DERIVED)
        assert held["code"] == "agent_review_required" and "monitor" not in held
        done = await call(client, "confirm", **card_ids(held), **REVIEW)
        assert done["agent_reviewed"] and identities() == ["agent:mcp-review"]
        assert not model.requests


@pytest.mark.parametrize("decision", ["once", "conversation"])
async def test_outstanding_chat_answer_survives_another_rejection(monitored, model, decision, conversations):
    host = monitored()
    model.turns.append(reply(**REJECT))
    async with connect(host) as client:
        original = await call(client, "call", **DERIVED)
        conversations[0].conversation_grant = "chat"
        other = await call(client, "call", **DERIVED)
        assert other["code"] == "monitor_rejected"
        done = await call(client, "confirm", **card_ids(original), designer_decision=decision, designer_reply="Yes")
        assert done["chat_approved"] and done["execution"]["success"]
        assert identities() == ["designer:mcp-chat"] and len(model.requests) == 1


async def test_outstanding_form_answer_survives_another_rejection(monitored, model):
    from revit_harness import mcp_server

    host = monitored()
    model.turns.append(reply(**REJECT))
    async with designer(host, accepting([]), protocol="2026-07-28") as client:
        async def submit(ticket=None, **responses):
            return await client.session.call_tool("harness_call", DERIVED, allow_input_required=True,
                                                  request_state=ticket.request_state if ticket else None,
                                                  input_responses=responses or None)

        form = await submit()
        assert "approve" in form.input_requests
        host.grants.add("*")
        assert (await call(client, "call", **DERIVED))["code"] == "monitor_rejected"
        done = await submit(form, approve=types.ElicitResult(action="accept", content={"decision": "once"}))
        assert done.structured_content["execution"]["success"]
        assert identities() == ["designer:mcp-call"] and len(model.requests) == 1


async def test_rejection_projection_ignores_snapshots_but_binds_document_and_expect(monitored, model, level_counts):
    from revit_harness.cards import CodeSpec, Deleted

    host = monitored()
    host.grants.add("*")
    model.turns.append(reply(**REJECT))
    async with connect(host, accepting([])) as client:
        first = await call(client, "code", **ARGS, expect=LEVELS_UNCHANGED)
        spec = CodeSpec.model_validate(first["card"]["spec"])
        key = host.rejection_key(spec)
        assert host.rejection_key(spec.model_copy(update={"task": "A new description", "snapshot_fingerprint": "new",
                                                          "snapshot_document_state": None})) == key
        assert host.rejection_key(spec.model_copy(update={"snapshot_document_id": "other"})) != key
        assert host.rejection_key(spec.model_copy(update={"expect": [Deleted(category="OST_Levels", deleted=1)]})) != key
        again = await call(client, "code", **dict(ARGS, task=ARGS["task"] + " please"), expect=LEVELS_UNCHANGED)
        assert again["code"] == "monitor_rejected" and len(model.requests) == 1


@pytest.mark.parametrize("scope", ["conversation", "project", "autonomy"])
async def test_missing_batch_expect_refuses_all_before_reads(monitored, model, revit, scope):
    from revit_harness.project_grants import project_from_roots
    from tests.test_autonomy import AUTO, unattended
    from tests.test_evolution import NAME, install

    host = monitored()
    port, _, _ = install(host)
    port.new_tools.trust(port.store, NAME)
    if scope == "conversation":
        host.grants.add("*")
    elif scope == "project":
        host.project_grants.allow(project_from_roots([URI], str), "Fake designer")
    handler = None if scope == "autonomy" else accepting([])
    async with designer(host, handler, uris=[URI]) as client:
        if scope == "autonomy":
            await unattended(client)
            model.turns.append(reply(**APPROVE))
            card = await call(client, "call", **GRID_CALL)
            assert (await call(client, "confirm", **card_ids(card), **AUTO))["autonomous"]
        before = identities()
        revit.requests.clear()
        result = await call(client, "call", calls=[GRID_CALL, {"tool": NAME, "params": {}}])
        assert result.get("code") == "expect_required" and "card" not in result, result
        assert not revit.requests and identities() == before and len(model.requests) == (scope == "autonomy")


@pytest.mark.parametrize("scope", ["personal", "conversation", "autonomy"])
@pytest.mark.usefixtures("individual_entries")
async def test_batch_counts_around_each_dispatch_and_stops_on_mismatch(monitored, model, level_counts, revit, scope):
    from tests.test_autonomy import AUTO, unattended
    from tests.test_evolution import NAME, install
    from tests.test_write_code import LEVEL_DELETED, MARK

    host = monitored()
    port, _, _ = install(host)
    port.new_tools.trust(port.store, NAME)
    if scope == "conversation":
        host.grants.add("*")
    prompts = []
    entry = {"tool": NAME, "params": {}, "expect": LEVELS_UNCHANGED}
    calls = [entry, {**entry, "expect": LEVEL_DELETED}, entry]
    async with connect(host, None if scope == "autonomy" else accepting(prompts)) as client:
        proposal = await call(client, "call", calls=calls)
        for shown, original in zip(proposal["card"]["entries"], calls, strict=True):
            assert shown["expect"] == original["expect"] and "Expect: " in str(shown["lines"])
        if scope == "autonomy":
            await unattended(client)
            assert (await call(client, "confirm", **card_ids(proposal)))["code"] == "autonomy_ready"
            model.turns.append(reply(**APPROVE))
        done = await call(client, "confirm", **card_ids(proposal), **(AUTO if scope == "autonomy" else {}))
        assert done["results"][0] == dict(index=1, ids=[4242])
        assert [r["status"] for r in done["results"][1:]] == ["failed", "not_run"], done
        assert batch_evidence(Ledger().recent()[1])["execution"]["checks"][0]["passed"]
        failure = done["results"][1]["error"]
        assert failure["error"] == "expect_mismatch" and failure["checks"][0]["actual"] == 0
        assert "Do not repeat" in done["next"]
        if scope == "personal":
            assert prompts[0].message.count("Expect: ") == 3
        if scope == "autonomy":
            assert [e["expect"] for e in brief(model.requests[0])["entries"]] == [e["expect"] for e in calls]
        bodies = [r["params"]["code"] for r in revit.requests if r["method"] == "send_code_to_revit"]
        assert [MARK in b for b in bodies if MARK in b or 'Enum.Parse(typeof(BuiltInCategory), "OST_Levels")' in b
                ] == [False, True, False] * 2
        assert [r["validation"]["after"]["checks"][0]["expected"] for r in Ledger().recent()] == [-1, 0]


async def test_batch_expect_cannot_be_bypassed_on_fresh_autonomy_or_later_grant(monitored, model):
    from tests.test_autonomy import AUTO, unattended
    from tests.test_evolution import NAME, install

    host = monitored()
    port, _, _ = install(host)
    port.new_tools.trust(port.store, NAME)
    calls = [{"tool": NAME, "params": {}}]
    async with connect(host) as client:
        await unattended(client)
        first = await call(client, "call", calls=calls)
        assert (await call(client, "confirm", **card_ids(first), **AUTO))["code"] == "expect_required"
        for args in ({"calls": calls, "expect": LEVELS_UNCHANGED}, {"calls": [dict(calls[0], expect=[])]}):
            assert (await call(client, "call", **args))["code"] == "invalid_args"
        for builtin in (GRID_CALL, {"tool": "query_levels", "params": {}}):
            result = await call(client, "call", calls=[dict(builtin, expect=LEVELS_UNCHANGED)])
            assert result["ignored"] == ["expect"] and "checks" not in result
            assert result["state"] == ("card" if builtin is GRID_CALL else "answered")
    async with connect(host, accepting([])) as client:
        card = await call(client, "call", calls=calls)
        host.grants.add("*")
        assert (await call(client, "confirm", **card_ids(card)))["code"] == "expect_required"
    assert identities() == ["host:read-only"] and not model.requests


async def test_full_size_code_card_keeps_complete_template_and_values(monitored, model, level_counts, revit):
    from tests.test_autonomy import AUTO, unattended

    host = monitored()
    template = ("//" + "a" * 63 + "\n") * 119 + 'return "{p0}{p1}{p2}";'
    parameters = [dict(name=f"p{i}", type="string", default="x" * 3600, description="Label") for i in range(3)]
    args = dict(ARGS, code=template, parameters=parameters, expect=LEVELS_UNCHANGED)

    def size(card):
        return len(cards.line_json({k: v for k, v in card.items() if k != "confirm"}))

    async with connect(host) as client:
        await unattended(client)
        proposed = await call(client, "code", **args, context="x")
        # Fill the remaining wire capacity with a caller account, measured once in the spec.
        room = cards.CARD_CHARS - size(proposed["card"])
        assert 0 < room < 1500
        await call(client, "decline", session_id=proposed["session_id"])
        full = await call(client, "code", **args, context="x" * (1 + room))
        assert size(full["card"]) == cards.CARD_CHARS
        model.turns.append(reply(**APPROVE))
        done = await call(client, "confirm", **card_ids(full), **AUTO)
        assert done["monitor_reviewed"]
        request, = model.requests
        assert sum(len(m["content"]) for m in request["messages"]) < monitor.MONITOR_BRIEF_CHARS
        data = brief(request)
        assert data["code"] == cards.numbered_code(template) and len(data["code"]) == cards.CODE_CARD_LINES
        assert [p["value"] for p in data["parameters"]] == [p["default"] for p in parameters]
        bound = checked(revit)[-1]["params"]["code"]
        assert "(string)parameters[2]" in bound and data["rendered_sha256"] == hashlib.sha256(bound.encode()).hexdigest()


async def test_largest_card_and_kept_probes_fit_by_construction(monitored, model):
    from revit_harness import monitor
    from revit_harness.cards import CARD_CHARS, bound_card, line_json
    from revit_harness.lean_context import EXECUTIONS_KEPT, EXECUTION_RESULT_CHARS

    host = monitored()
    assert monitor.MONITOR_BRIEF_CHARS == 160_000
    # Saturate the actual wire bound including JSON escapes. Installed bodies and other host
    # facts below are extra, and only complete probes that still fit may be attached.
    card = {"task": "check", "code": [""], "expect": []}
    space = CARD_CHARS - len(line_json(card))
    card["code"][0] = "\\" * (space // 2) + "x" * (space % 2)
    assert len(line_json(bound_card(card))) == CARD_CHARS
    escaped = "\\" * EXECUTION_RESULT_CHARS
    probes = [{"task": str(i), "result": escaped, "params": escaped} for i in reversed(range(EXECUTIONS_KEPT))]
    async with host.h.bound():
        target = await host.h.ports.models.resolve("monitor")
        for extra, kept, params in [(0, 3, True), (40_000, 2, True), (80_000, 1, False), (95_000, 0, False)]:
            messages = monitor._messages("review", {**card, "description": "x" * extra, "probes": probes},
                                         target, autonomous=True)
            assert sum(len(m["content"]) for m in messages) <= monitor.MONITOR_BRIEF_CHARS
            data = json.loads(messages[-1]["content"].split("\n")[0])
            assert data["code"] == card["code"] and len(data.get("probes", [])) == kept
            for probe, original in zip(data.get("probes", []), probes):
                assert probe["task"] == original["task"] and probe["result"] == escaped
                assert ("params" in probe) == params


@pytest.mark.parametrize("disabled", [True, False])
async def test_monitor_disclosed_for_mode_card_and_chat(monitored, disabled):
    from revit_harness import mcp_server

    host = monitored(no_chat_approval=disabled)
    prompts = []
    async with designer(host, accepting(prompts)) as client:
        await call(client, "call", **GRID_CALL)
    assert len(prompts) == (2 if disabled else 1)
    card = prompts[-1]
    sentence = "A separate monitor model reviews careful changes and code"
    assert (sentence in str(card.requested_schema)) is not disabled
    if disabled:
        assert prompts[0].message == mcp_server.MODE_MESSAGE
        assert "agent reviews careful changes and derived writes" in str(card.requested_schema)
    else:
        async with connect(host, settle=False) as client:
            first = await call(client, "status")
            assert "separate monitor" in first["mode_notice"]
            await call(client, "mode", mode="ask", mode_ticket=first["mode_ticket"])
            question = await call(client, "call", **GRID_CALL)
            assert sentence in question["ask_options"][1]["description"]


@pytest.mark.parametrize("autonomy", [False, True])
async def test_expanded_batch_that_cannot_fit_is_rejected(monitored, model, autonomy):
    from revit_harness.cards import code_too_long
    from revit_harness.write_batch import MAX_WRITES
    from tests.test_autonomy import AUTO, unattended, unattended_card

    host = monitored()
    if not autonomy:
        host.grants.add("*")
    port = host.h.ports.revit
    calls = []
    # A wide grant can cover only 20 entries. A fresh autonomy ticket covers all 50.
    for i in range(MAX_WRITES if autonomy else host.service.grant_budget.limit):
        name = f"large_pack_{i}"
        code = ("// " + str(i) + "x" * 384 + "\n") * 20 + 'return "{label}";'
        assert not code_too_long(code)
        port.store.solidify(name=name, code=code, description="Report the supplied label.",
                            parameters=[{"name": "label", "type": "string", "description": "Label to report"}])
        port.new_tools.trust(port.store, name)
        calls.append({"tool": name, "params": {"label": "Tag"}, "derived": ["label"], "expect": LEVELS_UNCHANGED})
    async with connect(host, accepting([])) as client:
        if autonomy:
            await unattended(client)
        result = await call(client, "call", calls=calls)
        if autonomy:
            result = await call(client, "confirm", **unattended_card(result), **AUTO)
        assert result["code"] == "monitor_rejected" and "monitor_cause" not in result
        assert result["reason"] == "The card is too large for the monitor to review."
    assert not model.requests and not identities()
