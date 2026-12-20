"""Exercise the stdio tools through a real MCP session and the stdio entry point."""
import asyncio
import hashlib
import json
import os
import socket
import subprocess
import sys
from contextlib import asynccontextmanager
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
from revit_harness.llm import LLMError
from revit_harness.mcp_server import MCPHost
from revit_harness.trace import Redactor
from tests.fake_model import FAKE_KEY, tool_turn
from tests.fake_revit import WALL, spec_for
from tests.test_command_line import writes


pytestmark = pytest.mark.anyio
TIMEOUT_NEXT = ("The designer did not answer in time. Tell the designer, "
                "then send the same call again to show the form again.")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def server(tmp_path, monkeypatch, revit):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_API_KEY", FAKE_KEY)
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
        # Older tests explicitly seed "*" to simulate a form grant on each fake connection.
        # Production stores only per-tool grants in host.grants.
        client_adapter = host.client_adapter

        def with_seeded_grant(ctx):
            state = ctx.lifespan_context
            if "*" in host.grants and state.mode.name != "unattended" and not state.allow_all:
                state.conversation_grant = "form"
                state.seeded_grant = True
            elif "*" not in host.grants and getattr(state, "seeded_grant", False):
                state.conversation_grant = None
                state.seeded_grant = False
            return client_adapter(ctx)

        host.client_adapter = with_seeded_grant
        hosts.append(host)
        return host

    yield make
    for host in hosts:
        await host.h.ports.revit.disconnect()


def ask_each_then(elicit):
    """Choose per-card approval for tests exercising the subsequent card and choice forms."""
    async def answer(ctx, params):
        if mcp_server.MODE_KEY in params.requested_schema["properties"]:
            return types.ElicitResult(action="accept", content={mcp_server.MODE_KEY: mcp_server.ASK_EACH})
        return await elicit(ctx, params)
    return answer


async def start_ask(client):
    """Act as the calling client for tests of work after the mode exchange."""
    first = await call(client, "status")
    assert first["mode_pending"] and first["mode_notice"]
    answer = await call(client, "mode", mode="ask", mode_ticket=first["mode_ticket"])
    assert answer["mode"] == "ask" and answer["mode_by"] == "client"


async def status_entries(client, section, **options):
    """Follow the advertised offsets and compare both MCP representations on each page."""
    rows = []
    while True:
        reply = await client.call_tool("harness_status", dict(section=section, offset=len(rows), **options))
        text, page = reply.content[0].text, reply.structured_content
        assert not reply.is_error and len(text) <= 16000 and FAKE_KEY not in text, text[:500]
        assert json.loads(text) == page and page["section"] == section
        rows.extend(page["entries"])
        if page["next_offset"] is None:
            assert len(rows) == page["total"]
            return rows
        assert page["entries"] and page["next_offset"] == len(rows) < page["total"]


async def status_histories(client):
    """Reassemble each retained history in the original chronological order."""
    histories = {}
    for row in reversed(await status_entries(client, "history", limit=100)):
        histories.setdefault(row.pop("history_kind"), []).append(row)
    return histories


@asynccontextmanager
async def connect(host, elicit=None, *, settle=True):
    async with create_client_server_memory_streams() as (client_streams, server_streams):
        server_task = asyncio.create_task(host.server.run(*server_streams, host.server.create_initialization_options()))
        try:
            callback = ask_each_then(elicit) if elicit else None
            async with ClientSession(*client_streams, elicitation_callback=callback, read_timeout_seconds=10) as client:
                client.test_host = host
                await client.initialize()
                if settle and host.chat_approval:
                    await start_ask(client)
                yield client
        finally:
            await client_streams[1].aclose()
            await asyncio.wait_for(server_task, 10)


def approval_options(prompt):
    properties = prompt.requested_schema["properties"]
    assert list(properties) == ["decision"] and properties["decision"]["default"] == "decline"
    return {option["const"] for option in properties["decision"]["oneOf"]}


async def call(client, name, *, progress=None, **arguments):
    response = await client.call_tool("harness_" + name, arguments, progress_callback=progress)
    assert FAKE_KEY not in response.model_dump_json()
    result = response.structured_content
    text = response.content[0].text
    assert len(text.splitlines()) == 1
    assert isinstance(result, dict) and json.loads(text) == result
    assert response.is_error == (result.get("state") == "error")
    return result


async def test_exact_tool_names(server):
    async with connect(server()) as client:
        assert {tool.name for tool in (await client.list_tools()).tools} == {
            "harness_call", "harness_request", "harness_answer", "harness_confirm", "harness_decline", "harness_status",
            "harness_code", "harness_review_tools", "harness_tools", "harness_dialog", "harness_mode",
            "harness_state", "harness_result",
        }


@pytest.mark.parametrize("batch", [False, True])
async def test_read_normalizes_only_numeric_negative_zero(server, revit, batch):
    """Equality alone cannot distinguish -0.0, 0.0, 0 and False."""
    payload = {"curve": {"Direction": [-3.898e-16, 1.0, -0.0]}, "text": '{"x": -0.0}', "count": 0, "flag": False}
    original = revit.handler

    def geometry(request):
        code = request.get("params", {}).get("code", "")
        if "var ids = new ElementId[]" in code:
            return revit.code_result(request["id"], {"document_id": "doc-1", "items": [{"id": 101}]})
        if "string idText =" in code:
            return revit.code_result(request["id"], payload)
        return original(request)

    revit.handler = geometry
    entry = {"tool": "get_element_geometry", "params": {"element_id": 101}}
    host = server()
    async with connect(host) as client:
        response = await client.call_tool("harness_call", {"calls": [entry, entry]} if batch else entry)
    structured = response.structured_content
    parsed = json.loads(response.content[0].text)
    assert not response.is_error and parsed == structured
    for body in (structured, parsed):
        rows = body["results"] if batch else [body]
        assert len(rows) == (2 if batch else 1)
        for row in rows:
            result = row["execution"]["result"]
            assert json.dumps(result["curve"]["Direction"]) == "[-3.898e-16, 1.0, 0.0]"
            assert result["text"] == payload["text"]
            assert type(result["count"]) is int and result["count"] == 0 and result["flag"] is False
    if not batch:
        assert json.dumps(payload) in structured["text"]
    session = host.h.find_session(structured["session_id"])
    assert session.executions[-1]["result"] == json.dumps(payload)


async def test_list_and_status(server, monkeypatch):
    """Mutation: hide the batch or provenance fields, or publish the former stated-only routing rule."""
    monkeypatch.delenv("LLM_API_KEY")
    async with connect(server()) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        review = ["review", "review_reason"]
        fields = {"call": ["tool", "params", "task", "context", "derived", "expect", "calls", "on_generalizing",
                           "session_id", "rows", "rows_from", "preview", "count_by", "rows_ticket",
                           "typed_rows_reason", "repairs", "abandon", "reason", "read_anyway", "run_again"],
                  "request": ["message", "context", "session_id", "profile", "language"], "answer": ["answers", "session_id", "designer_reply"],
                  "confirm": ["session_id", "card_id", "monitor_answer", *review,
                              "designer_reply", "designer_decision", "reason", "on_generalizing"],
                  "decline": ["session_id", "card_id", "designer_reply", "reason"],
                  "status": ["session_id", "report", "section", "offset", "limit"]}
        assert tools["harness_confirm"].input_schema["required"] == ["session_id"]
        rule = ("Only the designer approves a write outside unattended mode. Call harness_call or harness_confirm only for a change the "
                "designer asked for. In harness_call, say which values you derived; never present a derived value "
                "as stated.")
        for name, keys in fields.items():
            tool = tools["harness_" + name]
            if name in ("call", "confirm"):
                keys.extend(["wait", "after"])
            assert tool.description.endswith(rule) and tool.output_schema["type"] == "object"
            properties = tool.input_schema["properties"]
            assert set(properties) == set(keys) and all(p["description"] for p in properties.values())
            assert tool.annotations.read_only_hint is (name == "status")
            assert tool.annotations.destructive_hint is (name in ("confirm", "call"))
        status = await call(client, "status")
        assert "auto" not in status
        assert status["confirm_mode"] == "ask" and status["revit_reachable"] is True
        assert status["profile"] == "lean"
        assert all(row == {"model": "scripted", "entry": "environment", "key": "missing"}
                   for row in status["roles"].values())
        assert (await call(client, "status", session_id="unknown"))["code"] == "unknown_session"


