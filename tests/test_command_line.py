"""R3 acceptance through the real argument parser, TCP fake and HTTP mock transport."""
import io
import json
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from revit_harness import questions
from revit_harness.build import build_identity
from tests.test_questions import FORM
from revit_harness.cli import build, main
from revit_harness.engine import answers_for
from revit_harness.events import Event, from_json, to_json
from tests.fake_model import FAKE_KEY, USAGE_SHAPES, text_turn, tool_turn
from tests.test_provider_compat import provider


class Terminal(io.StringIO):
    def isatty(self):
        return True


@pytest.fixture
def cli(tmp_path, revit, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_BASE_URL", "https://api.x.ai/v1")
    monkeypatch.setenv("LLM_MODEL", "example-model")
    monkeypatch.setenv("LLM_API_KEY", FAKE_KEY)
    for var in ("AUTO_RUN_EXCLUDE", "AUTO_RUN_MAX_STEPS"):
        monkeypatch.delenv(var, raising=False)

    def invoke(*args, stdin="", tty=False):
        source = (Terminal if tty else io.StringIO)(stdin)
        code = main(list(args), reader=SimpleNamespace(readline=source.readline, isatty=source.isatty))
        out, err = capsys.readouterr()
        assert FAKE_KEY not in out + err
        events = [from_json(s) for s in out.splitlines()] if "--json" in args else []
        states = [e.data for e in events if e.name == "cli"]
        if "--json" in args:
            assert states[-1]["state"] == "final" and states[-1]["exit_code"] == code
        return SimpleNamespace(code=code, out=out, err=err, events=events, states=states)
    return invoke


def writes(fake):
    return [r for r in fake.requests if "Wall.Create(document" in r.get("params", {}).get("code", "")]


def test_chat_warns_before_config_and_accepts_short_key_in_grid_spacing(cli, model, monkeypatch, tmp_path):
    """Mutation: print the startup note late or twice, or reject a short key in ordinary streamed text."""
    (tmp_path / "models.yml").write_text("models: {main: {base_url: https://fake.example, model: main, "
                                        "api_key_env: FAKE_GRID_KEY}}\nroles: {planner: main, reviewer: main}")
    monkeypatch.setenv("FAKE_GRID_KEY", "x")
    model.turns.append(text_turn("Grid spacing is 600 x 600."))
    result = cli("chat", stdin="Grid spacing?\n/quit\n")
    assert result.code == 0 and "Grid spacing is 600 x 600." in result.out
    note = "FAKE_GRID_KEY is too short to be treated as a secret and will not be hidden in output."
    assert result.err.splitlines()[:2] == [note, "Unused model roles: reviewer"]
    assert result.err.count(note) == 1 and note not in result.out


def test_call_warns_for_short_environment_key_without_loading_models(cli, model, monkeypatch, tmp_path):
    """Mutation: skip the note on call, leak the key, or make structured calls depend on the models file."""
    monkeypatch.setenv("LLM_API_KEY", "fake007")
    (tmp_path / "models.yml").write_text("invalid: [")
    result = cli("call", "query_levels", "--dry-run", "--json")
    note = "LLM_API_KEY is too short to be treated as a secret and will not be hidden in output."
    assert result.code == 0 and not model.requests
    assert result.err.count(note) == 1 and note not in result.out and "fake007" not in result.out + result.err


def test_stdin_and_environment_example(cli, model):
    model.script("planner", text_turn("There are two levels."))
    result = cli("run", "-", stdin="Which levels are in this model?\n")
    assert result.code == 0 and "There are two levels." in result.out
    assert "Which levels are in this model?" in str(model.requests[0])
    assert "planner  example-model" in result.out and "usage planner" in result.out


def test_assistant_selection_in_console_card(cli, model, selection):
    model.script("planner", tool_turn(("run", {"tool": "select_by_filter", "params": {"category": "OST_Walls"},
                                              "task": "Select walls"})),
                 tool_turn(("run", {"tool": "zoom_to_elements", "params": {}, "task": "Zoom"})))
    result = cli("chat", stdin="Select walls\n/yes\nZoom to selection\n/card\n/quit\n", tty=True)
    assert result.code == 0
    # Both the released card and the designer's /card redisplay identify the writer.
    label = "Matches the selection the assistant set with select_by_filter in this conversation"
    assert result.out.splitlines().count(label) == 2


def test_unreachable_and_unknown_profile(cli):
    # Reserve a non-listening TCP port for this test, so it cannot reach an add-in.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        result = cli("run", "test", "--host", "127.0.0.1", "--port", str(sock.getsockname()[1]), "--json")
    assert result.code == 5 and result.err and "Traceback" not in result.err
    result = cli("chat", "--profile", "unknown", "--json")
    assert result.code == 2 and "Unknown harness profile" in result.err


@pytest.mark.parametrize("wire", [False, True])
def test_chat_resumes_after_error(cli, model, tmp_path, wire):
    model.script("planner", {"finish": "length"}, text_turn("Recovered."))
    lines = ['{"message":"first"}', '{"message":"second"}', '{"quit":true}'] if wire else ["first", "second", "/quit"]
    result = cli("chat", *(["--json"] if wire else []), "--trace", "calls", stdin="\n".join(lines), tty=not wire)
    assert result.code == 0 and "max_tokens" in result.err
    if wire:
        assert "".join(e.data for e in result.events if e.name == "token") == "Recovered."
        error = next(i for i, e in enumerate(result.events) if e.name == "error")
        assert result.events[error + 1] == Event("cli", {"state": "ready"})
        assert result.states[-1]["outcome"] == "quit"
    else:
        assert result.err.count("harness> ") == 3 and "Recovered." in result.out
    failed, recovered = [json.loads(line) for line in (tmp_path / "calls").read_text().splitlines()]
    assert failed["failed"] is True and not recovered.get("failed")


def test_trace_matches_calls_and_requests(cli, model, tmp_path):
    trace = tmp_path / "calls.jsonl"
    directory = tmp_path / "requests"
    message = "Project-specific private question"
    for _ in range(2):
        model.script("planner", tool_turn(("query", {"kind": "levels", "args": {}})), text_turn("Private reply", usage=USAGE_SHAPES["openai"][0]))
        result = cli("run", message, "--label", "test", "--json", "--trace", str(trace), "--trace-requests", str(directory))
        assert result.code == 0 and result.err.count("contain the conversation") == 1
        rows = [json.loads(s) for s in trace.read_text(encoding="utf-8").splitlines()]
        usage = [e.data for e in result.events if e.name == "usage"]
        assert len(usage) == 2
        for row, event in zip(rows[-2:], usage):
            assert {k: row[k] for k in event} == event
            assert (row["profile"], row["run_label"], row["entry"]) == ("lean", "test", "environment")
            assert row["time"] and row["session_id"] and row["turn"] == 1
    assert len(rows) == 4 and message not in str(rows) and "Private reply" not in str(rows)
    files = [p.read_text(encoding="utf-8") for p in sorted(directory.glob("*.json"))]
    assert [json.loads(f)["request"] for f in files] == model.requests
    assert json.loads(files[1])["reply"] == "Private reply"
    assert FAKE_KEY not in "".join(files) + str(rows)
    assert all("Authorization" not in json.loads(f)["request"] for f in files)


def test_redacts_key_in_inputs_diagnostics_and_dumps(cli, model, tmp_path):
    model.script("planner", tool_turn(("query", {"kind": "levels", "args": {}})), text_turn("ok"))
    result = cli("run", "Remember " + FAKE_KEY, "--trace", "calls", "--label", FAKE_KEY,
                 "--trace-requests", "requests", "--debug", "--json")
    assert result.code == 0 and all(FAKE_KEY not in p.read_text(encoding="utf-8")
                                    for p in [tmp_path / "calls", *(tmp_path / "requests").glob("*.json")])
    result = cli("run", "hi", "--models", FAKE_KEY, "--json", "--debug")
    assert result.code == 2 and "Traceback" in result.err


def test_json_tokens_redact_another_entry_across_three_deltas(cli, model, tmp_path, monkeypatch):
    key = "test-only-secondary-secret"
    monkeypatch.setenv("EXAMPLE_OTHER_KEY", key)
    (tmp_path / "models.yml").write_text(
        "models:\n"
        "  main: {base_url: https://fake.example/v1, model: main, api_key_env: LLM_API_KEY}\n"
        "  other: {base_url: https://fake.example/v1, model: other, api_key_env: EXAMPLE_OTHER_KEY}\n"
        "roles: {planner: main}\n", encoding="ascii")
    model.pieces = 3
    model.script("planner", text_turn("[" + key + "] test-"))
    result = cli("run", "hello", "--json")
    assert result.code == 0
    assert "".join(e.data for e in result.events if e.name == "token") == "[[redacted]] test-"
    assert key not in result.out + result.err


def test_json_token_boundaries_when_prefix_is_harmless(capsys):
    from revit_harness.console import Output
    from revit_harness.trace import Redactor
    output = Output(SimpleNamespace(json=True, debug=False), Redactor("test-only-secondary-secret"))
    events = [Event("token", v) for v in ("a test-", "only-", "example\ud800", "test-")]
    events += [Event("done", None), Event("token", "tail test-")]
    for event in events:
        output.event(event)
    output.end_text()
    assert capsys.readouterr().out.splitlines() == [to_json(e) for e in events]


def test_build_returns_shared_ports_redactor_and_trace(cli, tmp_path, revit, monkeypatch):
    monkeypatch.setenv("REVIT_BRIDGE_TOKEN", "fake-bridge-token")
    options = SimpleNamespace(models=None, harness=None, profile="lean", lang="en", host="127.0.0.1",
                              port=revit.port, allow_http=False, trace=tmp_path / "calls", trace_requests=None)
    h, redactor, trace = build(options)
    assert (h.profile.name, h.language) == ("lean", "en")
    assert redactor.keys == {FAKE_KEY, "fake-bridge-token"}
    assert trace.redactor is redactor and h.ports.call_log is h.ports.models.trace is trace
    assert trace.path == tmp_path / "calls" and not revit.requests


def test_event_unicode_and_ordered_multiple_answers():
    assert from_json(to_json(Event("token", "\u5899\ud800"))) == Event("token", "\u5899\ufffd")
    assert "\\u5899" not in to_json(Event("token", "\u5899"))
    q = questions.DesignerForm.model_validate({"questions": [
        {**FORM["questions"][0], "multiple": True},
        {**FORM["questions"][0], "id": "other"}]}).event()
    assert answers_for(q, ["2,1", "elsewhere"]) == {"ask_id": q["ask_id"], "items": [
        {"id": "level", "label": "L2", "value": 2}, {"id": "level", "label": "L1", "value": 1},
        {"id": "other", "label": "elsewhere", "value": "elsewhere"}]}


def test_json_usage_and_configuration_errors_stay_on_their_channels(cli):
    result = cli("run", "hello", "--models", "absent", "--json")
    assert result.code == 2 and [e.name for e in result.events] == ["cli"] and result.err
    result = cli("chat", "--json", stdin='{"confirm":"false"}\n{"confirm":true}\n{"quit":true}')
    assert result.code == 0 and [s["state"] for s in result.states].count("invalid") == 2


@pytest.mark.parametrize("shell", ["powershell", "bash", "python"])
def test_readme_commands(shell, cli, monkeypatch, tmp_path):
    """Execute the documented snippets unchanged against an HTTP mock and the TCP fixture."""
    import os
    import re
    import shlex
    import shutil
    import subprocess
    root = Path(__file__).resolve().parents[1]
    section = (root / "README.md").read_text(encoding="utf-8").split("## Command line\n")[1].split("## Configuration")[0]
    snippet = re.search(r"^```" + shell + r"\n(.*?)^```", section, re.M | re.S)[1]
    if shell == "python":
        assert len(snippet.splitlines()) == 12
        command = [sys.executable, "-c", snippet]
    elif shell == "bash" and os.name == "nt":
        # Native Windows can execute the example's argv/env even without a POSIX shell.
        command = shlex.split(snippet.replace("\\\n", ""))
    else:
        exe = shutil.which(shell) or (shutil.which("pwsh") if shell == "powershell" else None)
        if not exe:
            pytest.skip(f"{shell} is unavailable on this platform")
        command = [exe, "-NoProfile", "-Command", snippet] if shell == "powershell" else [exe, "-c", snippet]
    monkeypatch.setenv("XAI_API_KEY", FAKE_KEY)
    monkeypatch.setenv("XAI_MODEL", "example-model")
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    for key in ("LLM_MODEL", "LLM_API_KEY", "LLM_BASE_URL"):
        if shell != "python":
            monkeypatch.delenv(key)
    if shell == "bash" and os.name == "nt":
        while command and "=" in command[0]:
            name, value = command.pop(0).split("=", 1)
            monkeypatch.setenv(name, os.path.expandvars(value))
    # Install the mock in the child interpreter before the console script imports the transport.
    (tmp_path / "sitecustomize.py").write_text(
        "import httpx\nfrom tests.fake_model import FakeModel, text_turn\n"
        "fake = FakeModel([])\nfake.script('planner', text_turn('Two levels.'))\n"
        "client = httpx.AsyncClient\n"
        "httpx.AsyncClient = lambda *a, **kw: client(*a, **kw, transport=fake.transport)\n",
        encoding="ascii")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(tmp_path), str(root)]))
    result = subprocess.run(command, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
    assert FAKE_KEY not in result.stdout + result.stderr
    assert result.returncode == 0 and "Two levels." in result.stdout, result.stderr


def test_trace_request_retry(cli, monkeypatch, tmp_path):
    from tests.fake_model import FakeModel
    from tests.test_llm_usage import use_model
    fake = use_model(monkeypatch, FakeModel([text_turn("Done.")], refuse_usage_option=True))
    result = cli("run", "read", "--trace", "calls", "--trace-requests", "requests")
    assert result.code == 0
    records = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((tmp_path / "requests").glob("*.json"))]
    assert [r["request"] for r in records] == fake.refused + fake.requests
    assert [r["reply"] for r in records] == ["", "Done."]
    assert len((tmp_path / "calls").read_text(encoding="utf-8").splitlines()) == 1
    assert FAKE_KEY not in str(records)


