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
    assert check.returncode == 0 and check.stderr.strip() == "Unused model roles: analyst"
    data = json.loads(check.stdout)
    assert data["roles"] == {"planner": {"entry": "normal", "model": "main-model", "key": "set"}}
    assert "measured" in {p["name"] for p in data["profiles"]}
    check = cli("check")
    assert check.returncode == 0 and "key=set" in check.stdout
