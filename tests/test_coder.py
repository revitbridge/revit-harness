"""Role routing through the model transport, MCP approval and the local Revit fake."""
import hashlib
import json

import httpx
import pytest
from mcp import types
from revit_bridge.evidence.ledger import Ledger

from revit_harness import cli
from revit_harness.cards import CODE_LIMITS, VALUE_LIMITS, compact
from tests.fake_model import FAKE_KEY, text_turn, tool_turn
from tests.test_mcp_route import READ, READ_MARKER, large_view_list
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_planner_budget import stall
from tests.test_write_code import ARGS, call, checked, compiling, ran, tool_names


BRIEF = "Count levels in the project and return the requested label with that count."


def handoff(*refs):
    return tool_turn(("no_tool_fits", {"reason": BRIEF, "considered": ["count_by_level"], "facts": list(refs)}))


@pytest.fixture
def models_file(tmp_path, monkeypatch):
    def configure(*, coder=True, key=True):
        config = {
            "models": {"dispatch": {"base_url": "https://fake.example/v1", "model": "dispatch-model",
                                    "api_key_env": "FAKE_DISPATCH_KEY"}},
            "roles": {"planner": "dispatch"},
        }
        monkeypatch.setenv("FAKE_DISPATCH_KEY", FAKE_KEY)
        if coder:
            config["models"]["writer"] = {"base_url": "https://writer.example/v1", "model": "writer-model",
                                          "api_key_env": "FAKE_CODER_KEY"}
            config["roles"]["coder"] = "writer"
        if key:
            monkeypatch.setenv("FAKE_CODER_KEY", "fake-coder-key")
        else:
            monkeypatch.delenv("FAKE_CODER_KEY", raising=False)
        path = tmp_path / "models.yml"
        path.write_text(json.dumps(config), encoding="utf-8")
        return path
    return configure


