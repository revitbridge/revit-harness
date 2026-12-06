import io
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from revit_harness.cli import main


KEY = "test-key-123456789012"
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def cli(tmp_path, monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_ALLOW_HTTP", raising=False)
    monkeypatch.setenv("LLM_MODEL", "env-model")
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:8000/v1")

    def run(*args):
        result = subprocess.run([sys.executable, "-I", "-m", "revit_harness.cli", *args],
                                cwd=tmp_path, text=True, capture_output=True)
        output = result.stdout + result.stderr
        assert KEY not in output and KEY[-6:] not in output
        return result

    return run


def test_version(cli):
    result = cli("--version")
    assert result.returncode == 0 and result.stdout.strip() == "revit-harness 0.1.0"


def test_file_routing_and_key_status(cli, tmp_path, monkeypatch):
    monkeypatch.setenv("R1_TEST_KEY", KEY)
    monkeypatch.delenv("R1_EMPTY_KEY", raising=False)
    (tmp_path / "models.yml").write_text(
        "models:\n"
        "  normal: {base_url: https://example.org, model: main-model, api_key_env: R1_TEST_KEY}\n"
        "  small: {base_url: http://localhost:8000, model: small-model, api_key_env: R1_EMPTY_KEY}\n"
        "  strong: {base_url: https://example.org, model: strong-model, api_key_env: R1_TEST_KEY}\n"
        "roles: {planner: normal, analyst: small}\n", encoding="ascii")
    (tmp_path / "harness.yml").write_bytes((ROOT / "harness.example.yml").read_bytes())
    check = cli("check", "--json")
    assert check.returncode == 0 and not check.stderr
    data = json.loads(check.stdout)
    roles = data["roles"]
    assert set(roles) == {"analyst", "scout", "looker", "planner", "reviewer", "supervisor", "optimizer"}
    assert roles["scout"] == roles["analyst"] == {"entry": "small", "model": "small-model", "key": "missing"}
    for role in ("planner", "supervisor", "optimizer", "looker", "reviewer"):
        assert roles[role] == {"entry": "normal", "model": "main-model", "key": "set"}
    assert "measured" in {p["name"] for p in data["profiles"]}
    check = cli("check")
    assert check.returncode == 0 and "key=set" in check.stdout and "key=missing" in check.stdout


def test_environment_check(cli, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", KEY)
    result = cli("check", "--json")
    assert result.returncode == 0
    assert all(row == {"entry": "environment", "model": "env-model", "key": "set"}
               for row in json.loads(result.stdout)["roles"].values())


@pytest.mark.parametrize("source", ["file", "environment"])
def test_remote_http_requires_env_switch_or_flag(cli, tmp_path, monkeypatch, source):
    url = "http://remote.example/v1"
    if source == "file":
        (tmp_path / "models.yml").write_text(
            f"models: {{main: {{base_url: {url}, model: m, api_key_env: R1_TEST_KEY}}}}\n"
            "roles: {planner: main}\n", encoding="ascii")
        field = "models.main.base_url"
    else:
        monkeypatch.setenv("LLM_BASE_URL", url)
        field = "LLM_BASE_URL"
    result = cli("check")
    assert result.returncode == 2 and f"{field}: must be https://" in result.stderr
    monkeypatch.setenv("LLM_ALLOW_HTTP", "0")
    assert cli("check").returncode == 2
    assert cli("check", "--allow-http").returncode == 0
    monkeypatch.setenv("LLM_ALLOW_HTTP", "1")
    assert cli("check").returncode == 0


@pytest.mark.parametrize("encoding,model", [("utf-8", "\ud800"), ("gbk", "\U0001f600")])
def test_text_check_escapes_unencodable_model_names(tmp_path, monkeypatch, encoding, model):
    monkeypatch.chdir(tmp_path)
    config = {"models": {"main": {"base_url": "https://example.org", "model": model, "api_key_env": "R1_TEST_KEY"}},
              "roles": {"planner": "main"}}
    (tmp_path / "models.yml").write_text(yaml.safe_dump(config), encoding="ascii")
    stdout = io.TextIOWrapper(io.BytesIO(), encoding=encoding, errors="strict", write_through=True)
    stderr = io.TextIOWrapper(io.BytesIO(), encoding=encoding, errors="strict", write_through=True)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    assert main(["check"]) == 0
    assert b"model=" + model.encode(encoding, errors="backslashreplace") in stdout.buffer.getvalue()
    assert stderr.errors == "backslashreplace" and stderr.buffer.getvalue() == b""


def test_check_rejects_an_undefined_escalation_entry(cli, tmp_path):
    path = tmp_path / "harness.yml"
    path.write_text("profiles: {audited: {base: roles, escalate: {planner: missing}}}\n", encoding="ascii")
    result = cli("check", "--models", ROOT / "models.example.yml", "--harness", path)
    assert result.returncode == 2
    assert "profiles.audited.escalate.planner: entry missing" in result.stderr


def test_check_labels_long_entry_names_in_roles_and_escalations(cli, tmp_path):
    long_name = "long-model-entry-name"
    (tmp_path / "models.yml").write_text(
        "models:\n  main: {base_url: https://example.org, model: m, api_key_env: R1_TEST_KEY}\n"
        f"  {long_name}: {{base_url: https://example.org, model: m2, api_key_env: R1_TEST_KEY}}\n"
        f"roles: {{planner: main, analyst: {long_name}}}\n", encoding="ascii")
    (tmp_path / "harness.yml").write_text(
        f"profiles: {{audited: {{base: roles, escalate: {{planner: {long_name}}}}}}}\n", encoding="ascii")
    result = cli("check", "--json")
    assert result.returncode == 0 and long_name not in result.stdout
    data = json.loads(result.stdout)
    assert data["roles"]["analyst"]["entry"] == "<entry #2>"
    assert data["profiles"][-1]["escalate"] == {"planner": "<entry #2>"}
    text = cli("check")
    assert text.returncode == 0 and long_name not in text.stdout and "planner=<entry #2>" in text.stdout


def test_profiles(cli, tmp_path):
    assert len(json.loads(cli("profiles", "--json").stdout)["profiles"]) == 4
    path = tmp_path / "custom.yml"
    path.write_text("profiles:\n  audited:\n    base: roles_analyst\n    roles: {reviewer: on, scout: on}\n"
                    "    escalate: {planner: strong}\n    budget: {model_calls: 9, seconds: 90}\n"
                    "default: audited\n", encoding="ascii")
    result = cli("profiles", "--harness", path, "--json")
    assert result.returncode == 0
    document = json.loads(result.stdout)
    assert document["default"] == "audited"
    profiles = {p["name"]: p for p in document["profiles"]}
    assert set(profiles) == {"single", "roles", "roles_analyst", "lean", "audited"}
    assert profiles["lean"]["roles"] == ["planner"]
    audited = profiles["audited"]
    assert audited["base"] == "roles_analyst"
    assert set(audited["roles"]) == {"analyst", "planner", "supervisor", "reviewer", "scout"}
    assert audited["escalate"] == {"planner": "strong"}
    assert audited["budget"] == {"model_calls": 9, "seconds": 90}
    text = cli("profiles", "--harness", path)
    assert text.returncode == 0 and "audited" in text.stdout and "seconds=90" in text.stdout


@pytest.mark.parametrize("command,option,field", [
    ("check", "--models", "models.main.api_key"),
    ("check", "--harness", "profiles.demo.base"),
    ("profiles", "--harness", "profiles.demo.base"),
])
def test_invalid_config(cli, tmp_path, command, option, field):
    path = tmp_path / "bad.yml"
    path.write_text(f"models: {{main: {{api_key: {KEY}}}}}\n" if option == "--models"
                    else f"profiles: {{demo: {{base: {KEY}}}}}\n", encoding="ascii")
    result = cli(command, option, path)
    assert result.returncode == 2 and field in result.stderr and not result.stdout
    result = cli(command, option, path, "--json")
    assert result.returncode == 2 and field in json.loads(result.stdout)["error"] and not result.stderr


@pytest.mark.parametrize("option", ["--models", "--harness"])
def test_missing_explicit_file(cli, option):
    result = cli("check", option, "absent.yml")
    assert result.returncode == 2 and "absent.yml" in result.stderr


@pytest.mark.parametrize("name", ["run", "chat", "bench", "unknown"])
def test_unavailable_command(cli, name):
    result = cli(name)
    assert result.returncode == 2 and "not available in this version" in result.stderr
