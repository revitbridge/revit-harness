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