async def test_unreachable_status(server):
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        async with connect(server(port=reserved.getsockname()[1])) as client:
            assert (await call(client, "status"))["revit_reachable"] is False


@pytest.mark.parametrize("action,yes,reason", [
    ("decline", None, "declined"), ("cancel", None, "declined"),
    ("accept", False, "declined"), ("accept", "true", "declined"),
    ("unavailable", None, "client_cannot_ask"), ("error", None, "client_cannot_ask"),
])
async def test_ask_refusals_retain_card(server, model, revit, action, yes, reason):
    host = server("ask", no_chat_approval=reason == "client_cannot_ask")
    model.script("planner", tool_turn(("run", {"tool": "create_wall", "params": WALL, "task": "One wall"})))

    async def refuse(ctx, params):
        if action == "error":
            raise ValueError("broken test client")
        return types.ElicitResult(action=action, content={"decision": yes} if action == "accept" else None)

    async def accept(ctx, params):
        return types.ElicitResult(action="accept", content={"decision": "once"})

    async with connect(host, None if action == "unavailable" else refuse) as client:
        card = await call(client, "request", message="Build one wall.")
        sid = card["session_id"]
        if action == "unavailable":
            assert card["card"]["confirm"]["reason"] == "client_cannot_ask"
        refused = await call(client, "confirm", session_id=sid)
        assert refused["state"] == "card" and "execution" not in refused
        if action == "error":  # the client's own error is reported, not hidden
            assert "broken test client" in refused["confirm"]["detail"]
        assert refused["confirm"]["allowed"] is False and refused["confirm"]["reason"] == reason
        assert (await call(client, "status", session_id=sid))["card"]["spec"] == card["card"]["spec"]
        assert not writes(revit) and not Ledger().recent()
    async with connect(host, accept) as client:
        done = await call(client, "confirm", session_id=sid)
        assert done["execution"]["success"]
        assert (await call(client, "confirm", session_id=sid))["code"] == "not_ready"
    row, = Ledger().recent()
    assert row["confirmed_by"] == "designer:mcp" and len(writes(revit)) == 1


async def test_selection_changed_during_person_prompt(server, model, selection):
    model.script("planner", tool_turn(("run", {"tool": "delete_selected", "params": {}, "task": "Delete selection"})))
    prompts = []

    async def accept(ctx, params):
        prompts.append(params.message)
        selection["ids"] = ["55", "56"]
        return types.ElicitResult(action="accept", content={"decision": "once"})

    async with connect(server("ask"), accept) as client:
        card = await call(client, "request", message="Delete selected elements.")
        result = await call(client, "confirm", session_id=card["session_id"])
        assert result["code"] == "selection_changed" and not Ledger().recent()
        assert len(prompts) == 1 and "Selected elements: 2" in prompts[0]


async def test_confirm_checks_displayed_card_id(server, model, revit):
    prompts = []

    async def accept(ctx, params):
        prompts.append(params.message)
        return types.ElicitResult(action="accept", content={"decision": "once"})

    model.script("planner", tool_turn(("run", {"tool": "create_wall", "params": WALL, "task": "One wall"})))
    async with connect(server(), accept) as client:
        result = await call(client, "request", message="Build a wall.")
        sid, card = result["session_id"], result["card"]
        refused = await call(client, "confirm", session_id=sid, card_id="stale")
        assert refused["confirm"]["reason"] == "card_changed" and not prompts and not writes(revit)
        done = await call(client, "confirm", session_id=sid, card_id=card["card_id"])
        assert done["execution"]["success"] and len(prompts) == len(writes(revit)) == 1


@pytest.mark.parametrize("language,summary", [
    ("en", "+4,980 more; 5,000 from the current selection"),
    ("zh", "另有 4,980 个; 当前共选择 5,000 个"),
], ids=["english", "chinese"])
async def test_large_selection_prompt(server, model, selection, language, summary):
    prompts = []

    async def decline(ctx, params):
        prompts.append(params.message)
        return types.ElicitResult(action="decline")

    selection.update(ids=list(range(1, 5001)), count=5000)
    model.script("planner", tool_turn(("run", {"tool": "zoom_to_elements", "params": {}, "task": "Zoom to selection"})))
    async with connect(server(), decline) as client:
        card = await call(client, "request", message="Zoom to the selection.", language=language)
        await call(client, "confirm", session_id=card["session_id"])
    prompt, = prompts
    head = ", ".join(map(str, range(1, 21)))
    assert f"  element_ids = {head} ({summary})" in prompt.splitlines()
    count_line = "已选构件数量: 5000" if language == "zh" else "Selected elements: 5000"
    assert prompt.splitlines()[-1] == count_line
    assert len(prompt.encode("utf-8")) < 2048


@pytest.mark.parametrize("language,label", [
    ("en", "Matches the selection the assistant set with select_by_filter in this conversation"),
    ("zh", "与助手在本次对话中使用 select_by_filter 设置的选择一致"),
])
async def test_assistant_selection_in_mcp_prompt(server, model, selection, language, label):
    prompts = []

    async def accept(ctx, params):
        prompts.append(params.message)
        return types.ElicitResult(action="accept", content={"decision": "once"})

    async with connect(server(), accept) as client:
        first = await call(client, "call", tool="select_by_filter", params={"category": "OST_Walls"})
        assert first["execution"]["success"]
        sid = first["session_id"]
        model.script("planner", tool_turn(("run", {"tool": "zoom_to_elements", "params": {}, "task": "Zoom"})))
        await call(client, "request", message="Zoom to the selection.", session_id=sid, language=language)
        result = await call(client, "confirm", session_id=sid)
    assert result["execution"]["success"] and len(prompts) == 2
    assert label in prompts[1].splitlines()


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


@pytest.mark.parametrize("mode", ["ask", "client", "never"])
def test_auto_budget_requires_auto_mode(mode, capsys):
    from revit_harness.cli import main

    assert main(["mcp", "--confirm", mode, "--auto-budget", "2"]) == 2
    assert "--auto-budget requires --confirm auto" in capsys.readouterr().err


def test_mcp_rejects_the_removed_chat_opt_in(capsys):
    from revit_harness.cli import main

    assert main(["mcp", "--chat-approval", "--print-instructions"]) == 2
    result = capsys.readouterr()
    assert result.err and not result.out


