"""The doctor report is complete whatever is missing, and never carries a key."""
import json
import pytest

from revit_harness import cli, doctor
LLM = ("LLM_API_KEY", "LLM_MODEL", "LLM_BASE_URL")


@pytest.fixture
def no_model(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for var in LLM:
        monkeypatch.delenv(var, raising=False)


def run(capsys, *argv):
    code = cli.main(["doctor", "--json", *argv])
    return code, json.loads(capsys.readouterr().out)


def test_key_missing_is_named_without_a_value(no_model, monkeypatch, revit, capsys):
    monkeypatch.setenv("LLM_MODEL", "scripted")
    monkeypatch.setenv("LLM_BASE_URL", "https://fake.example/v1")
    code, data = run(capsys)
    assert code == 1 and data["models"]["roles"]["planner"]["key"] == "missing"
    assert data["ready"] == {"requests_in_words": False, "structured_calls": True}
    assert "Never write the key into a file" in data["next"][0]


def test_port_zero_is_not_ready(no_model, revit, capsys):
    code, data = run(capsys, "--port", "0")
    assert data["ready"]["structured_calls"] is False and "between 1 and 65535" in data["revit"]["error"]


def test_a_short_key_does_not_break_the_report(no_model, monkeypatch, revit, capsys):
    """Mutations: redact field names or ordinary text, or report a placeholder as a readiness error."""
    key = "revit"
    as_json = False
    monkeypatch.setenv("LLM_API_KEY", key)
    monkeypatch.setenv("LLM_MODEL", "scripted")
    monkeypatch.setenv("LLM_BASE_URL", "https://fake.example/v1")
    assert cli.main(["doctor"] + (["--json"] if as_json else [])) == 0
    out = capsys.readouterr().out
    note = "LLM_API_KEY is too short to be treated as a secret and will not be hidden in output."
    assert out.startswith("revit-harness ") and "Note: " + note in out


def test_values_are_redacted(monkeypatch):
    from revit_harness.trace import Redactor

    redactor = Redactor()
    redactor.add("s3cret-token")
    cleaned = doctor._clean_values({"revit": {"error": "refused s3cret-token", "n": 1}, "next": ["use s3cret-token"]}, redactor)
    assert "s3cret-token" not in json.dumps(cleaned) and set(cleaned) == {"revit", "next"} and cleaned["revit"]["n"] == 1
