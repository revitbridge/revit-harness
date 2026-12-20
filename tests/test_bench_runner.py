"""Command-level bench tests with scripted completions and a private TCP fake."""
import json
from pathlib import Path

import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import cli
from revit_harness.bench.runner import TaskTurn
from revit_harness.build import build_identity
from revit_harness.errors import ApiError
from tests.fake_model import FAKE_KEY
from tests.fake_model import USAGE_SHAPES, text_turn, tool_turn
from tests.fake_revit import WALL as WALL_PARAMS

CHAT = {"id": "chat", "kind": "chat", "message": "Hello."}
WALL = {"id": "wall", "kind": "tool", "message": "Build a wall", "expect": {"tool": "create_wall"}}
LATER = {**CHAT, "id": "later"}
COUNTS = USAGE_SHAPES["openai_cache_write"][0]


@pytest.fixture
def bench(tmp_path, monkeypatch, revit, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_BASE_URL", "https://models.invalid/v1")
    monkeypatch.setenv("LLM_MODEL", "fixture-model")
    monkeypatch.setenv("LLM_API_KEY", FAKE_KEY)
    monkeypatch.delenv("AUTO_RUN_EXCLUDE", raising=False)
    monkeypatch.delenv("AUTO_RUN_MAX_STEPS", raising=False)

    def invoke(tasks, *flags, label="trial", code=0):
        Path("tasks.yml").write_text(json.dumps(tasks), encoding="utf-8")
        actual = cli.main(["bench", "run", "--label", label, "--tasks", "tasks.yml", *flags])
        out, err = capsys.readouterr()
        assert actual == code, err
        assert FAKE_KEY not in out + err
        path = Path("bench-results") / (label + ".json")
        contents = path.read_text(encoding="utf-8") if path.exists() else "{}"
        assert FAKE_KEY not in contents
        return json.loads(contents), out, err
    return invoke


def test_bench_task_error_is_safe_on_the_terminal(bench, monkeypatch):
    """Mutation: print a raw task failure or serialize bench events with literal C1 controls."""
    wire = False
    async def fail(self, task):
        raise ApiError(422, "invalid_spec", "Level\x1b[8m\x9b")

    monkeypatch.setattr(TaskTurn, "run", fail)
    saved, out, _ = bench([CHAT], *(["--json"] if wire else []))
    raw = saved["runs"][0]["runs"][0]["tasks"][0]["error"]
    assert raw.endswith("Level\x1b[8m\x9b")
    assert r"Level\u001b[8m\u009b" in out and "\x1b" not in out and "\x9b" not in out


def test_task_errors_are_isolated(bench, model, monkeypatch):
    failure = "model"
    model.script("planner", {"finish": "length"})
    reason = "max_tokens"
    model.script("planner", text_turn("Recovered", usage=COUNTS))
    flags = ["--timeout", "2"] if failure == "timeout" else []
    data, _, _ = bench([WALL, CHAT], *flags)
    run, = data["runs"][0]["runs"]
    bad, good = run["tasks"]
    assert not bad["correct"] and reason in bad["error"] and good["correct"]
    assert good["session_id"] != bad["session_id"]
    assert bad["failed_calls"] == 1 and good["failed_calls"] == 0
    assert run["totals"]["calls"] == (2 if failure == "model" else 1)


@pytest.mark.parametrize("flags,reason", [(["--host", "remote.invalid"], "--allow-remote")])
def test_refuse_before_first_task(bench, model, revit, flags, reason):
    data, out, err = bench([WALL], *flags, code=2)
    assert reason in err and not model.requests and not revit.requests and not data


def test_list_custom_tasks_honors_skip_filters(bench):
    tasks = [{**CHAT, "requires": ["custom"]}, LATER]
    data, out, _ = bench(tasks, "--list-tasks", "--skip-requires", "custom", "--only", "chat")
    assert out.strip() == "chat  chat  SKIPPED requires custom (--skip-requires)" and not data


def test_bench_builds_and_comparison_with_older_rows(bench, model):
    model.script("planner", text_turn("Hello", usage=COUNTS))
    result, _, _ = bench([CHAT, dict(LATER, requires=["custom"])], "--skip-requires", "custom")
    profile, = result["runs"]
    trial, = profile["runs"]
    rows = [result, profile, trial, *trial["tasks"], *profile["summary"]["tasks"]]
    assert {row["build"] for row in rows} == {build_identity()["label"]}
    assert result["label"] == "trial"
    for row in rows:
        del row["build"]
    legacy = Path("old.json")
    legacy.write_text(json.dumps(result), encoding="utf-8")
    assert cli.main(["bench", "compare", str(legacy), "trial"]) == 0


def test_keys_redacted_in_artifacts_and_kept_events(bench, model):
    # The fixture exercises nested event payloads independently of the model
    # transport's own refusal to stream its API key.
    task = {**WALL, "execution": {"success": True, "result": {"note": FAKE_KEY}}}
    model.script("planner", tool_turn(("run", {"tool": "create_wall", "params": WALL_PARAMS, "task": "Wall"})), text_turn("Ready"))
    data, out, err = bench([task], "--keep-events", "--trace", "calls.jsonl", "--trace-requests", "requests", "--json")
    events = data["runs"][0]["runs"][0]["tasks"][0]["events"]
    assert [e["result"]["note"] for e in events if e["type"] == "execution"] == ["[redacted]"]
    assert FAKE_KEY not in Path("calls.jsonl").read_text()
    assert all(FAKE_KEY not in p.read_text(encoding="utf-8") for p in Path("requests").glob("*.json"))


def test_direct_keyboard_interrupt_preserves_earlier_tasks(bench, model):
    def interrupt(body):
        raise KeyboardInterrupt

    model.script("planner", text_turn("First finished"), interrupt)
    data, _, _ = bench([CHAT, WALL, LATER])
    assert data["incomplete"]
    first, interrupted = data["runs"][0]["runs"][0]["tasks"]
    assert first["correct"] and interrupted["error"] == "Task interrupted" and not Ledger().recent()


@pytest.mark.parametrize("first,last,expected", [("Checking.", "LEVEL   one and Level\nTwo.", True)])
def test_expect_text_uses_only_final_reply(bench, model, first, last, expected):
    task = {"id": "levels", "kind": "query", "message": "Which levels?", "answers": ["Continue."],
            "expect_text": ["level one", "Level Two"]}
    model.script("planner", text_turn(first), text_turn(last))
    data, _, _ = bench([task])
    row, = data["runs"][0]["runs"][0]["tasks"]
    assert row["correct"] is expected and row["tool_calls"] == 0


def test_named_profiles_call_their_configured_models(bench, model):
    entries = {name: {"model": name + "-model", "base_url": "https://models.invalid/v1",
                      "api_key_env": "LLM_API_KEY"} for name in ("first", "second")}
    entries["unused"] = {**entries["first"], "api_key_env": "UNSET_FIXTURE_KEY"}
    Path("models.yml").write_text(json.dumps({"models": entries, "roles": {"planner": "unused"}}))
    profiles = {name: {"base": "lean", "model": name, "budget": {"model_calls": limit}}
                for name, limit in (("first", 1), ("second", 2))}
    Path("harness.yml").write_text(json.dumps({"profiles": profiles}))
    query = tool_turn(("query", {"kind": "levels"}))
    model.script("planner", query, query, text_turn("Two levels"))
    data, _, _ = bench([CHAT], "--profile", "first", "second")
    assert [r["roles"]["planner"]["entry"] for r in data["runs"]] == ["first", "second"]
    assert [r["runs"][0]["totals"]["calls"] for r in data["runs"]] == [1, 2]
    assert [request["model"] for request in model.requests] == ["first-model", "second-model", "second-model"]