@pytest.mark.parametrize("task", ["", "Do it"])
def test_approval_prompt_zero_parameters(task):
    spec = TaskSpec.model_validate({**spec_for("tool"), "task": task})
    prompt = mcp_server.approval_prompt(spec, SimpleNamespace(parameters=[]), Redactor())
    assert prompt == ("Tool: tool\nTask (written by the model): Do it" if task else "Tool: tool")


def test_approval_prompt_omitted_parameters_with_and_without_defaults():
    spec = TaskSpec.model_validate({**spec_for("tool"), "language": "en"})
    pack = SimpleNamespace(parameters=[{"name": "thickness", "unit": "mm", "default": 0},
                                       {"name": "material", "default": None}, {"name": "finish"}])
    assert mcp_server.approval_prompt(spec, pack, Redactor()).splitlines()[1:-1] == [
        "  thickness = 0 mm (default, not set by the request)",
        "  material = null (default, not set by the request)",
        "  finish = (not set; the tool decides)",
        "Pack defaults: thickness=0, material=null",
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
                         r'  note\nend_x \= 1 = "' + "a" * 201 + '" (not declared by the tool)',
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


def test_approval_prompt_preserves_names_and_values_with_matching_prefixes():
    """Mutation: replace distinct tails with a common truncated prefix."""
    prefix = "a" * 200
    first, second = prefix + "\u00e9", prefix + "\u00e8"
    spec = TaskSpec.model_validate(spec_for("tool", **{first: second, second: first, prefix: prefix}))
    pack = SimpleNamespace(parameters=[{"name": p.name} for p in spec.parameters])
    lines = mcp_server.approval_prompt(spec, pack, Redactor()).replace("\n    | ", "").splitlines()
    assert lines[1:-1] == [f'  {first} = "{second}"', f'  {second} = "{first}"', f'  {prefix} = "{prefix}"']


def test_prompt_preserves_escaped_text_after_redaction():
    """Mutation: cut the escape for the quote after redacting the full key."""
    prefix = "a" * 189 + "[redacted]"
    tail = '"tail'
    redacted = prefix + tail
    expected = json.dumps(redacted)
    for key in (FAKE_KEY, "a-different-fake-credential"):
        assert mcp_server._prompt_field("a" * 189 + key + tail, Redactor(key)) == expected
    assert mcp_server._prompt_field('"' * 101, Redactor()) == json.dumps('"' * 101)


def test_long_object_preserves_all_json_values_after_redaction():
    """Mutation: drop the last item or emit the original key."""
    value = {FAKE_KEY: ['"' * 100, None]}
    redacted = json.dumps({"[redacted]": value[FAKE_KEY]})
    shown = mcp_server._prompt_field(value, Redactor(FAKE_KEY))
    assert shown == redacted


def test_prompt_text_escapes_line_breaks_and_other_controls():
    def task_line(task):
        spec = TaskSpec.model_validate({**spec_for("tool"), "task": task})
        prompt = mcp_server.approval_prompt(spec, SimpleNamespace(parameters=[]), Redactor(), structured=True)
        return prompt.removeprefix("Tool: tool\nTask: ")

    controls = "\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029\x00\t\x7f\u200b\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
    assert task_line(controls) == (
        r"\r\n\u000b\f\u001c\u001d\u001e\u0085\u2028\u2029\u0000\t\u007f\u200b"
        r"\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
    assert task_line("a" * 299 + "\u2028") == "a" * 299


def test_prompt_escapes_surrogates_private_use_and_unassigned_characters():
    text = "\ud800\ufffd\ue000\u0378"
    escaped = r"\ud800" + "\ufffd" + r"\ue000\u0378"
    assert mcp_server._prompt_field(text, Redactor()) == f'"{escaped}"'
    assert mcp_server._prompt_field([text], Redactor()) == f'["{escaped}"]'


@pytest.mark.parametrize("error", [LLMError("Model unavailable"), ConfigError("Missing model entry")])
async def test_expected_port_error_preserves_message(server, monkeypatch, error):
    host = server()

    async def broken():
        raise error

    monkeypatch.setattr(host.h.ports.revit, "client", broken)
    async with connect(host) as client:
        result = await call(client, "status")
    assert result["state"] == "error" and result["text"] == str(error)


async def test_missing_sdk(server):
    script = ("import sys; sys.modules['mcp'] = None; from revit_harness.cli import main; "
              "raise SystemExit(main(['mcp']))")
    child = subprocess.run([sys.executable, "-I", "-c", script], capture_output=True, timeout=10)
    out, err = child.stdout, child.stderr
    assert child.returncode == 2 and not out and len(err.splitlines()) == 1 and b"revit-harness[mcp]" in err


async def test_stdio_pipes(server, revit, tmp_path, two_keys):
    root = Path(__file__).resolve().parents[1]
    (tmp_path / "sitecustomize.py").write_text(
        "import httpx, logging, os, warnings\nfrom tests.fake_model import FakeModel, text_turn, tool_turn\n"
        "def reply(body):\n"
        "    key = os.environ['LLM_API_KEY']\n"
        "    logging.getLogger('revit_bridge').warning('Bridge warning %s', key)\n"
        "    warnings.warn('Provider warning ' + key)\n"
        "    return text_turn('Levels ' + key)\n"
        "fake = FakeModel([])\nfake.script('planner', tool_turn(('query', {'kind': 'levels'})), reply)\n"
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
        assert obj["jsonrpc"] == "2.0" and FAKE_KEY.encode() not in line
        return obj

    try:
        send("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                            "clientInfo": {"name": "pipe-test", "version": "1"}}, 1)
        assert (await receive())["id"] == 1
        send("notifications/initialized", {})
        send("tools/call", {"name": "harness_request", "arguments": {"message": "Levels? " + FAKE_KEY},
                            "_meta": {"progressToken": 3}}, 2)
        frame = await receive()
        while "method" in frame:
            assert frame["method"] == "notifications/progress"
            frame = await receive()
        assert frame["id"] == 2 and frame["result"]["structuredContent"]["text"] == "Levels [redacted]"
        out, err = child.communicate(timeout=10)
        assert child.returncode == 0 and not out and FAKE_KEY.encode() not in err
        assert err.count(b"MCP client confirmation mode") == 1 and revit.requests
        assert b"Bridge warning [redacted]" in err
        assert b"Provider warning [redacted]" in err
        assert all(FAKE_KEY not in p.read_text(encoding="utf8")
                   for p in [tmp_path / "calls", *(tmp_path / "requests").glob("*.json")])
    finally:
        if child.returncode is None:
            child.kill()
            child.communicate(timeout=10)


async def test_the_server_starts_without_a_model_and_says_what_is_missing(server, monkeypatch):
    """Mutations: refuse to start (the client then sees no tools and probes the machine),
    run a request in words without a model, or leave the status silent about the cause."""
    for var in ("LLM_API_KEY", "LLM_MODEL", "LLM_BASE_URL"):
        monkeypatch.delenv(var)
    host = server()
    assert "harness_status" in host.server.instructions and "Do not read the package's source" in host.server.instructions
    async with connect(host) as client:
        assert len((await client.list_tools()).tools) == 13
        status = await call(client, "status")
        assert status["revit_reachable"] is True and status["roles"] == {} and status["version"]
        assert status["route"] == "direct" and status["planner_code"] is False
        assert "LLM_BASE_URL" in status["model_error"] and "never a key value" in status["model_error"]
        refused = await call(client, "request", message="List the levels")
        assert refused["state"] == "error" and refused["code"] == "model_not_configured"


async def test_status_names_a_missing_key(server, monkeypatch):
    monkeypatch.delenv("LLM_API_KEY")
    async with connect(server()) as client:
        status = await call(client, "status")
        assert status["roles"]["planner"]["key"] == "missing" and "API key is not set" in status["model_error"]


@pytest.mark.parametrize("client", ["no-elicitation", "broken-elicitation"])
@pytest.mark.parametrize("answer,executed", [("yes", True), ("no", False), ("timeout", False)])
async def test_the_harness_window_asks_when_the_client_cannot(server, model, revit, monkeypatch, client, answer, executed):
    """Mutations: execute without the window, treat a timeout or No as approval, skip the window
    for a client that advertises a prompt and then fails, or show something other than the card."""
    shown = []

    def window_answer(text, title, timeout=None):
        shown.append((text, title))
        return answer

    monkeypatch.setattr(mcp_server.window, "available", lambda: True)
    monkeypatch.setattr(mcp_server.window, "ask_yes_no", window_answer)
    model.script("planner", tool_turn(("run", {"tool": "create_wall", "params": WALL, "task": "One wall"})))

    async def broken(ctx, params):
        raise ValueError("broken test client")

    async with connect(server("ask"), broken if client == "broken-elicitation" else None) as session:
        card = await call(session, "request", message="Build one wall.")
        assert card["card"]["confirm"]["allowed"] is True
        assert not shown
        done = await call(session, "confirm", session_id=card["session_id"])
    (text, title), = shown  # the approval prompt; the window adds its own question and buttons
    assert "create_wall" in text and "One wall" in text and title.startswith("revit-harness")
    if executed:
        row, = Ledger().recent()
        assert done["execution"]["success"] and row["confirmed_by"] == "designer:mcp" and len(writes(revit)) == 1
    else:
        assert done["confirm"] == {"allowed": False, "reason": "declined", "how": done["confirm"]["how"]}
        assert "execution" not in done and not writes(revit) and not Ledger().recent()


def test_no_window_outside_a_desktop(monkeypatch):
    """The test run itself must never open one; an oversized text is refused unseen. Mutations: build
    a window without the owner's switch, or show part of a text longer than the prompt cap."""
    w = mcp_server.window
    monkeypatch.setattr(w, "_scroll_window", lambda *_: pytest.fail("Built a window"))
    monkeypatch.setattr(w, "_message_box", lambda *_: pytest.fail("Showed a message box"))
    assert w.available() is False
    assert w.ask_yes_no("x", "t") == "unavailable"  # the switch is checked again where the window is built
    monkeypatch.delenv("REVIT_HARNESS_WINDOW")
    assert w.available() is False  # off unless the owner switches it on
    monkeypatch.setenv("REVIT_HARNESS_WINDOW", "1")
    monkeypatch.setattr(w.sys, "platform", "linux")
    assert w.available() is False and w.ask_yes_no("x", "t") == "unavailable"
    assert w.ask_yes_no("x" * (w.PROMPT_CHARS + 1), "t") == "too_long"
    # The message box, used where Tk cannot build the window: Cancel is the default, no Yes
    # button (it answers to the Y key), no focus grab.
    assert w.FLAGS & w.MB_DEFBUTTON2 and w.FLAGS & 0xF == w.MB_OKCANCEL and not w.FLAGS & 0x10000


@pytest.mark.parametrize("yes,executed", [("once", True), ("decline", False)])
async def test_a_2026_client_is_asked_through_input_required(server, model, revit, yes, executed):
    """A 2026-07-28 client takes no request in the middle of a call. Mutations: fail with
    client_cannot_ask, execute on the first call, or accept an answer given for another text."""
    from mcp.client import Client

    prompts = []

    async def answer(ctx, params):
        prompts.append(params.message)
        return types.ElicitResult(action="accept", content={"decision": yes})

    model.script("planner", tool_turn(("run", {"tool": "create_wall", "params": WALL, "task": "One wall"})))
    host = server("ask")
    async with Client(host.server, mode="2026-07-28", elicitation_callback=ask_each_then(answer)) as client:
        await start_ask(client)
        card = (await client.call_tool("harness_request", {"message": "Build one wall."})).structured_content
        assert card["card"]["confirm"]["allowed"] is True and not prompts and not writes(revit)
        sid = card["session_id"]
        first = await client.session.call_tool("harness_confirm", {"session_id": sid}, allow_input_required=True)
        assert isinstance(first, types.InputRequiredResult) and not writes(revit)
        request = first.input_requests[mcp_server.APPROVAL_KEY]
        assert "create_wall" in request.params.message and first.request_state
        # The state is a one-time ticket, not something the client can compute from the text.
        assert first.request_state != hashlib.sha256(request.params.message.encode()).hexdigest()
        stale = await client.session.call_tool(
            "harness_confirm", {"session_id": sid}, allow_input_required=True, request_state="0" * 64,
            input_responses={mcp_server.APPROVAL_KEY: types.ElicitResult(action="accept", content={"decision": "once"})})
        assert isinstance(stale, types.InputRequiredResult) and not writes(revit)  # asked again, nothing ran
        done = (await client.call_tool("harness_confirm", {"session_id": sid})).structured_content
    assert len(prompts) == 1 and "create_wall" in prompts[0]
    if executed:
        row, = Ledger().recent()
        assert done["execution"]["success"] and row["confirmed_by"] == "designer:mcp" and len(writes(revit)) == 1
    else:
        assert done["confirm"]["reason"] == "declined" and not writes(revit) and not Ledger().recent()


async def test_the_request_schema_is_one_flat_object(server):
    """A client that builds its own tool declaration from the schema must see every field.
    Mutation: move a field under allOf (one client then showed its model only "context")."""
    async with connect(server()) as client:
        tools = {tool.name: tool.input_schema for tool in (await client.list_tools()).tools}
    for name, schema in tools.items():
        assert not {"allOf", "anyOf", "oneOf", "unevaluatedProperties"} & set(schema), name
        assert schema["type"] == "object" and schema["additionalProperties"] is False
    request = tools["harness_request"]
    assert list(request["properties"]) == ["message", "context", "session_id", "profile", "language"]
    assert request["required"] == ["message"]


async def test_wrong_arguments_are_named(server):
    """Mutation: answer only "supply the fields described by the tool schema" and let the caller guess."""
    async with connect(server()) as client:
        wrong = await call(client, "request", text="secret words")
        assert wrong["code"] == "invalid_arguments" and "secret words" not in str(wrong)
        assert "unknown field: text" in wrong["text"] and "missing field: message" in wrong["text"]
        assert "This tool takes message, context (optional), session_id (optional)" in wrong["text"]
        typed = await call(client, "confirm", session_id=5)
        assert "wrong type or value in: session_id" in typed["text"]


@pytest.mark.parametrize("arguments,expected", [
    ({"tool": "private_tool"},
     "A single call requires tool and params; send params as {} when the tool takes no values."),
    ({"params": {"x": "private_value"}},
     "A single call requires tool and params; send params as {} when the tool takes no values."),
    ({"calls": [{"tool": "private_tool", "params": {}}], "derived": ["private_name"]},
     "A batch accepts calls and an optional task description; put derived inside each entry of calls."),
    ({"calls": [{"tool": "private_tool", "params": {}}], "tool": "private_tool"},
     "A batch accepts calls and an optional task description."),
], ids=["missing-params", "missing-tool", "batch-derived", "batch-tool"])
async def test_call_shape_errors_explain_the_fix(server, arguments, expected):
    async with connect(server()) as client:
        result = await call(client, "call", **arguments)
    assert (result["status"], result["code"]) == (422, "invalid_args")
    assert result["text"] == expected and "private_" not in str(result)


@pytest.mark.parametrize("name,arguments,problem,hint", [
    ("call", {"tool": "private_tool", "parameters": {"x": "private_value"}},
     "unknown field: parameters", "Put the tool's values in params."),
    ("call", {"tool": "private_tool", "params": {}, "derived": "private_name"},
     "wrong type or value in: derived", "derived is a list of parameter names."),
    ("code", {"task": "private_task", "name": "private_name", "code": "private_code",
              "description": "private_description", "considered": "private_reason"},
     "wrong type or value in: considered", mcp_server.CONSIDERED_HELP),
], ids=["parameters", "derived", "considered"])
async def test_argument_errors_include_field_hints(server, name, arguments, problem, hint):
    async with connect(server()) as client:
        response = await client.call_tool("harness_" + name, arguments)
    result = response.structured_content
    assert response.is_error and json.loads(response.content[0].text) == result
    assert (result["status"], result["code"]) == (422, "invalid_arguments")
    text = result["text"]
    assert problem + ". This tool takes " in text and text.endswith(hint)
    assert text.isascii() and len(text) <= 600 and "private_" not in str(result)


@pytest.mark.parametrize("arguments,hint", [
    ({"calls": [{"tool": "private_tool", "params": {}}], "derived": "private_name"},
     "derived is a list of parameter names."),
    ({"calls": [{"tool": "private_tool", "params": {}, "derived": "private_name"}] * 20},
     "derived is a list of parameter names."),
    ({"calls": [{"tool": "private_tool", "parameters": {"x": "private_value"}}]},
     "Put the tool's values in params."),
], ids=["top-derived", "entry-derived", "entry-parameters"])
async def test_batch_argument_hints_keep_the_batch_error_code(server, arguments, hint):
    async with connect(server()) as client:
        result = await call(client, "call", **arguments)
    assert (result["status"], result["code"]) == (422, "invalid_args")
    assert result["text"].endswith(hint) and "This tool takes " in result["text"]
    assert len(result["text"]) <= 600 and "private_" not in str(result)


@pytest.mark.parametrize("opt_out", [False, True])
async def test_considered_example_and_batch_expect_placement(server, opt_out, revit):
    entry = {"tool": "query_levels", "params": {}}
    expect = [{"category": "OST_Levels", "unchanged": True}]
    async with connect(server(no_chat_approval=opt_out)) as client:
        missing = await call(client, "code", task="test", description="Read one value.")
        assert missing["code"] == "invalid_arguments" and "missing field: code" in missing["text"]
        assert ("missing field: code, considered" in missing["text"]) is opt_out
        assert '"considered": ["create_wall: cannot create a curved floor"]' not in missing["text"]
        for checks in (expect, []):
            result = await call(client, "call", calls=[entry], expect=checks)
            assert result["code"] == "invalid_args" and "inside each writing user tool entry" in result["text"]
        assert not revit.requests
        for checks in (expect, []):
            result = await call(client, "call", calls=[dict(entry, expect=checks)])
            assert result["ignored"] == ["expect"] and result["results"][0]["execution"]["success"]


YES = {"accept-yes": ("accept", {"decision": "once"})}
NOT_YES = {"decline": ("decline", None), "cancel": ("cancel", None), "no-content": ("accept", None),
           "text-true": ("accept", {"decision": "true"}), "one": ("accept", {"decision": 1}),
           "decline-choice": ("accept", {"decision": "decline"}), "unoffered-tool-grant": ("accept", {"decision": "tool"}),
           "decline-with-yes": ("decline", {"decision": "once"})}


async def test_expired_modern_card_ticket_keeps_card_pending(server, model):
    """Mutation: accept a late yes or lose the pending card after a modern approval ticket expires."""
    from mcp.client import Client

    host = server(form_wait=.15)
    async with Client(host.server, mode="2026-07-28", elicitation_callback=ask_each_then(None)) as client:
        await start_ask(client)
        sid = await _wall_card(client, model)
        first = await _confirm(client, sid)
        await asyncio.sleep(.17)
        late = (await _confirm(client, sid, first.request_state, YES["accept-yes"])).structured_content
        assert late["state"] == "card" and late["code"] == "approval_unanswered"
        assert late["next"] == TIMEOUT_NEXT and not Ledger().recent()
        fresh = await _confirm(client, sid)
        done = (await _confirm(client, sid, fresh.request_state, YES["accept-yes"])).structured_content
        assert done["execution"]["success"]


async def _wall_card(client, model):
    model.script("planner", tool_turn(("run", {"tool": "create_wall", "params": WALL, "task": "One wall"})))
    return (await client.call_tool("harness_request", {"message": "Build one wall."})).structured_content["session_id"]


async def _confirm(client, sid, state=None, reply=None):
    responses = {mcp_server.APPROVAL_KEY: types.ElicitResult(action=reply[0], content=reply[1])} if reply else None
    return await client.session.call_tool("harness_confirm", {"session_id": sid}, allow_input_required=True,
                                          request_state=state, input_responses=responses)


async def test_approval_ticket_covers_ids_beyond_selection_preview(server, model, selection):
    """Mutation: size the full wire card on MCP, or bind its ticket only to the displayed 20 IDs."""
    from mcp.client import Client

    host = server()
    ids = list(range(1000000, 1005000))
    selection.update(ids=list(map(str, ids)), count=len(ids))
    async with Client(host.server, mode="2026-07-28", elicitation_callback=ask_each_then(None)) as client:
        await start_ask(client)
        async def propose(**session):
            plan = {"tool": "zoom_to_elements", "params": {}, "task": "Zoom to the selection"}
            model.script("planner", tool_turn(("run", plan)))
            return await call(client, "request", message=plan["task"], **session)

        first = await propose()
        sid = first["session_id"]
        ticket = await _confirm(client, sid)
        prompt = ticket.input_requests["approve"].params.message
        assert "4,980 more; 5,000 from the current selection" in prompt and str(ids[-1]) not in prompt
        selection["ids"][-1] = str(ids[-1] + 1)
        second = await propose(session_id=sid)
        assert first["card"]["card_id"] != second["card"]["card_id"]
        fresh = await _confirm(client, sid, ticket.request_state, YES["accept-yes"])
        assert isinstance(fresh, types.InputRequiredResult) and fresh.request_state != ticket.request_state
        assert fresh.input_requests["approve"].params.message == prompt
        assert host.issued[fresh.request_state].binding["card_id"] == second["card"]["card_id"]
        assert not Ledger().recent()


@pytest.mark.parametrize("mode", ["client", "never"])
async def test_direct_call_cannot_bind_selection_without_designer_prompt(server, revit, mode):
    """Mutation: read or bind the live selection in client or never mode before the selection_target refusal."""
    async with connect(server(mode)) as client:
        refused = await call(client, "call", tool="zoom_to_elements", params={})
    assert refused["code"] == "selection_target" and not revit.requests and not Ledger().recent()


async def test_single_structured_call_approves_5000_selected_ids(server, selection):
    """Mutation: refuse the reviewed direct picker, measure its full list, or dispatch the preview."""
    shown = []

    async def approve(ctx, prompt):
        shown.append(prompt.message)
        return types.ElicitResult(action="accept", content={"decision": "once"})

    ids = list(map(str, range(1000000, 1005000)))
    selection.update(ids=ids, count=len(ids))
    async with connect(server(), approve) as client:
        done = await call(client, "call", tool="zoom_to_elements", params={})
    prompt, = shown
    assert ids[19] in prompt and ids[20] not in prompt and "5,000 from the current selection" in prompt
    assert done["execution"]["success"] and done["card"]["selection_count"] == 5000
    row, = Ledger().recent()
    assert row["params"]["element_ids"] == ",".join(ids)


@pytest.mark.parametrize("oversized", ["prompt", "card"])
async def test_confirm_rechecks_both_limits_on_single_card_before_wide_grant(oversized, server, model, revit, monkeypatch):
    """Mutation: cap only proposals or batches, or check the returned card after a granted write."""
    host = server()
    host.grants.add("*")
    prompts = []

    async def approve(ctx, params):
        prompts.append(params)
        return types.ElicitResult(action="accept", content={"decision": "once"})

    async with connect(host, approve) as client:
        sid = await _wall_card(client, model)
        if oversized == "prompt":
            monkeypatch.setattr(mcp_server, "approval_prompt", lambda *args, **kwargs: "p" * 30001)
            expected, limit = 30001, 30000
        else:
            card = host.service.threads[sid].proposal.card
            expected = len(mcp_server.line_json(card))
            card["card"] += "c" * (60001 - expected)
            expected, limit = 60001, 60000
        refusal = await call(client, "confirm", session_id=sid)
        assert refusal["code"] == "invalid_args" and f"{expected} characters" in refusal["text"]
        assert str(limit) in refusal["text"] and "split it across calls" in refusal["text"]
        assert "card" not in refusal and not prompts and not writes(revit) and not Ledger().recent()


@pytest.mark.parametrize("reply,same_text", [
    (("accept", {}), False), (NOT_YES["cancel"], False), (NOT_YES["decline"], False),
    (NOT_YES["decline-choice"], False), (YES["accept-yes"], False), (YES["accept-yes"], True),
], ids=["empty-accept", "cancel", "decline", "decline-choice", "once", "same-text-new-revision"])
async def test_replacement_wall_card_requires_its_own_ticket(server, model, revit, reply, same_text):
    """Let a reply to the old card decline or execute its replacement, including under a newly available grant."""
    from mcp.client import Client

    host = server()
    revit.document_changes = True
    async with Client(host.server, mode="2026-07-28", elicitation_callback=ask_each_then(None)) as client:
        await start_ask(client)
        sid = await _wall_card(client, model)
        original = (await call(client, "status", session_id=sid))["card"]
        ticket = await _confirm(client, sid)
        old_prompt = ticket.input_requests[mcp_server.APPROVAL_KEY].params
        revit.outside_edit(modified=[2])
        task = "One wall" if same_text else "Replacement wall"
        model.script("planner", tool_turn(("run", {"tool": "create_wall", "params": WALL, "task": task})))
        replacement = await call(client, "request", session_id=sid, message=task)
        new_id = replacement["card"]["card_id"]
        assert new_id != original["card_id"]
        host.grants.add("*")
        fresh = await _confirm(client, sid, ticket.request_state, reply)
        assert isinstance(fresh, types.InputRequiredResult) and fresh.request_state != ticket.request_state
        new_prompt = fresh.input_requests[mcp_server.APPROVAL_KEY].params
        assert task in new_prompt.message and (new_prompt.message == old_prompt.message) == same_text
        assert new_prompt.requested_schema == old_prompt.requested_schema
        assert ticket.request_state not in host.issued and host.issued[fresh.request_state].binding["card_id"] == new_id
        assert (await call(client, "status", session_id=sid))["card"]["card_id"] == new_id
        assert host.grants == {"*"} and host.granted_runs == 0 and not writes(revit) and not Ledger().recent()


async def test_same_card_with_changed_prompt_text_reasks_after_decline(server, model, revit, monkeypatch):
    """Accept a decline by card ID alone after the wording presented to the designer changed."""
    from mcp.client import Client

    host = server()
    render = mcp_server.approval_prompt
    async with Client(host.server, mode="2026-07-28", elicitation_callback=ask_each_then(None)) as client:
        await start_ask(client)
        sid = await _wall_card(client, model)
        ticket = await _confirm(client, sid)
        monkeypatch.setattr(mcp_server, "approval_prompt", lambda *a, **kw: render(*a, **kw) + "\nRevised wording")
        fresh = await _confirm(client, sid, ticket.request_state, NOT_YES["decline"])
        assert isinstance(fresh, types.InputRequiredResult) and fresh.request_state != ticket.request_state
        assert fresh.input_requests[mcp_server.APPROVAL_KEY].params.message.endswith("Revised wording")
        assert not host.grants and not writes(revit) and not Ledger().recent()


@pytest.mark.parametrize("batch", [False, True])
async def test_changed_approval_options_require_a_fresh_ticket(batch, server, model, revit, monkeypatch):
    """P4: hash only the prompt text and execute a newly offered grant with the old ticket."""
    from mcp.client import Client

    host = server("ask")
    async with Client(host.server, mode="2026-07-28", elicitation_callback=ask_each_then(None)) as client:
        await start_ask(client)
        if batch:
            args = {"calls": [{"tool": "create_wall", "params": WALL}]}
            sid = (await client.call_tool("harness_call", args)).structured_content["session_id"]
        else:
            sid = await _wall_card(client, model)
        with monkeypatch.context() as restricted:
            restricted.setattr(host, "grantable", lambda *args: False)
            first = await _confirm(client, sid)
        old = first.input_requests[mcp_server.APPROVAL_KEY].params
        assert approval_options(old) == {"decline", "once"}
        answer = ("accept", {"decision": "all"})
        fresh = await _confirm(client, sid, first.request_state, answer)
        assert isinstance(fresh, types.InputRequiredResult) and fresh.request_state != first.request_state
        new = fresh.input_requests[mcp_server.APPROVAL_KEY].params
        assert old.message == new.message and "all" in approval_options(new)
        assert not host.grants and not writes(revit) and not Ledger().recent()
        done = (await _confirm(client, sid, fresh.request_state, answer)).structured_content
        assert done["state"] == "answered" and len(writes(revit)) == 1


async def test_stale_once_on_a_newly_careful_card_prompts_before_agent_review(server):
    """P23: route a stale once to agent review under a grant acquired while the form was open."""
    from mcp.client import Client

    host = server("ask")
    port = host.h.ports.revit
    name = "kept_mark"
    port.store.solidify(name=name, code="return 42;", description="Kept test pack")
    port.new_tools.trust(port.store, name)
    options = []

    async def answer(ctx, params):
        options.append(approval_options(params))
        if len(options) == 1:
            port.new_tools.untrust(name)
            host.grants.add("*")
            host.service.grant_budget.renew()
        return types.ElicitResult(action="accept", content={"decision": "once"})

    async with Client(host.server, mode="2026-07-28", elicitation_callback=ask_each_then(answer)) as client:
        await start_ask(client)
        done = await call(client, "call", tool=name, params={})
    assert options == [{"decline", "once", "all"}] * 2  # the review policy changed even with the same choices
    assert done["execution"]["success"] and host.granted_runs == 0
    row, = Ledger().recent()
    assert row["confirmed_by"] == "designer:mcp-call"


async def test_resumed_failed_call_returns_its_card_and_error_state(server, revit):
    """Mutations: omit the prepared card on resume or report a failed execution as answered."""
    from mcp.client import Client

    original = revit.handler

    def fail_wall(request):
        if "Wall.Create(document" in request["params"].get("code", ""):
            return revit.code_result(request["id"], "Wall failed", success=False)
        return original(request)

    async def once(ctx, params):
        return types.ElicitResult(action="accept", content={"decision": "once"})

    revit.handler = fail_wall
    host = server("ask")
    async with Client(host.server, mode="2026-07-28", elicitation_callback=ask_each_then(once)) as client:
        await start_ask(client)
        result = await call(client, "call", tool="create_wall", params=WALL)
    assert result["state"] == "error" and result["code"] == "execution_failed"
    assert result["execution"]["success"] is False and len(writes(revit)) == 1
    assert result["card"]["spec"]["action"]["tool"] == "create_wall"


async def test_resumed_refusal_preserves_the_replacement_card(server, model, revit, monkeypatch):
    """Mutation: overwrite the service's newer card with the snapshot taken before confirmation."""
    from mcp.client import Client

    host = server("ask")
    status = host.service.thread_status
    model.script("planner", tool_turn(("run", {"tool": "create_wall", "params": WALL, "task": "Replacement wall"})))

    async def replace_after_snapshot(sid):
        snapshot = await status(sid)
        async for frame in host.service.turn_start(sid, "Build the replacement wall."):
            if frame["event"] == "turn_completed":
                assert frame["data"]["card"]["card_id"] != snapshot["card"]["card_id"]
        return snapshot

    async def once(ctx, params):
        return types.ElicitResult(action="accept", content={"decision": "once"})

    monkeypatch.setattr(host.service, "thread_status", replace_after_snapshot)
    async with Client(host.server, mode="2026-07-28", elicitation_callback=ask_each_then(once)) as client:
        await start_ask(client)
        result = await call(client, "call", tool="create_wall", params=WALL)
    assert result["confirm"]["reason"] == "card_changed" and not writes(revit) and not Ledger().recent()
    assert result["card"]["spec"]["task"] == "Replacement wall"


async def test_only_an_issued_ticket_approves_and_only_once(server, model, revit):
    """Mutations: accept an answer the server never asked for (a state the client computed from the
    card text, or any state on a first call), accept a ticket twice, or accept one session's ticket
    for another session's identical card."""
    from mcp.client import Client

    host = server("ask")

    async def never(ctx, params):
        raise AssertionError("this test drives the rounds by hand")

    async with Client(host.server, mode="2026-07-28", elicitation_callback=ask_each_then(never)) as client:
        await start_ask(client)
        one = await _wall_card(client, model)
        asked = await _confirm(client, one)
        text = asked.input_requests[mcp_server.APPROVAL_KEY].params.message
        guessed = hashlib.sha256(text.encode()).hexdigest()
        two = await _wall_card(client, model)
        # A pre-answer on the first call, with a state computed from the text or invented.
        for state in (guessed, "0" * 22, ""):
            again = await _confirm(client, two, state, YES["accept-yes"])
            assert isinstance(again, types.InputRequiredResult) and not writes(revit)
        # Session one's ticket does not open session two's identical card, and is spent by the attempt.
        crossed = await _confirm(client, two, asked.request_state, YES["accept-yes"])
        assert isinstance(crossed, types.InputRequiredResult) and not writes(revit)
        spent = await _confirm(client, one, asked.request_state, YES["accept-yes"])
        assert isinstance(spent, types.InputRequiredResult) and not writes(revit)
        # The ticket from the latest request for session one works, once.
        done = await _confirm(client, one, spent.request_state, YES["accept-yes"])
        assert done.structured_content["execution"]["success"] and len(writes(revit)) == 1
        replay = await _confirm(client, two, spent.request_state, YES["accept-yes"])
        assert isinstance(replay, types.InputRequiredResult) and len(writes(revit)) == 1
    assert len(host.issued) <= mcp_server.MAX_OPEN_PROMPTS


@pytest.mark.parametrize("shape", sorted(NOT_YES))
async def test_only_an_accepted_offered_execution_choice_approves(server, model, revit, shape):
    """Mutations: a truthy yes, or ignoring the action."""
    from mcp.client import Client

    async def never(ctx, params):
        raise AssertionError("driven by hand")

    async with Client(server("ask").server, mode="2026-07-28", elicitation_callback=ask_each_then(never)) as client:
        await start_ask(client)
        sid = await _wall_card(client, model)
        asked = await _confirm(client, sid)
        refused = await _confirm(client, sid, asked.request_state, NOT_YES[shape])
        # A cancel after reading is the designer closing the form: a decline.
        expected = "declined"
        assert refused.structured_content["confirm"]["reason"] == expected
    assert not writes(revit) and not Ledger().recent()


async def test_a_legacy_client_cannot_answer_ahead_of_the_prompt(server, model, revit):
    """Before 2026-07-28 the prompt is a request during the call. Mutation: take input_responses
    from such a client in place of the prompt."""
    prompts = []

    async def decline(ctx, params):
        prompts.append(params.message)
        return types.ElicitResult(action="decline")

    host = server("ask")
    model.script("planner", tool_turn(("run", {"tool": "create_wall", "params": WALL, "task": "One wall"})))
    async with connect(host, decline) as client:
        sid = (await call(client, "request", message="Build one wall."))["session_id"]
        assert (await call(client, "confirm", session_id=sid))["confirm"]["reason"] == "declined"
        forged = await client.call_tool(
            "harness_confirm", {"session_id": sid}, request_state=hashlib.sha256(prompts[0].encode()).hexdigest(),
            input_responses={mcp_server.APPROVAL_KEY: types.ElicitResult(action="accept", content={"decision": "once"})})
        assert forged.structured_content["confirm"]["reason"] == "declined"
    assert len(prompts) == 2 and not writes(revit) and not Ledger().recent() and not host.issued


LEVEL_FORM = ("ask", {"questions": [{"id": "level_name", "text": "Which level?",
                                     "options": [{"value": name} for name in ("L1", "L2")]}]})


def _form_then_card(model, ask=LEVEL_FORM):
    model.script("planner", tool_turn(ask), tool_turn(("run", {"tool": "create_wall", "params": WALL, "task": "One wall"})))


async def test_unanswered_question_stays_open_for_harness_answer(server, model):
    """Mutations: await clarification forever, omit retry guidance or submit a default answer on timeout."""
    async def unanswered(ctx, params):
        await asyncio.Future()
    _form_then_card(model)
    async with connect(server(form_wait=.08), unanswered) as client:
        pending = await asyncio.wait_for(call(client, "request", message="Build a wall"), 3)
        assert pending["state"] == "form" and len(model.requests) == 1
        assert pending["next"] == mcp_server.FORM_OPEN
        done = await call(client, "answer", session_id=pending["session_id"], answers=["2"])
        assert done["state"] == "card"


async def test_late_question_form_pick_leaves_the_question_open(server, model):
    """Mutation: use a valid pick from an expired question ticket to continue planning."""
    from mcp.client import Client

    host = server(form_wait=.15)
    _form_then_card(model)
    args = {"message": "Build one wall."}
    async with Client(host.server, mode="2026-07-28", elicitation_callback=ask_each_then(None)) as client:
        await start_ask(client)
        async def request(**retry):
            return await client.session.call_tool("harness_request", args, allow_input_required=True, **retry)

        ticket = await request()
        field = ticket.input_requests[mcp_server.FORM_KEY].params.requested_schema["properties"]["level_name"]
        pick = types.ElicitResult(action="accept", content={"level_name": field["enum"][1]})
        await asyncio.sleep(host.form_wait + .02)
        late = await request(request_state=ticket.request_state, input_responses={mcp_server.FORM_KEY: pick})
        result = late.structured_content
        assert result["state"] == "form" and result["form"]["questions"][0]["id"] == "level_name"
        assert result["next"] == TIMEOUT_NEXT and len(model.requests) == 1


@pytest.mark.parametrize("reply, state", [(("accept", {"level_name": "2. L2"}), "card"), (("decline", None), "form"),
                                          (("accept", {"level_name": "L2"}), "form"), (("accept", {}), "form"),
                                          (("accept", {"level_name": "7. nope"}), "form"),
                                          (("accept", {"level_name": "1.5. L1"}), "form"),
                                          (("decline", {"level_name": "2. L2"}), "form")])
async def test_a_choice_form_is_shown_in_the_client(server, model, revit, reply, state):
    """The designer picks in the client's own form. Mutations: leave the form as chat text for a
    client that can ask, treat a declined or malformed pick as a choice, or approve on the way."""
    asked = []

    async def pick(ctx, params):
        asked.append(params)
        return types.ElicitResult(action=reply[0], content=reply[1])

    _form_then_card(model)
    async with connect(server("ask"), pick) as client:
        result = await call(client, "request", message="Build one wall.")
        assert result["state"] == state and len(asked) == 1
        choices = asked[0].requested_schema["properties"]["level_name"]
        assert choices["title"] == "Which level?" and choices["enum"] == ["1. L1", "2. L2"]
        if state == "form":  # still open: the agent can show it and answer with harness_answer
            assert (await call(client, "answer", session_id=result["session_id"], answers=["2"]))["state"] in ("card", "form")
    assert not writes(revit) and not Ledger().recent()


async def test_a_2026_client_gets_the_form_as_input_required(server, model, revit):
    """Mutations: start the turn again on the retry (a second planner run), accept a pick without a
    ticket this server issued, or take the ticket twice."""
    from mcp.client import Client

    async def never(ctx, params):
        raise AssertionError("driven by hand")

    _form_then_card(model)
    host = server("ask")
    async with Client(host.server, mode="2026-07-28", elicitation_callback=never) as client:
        await start_ask(client)
        arguments = {"message": "Build one wall."}
        first = await client.session.call_tool("harness_request", arguments, allow_input_required=True)
        assert isinstance(first, types.InputRequiredResult)
        request = first.input_requests[mcp_server.FORM_KEY]
        assert request.params.requested_schema["properties"]["level_name"]["enum"] == ["1. L1", "2. L2"]
        pick = {mcp_server.FORM_KEY: types.ElicitResult(action="accept", content={"level_name": "2. L2"})}
        second = await client.session.call_tool("harness_request", arguments, allow_input_required=True,
                                                request_state=first.request_state, input_responses=pick)
        card = second.structured_content
        assert card["state"] == "card" and card["session_id"] and not host.issued
        # The spent ticket does nothing more: the same call starts a new turn like any first call.
        model.script("planner", {"content": "Nothing to do."})
        third = await client.session.call_tool("harness_request", arguments, allow_input_required=True,
                                               request_state=first.request_state, input_responses=pick)
        assert third.structured_content["state"] == "answered"
        assert third.structured_content["session_id"] != card["session_id"]
    assert not writes(revit) and not Ledger().recent()


async def test_a_form_the_client_cannot_show_stays_a_tool_result(server, model):
    """Several choices or free text do not fit one flat pick; a client without prompts is not asked."""
    many = ("ask", {"questions": [{"id": "level_name", "text": "Which levels?", "multiple": True,
                                   "options": [{"value": name} for name in ("L1", "L2")]}]})

    async def never(ctx, params):
        raise AssertionError("not a single choice")

    model.script("planner", tool_turn(many))
    async with connect(server("ask"), never) as client:
        assert (await call(client, "request", message="Build walls."))["state"] == "form"
    model.script("planner", tool_turn(LEVEL_FORM))
    async with connect(server("ask")) as client:
        assert (await call(client, "request", message="Build one wall."))["state"] == "form"


TOP_FORM = ("ask", {"questions": [{"id": "level_name", "text": "Which TOP level?",
                                   "options": [{"value": name} for name in ("L1", "L2")]}]})


async def test_a_pick_answers_only_the_form_that_was_shown(server, model, revit):
    """Mutation: let a ticket for one form answer the session's next form (the planner then gets
    a choice the designer made for a different question)."""
    from mcp.client import Client

    async def never(ctx, params):
        raise AssertionError("driven by hand")

    model.script("planner", {"content": "Hello."}, tool_turn(LEVEL_FORM), tool_turn(TOP_FORM))
    async with Client(server("ask").server, mode="2026-07-28", elicitation_callback=ask_each_then(never)) as client:
        await start_ask(client)
        opened = await client.call_tool("harness_request", {"message": "Hi"})
        sid = opened.structured_content["session_id"]
        arguments = {"message": "Build one wall.", "session_id": sid}
        first = await client.session.call_tool("harness_request", arguments, allow_input_required=True)
        assert first.input_requests[mcp_server.FORM_KEY].params.requested_schema["properties"]["level_name"]["title"] == "Which level?"
        # The session moves on to another form before the first pick arrives.
        moved = await client.session.call_tool("harness_answer", {"session_id": sid, "answers": ["1"]},
                                               allow_input_required=True)
        assert isinstance(moved, types.InputRequiredResult)
        pick = {mcp_server.FORM_KEY: types.ElicitResult(action="accept", content={"level_name": "2. L2"})}
        late = await client.session.call_tool("harness_request", arguments, allow_input_required=True,
                                              request_state=first.request_state, input_responses=pick)
        # The late pick is dropped and the current form is asked; the planner is not called again
        # (its script is used up, so a call would fail the turn).
        assert isinstance(late, types.InputRequiredResult)
        assert late.input_requests[mcp_server.FORM_KEY].params.requested_schema["properties"]["level_name"]["title"] == "Which TOP level?"
        status = await client.session.call_tool("harness_status", {"session_id": sid})
        assert status.structured_content["state"] == "form"
    assert not writes(revit)


def test_form_labels_are_cleaned_like_other_client_text():
    """Mutation: send a Revit name to the client's form as it is (a key or a terminal escape in it)."""
    redactor = Redactor()
    redactor.add(FAKE_KEY)
    form = {"ask_id": "a", "questions": [{"id": "view_id", "text": "Which " + FAKE_KEY + "?", "options": [
        {"value": 1, "label": "V" + FAKE_KEY + "x"}, {"value": 2, "label": "V\x1b[2J\u202ex"}]}]}
    field = mcp_server.form_schema(form, redactor)["properties"]["view_id"]
    text = json.dumps(field, ensure_ascii=False)
    assert FAKE_KEY not in text and "\x1b" not in text and "\u202e" not in text
    assert field["enum"][0] == "1. V[redacted]x" and field["title"] == "Which [redacted]?"
    for kind in ("multiple", "allow_other"):
        assert mcp_server.form_schema({"questions": [{**form["questions"][0], kind: True}]}, redactor) is None