@pytest.mark.anyio
async def test_no_coder_preserves_both_recorded_planner_request_bodies(server, models_file, model, compiling):
    """Mutation: change any wire byte of the planner's code request or its repair without a coder role."""
    digests = []

    def record(request):
        digests.append(hashlib.sha256(request.content).hexdigest())
        return model._handle(request)

    model.transport = httpx.MockTransport(record)
    model.script("planner", tool_turn(("write_code", {**ARGS, "code": "// unsafe\nreturn 1;"})),
                 tool_turn(("write_code", ARGS)))
    async with connect(server(models=models_file(coder=False), route="delegate")) as client:
        result = await call(client, "request", message=ARGS["task"])
    assert result["state"] == "card"
    assert digests == ["eb31dcc883c99ffa6d7a9af091f6c7dc904060c81eae4bfdb8c1c0c66ab8ed3e",
                       "f3b6b242839907c6ca892c972667e01c611a1d73b0fff592ed9851bf40d46be7"]


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["direct", "delegate"])
async def test_coder_uses_same_card_approval_save_and_review(server, models_file, model, revit, large_view_list,
                                                           tmp_path, route):
    """Mutations: give the planner write_code, drop referenced reads, bypass approval or save outside review."""
    message = "Count and label the levels in this design."
    model.script("planner", tool_turn(("write_code", ARGS)))
    async with connect(server(models=models_file(coder=False), planner_code=True)) as client:
        original = (await call(client, "request", message=message))["card"]

    trace = tmp_path / "usage.jsonl"
    flags = {"planner_code": True} if route == "direct" else {}
    host = server(models=models_file(), route=route, trace=trace, **flags)
    prompts = []

    async def approve(ctx, prompt):
        prompts.append(prompt)
        choice = {"keep": ["t1"]} if "keep" in prompt.requested_schema["properties"] else {"decision": "once"}
        return types.ElicitResult(action="accept", content=choice)

    brief = {**handoff("1.1.1", "project"), "content": "Intermediate read: " + READ_MARKER}
    model.turns.extend([READ, brief, tool_turn(("write_code", ARGS))])
    async with connect(host, approve) as client:
        result = await call(client, "request", message=message)
        first, second, writer = model.requests[1:]
        assert [r["model"] for r in (first, second, writer)] == ["dispatch-model", "dispatch-model", "writer-model"]
        for planner in (first, second):
            assert "no_tool_fits" in tool_names(planner) and "write_code" not in json.dumps(planner)
        assert json.loads(second["messages"][-1]["content"])["fact_ref"] == "1.1.1"
        assert tool_names(writer) == ["write_code"]
        rules, task = writer["messages"]
        task = json.loads(task["content"])
        assert task["designer_request"] == message and task["brief"] == BRIEF
        assert set(task["facts"]) == {"1.1.1", "project"}
        assert "Project1" in compact(task["facts"]["project"])
        read = task["facts"]["1.1.1"]
        assert len(compact(read)) <= 4000 and READ_MARKER in compact(read) and "truncated" in compact(read)
        assert "count_by_level" in compact(task["nearest_tools"])
        for rule in (CODE_LIMITS, VALUE_LIMITS, "{name}", "sandbox", "reflection", "defaults"):
            assert rule in rules["content"]
        assert result["state"] == "card" and result["card"]["confirm"]["allowed"]
        if route == "delegate":
            assert READ_MARKER not in compact(result)
        assert result["card"]["card"] == original["card"]
        for field in ("action", "save"):
            assert result["card"]["spec"][field] == original["spec"][field]
        assert not prompts and not ran(revit) and all(r["action"] == "dry_run" for r in Ledger().recent())
        assert host.h.ports.revit.store.load(ARGS["name"]) is None
        assert [(r["role"], r["calls"]) for r in result["usage"]] == [("planner", 2), ("coder", 1)]
        status = await call(client, "status")
        assert status["roles"]["coder"] == {"entry": "writer", "model": "writer-model", "key": "set"}
        done = await call(client, "confirm", session_id=result["session_id"])
        assert done["execution"]["saved_tool"]["review"] == "pending" and len(prompts) == len(ran(revit)) == 1
        assert host.h.ports.revit.store.load(ARGS["name"]).code_template == ARGS["code"]
        assert (await call(client, "status"))["tools_to_review"] == done["new_tools"]
        assert (await call(client, "review_tools"))["kept"] == [ARGS["name"]]
    row, = [r for r in Ledger().recent() if r["action"] == "execute_code"]
    assert row["confirmed_by"] == "designer:mcp"
    raw = trace.read_text(encoding="utf-8")
    rows = [json.loads(line) for line in raw.splitlines()]
    assert [(r["role"], r["entry"], r["round"]) for r in rows] == [
        ("planner", "dispatch", 1), ("planner", "dispatch", 2), ("coder", "writer", 3)]
    assert all(r["route"] == route for r in rows)
    assert all(secret not in raw for secret in (BRIEF, message, READ_MARKER, ARGS["name"], FAKE_KEY, "fake-coder-key"))


@pytest.mark.anyio
@pytest.mark.parametrize("code,error", [("// unsafe\nreturn 1;", "blocked_code"),
                                      ("return undefined_name;", "compile_failed"), ("x" * 401, "code_too_long")])
async def test_refusal_and_diagnostics_return_to_coder_for_repair(server, models_file, model, compiling, revit,
                                                                 code, error):
    """Mutations: skip a written-code check, omit its diagnostics, or send a refused draft to the planner."""
    bad = tool_turn(("write_code", {**ARGS, "code": code}))
    good = tool_turn(("write_code", ARGS))
    refusals = []
    for coder in (False, True):
        model.requests.clear()
        model.turns.extend(([handoff()] if coder else []) + [bad, good])
        async with connect(server(models=models_file(coder=coder), route="delegate")) as client:
            result = await call(client, "request", message=ARGS["task"])
        assert result["state"] == "card" and not ran(revit)
        assert [r["model"] for r in model.requests] == (
            ["dispatch-model", "writer-model", "writer-model"] if coder else ["dispatch-model"] * 2)
        refusal = json.loads(model.requests[-1]["messages"][-1]["content"])
        assert refusal["error"] == error
        refusals.append(refusal)
    assert refusals[0] == refusals[1]
    if error == "compile_failed":
        assert "CS0103" in compact(refusals[1]["diagnostics"])


