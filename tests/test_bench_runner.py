"""Command-level bench tests with scripted completions and a private TCP fake."""
import asyncio
import hashlib
import json
import signal
import socket
from pathlib import Path

import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import captures, cli, plans, questions, tools
from revit_harness.bench.commands import task_file
from revit_harness.errors import ApiError
from revit_harness.local import LocalRevit
from revit_harness.trace import CallTrace, ObservedModels
from tests import parity_cases as cases
from tests.fake_model import USAGE_SHAPES, json_turn, text_turn, tool_turn
from tests.reviewer_model import model
from tests.test_command_line import BRIEF, draft, proposal, writes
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
    for word in ("Right/scored", "Turns", "Cache read", "Cache write", "Wall ms", "single -> roles",
                 "1/1 (0 need confirmation) -> 1/1 (0 need confirmation)"):
        assert word in out
    assert data["entry"] == "web"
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


@pytest.mark.parametrize("failure", ["model", "timeout"])
def test_task_errors_are_isolated(bench, model, monkeypatch, failure):
    if failure == "model":
        model.script("planner", {"finish": "length"})
        reason = "max_tokens"
    else:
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
    model.script("planner", text_turn("Recovered", usage=COUNTS))
    flags = ["--timeout", "0.25"] if failure == "timeout" else []
    data, _, _ = bench([WALL, CHAT], *flags)
    run, = data["runs"][0]["runs"]
    bad, good = run["tasks"]
    assert not bad["correct"] and reason in bad["error"] and good["correct"]
    assert good["session_id"] != bad["session_id"]
    assert bad["failed_calls"] == run["trace_usage"]["failed_calls"] == 1 and good["failed_calls"] == 0
    assert run["trace_usage"]["match"] and run["trace_usage"]["host"]["calls"] == 1
    assert run["totals"]["calls"] == (2 if failure == "model" else 1)


@pytest.mark.parametrize("issue", ["revit_busy", "turn_in_progress"])
def test_tool_error_returns_to_model_for_host_scoring(bench, model, monkeypatch, issue):
    async def unavailable(*args, **kwargs):
        raise ApiError(503, issue, "Try again")
    monkeypatch.setattr(LocalRevit, "snapshot_now", unavailable)
    model.script("planner", tool_turn(("get_project_snapshot", {})), text_turn("Could not read the model"))
    data, _, _ = bench([CHAT], "--keep-events")
    row, = data["runs"][0]["runs"][0]["tasks"]
    assert row["correct"] and row["error"] is None and row["usage"]["calls"] == 2
    assert any(e.get("status") == "error" and issue in e["error"] for e in row["events"])


@pytest.mark.parametrize("source", ["snapshot", "reconcile", "direct_read"])
def test_disconnect_saves_partial_run(bench, model, monkeypatch, source):
    async def unavailable(*args, **kwargs):
        raise ApiError(503, "revit_unreachable", "Disconnected")

    if source == "direct_read":
        async def refused(*args, **kwargs):
            return {"success": False, "error": "revit_unreachable"}
        monkeypatch.setattr(tools, "try_read", refused)
        attempt = proposal(spec_for("query_levels"))
    else:
        monkeypatch.setattr(LocalRevit, "snapshot_now", unavailable)
        attempt = proposal() if source == "reconcile" else tool_turn(("get_project_snapshot", {}))
    model.script("planner", text_turn("Hello", usage=COUNTS), attempt)
    result, out, _ = bench([CHAT, WALL, {**CHAT, "id": "later"}], "--profile", "roles", "lean", "--repeat", "2",
                           "--json", code=5)
    assert result["incomplete"] and json.loads(out.splitlines()[-1])["exit_code"] == 5
    profile, = result["runs"]
    trial, = profile["runs"]
    good, skipped = trial["tasks"]
    assert good["correct"] and skipped["id"] == "wall" and skipped["skipped"] == "revit_unreachable"
    assert skipped["correct"] is None and profile["summary"]["scored"]["median"] == 1
    assert trial["trace_usage"]["match"] and trial["totals"]["calls"] == 1 and len(model.requests) == 2


def test_text_answer_after_statement_without_card(bench, model):
    task = {**WALL, "kind": "ask", "answers": ["Use L1.", "Unused"]}
    model.script("planner", text_turn("I can place a wall."), proposal(), text_turn("Ready"))
    model.script("supervisor", json_turn(cases.DONE))
    data, _, _ = bench([task])
    row, = data["runs"][0]["runs"][0]["tasks"]
    assert row["correct"] and row["turns"] == 2 and row["feedback_turns"] == 1
    assert "Use L1." in str(model.requests[1]) and "Unused" not in str(model.requests)


def test_roles_analyst_form_reuses_routing(bench, model):
    model.script("analyst", json_turn(cases.ROUTING_TOOL))
    model.script("planner", tool_turn(("ask_designer", cases.FORM)), proposal(), text_turn("Ready"))
    model.script("supervisor", json_turn(cases.DONE))
    data, _, _ = bench([{**WALL, "kind": "ask", "answers": ["2"]}], "--profile", "roles_analyst")
    row, = data["runs"][0]["runs"][0]["tasks"]
    assert row["correct"] and row["turns"] == 2 and row["by_role"]["analyst"]["calls"] == 1
    assert "Base level?: L2" in str(model.requests_of("planner")[1])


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


