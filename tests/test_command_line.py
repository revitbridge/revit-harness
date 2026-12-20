"""R3 acceptance through the real argument parser, TCP fake and HTTP mock transport."""
import io
import json
import socket
from types import SimpleNamespace

import pytest

from revit_harness import questions
from tests.test_questions import FORM
from revit_harness.cli import build, main
from revit_harness.engine import answers_for
from revit_harness.events import Event, from_json, to_json
from tests.fake_model import FAKE_KEY, USAGE_SHAPES, text_turn, tool_turn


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


def test_chat_usage_summarizes_the_current_session(cli, model):
    model.script("planner", text_turn("Hello", usage=USAGE_SHAPES["openai"][0]))
    result = cli("chat", stdin="/usage\nHello\n/usage\n/quit\n", tty=True)
    assert result.code == 0 and "No model calls." in result.out
    assert "planner  example-model" in result.out and "calls=1" in result.out
