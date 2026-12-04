"""Command-level bench tests with scripted completions and a private TCP fake."""
import asyncio
import hashlib
import json
import signal
import socket
from pathlib import Path

import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import cli
from revit_harness.errors import ApiError
from revit_harness.local import LocalRevit
from revit_harness.trace import CallTrace, ObservedModels
from tests import parity_cases as cases
from tests.fake_model import USAGE_SHAPES, json_turn, text_turn, tool_turn
from tests.reviewer_model import model
from tests.test_command_line import BRIEF, proposal, writes
from tests.test_tools import spec_for

CHAT = {"id": "chat", "kind": "chat", "message": "Hello."}
WALL = {"id": "wall", "kind": "tool", "message": BRIEF, "expect": {"tool": "create_wall"}}
PICK = {"id": "pick", "kind": "query", "message": "Read these", "mentions": [{"kind": "level", "id": 5}]}
EXECUTE = ["--execute", "--i-understand-this-changes-the-model"]
COUNTS = USAGE_SHAPES["openai_cache_write"][0]


@pytest.fixture
def bench(tmp_path, monkeypatch, revit, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_BASE_URL", "https://models.invalid/v1")
    monkeypatch.setenv("LLM_MODEL", "fixture-model")
    monkeypatch.setenv("LLM_API_KEY", cases.FAKE_KEY)
    monkeypatch.delenv("AUTO_RUN_EXCLUDE", raising=False)
    monkeypatch.delenv("AUTO_RUN_MAX_STEPS", raising=False)

    def invoke(tasks, *flags, label="trial", code=0):
        Path("tasks.yml").write_text(json.dumps(tasks), encoding="utf-8")
        actual = cli.main(["bench", "run", "--label", label, "--tasks", "tasks.yml", *flags])
        out, err = capsys.readouterr()
        assert actual == code, err
        assert cases.FAKE_KEY not in out + err
        path = Path("bench-results") / (label + ".json")
        contents = path.read_text(encoding="utf-8") if path.exists() else "{}"
        assert cases.FAKE_KEY not in contents
        return json.loads(contents), out, err
    return invoke


# from bench/tests/test_host_run.py::test_a_full_run_with_repeats_against_the_host
# from bench/tests/test_host_run.py::test_a_run_under_the_roles_records_each_role_and_reaches_the_supervisor
def test_profiles_forms_repeats_and_usage(bench, model, revit, monkeypatch):
    ask = {**WALL, "kind": "ask", "answers": ["2", "unused"]}
    fixture = {"success": True, "result": {"note": "r5 fixture"}}
    Path("fixture.json").write_text(json.dumps(fixture), encoding="utf-8")
    for role in ("single", "planner"):
        for i in range(2):
            script = [tool_turn(("ask_designer", cases.FORM)), proposal(), text_turn("Ready")]
            if role == "single":
                script.append(text_turn("Reported"))
            model.script(role, *[{**turn, "usage": COUNTS} for turn in script])
    model.script("supervisor", *(json_turn(cases.DONE, usage=COUNTS) for _ in range(2)))
    built = []
    build = cli.build
    def observe(options, **kwargs):
        assert isinstance(options, cli.BuildOptions)
        harness, redactor, trace = build(options, **kwargs)
        built.append(trace)
        return harness, redactor, trace
    monkeypatch.setattr(cli, "build", observe)
    data, out, err = bench([ask, CHAT, PICK], "--profile", "single", "--profile", "roles", "--repeat", "2",
                           "--only", "wall", "pick", "--json", "--keep-events", "--execution-fixture", "fixture.json")
    assert len(built) == 1 and {r["profile"] for r in built[0].rows} == {"single", "roles"}
    assert all("entry" in r for r in built[0].rows)
    assert data["tasks_sha256"] == hashlib.sha256(Path("tasks.yml").read_bytes()).hexdigest()
    assert data["version"] == 3 and data["package_version"] and not data["incomplete"]
    assert data["profiles"] == ["single", "roles"]
    ids = set()
    for profile in data["runs"]:
        name = profile["profile"]
        assert profile["roles"]["planner"]["model"] == "fixture-model"
        assert set(profile["roles"]["planner"]) == {"entry", "model"}
        for i, run in enumerate(profile["runs"], 1):
            assert run["label"] == f"trial-{name}-{i}" and run["trace_usage"]["match"]
            wall, pick = run["tasks"]
            ids.add(wall["session_id"])
            assert wall["correct"] and wall["turns"] == 2 and wall["requests"] == 3 and wall["feedback_turns"] == 1
            assert wall["usage"]["calls"] == 4
            counts = {role: group["calls"] for role, group in wall["by_role"].items()}
            assert counts == ({"planner": 4} if name == "single" else {"planner": 3, "supervisor": 1})
            for role, n in counts.items():
                group = wall["by_role"][role]
                assert [group[k] for k in ("input", "output", "cache_read", "cache_write")] == [
                    12000*n, 80*n, 4000*n, 7000*n]
            assert [e["result"] for e in wall["events"] if e["type"] == "execution"] == [fixture["result"]]
            assert pick["correct"] is None and pick["skipped"] == "mentions are not supported by this package yet"
        assert profile["summary"]["correct"] == {"median": 1, "min": 1, "max": 1}
        assert profile["summary"]["tasks"][0]["metrics"]["input"] == {"median": 48000, "min": 48000, "max": 48000}
    assert len(ids) == 4 and not writes(revit) and not Ledger().recent()
    assert not model.left()
    for role in ("single", "planner"):
        assert "Base level?: L2" in str(model.requests_of(role)[1])
        assert "unused" not in str(model.requests_of(role))
    lines = [json.loads(s) for s in out.splitlines()]
    assert [s["event"] for s in lines] == ["task"] * 8 + ["final"] and lines[-1]["exit_code"] == 0


def test_comparison_printed_and_events_opt_in(bench, model, capsys):
    model.script("single", text_turn("Hello", usage=COUNTS))
    model.script("planner", text_turn("Hello", usage=COUNTS))
    data, out, _ = bench([CHAT], "--profile", "single", "--profile", "roles")
    for word in ("Right/scored", "Turns", "Cache read", "Cache write", "Wall ms", "single -> roles", "1/1 -> 1/1"):
        assert word in out
    assert all("events" not in p["runs"][0]["tasks"][0] for p in data["runs"])
    assert cli.main(["bench", "compare", "trial", "trial"]) == 0
    assert "Profile single" in capsys.readouterr().out


def test_missing_trace_row(bench, model, monkeypatch):
    record = CallTrace.record_call
    def drop(self, **fields):
        if fields["turn"] != 1 or fields["round"] != 1:
            record(self, **fields)
    monkeypatch.setattr(CallTrace, "record_call", drop)
    model.script("planner", text_turn("hi", usage=COUNTS))
    data, out, _ = bench([CHAT])
    run = data["runs"][0]["runs"][0]
    assert run["tasks"][0]["correct"] and run["totals"]["input"] == 12000
    assert not run["trace_usage"]["match"] and run["trace_usage"]["mismatches"] and "DIFFERS" in out


@pytest.mark.parametrize("failure", ["model", "timeout", "busy"])
def test_task_errors_are_isolated(bench, model, monkeypatch, failure):
    if failure == "model":
        model.script("planner", {"finish": "length"})
        reason = "max_tokens"
    elif failure == "timeout":
        stream = ObservedModels.stream
        first = True
        async def delayed(self, *args, **kwargs):
            nonlocal first
            if first:
                first = False
                await asyncio.sleep(60)
            async for item in stream(self, *args, **kwargs):
                yield item
        monkeypatch.setattr(ObservedModels, "stream", delayed)
        reason = "timed out"
    else:
        async def busy(*args, **kwargs):
            raise ApiError(409, "revit_busy", "Revit is busy")
        monkeypatch.setattr(LocalRevit, "snapshot_now", busy)
        model.script("planner", proposal())
        reason = "busy"
    model.script("planner", text_turn("Recovered", usage=COUNTS))
    flags = ["--timeout", "0.25"] if failure == "timeout" else []
    data, _, _ = bench([WALL, CHAT], *flags)
    bad, good = data["runs"][0]["runs"][0]["tasks"]
    assert not bad["correct"] and reason in bad["error"] and good["correct"]
    assert good["session_id"] != bad["session_id"]


def test_ctrl_c_finishes_active_task_and_persists_partial_file(bench, model):
    def interrupt(body):
        signal.raise_signal(signal.SIGINT)
        return text_turn("Completed despite interrupt", usage=COUNTS)
    model.script("planner", interrupt)
    data, out, _ = bench([CHAT, WALL], "--json", "--repeat", "2", "--profile", "roles", "--profile", "single")
    assert data["incomplete"] and len(data["runs"]) == 1
    repeat, = data["runs"][0]["runs"]
    task, = repeat["tasks"]
    assert task["correct"] and task["text"] == "Completed despite interrupt" and repeat["trace_usage"]["match"]
    assert json.loads(out.splitlines()[-1])["incomplete"]


@pytest.mark.parametrize("flags,reason", [
    (["--execute"], "--i-understand-this-changes-the-model"),
    ([*EXECUTE, "--execution-fixture", "missing.json"], "--execution-fixture"),
    ([*EXECUTE, "--host", "remote.invalid"], "--allow-remote"),
    (["--only", "missing"], "--only"), (["--profile", "unknown"], "profile"),
])
def test_refuse_before_first_task(bench, model, revit, flags, reason):
    data, out, err = bench([WALL], *flags, code=2)
    assert reason in err and not model.requests and not revit.requests and not data


def test_unreachable(bench, model):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        data, out, err = bench([CHAT], "--port", str(sock.getsockname()[1]), "--json", code=5)
    assert not model.requests and not data and json.loads(out)["exit_code"] == 5


# from bench/tests/test_bench.py::test_execute_reports_once_even_when_a_new_card_comes_back
# from bench/tests/test_host_run.py::test_execute_runs_the_pack_in_the_fake_addin
@pytest.mark.parametrize("mode,excluded", [("confirm", False), ("auto", False), ("auto", True)])
def test_execution_and_auto_refusal(bench, model, revit, mode, excluded, monkeypatch):
    if excluded:
        monkeypatch.setenv("AUTO_RUN_EXCLUDE", "create_wall")
    model.script("planner", proposal(), text_turn("Card"))
    if not excluded:
        model.script("supervisor", json_turn(cases.DONE))
    data, _, err = bench([WALL], *EXECUTE, "--run", mode)
    task, = data["runs"][0]["runs"][0]["tasks"]
    assert task["correct"] and not task["error"] and "WARNING" in err
    rows = Ledger().recent()
    if excluded:
        assert task["auto_refusal"] == "excluded_tool" and task["execution"] is None
        assert not rows and not writes(revit)
    else:
        assert task["execution"]["success"] and task["feedback_turns"] == 1
        assert len(writes(revit)) == len(rows) == 1 and rows[0]["confirmed_by"] == "designer:bench"


def test_auto_step_counter(bench, model, revit, monkeypatch):
    monkeypatch.setenv("AUTO_RUN_MAX_STEPS", "1")
    steps = [cases.STEPS[0], {"id": "again", "tool": "create_wall", "title": "Another wall"}]
    model.script("planner", tool_turn(("set_plan", {"steps": steps})), proposal(step_id="wall"), text_turn("First"),
                 proposal(step_id="again"), text_turn("Second"))
    model.script("supervisor", json_turn(cases.DONE))
    data, _, _ = bench([WALL], *EXECUTE, "--run", "auto")
    task, = data["runs"][0]["runs"][0]["tasks"]
    assert task["correct"] and task["auto_refusal"] == "step_limit" and len(writes(revit)) == 1


# from bench/tests/test_bench.py::test_a_report_answered_with_a_new_card_is_reported_again_at_most_three_times
def test_fixture_sendbacks_bounded_and_overridden_by_task(bench, model, revit):
    task = {**WALL, "execution": {"success": False, "error": "specific to task"}}
    model.script("single", *(turn for _ in range(4) for turn in (proposal(), text_turn("Another card"))))
    data, _, _ = bench([task], "--profile", "single", "--keep-events")
    row, = data["runs"][0]["runs"][0]["tasks"]
    assert row["correct"] and row["feedback_turns"] == 3
    assert [e["error"] for e in row["events"] if e["type"] == "execution"] == ["specific to task"] * 3
    assert not Ledger().recent() and not writes(revit)


def test_default_read_pack_uses_fixture(bench, model, revit):
    model.script("planner", proposal(spec_for("query_levels")), text_turn("Review the levels"))
    model.script("supervisor", json_turn(cases.DONE))
    data, _, _ = bench([{**CHAT, "kind": "query"}])
    row, = data["runs"][0]["runs"][0]["tasks"]
    assert row["correct"] and row["actual_tool"] == "query_levels" and row["feedback_turns"] == 1
    assert not Ledger().recent() and not writes(revit)


# from bench/tests/test_bench.py::test_required_and_placeholder_tasks_are_skipped_not_scored
def test_filters_and_cut_seams(bench, model):
    tasks = [{**CHAT, "requires": ["basic-tools"]}, {**PICK, "placeholder_ids": True},
             {**WALL, "requires": ["sketch"]}, {**CHAT, "id": "workflow", "requires": ["saved-workflows"]}]
    data, out, _ = bench(tasks, "--skip-requires", "basic-tools,other")
    profile, = data["runs"]
    rows = profile["runs"][0]["tasks"]
    assert all(r["correct"] is None for r in rows) and out.count("SKIPPED") == 4
    assert [r["skipped"].split()[0] for r in rows] == ["requires", "placeholder", "sketches", "saved"]
    assert profile["summary"]["scored"]["median"] == 0
    data, _, _ = bench(tasks, "--only", "pick", "--include-placeholder-ids", label="filled")
    assert data["runs"][0]["runs"][0]["tasks"][0]["skipped"].startswith("mentions")
    assert not model.requests


def test_keys_redacted_in_artifacts_and_kept_events(bench, model):
    # The fixture exercises nested event payloads independently of the model
    # transport's own refusal to stream its API key.
    task = {**WALL, "execution": {"success": True, "result": {"note": cases.FAKE_KEY}}}
    model.script("planner", proposal(), text_turn("Ready"))
    model.script("supervisor", json_turn(cases.DONE))
    data, out, err = bench([task], "--keep-events", "--trace", "calls.jsonl", "--trace-requests", "requests", "--json")
    events = data["runs"][0]["runs"][0]["tasks"][0]["events"]
    assert [e["result"]["note"] for e in events if e["type"] == "execution"] == ["[redacted]"]
    assert cases.FAKE_KEY not in Path("calls.jsonl").read_text()
    assert all(cases.FAKE_KEY not in p.read_text(encoding="utf-8") for p in Path("requests").glob("*.json"))


# from bench/tests/test_host_run.py::test_confirm_once_lets_the_model_reach_propose_spec
@pytest.mark.parametrize("policy", ["once", "never"])
def test_confirm_once_uses_reconcile_events(bench, model, revit, policy):
    model.script("single", tool_turn(("reconcile", {"spec": spec_for("create_wall", **cases.WALL)})),
                 text_turn("Please confirm"))
    if policy == "once":
        model.script("single", proposal(), text_turn("Ready"), text_turn("Report"))
    data, _, _ = bench([WALL], "--profile", "single", "--confirm", policy)
    profile, = data["runs"]
    row, = profile["runs"][0]["tasks"]
    assert row["correct"] is (policy == "once")
    assert row["confirm_turns"] == row["feedback_turns"] == int(policy == "once")
    assert profile["confirm_policy"] == policy and not writes(revit) and not Ledger().recent()


# from bench/tests/test_bench.py::test_execute_reports_once_even_when_a_new_card_comes_back
def test_confirm_once_execution_scores_original_card(bench, model, revit):
    model.script("single", proposal(), text_turn("Card"), proposal(spec_for("query_levels")), text_turn("New card"))
    data, _, _ = bench([WALL], "--profile", "single", *EXECUTE)
    row, = data["runs"][0]["runs"][0]["tasks"]
    assert row["correct"] and row["actual_tool"] == "create_wall"
    assert len(writes(revit)) == len(Ledger().recent()) == row["feedback_turns"] == 1


def test_execute_preserves_desktop_selection(bench, model):
    model.script("single", proposal(spec_for("select_elements", element_ids="10,20")), text_turn("Select them"))
    data, _, _ = bench([CHAT], "--profile", "single", *EXECUTE)
    row, = data["runs"][0]["runs"][0]["tasks"]
    assert row["skipped"] == "UI-only packs require designer interaction" and not Ledger().recent()


def test_direct_keyboard_interrupt_preserves_earlier_tasks(bench, model):
    def interrupt(body):
        raise KeyboardInterrupt

    model.script("planner", text_turn("First finished"), interrupt)
    data, _, _ = bench([CHAT, WALL, PICK])
    assert data["incomplete"]
    first, interrupted = data["runs"][0]["runs"][0]["tasks"]
    assert first["correct"] and interrupted["error"] == "Task interrupted"