@pytest.mark.parametrize("mode", ["confirm", "auto"])
def test_ctrl_c_during_proposal_prevents_write(bench, model, revit, mode):
    def interrupt(body):
        signal.raise_signal(signal.SIGINT)
        return proposal()
    model.script("planner", interrupt, text_turn("Ready"))
    data, _, _ = bench([WALL, CHAT], *EXECUTE, "--run", mode)
    row, = data["runs"][0]["runs"][0]["tasks"]
    assert data["incomplete"] and row["error"] == "interrupted before execution"
    assert row["execution"] is None and row["feedback_turns"] == 0
    assert not writes(revit) and not Ledger().recent()


def test_ctrl_c_after_first_auto_step_prevents_second_write(bench, model, revit):
    def interrupt_after_write(body):
        assert len(writes(revit)) == 1
        signal.raise_signal(signal.SIGINT)
        return proposal(step_id="again")
    steps = [cases.STEPS[0], {"id": "again", "tool": "create_wall", "title": "Another wall"}]
    model.script("planner", tool_turn(("set_plan", {"steps": steps})), proposal(step_id="wall"),
                 interrupt_after_write)
    model.script("supervisor", json_turn(cases.DONE))
    data, _, _ = bench([WALL, CHAT], *EXECUTE, "--run", "auto")
    row, = data["runs"][0]["runs"][0]["tasks"]
    assert data["incomplete"] and row["error"] == "interrupted before execution"
    assert row["execution"]["success"] and row["feedback_turns"] == len(writes(revit)) == len(Ledger().recent()) == 1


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


@pytest.mark.parametrize("ending", [b"\n", b"\r\n"], ids=["lf", "crlf"])
def test_task_hash_matches_host_lf_bytes(bench, model, ending):
    # SHA-256 of bench/tasks.yml at c35d5c8 with LF line endings.
    host_hash = "066538179120e82031c7b72875c603ca07cdce7efa4f286a6a0c1c491c181792"
    raw = task_file("default").read_bytes().replace(b"\r\n", b"\n")
    Path("copy.yml").write_bytes(raw.replace(b"\n", ending))
    data, _, _ = bench([CHAT], "--tasks", "copy.yml", "--only", "mentioned-level")
    assert data["tasks_sha256"] == host_hash


@pytest.mark.parametrize("name,file", [("default", "tasks.yml"), ("supervisor", "tasks-supervisor.yml")])
def test_list_bundled_tasks_without_model_or_revit(tmp_path, monkeypatch, capsys, name, file):
    from revit_harness.bench.tasks import load_tasks
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "build", lambda *a, **kw: pytest.fail("listing built a live harness"))
    assert cli.main(["bench", "run", "--tasks", name, "--list-tasks"]) == 0
    lines = capsys.readouterr().out.splitlines()
    tasks = load_tasks(task_file("default").with_name(file))
    assert [line.split()[:2] for line in lines] == [[t["id"], t["kind"]] for t in tasks]
    for line, task in zip(lines, tasks):
        assert ("SKIPPED mentions" in line) == bool(task.get("mentions"))
    assert not list(tmp_path.iterdir())


def test_list_custom_tasks_honors_skip_filters(bench):
    tasks = [{**CHAT, "requires": ["custom"]}, PICK]
    data, out, _ = bench(tasks, "--list-tasks", "--skip-requires", "custom", "--only", "chat")
    assert out.strip() == "chat  chat  SKIPPED requires custom (--skip-requires)" and not data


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
    model.script("planner", tool_turn(("set_plan", {"steps": steps})), proposal(step_id="wall"),
                 proposal(step_id="again"))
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


def test_scripted_answer_after_interpreted_feedback(bench, model):
    interpreted = draft(interpretations=[{"param": "height", "text": "Assumed height", "confirmed": False}])
    model.script("single", proposal(), text_turn("Ready"), proposal(interpreted), text_turn("Check height"),
                 proposal(), text_turn("Ready"), text_turn("Reported"))
    report, _, _ = bench([{**WALL, "answers": ["Use height 3000 mm"]}], "--profile", "single")
    row, = report["runs"][0]["runs"][0]["tasks"]
    assert row["correct"] and not row["needs_confirmation"]
    assert row["turns"] == 2 and row["feedback_turns"] == 2


