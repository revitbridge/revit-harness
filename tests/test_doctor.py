"""The doctor report is complete whatever is missing, and never carries a key."""
import json
import socket

import pytest

from revit_harness import cli, doctor
from tests.fake_model import FAKE_KEY

LLM = ("LLM_API_KEY", "LLM_MODEL", "LLM_BASE_URL")


@pytest.fixture
def no_model(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for var in LLM:
        monkeypatch.delenv(var, raising=False)


def run(capsys, *argv):
    code = cli.main(["doctor", "--json", *argv])
    return code, json.loads(capsys.readouterr().out)


def test_everything_missing_still_reports(no_model, monkeypatch, capsys):
    """Mutation: stop at the first problem with a bare error, as check does."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed = probe.getsockname()[1]
    monkeypatch.setenv("REVIT_BRIDGE_TIMEOUT", "2")
    code, data = run(capsys, "--port", str(closed))
    assert code == 1 and data["revit_harness"] and data["executable"]
    assert data["models"]["ok"] is False and "LLM_BASE_URL" in data["models"]["error"]
    assert data["revit"] == {"reachable": False, "endpoint": f"127.0.0.1:{closed}", "error": data["revit"]["error"]}
    assert data["ready"] == {"requests_in_words": False, "structured_calls": False}
    assert any("LLM_API_KEY" in step for step in data["next"]) and any("Start Revit" in step for step in data["next"])
    assert "Do not read the source" in data["how_to_verify"]


def test_ready_install(no_model, monkeypatch, revit, capsys):
    """Mutations: print the key, report ready without Revit or call the model."""
    monkeypatch.setenv("LLM_API_KEY", FAKE_KEY)
    monkeypatch.setenv("LLM_MODEL", "scripted")
    monkeypatch.setenv("LLM_BASE_URL", "https://fake.example/v1")
    code = cli.main(["doctor", "--json"])
    out = capsys.readouterr().out
    data = json.loads(out)
    assert code == 0 and FAKE_KEY not in out
    assert data["models"]["roles"]["planner"] == {"entry": data["models"]["roles"]["planner"]["entry"],
                                                  "model": "scripted", "key": "set"}
    assert data["revit"]["reachable"] is True and data["ready"]["requests_in_words"] is True
    assert not [step for step in data["next"] if "Optional" not in step]


def test_key_missing_is_named_without_a_value(no_model, monkeypatch, revit, capsys):
    monkeypatch.setenv("LLM_MODEL", "scripted")
    monkeypatch.setenv("LLM_BASE_URL", "https://fake.example/v1")
    code, data = run(capsys)
    assert code == 1 and data["models"]["roles"]["planner"]["key"] == "missing"
    assert data["ready"] == {"requests_in_words": False, "structured_calls": True}
    assert "Never write the key into a file" in data["next"][0]


def test_text_form(no_model, revit, capsys):
    assert cli.main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert out.startswith("revit-harness ") and "Model: not configured" in out and "Revit: connected at" in out


@pytest.mark.parametrize("var,value", [("REVIT_BRIDGE_PORT", "abc"), ("REVIT_BRIDGE_TIMEOUT", "abc")])
def test_a_bad_revit_setting_is_a_line_of_the_report(no_model, monkeypatch, capsys, var, value):
    """Mutation: crash with a traceback and no JSON."""
    monkeypatch.setenv(var, value)
    code, data = run(capsys)
    assert code == 1 and data["revit"]["reachable"] is False and var in data["revit"]["error"]
    assert any("Fix the Revit connection settings" in step for step in data["next"])


def test_port_zero_is_not_ready(no_model, revit, capsys):
    code, data = run(capsys, "--port", "0")
    assert data["ready"]["structured_calls"] is False and "between 1 and 65535" in data["revit"]["error"]


def test_a_profile_the_server_would_refuse_is_not_ready(no_model, monkeypatch, revit, tmp_path, capsys):
    """Mutations: skip profile validation, or ignore the explicit files."""
    monkeypatch.setenv("LLM_API_KEY", FAKE_KEY)
    monkeypatch.setenv("LLM_MODEL", "scripted")
    monkeypatch.setenv("LLM_BASE_URL", "https://fake.example/v1")
    bad = tmp_path / "h.yml"
    bad.write_text("profiles:\n  x:\n    base: lean\n    model: nope\n", encoding="utf-8")
    code, data = run(capsys, "--harness", str(bad))
    assert code == 1 and data["models"]["ok"] is False and "nope" in data["models"]["error"]
    code, data = run(capsys, "--models", str(tmp_path / "missing.yml"))
    assert code == 1 and data["models"]["ok"] is False


def test_model_ready_but_revit_away(no_model, monkeypatch, capsys):
    """Mutation: ready ignores Revit."""
    monkeypatch.setenv("LLM_API_KEY", FAKE_KEY)
    monkeypatch.setenv("LLM_MODEL", "scripted")
    monkeypatch.setenv("LLM_BASE_URL", "https://fake.example/v1")
    monkeypatch.setenv("REVIT_BRIDGE_TIMEOUT", "2")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed = probe.getsockname()[1]
    code, data = run(capsys, "--port", str(closed))
    assert code == 1 and data["models"]["ok"] is True
    assert data["ready"] == {"requests_in_words": False, "structured_calls": False}


@pytest.mark.parametrize("key", ["x", "e", "revit"])
@pytest.mark.parametrize("as_json", [True, False])
def test_a_short_key_does_not_break_the_report(no_model, monkeypatch, revit, capsys, key, as_json):
    """Mutations: redact field names or ordinary text, or report a placeholder as a readiness error."""
    monkeypatch.setenv("LLM_API_KEY", key)
    monkeypatch.setenv("LLM_MODEL", "scripted")
    monkeypatch.setenv("LLM_BASE_URL", "https://fake.example/v1")
    assert cli.main(["doctor"] + (["--json"] if as_json else [])) == 0
    out = capsys.readouterr().out
    note = "LLM_API_KEY is too short to be treated as a secret and will not be hidden in output."
    if as_json:
        data = json.loads(out)
        assert {"executable", "revit", "ready", "models"} <= set(data)
        assert data["notes"] == [note] and data["ready"] == {"requests_in_words": True, "structured_calls": True}
    else:
        assert out.startswith("revit-harness ") and "Note: " + note in out


def test_values_are_redacted(monkeypatch):
    from revit_harness.trace import Redactor

    redactor = Redactor()
    redactor.add("s3cret-token")
    cleaned = doctor._clean_values({"revit": {"error": "refused s3cret-token", "n": 1}, "next": ["use s3cret-token"]}, redactor)
    assert "s3cret-token" not in json.dumps(cleaned) and set(cleaned) == {"revit", "next"} and cleaned["revit"]["n"] == 1
