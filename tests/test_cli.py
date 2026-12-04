import json
import subprocess
import sys
from pathlib import Path

import pytest


KEY = "test-key-123456789012"
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def cli(tmp_path, monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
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
        "  small: {base_url: http://local.example:8000, model: small-model, api_key_env: R1_EMPTY_KEY}\n"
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


def test_profiles(cli, tmp_path):
    assert len(json.loads(cli("profiles", "--json").stdout)["profiles"]) == 3
    path = tmp_path / "custom.yml"
    path.write_text("profiles:\n  audited:\n    base: roles_analyst\n    roles: {reviewer: on, scout: on}\n"
                    "    escalate: {planner: strong}\n    budget: {model_calls: 9, seconds: 90}\n"
                    "default: audited\n", encoding="ascii")
    result = cli("profiles", "--harness", path, "--json")
    assert result.returncode == 0
    document = json.loads(result.stdout)
    assert document["default"] == "audited"
    profiles = {p["name"]: p for p in document["profiles"]}
    assert set(profiles) == {"single", "roles", "roles_analyst", "audited"}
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


@pytest.mark.parametrize("name", ["run", "chat", "mcp", "bench", "unknown"])
def test_unavailable_command(cli, name):
    result = cli(name)
    assert result.returncode == 2 and "not available in this version" in result.stderr