@pytest.mark.anyio
async def test_coder_retries_end_at_shared_model_call_limit(server, models_file, model, compiling, revit):
    """Mutation: give coder repairs a fresh call allowance or return a rejected proposal on exhaustion."""
    bad = tool_turn(("write_code", {**ARGS, "code": "x" * 401}))
    model.turns.extend([handoff(), bad, bad, bad])
    async with connect(server(models=models_file(), route="delegate")) as client:
        result = await call(client, "request", message=ARGS["task"])
    assert "limit of 4 model requests" in result["text"] and "card" not in result and "ran_tools" not in result
    assert [r["model"] for r in model.requests] == ["dispatch-model"] + ["writer-model"] * 3
    assert not checked(revit) and not ran(revit)


@pytest.mark.anyio
async def test_coder_stream_uses_time_left_by_planner(server, models_file, model, compiling, stall, revit):
    """Mutation: start a fresh timeout on handoff or leave a timed-out coder stream open."""
    stalled = stall(after=1, slow=.8)
    model.turns.append(handoff())
    async with connect(server(models=models_file(), route="delegate", planner_budget=1.0)) as client:
        result = await call(client, "request", message=ARGS["task"])
    assert result["planner_budget"] and result["code"] == "planner_budget" and result["budget_s"] == 1
    assert stalled.calls == 2 and stalled.closed == 1 and stalled.hung < .6
    assert [r["role"] for r in result["usage"]] == ["planner", "coder"]
    assert "card" not in result and not checked(revit)


@pytest.mark.anyio
async def test_missing_coder_key_fails_only_the_handoff(server, models_file, model, compiling):
    """Mutation: fail ordinary dispatch on a missing coder key or silently write code on the planner."""
    model.turns.extend([text_turn("Two levels."), handoff()])
    async with connect(server(models=models_file(key=False), route="delegate")) as client:
        assert (await call(client, "request", message="Count levels."))["text"] == "Two levels."
        status = await call(client, "status")
        assert status["roles"]["coder"]["key"] == "missing" and "coder" in status["model_error"]
        refusal = await call(client, "request", message=ARGS["task"])
    assert refusal["state"] == "error" and "coder's API key is missing" in refusal["text"]
    assert [r["model"] for r in model.requests] == ["dispatch-model", "dispatch-model"]


@pytest.mark.anyio
async def test_coder_resolves_its_own_endpoint_and_current_key_at_handoff(server, models_file, model, compiling,
                                                                        monkeypatch):
    """Mutation: reuse the planner's URL or credentials, or cache a missing coder key before the planner runs."""
    path = models_file(key=False)
    observed = []

    def respond(request):
        observed.append((request.url.host, request.headers["Authorization"]))
        return model._handle(request)

    def brief(request):
        monkeypatch.setenv("FAKE_CODER_KEY", "fake-rotated-key")
        return handoff()

    model.transport = httpx.MockTransport(respond)
    model.turns.extend([brief, tool_turn(("write_code", ARGS))])
    async with connect(server(models=path, route="delegate")) as client:
        assert (await call(client, "request", message=ARGS["task"]))["state"] == "card"
    assert observed == [("fake.example", "Bearer " + FAKE_KEY), ("writer.example", "Bearer fake-rotated-key")]


def test_cli_check_and_doctor_report_configured_coder_key(models_file, revit, capsys):
    """Mutation: leave coder out of key checks or report its missing key against the planner."""
    path = models_file(key=False)
    for command, code in (("check", 0), ("doctor", 1)):
        assert cli.main([command, "--models", str(path), "--json"]) == code
        report = json.loads(capsys.readouterr().out)
        if command == "doctor":
            assert report["ready"]["requests_in_words"] and not report["models"]["ok"]
            assert "coder" in report["models"]["error"]
            report = report["models"]
        assert report["roles"]["planner"]["key"] == "set"
        assert report["roles"]["coder"] == {"entry": "writer", "model": "writer-model", "key": "missing"}