def test_argument_error_is_redacted_json(cli):
    result = cli("run", "read", "--json", "--lang", FAKE_KEY)
    assert result.code == 2 and len(result.events) == 1 and result.err


def test_responses_trace_matches_provider(cli, provider, tmp_path):
    (tmp_path / "models.yml").write_text(
        "models: {main: {base_url: https://fake.example/v1, model: response-model, api_key_env: LLM_API_KEY, api: responses}}\n"
        "roles: {planner: main}\n", encoding="ascii")
    provider.replies.append({"status": "completed", "output": [
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "OK"}]}]})
    result = cli("run", "Test", "--trace-requests", "requests")
    assert result.code == 0
    dump = (tmp_path / "requests/000001.json").read_text(encoding="utf-8")
    assert json.loads(dump) == {"request": provider.sent[0]["body"], "reply": "OK", "reasoning_text": None,
                                "build": build_identity()["label"],
                                "reasoning_chars": 0, "text_chars": 2, "finish": "completed", "ended": "completed",
                                "usage": dict.fromkeys(("input", "output", "cache_read", "cache_write", "reasoning"))}
    assert provider.sent[0]["authorization"] not in dump and FAKE_KEY not in dump


def test_form_reply_limits_utf16_text_and_keeps_verified_values():
    from revit_harness.driver import form_reply

    label = "\U0001f642" * 500
    options = [{"label": label, "value": i} for i in range(4)]
    questions = [{"id": str(i), "text": "Choices?", "multiple": True, "options": options} for i in range(2)]
    summary, answers = form_reply({"ask_id": "choose", "questions": questions}, ["1,2,3,4"] * 2, "en")
    expected = "\n".join(f"{i}. Choices?: " + ", ".join([label] * 4) for i in (1, 2))
    assert summary == expected.encode("utf-16-le")[:16000].decode("utf-16-le", errors="replace")
    assert [item["value"] for item in answers["items"]] == list(range(4)) * 2


def test_chat_usage_summarizes_the_current_session(cli, model):
    model.script("planner", text_turn("Hello", usage=USAGE_SHAPES["openai"][0]))
    result = cli("chat", stdin="/usage\nHello\n/usage\n/quit\n", tty=True)
    assert result.code == 0 and "No model calls." in result.out
    assert "planner  example-model" in result.out and "calls=1" in result.out