@pytest.mark.parametrize("tool", ["query_levels", "capture_view_image"])
def test_direct_read_requests_equal_run(bench, model, revit, monkeypatch, tool):
    cases.fixed_sources(monkeypatch, plans, questions, tools, captures)
    if tool == "capture_view_image":
        original = revit.handler
        def handler(req):
            method = "export_view_image_in_revit"
            if req["method"] == "get_bridge_capabilities":
                return revit.ok(req["id"], {"protocol": "1", "methods": ["send_code_to_revit", method]})
            if req["method"] == method:
                return revit.ok(req["id"], {"png_base64": cases.PNG, "width": 1, "height": 1, "view_name": "Plan"})
            return original(req)
        revit.handler = handler
        first = tool_turn((tool, {}))
    else:
        first = proposal(spec_for(tool))
    message = "Read the current view" if tool == "capture_view_image" else "List the levels in the current model."
    script = [first, text_turn("Read complete")]
    model.script("planner", *script)
    data, _, _ = bench([{**CHAT, "kind": "query", "message": message}], "--entry", "terminal")
    assert data["entry"] == "terminal"
    row, = data["runs"][0]["runs"][0]["tasks"]
    assert row["error"] is row["skipped"] is row["actual_tool"] is None
    assert row["correct"]
    assert (row["requests"], row["feedback_turns"], row["usage"]["calls"]) == (1, 0, 2)
    evidence, = Ledger().recent()
    assert evidence["success"] and evidence["confirmed_by"] == "host:read-only" and not writes(revit)
    assert model.tool_results("propose_spec" if tool == "query_levels" else tool)[0]["success"]
    model.script("planner", *script)
    assert cli.main(["run", message]) == 0
    assert model.requests[:2] == model.requests[2:]


def test_auto_write_uses_direct_read_evidence(bench, model, revit):
    def with_read_evidence(body):
        read = json.loads(body["messages"][-1]["content"])
        spec = draft()
        level = next(p for p in spec["parameters"] if p["name"] == "level_name")
        level.update(source="tool", evidence=f"result:{read['evidence_id']}#0.Name")
        return proposal(spec)
    model.script("planner", proposal(spec_for("query_levels")), with_read_evidence, text_turn("Ready"))
    model.script("supervisor", json_turn(cases.DONE))
    data, _, _ = bench([WALL], *EXECUTE, "--run", "auto")
    row, = data["runs"][0]["runs"][0]["tasks"]
    assert row["correct"] and row["execution"]["success"] and len(writes(revit)) == 1
    assert {r["confirmed_by"] for r in Ledger().recent()} == {"host:read-only", "designer:bench"}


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
    model.script("single", proposal(), text_turn("Card"),
                 proposal(spec_for("create_level", name="Roof", elevation=6000)), text_turn("New card"))
    data, _, _ = bench([WALL], "--profile", "single", *EXECUTE)
    row, = data["runs"][0]["runs"][0]["tasks"]
    assert row["correct"] and row["actual_tool"] == "create_wall"
    assert len(writes(revit)) == len(Ledger().recent()) == row["feedback_turns"] == 1


def test_execute_preserves_desktop_selection(bench, model):
    model.script("single", proposal(spec_for("select_elements", element_ids="10,20")), text_turn("Select them"),
                 text_turn("Hello", usage=COUNTS))
    data, _, _ = bench([CHAT, {**CHAT, "id": "next"}], "--profile", "single", *EXECUTE)
    profile, = data["runs"]
    run, = profile["runs"]
    row, scored = run["tasks"]
    assert row["skipped"] == "UI-only packs require designer interaction" and not Ledger().recent()
    assert row["usage"]["calls"] == 2 and scored["usage"] == run["totals"]
    assert run["by_role"] == scored["by_role"] and run["trace_usage"]["match"]
    assert profile["summary"]["totals"]["calls"]["median"] == 1


@pytest.mark.parametrize("flags,error", [([], "Task interrupted"), (EXECUTE, "interrupted before execution")])
def test_direct_keyboard_interrupt_preserves_earlier_tasks(bench, model, flags, error):
    def interrupt(body):
        raise KeyboardInterrupt

    model.script("planner", text_turn("First finished"), interrupt)
    data, _, _ = bench([CHAT, WALL, PICK], *flags)
    assert data["incomplete"]
    first, interrupted = data["runs"][0]["runs"][0]["tasks"]
    assert first["correct"] and interrupted["error"] == error and not Ledger().recent()


@pytest.mark.parametrize("first,last,expected", [
    ("Checking.", "LEVEL   one and Level\nTwo.", True),
    ("Level one", "Level two", False),
])
def test_expect_text_uses_only_final_reply(bench, model, first, last, expected):
    task = {"id": "levels", "kind": "query", "message": "Which levels?", "answers": ["Continue."],
            "expect_text": ["level one", "Level Two"]}
    model.script("planner", text_turn(first), text_turn(last))
    data, _, _ = bench([task])
    row, = data["runs"][0]["runs"][0]["tasks"]
    assert row["correct"] is expected and row["tool_calls"] == 0


def test_expect_text_rejects_even_unready_write_card(bench, model):
    spec = draft()
    spec["parameters"][0].update(value="missing-level")
    model.script("planner", proposal(spec), text_turn("Level one"))
    task = {"id": "levels", "kind": "query", "message": "Which levels?", "expect_text": ["Level one"]}
    data, _, _ = bench([task], "--keep-events")
    row, = data["runs"][0]["runs"][0]["tasks"]
    assert row["text"] == "Level one" and any(e["type"] == "spec" for e in row["events"])
    assert row["correct"] is False