@pytest.mark.anyio
async def test_direct_route_with_planner_code_off_keeps_caller_as_author(server, models_file, model, compiling):
    """Mutation: recruit the coder for an agent-written-code entry or advertise it as active in status."""
    model.turns.append(tool_turn(("no_tool_fits", {"reason": BRIEF, "considered": []})))
    async with connect(server(models=models_file())) as client:
        status = await call(client, "status")
        result = await call(client, "request", message=ARGS["task"])
    assert status["roles"]["coder"]["status"] == "unused (planner code disabled)" and not status["planner_code"]
    assert result["no_tool_fits"] and len(model.requests) == 1
    assert model.requests[0]["model"] == "dispatch-model" and "write_code" not in tool_names(model.requests[0])


@pytest.mark.anyio
async def test_profile_disables_coder_even_on_delegate(server, models_file, model, compiling, tmp_path):
    """Mutation: consult only the entry's planner-code flag and hand off past a profile prohibition."""
    profile = tmp_path / "harness.yml"
    profile.write_text("profiles: {lean: {base: lean, write_code: false}}", encoding="ascii")
    model.turns.append(text_turn("Use an installed tool."))
    async with connect(server(models=models_file(), harness=profile, route="delegate")) as client:
        status = await call(client, "status")
        await call(client, "request", message=ARGS["task"])
    assert status["roles"]["coder"]["status"] == "unused (planner code disabled)"
    request, = model.requests
    assert not {"no_tool_fits", "write_code"}.intersection(tool_names(request))


@pytest.mark.anyio
@pytest.mark.parametrize("refs", [["unknown_read"], ["project"] * 5])
async def test_planner_can_only_forward_four_known_fact_sources(server, models_file, model, compiling, refs):
    """Mutation: accept invented references or let the handoff exceed the source limit."""
    model.turns.extend([handoff(*refs), handoff("project"), tool_turn(("write_code", ARGS))])
    async with connect(server(models=models_file(), route="delegate")) as client:
        result = await call(client, "request", message=ARGS["task"])
    first, retry, writer = model.requests
    assert first["model"] == retry["model"] == "dispatch-model" and writer["model"] == "writer-model"
    assert "at most 4 available host sources" in retry["messages"][-1]["content"]
    assert result["state"] == "card"


@pytest.mark.anyio
async def test_planner_cannot_force_write_and_coder_cannot_force_other_tools(server, models_file, model, compiling,
                                                                          revit):
    """Mutation: trust model tool names even when the active role has no such capability."""
    model.turns.extend([tool_turn(("write_code", ARGS)), handoff(), tool_turn(("open_view", {"name": "Level 1"})),
                        tool_turn(("write_code", ARGS))])
    async with connect(server(models=models_file(), route="delegate")) as client:
        result = await call(client, "request", message=ARGS["task"])
    assert [r["model"] for r in model.requests] == ["dispatch-model"] * 2 + ["writer-model"] * 2
    assert "unknown function write_code" in model.requests[1]["messages"][-1]["content"]
    assert "exactly one write_code" in model.requests[-1]["messages"][-1]["content"]
    assert len(checked(revit)) == 1 and result["card"]["spec"]["action"]["kind"] == "execute_code"


@pytest.mark.anyio
async def test_cut_coder_draft_is_neither_checked_nor_retried(server, models_file, model, compiling, revit):
    """Mutation: dispatch a syntactically complete tool call from a coder reply cut at the output limit."""
    model.turns.extend([handoff(), {**tool_turn(("write_code", ARGS)), "finish": "length"}])
    async with connect(server(models=models_file(), route="delegate")) as client:
        refused = await call(client, "request", message=ARGS["task"])
    assert refused["state"] == "error" and refused["code"] == "planner_output_cut" and "coder" in refused["text"]
    assert len(model.requests) == 2 and "card" not in refused and not checked(revit)
