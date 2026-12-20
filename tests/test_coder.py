"""Role routing through the model transport, MCP approval and the local Revit fake."""
import json
from dataclasses import replace
from itertools import count
from types import SimpleNamespace

import httpx
import pytest
from revit_harness import cli, lean, mcp_server
from revit_harness.cards import compact
from revit_harness.errors import ApiError
from tests.fake_model import FAKE_KEY, text_turn, tool_turn
from tests.fake_revit import COMPILE_ERROR, model_handler, with_check_code
from tests.test_grants_and_review import accepting
from tests.test_mcp_route import READ
from tests.test_mcp_server import LEVEL_FORM, anyio_backend, connect, server
from tests.test_turn_context import IMAGE, settings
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
@pytest.mark.parametrize("stop", [code for code in mcp_server.DELEGATE_STOPS if code != "request_failed"])
async def test_each_delegate_stop_hands_control_to_caller(server, models_file, model, compiling, stop, tmp_path,
                                                           monkeypatch, revit):
    await check_delegate_stop(server, models_file, model, compiling, stop, tmp_path, monkeypatch, revit)


@pytest.mark.anyio
async def test_delegate_host_request_failure(server, models_file, model, compiling, tmp_path, monkeypatch, revit):
    await check_delegate_stop(server, models_file, model, compiling, "request_failed", tmp_path, monkeypatch, revit)


async def check_delegate_stop(server, models_file, model, compiling, stop, tmp_path, monkeypatch, revit):
    options = {"route": "delegate", "models": models_file(key=stop != "coder_not_configured")}
    request = {"message": ARGS["task"]}
    scripts = {
        "planner_budget": [{"hang": True}], "no_tool_fits": [handoff()],
        "planner_output_cut": [{**text_turn("partial"), "finish": "length"}],
        "model_calls": [READ] * 4, "coder_not_configured": [handoff()],
        "invalid_args": [handoff(), tool_turn(("write_code", {})), text_turn("No proposal.")],
        "model_not_configured": [], "provider_error": [], "empty_reply": [text_turn(" ")],
        "lean_unsupported": [tool_turn(LEVEL_FORM, LEVEL_FORM)], "turn_budget": [], "no_vision_model": [],
        "request_failed": [],
    }
    assert set(scripts) == set(mcp_server.DELEGATE_STOPS)
    if stop == "planner_budget":
        options["planner_budget"] = 0.1
    elif stop == "no_tool_fits":
        options["planner_code"] = False
    elif stop == "model_not_configured":
        options["models"] = tmp_path / "absent.yml"
    elif stop == "no_vision_model":
        request["context"] = [IMAGE]
    elif stop == "request_failed":
        async def disconnected(**kwargs):
            raise ApiError(503, "revit_unreachable", "Disconnected.")
        monkeypatch.setattr(lean, "project_snapshot", disconnected)
    host = server(**options)
    if stop == "turn_budget":
        clock = SimpleNamespace(monotonic=count(0, 12).__next__)
        host.h.ports = replace(host.h.ports, clock=clock)
        host.h.profile = replace(host.h.profile, budget=replace(host.h.profile.budget, seconds=10))
    model.turns.extend(scripts[stop])
    async with connect(host, accepting([])) as client:
        instructions = (await client.initialize()).instructions
        result = await call(client, "request", **request)
    assert result["stop_code"] == stop and result["next"] == mcp_server.NEXT_NO_PLANNER
    assert stop in instructions and result["wrote"] is False
    assert result["code"] == ("revit_unreachable" if stop == "request_failed" else stop)
    assert not {"form", "card", "execution"}.intersection(result) and not checked(revit) and not ran(revit)
    assert all("write_code" not in tool_names(r) for r in model.requests if r["model"] == "dispatch-model")


@pytest.mark.anyio
async def test_planner_preserves_placeholders_and_redacts_other_role_key(server, models_file, model, revit,
                                                                         monkeypatch, tmp_path):
    """Mutations: redact an ID or escaped placeholder, drop the auth header, or leak the coder key in text or trace."""
    placeholder = "1234"
    path = models_file()
    secret = "fake-key"
    monkeypatch.setenv("FAKE_DISPATCH_KEY", placeholder)
    monkeypatch.setenv("FAKE_CODER_KEY", secret)
    message = f"Compare views 1234 and 51234 for {placeholder}."
    label = f"Plan {placeholder} {secret}"
    revit.handler = model_handler(view_rows=[
        {"Id": n, "Name": label, "Type": "FloorPlan", "Level": None} for n in (1234, 51234)])
    headers = []

    def respond(request):
        headers.append(request.headers["Authorization"])
        return model._handle(request)

    model.transport = httpx.MockTransport(respond)
    model.turns.extend([READ, text_turn("View 51234 " + secret)])
    traces = tmp_path / "requests"
    async with connect(server(models=path, route="delegate", trace_requests=traces)) as client:
        result = await call(client, "request", message=message)
    first, second = model.requests
    assert headers == ["Bearer " + placeholder] * 2
    assert first["messages"][-1]["content"].split("\n\n", 1)[0] == message
    read = json.loads(second["messages"][-1]["content"])
    assert [(row["id"], row["name"]) for row in read["items"]] == [
        (n, f"Plan {placeholder} [redacted]") for n in (1234, 51234)]
    assert result["text"] == "View 51234 [redacted]" and secret not in compact([model.requests, result])
    captures = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(traces.glob("*.json"))]
    assert [c["request"] for c in captures] == model.requests
    assert captures[-1]["reply"] == result["text"] and secret not in compact(captures)


@pytest.mark.anyio
async def test_one_character_key_preserves_mcp_request_output_schema(server, model, monkeypatch):
    """Mutation: replace x in the required text field or in its value before MCP output validation."""
    monkeypatch.setenv("LLM_API_KEY", "x")
    model.turns.append(text_turn("Next text."))
    async with connect(server()) as client:
        # ClientSession.call_tool validates successful results against the advertised output schema.
        result = await call(client, "request", message="Explain the next step.")
    assert result["state"] == "answered" and result["text"] == "Next text."


@pytest.mark.anyio
async def test_planner_view_ids_survive_redaction_of_json_escaped_key(server, model, revit, monkeypatch):
    """Mutation: redact part of a view ID, or miss a key whose quote or backslash was escaped in JSON."""
    key = 'fake\\key1234'
    monkeypatch.setenv("REVIT_BRIDGE_TOKEN", key)
    rows = [{"Id": n, "Name": "Plan " + key, "Type": "FloorPlan", "Level": None} for n in (1234, 51234)]
    revit.handler = with_check_code(model_handler(view_rows=rows))
    model.turns.extend([READ, text_turn("Done.")])
    async with connect(server(route="delegate")) as client:
        assert (await call(client, "request", message="List the views."))["text"] == "Done."
    read = json.loads(model.requests[1]["messages"][-1]["content"])
    assert [(row["id"], row["name"]) for row in read["items"]] == [(1234, "Plan [redacted]"), (51234, "Plan [redacted]")]


@pytest.mark.anyio
async def test_planner_read_and_coder_inputs_redact_other_roles_keys(server, models_file, model, revit, monkeypatch):
    """Mutation: expose a configured key in a read, note, brief, referenced host fact or repair diagnostic."""
    rows = [{"Id": 301, "Name": "Plan " + FAKE_KEY, "Type": "FloorPlan", "Level": None}]
    revit.handler = with_check_code(model_handler(view_rows=rows))
    secret = "fake-coder-key"
    monkeypatch.setitem(COMPILE_ERROR, "message", "Failed on " + FAKE_KEY)
    brief = {"reason": "Label " + secret, "considered": [], "facts": ["1.1.1", "attached context"]}
    draft = tool_turn(("write_code", {**ARGS, "code": "return undefined_name;"}))
    model.turns.extend([READ, tool_turn(("no_tool_fits", brief)), draft, tool_turn(("write_code", ARGS))])
    async with connect(server(models=models_file(), route="delegate")) as client:
        result = await call(client, "request", message=ARGS["task"], context=[{"type": "text", "text": "Note " + secret}])
    first, read, coder, repair = model.requests
    assert result["state"] == "card" and not result["wrote"]
    assert secret not in compact(model.requests) and FAKE_KEY not in compact(model.requests)
    assert "Note [redacted]" in first["messages"][-1]["content"]
    assert "Plan [redacted]" in read["messages"][-1]["content"]
    task = json.loads(coder["messages"][1]["content"])
    assert task["brief"] == "Label [redacted]"
    assert "Plan [redacted]" in compact(task["facts"]["1.1.1"])
    assert "Note [redacted]" in compact(task["facts"]["attached context"])
    assert "Failed on [redacted]" in repair["messages"][-1]["content"]


@pytest.mark.anyio
async def test_looker_redacts_other_known_key_without_changing_image(server, model, tmp_path, monkeypatch):
    """Mutation: bypass redaction for multimodal content or rewrite the encoded image."""
    monkeypatch.setenv("REVIT_BRIDGE_TOKEN", "fake-bridge-secret")
    model.turns.extend([text_turn("A plan."), text_turn("Done.")])
    async with connect(server(models=settings(tmp_path, "looker"), route="delegate")) as client:
        result = await call(client, "request", message="Inspect fake-bridge-secret", context=[IMAGE])
    assert result["text"] == "Done."
    looker, planner = model.requests
    assert looker["model"] == "looker" and "fake-bridge-secret" not in compact([looker, planner])
    note, image = looker["messages"][-1]["content"]
    assert note["text"] == "Inspect [redacted]" and image["image_url"]["url"].endswith(IMAGE["data"])
