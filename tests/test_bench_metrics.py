"""The judging and comparison contracts of revit-bridge-web c35d5c8."""
import json
from pathlib import Path

import pytest

from revit_harness import bench
from revit_harness.bench.metrics import (
    accepted, compare_exit_code, compare_runs, equal_value, evaluate, merge_tools, role_usage, run_totals,
    stat, sum_usage, summarize,
)
from revit_harness.bench.runner import FEEDBACK_FOLLOWS
from revit_harness.bench.tasks import load_tasks
from revit_harness.cli import main


# from bench/tests/test_bench.py::usage
def usage(role="planner", **changes):
    return {"role": role, "model": "fixture-model", "round": 1, "input": 100,
            "output": 20, "cache_read": 40, "cache_write": 0, "ms": 10, **changes}


# from bench/tests/test_bench.py::spec
def spec(tool="create_wall", **changes):
    return {"spec": {"action": {"kind": "run_tool", "tool": tool},
                     "parameters": [{"name": "height", "value": 3000.0}]},
            "errors": [], "reconcile": {"ready": True}, **changes}


# from bench/tests/test_bench.py::task
def task(task_id="wall", **changes):
    return {"id": task_id, "kind": "tool", "message": "Make a wall",
            "expect": {"tool": "create_wall", "params": {"height": 3000}, "max_turns": 3}, **changes}


# from bench/tests/test_bench.py::test_spec_acceptance_is_strict
@pytest.mark.parametrize("changes", [
    {"errors": ["bad"]}, {"errors": None}, {"reconcile": {"ready": False}},
    {"reconcile": {"ready": 1}}, {"reconcile": None}, {"spec": None},
])
def test_spec_acceptance_is_strict(changes):
    assert accepted({"type": "spec", **spec()})
    assert not accepted({"type": "spec", **spec(**changes)})


# from bench/tests/test_bench.py::test_params_compare_numerically_without_boolean_or_string_coercion
def test_params_compare_numerically_without_boolean_or_string_coercion():
    assert equal_value(3000, 3000.0)
    assert equal_value({"x": [1, 2]}, {"x": [1.0, 2]})
    assert not equal_value(True, 1)
    assert not equal_value("3000", 3000)
    assert not equal_value({"x": 1}, {"x": 1, "y": 2})


# from bench/tests/test_bench.py::test_usage_null_propagates_per_field_and_no_events_is_unknown
def test_usage_null_propagates_per_field_and_no_events_is_unknown():
    result = sum_usage([usage(), usage(input=None, cache_read=None)])
    assert result == {"calls": 2, "input": None, "output": 40, "cache_read": None,
                      "cache_write": 0, "ms": 20}
    assert sum_usage([])["input"] is None and sum_usage([])["calls"] is None
    assert sum_usage([usage(input=0)])["input"] == 0


# from bench/tests/test_bench.py::test_example_tasks_need_nothing_unreleased_and_pick_their_mentions
def test_example_tasks_need_nothing_unreleased_and_pick_their_mentions():
    tasks = load_tasks(Path(bench.__file__).with_name("tasks.yml"))
    assert len(tasks) == 15
    # create_level, create_grid and move_elements ship with revit-bridge 0.9.1: no task is marked.
    assert [item["id"] for item in tasks if item.get("requires")] == []
    assert {item["id"] for item in tasks if item.get("placeholder_ids")} == set()
    mentions = {item["id"]: item["mentions"] for item in tasks if item.get("mentions")}
    assert mentions == {"mentioned-level": [{"kind": "level", "pick": {"name": "F2"}}],
                        "mentioned-link": [{"kind": "link", "pick": {"first": True}}],
                        "wall-by-type": [{"kind": "type", "pick": {"first": True, "category": "OST_Walls"}},
                                        {"kind": "level", "pick": {"first": True}}],
                        "wall-from-selection": [{"kind": "element", "pick": {"first": True, "category": "OST_Walls"}}],
                        "window-along-wall": [{"kind": "element", "pick": {"first": True, "category": "OST_Walls"}},
                                              {"kind": "type", "pick": {"first": True, "category": "OST_Windows"}}]}


# from bench/tests/test_bench.py::test_task_file_validation
def test_task_file_validation(tmp_path):
    path = tmp_path / "tasks.yml"
    for data in ([], [task(), task()], [task(kind="invalid")], [task(expect={"max_turns": 0})],
                 [task(answers="answer")], [task(mentions=[{"kind": "level", "id": True}])],
                 [task(mentions={"kind": "level", "id": 1})], [task(mentions=[{"kind": "view", "id": 1}])],
                 [task(mentions=[{"kind": "level", "id": 1}] * 21)],
                 [task(mentions=[{"kind": "level", "pick": {}}])],
                 [task(mentions=[{"kind": "level", "pick": {"name": "F2", "first": True}}])],
                 [task(mentions=[{"kind": "level", "pick": {"name": " "}}])],
                 [task(mentions=[{"kind": "level", "pick": {"first": False}}])],
                 [task(mentions=[{"kind": "level", "pick": {"name": "F2", "level": 1}}])],
                 [task(mentions=[{"kind": "level", "id": 1, "pick": {"name": "F2"}}])],
                 [task(mentions=[{"kind": "level", "pick": {"name": "F2", "category": "OST_Walls"}}])],
                 [task(mentions=[{"kind": "type", "pick": {"name": "Generic - 200mm"}}])],
                 [task(mentions=[{"kind": "type", "pick": {"name": "Generic", "category": "Walls"}}])],
                 [task(expect={"tool": "wall", "pick_params": {"wall_id": 0}})],
                 [task(requires="basic-tools")], [task(requires=["Basic Tools"])],
                 [task(placeholder_ids="yes")], [task(execution="failed")], [task(execution={"error": "x"})],
                 [task(execution={"success": "no"})]):
        path.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(ValueError):
            load_tasks(path)


@pytest.mark.parametrize("value,reply,correct", [
    ("3", "There are 13 walls", False), ("3", "There are 3 walls", True), ("3", "共有3面墙", True),
    ("3", "3A", False), ("3", "A3", False), ("3", "30", False), ("3", "13 or 3?", True),
    ("3", "\u00e93", False),
    ("3", "The height is 3.5 m.", False), ("3", "Elevation 1.3 m.", False),
    ("3", "Length 3,000 mm.", False), ("level 3", "Level 3.5 is the roof.", False),
    ("3000", "3000.5 mm", False), ("3", "There are 3.", True), ("3", "Counts: 3 and 5.", True),
    ("1", "1,2,3", True), ("2", "1,2,3", True), ("3", "1,2,3", True),
    ("一层", "十一层", False), ("一层", "在一层", True),
    ("地下十", "地下十一", False), ("地下十", "地下十层", True),
    ("一", "零一", False), ("一", "一零", False), ("一", "亿一", False), ("一", "一亿", False),
    ("3", ".3", False), ("3", "Value: \uff0e3", False), ("3", "3\uff0e5", False),
    ("3", "3\uff0c000", False), ("3", "1\uff0c3", True), ("3", "3\uff0e", True),
    *(("1", "1" + unit, False) for unit in "十百千万亿"),
    ("1万", "共有1万元", True), ("1", "1元", True),
])
def test_expect_text_token_boundaries(value, reply, correct):
    query = {"kind": "query", "expect_text": [value]}
    assert evaluate(query, [], [], reply, 1)["correct"] is correct


@pytest.mark.parametrize("comma", [",", "\uff0c"], ids=["ascii", "full-width"])
@pytest.mark.parametrize("value,reply,correct", [
    ("3", "3,4 and 5", True), ("3", "3,4\u548c5", True),
    ("3", "3,40", True), ("3", "3,4000", True),
    ("3", "3, 400", True), ("3", "3,next", True), ("400", "Counts,400", True),
    ("3", "3,000", False), ("000", "3,000", False),
    ("234", "1,234,567", False), ("1,234", "1,234,567", False),
])
def test_expect_text_comma_boundaries(comma, value, reply, correct):
    query = {"kind": "query", "expect_text": [value.replace(",", comma)]}
    assert evaluate(query, [], [], reply.replace(",", comma), 1)["correct"] is correct


@pytest.mark.parametrize("message,value", [
    ("Is this LEVEL   ONE?", "level\none"),
    ("Which level is named Level 3?", "level 3."),
    ("Which level is named Level 3?", "  ( level 3! ) "),
])
def test_load_rejects_expect_text_in_message(message, value):
    query = {"id": "echo-level", "kind": "query", "message": message, "expect_text": ["Level Two", value]}
    with pytest.raises(ValueError, match="echo-level: expect_text"):
        load_tasks(json.dumps([query]).encode())


# from bench/tests/test_bench.py::test_stat_median_min_max_and_unknown
def test_stat_median_min_max_and_unknown():
    assert stat([3, 1, 2]) == {"median": 2, "min": 1, "max": 3}
    assert stat([100, 102]) == {"median": 101, "min": 100, "max": 102}
    assert stat([100, 101]) == {"median": 100.5, "min": 100, "max": 101}
    assert stat([100, None, 300]) == {"median": None, "min": None, "max": None}
    assert stat([]) == {"median": None, "min": None, "max": None}
    assert stat([0, 0]) == {"median": 0, "min": 0, "max": 0}


# from bench/tests/test_bench.py::test_role_zero_fill_only_when_the_host_reported_usage
def test_role_zero_fill_only_when_the_host_reported_usage():
    from revit_harness.bench.metrics import role_values
    done = {"error": None, "usage": {"calls": 1}, "by_role": {"planner": {}}}
    assert role_values(done, "supervisor")["input"] == 0
    assert role_values({**done, "usage": {"calls": None}}, "supervisor") is None
    assert role_values({**done, "error": "x"}, "supervisor") is None


# from bench/tests/test_bench.py::test_the_cross_check_compares_roles_when_the_host_gives_by_role
def test_the_cross_check_compares_roles_when_the_host_gives_by_role():
    from revit_harness.bench.runner import cross_check
    run = {"label": "r-1",
           "totals": {"calls": 3, "input": 300, "output": 60, "cache_read": None, "cache_write": 0, "ms": 30},
           "by_role": {"planner": {"calls": 2, "input": 200, "output": 40, "cache_read": None, "cache_write": 0,
                                   "ms": 20, "tool_calls": 1},
                       "supervisor": {"calls": 1, "input": 100, "output": 20, "cache_read": 0, "cache_write": 0,
                                      "ms": 10, "tool_calls": 0}}}
    part = {"role": "planner", "model": "big", "calls": 1, "input": 100, "output": 20, "cache_read": None,
            "cache_write": 0, "ms": 10}
    row = {"run_label": "r-1", "calls": 3, "input": 300, "output": 60, "cache_read": None, "cache_write": 0,
           "ms": 30, "by_role": [part, {**part, "model": "other", "cache_read": 5},
                                 {**part, "role": "supervisor", "cache_read": 0}]}
    check = cross_check(run, {"r-1": row}, None)
    # two models of the planner add up; one unknown cache count makes the planner's unknown
    assert check["match"], check["mismatches"]
    assert check["host_by_role"]["planner"] == {"calls": 2, "input": 200, "output": 40, "cache_read": None,
                                                "cache_write": 0, "ms": 20}
    row["by_role"][2] = {**part, "role": "supervisor", "cache_read": None}
    row["by_role"].append({**part, "role": "analyst"})
    check = cross_check(run, {"r-1": row}, None)
    assert check["mismatches"] == ["supervisor.cache_read", "analyst (only on the host)"]
    assert cross_check(run, {"r-1": {k: v for k, v in row.items() if k != "by_role"}}, None)["host_by_role"] is None


# from bench/tests/test_bench.py::summary_task
def summary_task(task_id="a", correct=1, runs=1, tokens=100, skipped=None, failed=0, **fields):
    metrics = {field: {"median": value, "min": value, "max": value}
               for field, value in {"calls": 1, "input": tokens, "output": 10, "cache_read": None,
                                    "cache_write": 0, **fields}.items()}
    return {"id": task_id, "kind": "tool", "requires": [], "skipped": skipped, "runs": 0 if skipped else runs,
            "correct": correct, "failed": failed, "errors": [], "metrics": metrics, "by_role": {}}


# from bench/tests/test_bench.py::results
def results(*tasks):
    return {"version": 2, "summary": {"tasks": list(tasks)}}


# from bench/tests/test_bench.py::test_compare_rules
@pytest.mark.parametrize("old,new,status", [
    (summary_task(), summary_task(correct=0), "regression"),
    (summary_task(), summary_task(tokens=105), "ok"),
    (summary_task(), summary_task(tokens=106), "regression"),
    (summary_task(tokens=0), summary_task(tokens=1), "regression"),
    # unknown on one side or both: cannot say it did not get worse
    (summary_task(tokens=100), summary_task(tokens=None), "uncomparable"),
    (summary_task(tokens=None), summary_task(tokens=200), "uncomparable"),
    (summary_task(tokens=None), summary_task(tokens=None), "uncomparable"),
    # wrong both times: more tokens are not a regression, unknown is not looked at
    (summary_task(correct=0), summary_task(correct=0, tokens=200), "ok"),
    (summary_task(correct=0), summary_task(correct=0, tokens=None), "ok"),
    # repeats: the share of correct repeats
    (summary_task(correct=3, runs=3), summary_task(correct=2, runs=3), "regression"),
    (summary_task(correct=2, runs=3), summary_task(correct=3, runs=3, tokens=500), "ok"),
    (summary_task(), summary_task(skipped="requires basic-tools"), "uncomparable"),
    (summary_task(skipped="requires basic-tools"), summary_task(), "new"),
    (summary_task(skipped="x"), summary_task(skipped="x"), "skipped"),
])
def test_compare_rules(old, new, status):
    rows = compare_runs(results(old), results(new))
    assert rows[0]["status"] == status
    assert rows[0]["tokens"]["cache_read"]["delta"] is None


# from bench/tests/test_bench.py::test_compare_deltas_are_unknown_when_either_side_is
def test_compare_deltas_are_unknown_when_either_side_is():
    rows = compare_runs(results(summary_task(tokens=100)), results(summary_task(tokens=None)))
    assert rows[0]["tokens"]["input"] == {"before": 100, "after": None, "delta": None}
    assert rows[0]["reasons"] == ["input tokens unknown (after)"]
    rows = compare_runs(results(summary_task(tokens=100)), results(summary_task(tokens=90)))
    assert rows[0]["tokens"]["input"] == {"before": 100, "after": 90, "delta": -10}


# from bench/tests/test_bench.py::test_compare_missing_and_new_tasks
def test_compare_missing_and_new_tasks():
    rows = compare_runs(results(summary_task()), results(summary_task("new")))
    assert rows[0]["status"] == "regression" and rows[0]["reasons"] == ["task missing"]
    assert rows[1]["status"] == "new"


# from bench/tests/test_bench.py::test_compare_cli_exit_codes_and_table
@pytest.mark.parametrize("old,new,code", [
    (summary_task(), summary_task(), 0),
    (summary_task(), summary_task(correct=0), 1),
    (summary_task(tokens=100), summary_task(tokens=None), 3),
])
def test_compare_cli_exit_codes_and_table(tmp_path, capsys, old, new, code):
    paths = [tmp_path / "a.json", tmp_path / "b.json"]
    for path, value in zip(paths, (results(old), results(new))):
        path.write_text(json.dumps(value), encoding="utf-8")
    assert main(["bench", "compare", *map(str, paths)]) == code
    out = capsys.readouterr().out
    assert "Cache read" in out
    if code == 3:
        assert "uncomparable: input tokens unknown (after)" in out and "100 -> ?" in out


def test_compare_shows_confirmation_count_on_each_side(tmp_path, capsys):
    paths = [tmp_path / "before.json", tmp_path / "after.json"]
    for path, count in zip(paths, (2, 1)):
        task = {**summary_task(correct=8, runs=9), "needs_confirmation": count}
        path.write_text(json.dumps(results(task)), encoding="utf-8")
    assert main(["bench", "compare", *map(str, paths)]) == 0
    assert "8/9 (2 need confirmation) -> 8/9 (1 need confirmation)" in capsys.readouterr().out


# from bench/tests/test_bench.py::test_compare_flags_runs_that_fed_results_back_differently
def test_compare_flags_runs_that_fed_results_back_differently(tmp_path, capsys):
    old, new = results(summary_task()), {**results(summary_task()), "feedback_policy": FEEDBACK_FOLLOWS}
    paths = [tmp_path / "a.json", tmp_path / "b.json"]
    for path, value in zip(paths, (old, new)):
        path.write_text(json.dumps(value), encoding="utf-8")
    assert main(["bench", "compare", *map(str, paths)]) == 3
    out = capsys.readouterr().out
    assert "NOTE: the runs fed execution results back differently: before one report per task" in out
    # The same policy: nothing to note.
    paths[0].write_text(json.dumps(new), encoding="utf-8")
    assert main(["bench", "compare", *map(str, paths)]) == 0
    assert "NOTE" not in capsys.readouterr().out


# from bench/tests/test_bench.py::test_compare_exit_code_prefers_regression_over_uncomparable
def test_compare_exit_code_prefers_regression_over_uncomparable():
    rows = compare_runs(results(summary_task("a"), summary_task("b", tokens=100)),
                        results(summary_task("a", correct=0), summary_task("b", tokens=None)))
    assert [row["status"] for row in rows] == ["regression", "uncomparable"]
    assert compare_exit_code(rows) == 1


# from bench/tests/test_bench.py::test_compare_finds_labels_in_out
def test_compare_finds_labels_in_out(tmp_path, capsys):
    (tmp_path / "one.json").write_text(json.dumps(results(summary_task())), encoding="utf-8")
    (tmp_path / "two.json").write_text(json.dumps(results(summary_task())), encoding="utf-8")
    assert main(["bench", "compare", "one", "two", "--out", str(tmp_path)]) == 0
    (tmp_path / "old.json").write_text(json.dumps({"version": 1, "tasks": []}), encoding="utf-8")
    assert main(["bench", "compare", str(tmp_path / "old.json"), "two", "--out", str(tmp_path)]) == 2
    assert "version 2" in capsys.readouterr().err


# from bench/tests/test_bench.py::test_compare_notes_catalogue_changes
def test_compare_notes_catalogue_changes(tmp_path, capsys):
    paths = []
    for version, count in (("0.9.1", 22), ("0.10.0", 40)):
        result = results(summary_task())
        result["host"] = {"revit_bridge_version": version, "tool_count": count}
        path = tmp_path / f"{version}.json"
        path.write_text(json.dumps(result), encoding="utf-8")
        paths.append(path)
    assert main(["bench", "compare", *map(str, paths)]) == 0
    out = capsys.readouterr().out
    assert "NOTE: revit_bridge version differs: before 0.9.1, after 0.10.0." in out
    assert "NOTE: tool count differs: before 22, after 40." in out


# from bench/tests/test_bench.py::test_query_needs_successful_read_tool_and_no_accepted_spec
# from bench/tests/test_bench.py::test_a_query_answered_with_a_read_only_pack_counts
# from bench/tests/test_bench.py::test_missing_expected_parameter_fails_even_when_expected_null
# from bench/tests/test_bench.py::test_clarification_rejected_spec_does_not_send_execution
# kind, proposed tool, successful read, reply, designer turns, expected params, verdict
CASES = [
    ("chat", None, None, "Hello", 1, {}, True),
    ("none", None, None, "   ", 1, {}, False),
    ("query", None, "query", "Two levels", 1, {}, True),
    ("query", None, "get_project_snapshot", "Two levels", 1, {}, True),
    ("query", None, None, "Two levels", 1, {}, False),
    *(("query", name, None, "", 1, {}, True) for name in (
        "query_levels", "query_model_stats", "count_by_level", "list_types", "elements_in_link",
        "list_elements", "get_element_geometry", "get_element_parameters")),
    ("query", "create_level", None, "Ready", 1, {}, False),
    ("tool", "create_wall", None, "", 1, {"height": 3000}, True),
    ("tool", "create_wall", None, "", 1, {"height": "3000"}, False),
    ("tool", "create_wall", None, "", 1, {"unknown": None}, False),
    ("ask", "create_wall", None, "", 1, {}, False),
    ("ask", "create_wall", None, "", 2, {}, True),
]


def synthetic_case(case):
    kind, name, read, text, turns, params, expected = case
    expect = {"params": params}
    if kind in ("ask", "tool"):
        expect["tool"] = "create_wall"
    task_row = task(kind=kind, expect=expect)
    specs = [{"type": "spec", **spec(name)}] if name else []
    tools = [{"type": "tool", "name": read, "status": "ok", "id": "1", "request": 1}] if read else []
    return task_row, specs, tools, text, turns


@pytest.mark.parametrize("case", CASES)
def test_host_judging_table(case):
    assert evaluate(*synthetic_case(case))["correct"] is case[-1]


@pytest.mark.parametrize("function", ["propose_spec", "run"])
@pytest.mark.parametrize("success", [True, False, 1, "true"])
def test_query_credits_direct_read_receipt(function, success):
    tool = {"name": function, "status": "ok", "read": {"name": "query_levels", "result": {"success": success}}}
    verdict = evaluate({"kind": "query"}, [], [tool], "Two levels.", 1)
    assert verdict["correct"] is (success is True)


def test_only_interpretations_count_as_a_proposed_card():
    errors = [{"code": "unconfirmed_interpretation", "param": "height"}]
    event = {"type": "spec", **spec(errors=errors, reconcile={"ready": False})}
    assert accepted(event)
    assert not accepted({**event, "errors": [*errors, {"code": "missing_parameter"}]})
    assert not accepted({**event, "reconcile": {"ready": False, "conflicts": ["wrong level"]}})


# from bench/tests/test_bench.py::test_tool_ids_are_scoped_per_request_and_errors_remain_visible
def test_merge_tool_states():
    row = {"id": "same", "name": "query", "role": "planner", "request": 1}
    events = [{**row, "status": "running"}, {**row, "status": "error"}, {**row, "request": 2, "status": "ok"}]
    assert merge_tools(events) == events[1:]


def synthetic_run(inputs, *, failed=False):
    tasks = []
    for name, values in zip(("wall", "none"), inputs):
        rows = [{"type": "usage", **usage(role, input=value)} for role, value in values]
        tasks.append({"id": name, "kind": "tool" if name == "wall" else "none",
                      "correct": not failed, "error": "model failed" if failed else None,
                      "usage": sum_usage(rows), "by_role": role_usage(rows, []),
                      "events": rows, "tools": [], "tool_calls": 0, "elapsed_ms": 50})
    totals, by_role = run_totals(tasks)
    return {"tasks": tasks, "totals": totals, "by_role": by_role}


# from bench/tests/test_bench.py::test_repeats_use_numbered_labels_and_summarize_with_unknowns
# from bench/tests/test_bench.py::test_a_failed_repeat_makes_the_task_numbers_unknown
@pytest.mark.parametrize("failed,expected", [
    (False, {"median": 60, "min": 50, "max": 70}),
    (True, {"median": None, "min": None, "max": None}),
])
def test_host_repeat_table(failed, expected):
    runs = [synthetic_run([[("planner", a), ("supervisor", b)], [("planner", c)]], failed=failed and i == 1)
            for i, (a, b, c) in enumerate([(100, 10, 50), (None, 30, 70), (300, 20, 60)])]
    for run in runs[:2]:
        run["tasks"][0]["needs_confirmation"] = True
    summary = summarize(runs)
    wall, none = summary["tasks"]
    assert wall["runs"] == 3 and wall["correct"] == 3 - int(failed)
    assert wall["needs_confirmation"] == 2 - int(failed)
    assert wall["metrics"]["input"] == {"median": None, "min": None, "max": None}
    assert none["metrics"]["input"] == expected
    assert none["failed"] == int(failed)
    assert summary["by_role"]["supervisor"]["input"] == {"median": 20, "min": 10, "max": 30}
    assert summary["totals"]["calls"] == {"median": 3, "min": 3, "max": 3}


# from bench/tests/test_bench.py::test_compare_notes_a_different_confirm_policy
# from bench/tests/test_bench.py::test_compare_notes_the_modes_the_host_ran
@pytest.mark.parametrize("field,left,right,code,notice", [
    ("confirm_policy", "once", "never", 3, "confirmed ready proposals differently"),
    ("run", "confirm", "auto", 3, "execution policy differs"),
    ("chat", {"modes_seen": ["roles"]}, {"modes_seen": ["single"]}, 0, "ran different chat modes"),
])
def test_compare_policy_notes(tmp_path, capsys, field, left, right, code, notice):
    paths = [tmp_path / "a.json", tmp_path / "b.json"]
    for path, value in zip(paths, (left, right)):
        path.write_text(json.dumps({**results(summary_task()), field: value}), encoding="utf-8")
    assert main(["bench", "compare", *map(str, paths)]) == code
    assert notice in capsys.readouterr().out


@pytest.mark.parametrize("before,after,notice", [
    ({}, {"entry": "mcp"}, "entry"),
    ({"tasks_sha256": "aaa"}, {"tasks_sha256": "bbb"}, "task-file hash"),
    ({"package_version": "0.1.0"}, {"package_version": "0.2.0"}, "package version"),
    ({"version": 2}, {"version": 3}, "result-file version"),
    ({"mode": "synthetic"}, {"mode": "execute"}, "execution mode"),
    ({"incomplete": True}, {}, "incomplete"),
    ({}, {"incomplete": True}, "incomplete"),
    ({"incomplete": True}, {"incomplete": True}, "incomplete"),
])
@pytest.mark.parametrize("regression", [False, True])
def test_compare_file_metadata(tmp_path, capsys, before, after, notice, regression):
    paths = [tmp_path / "before.json", tmp_path / "after.json"]
    for path, metadata, correct in zip(paths, (before, after), (1, int(not regression))):
        profile = {"summary": {"tasks": [summary_task(correct=correct)]}}
        result = (profile if metadata.get("version") == 2 else {"runs": [profile]})
        path.write_text(json.dumps({"version": 3, **result, **metadata}), encoding="utf-8")
    assert main(["bench", "compare", *map(str, paths)]) == (1 if regression else 3)
    assert f"NOTE: {notice}" in capsys.readouterr().out


def test_compare_incomplete_before_first_profile(tmp_path, capsys):
    path = tmp_path / "partial.json"
    path.write_text(json.dumps({"version": 3, "incomplete": True, "runs": []}), encoding="utf-8")
    assert main(["bench", "compare", str(path), str(path)]) == 3
    assert "NOTE: incomplete" in capsys.readouterr().out


# from bench/tests/test_bench.py::test_selected_wall_on_a_later_page_is_scored_against_its_id_and_evidence
@pytest.mark.parametrize("value,evidence,correct", [
    ("820", "mention:element#820", True), ("820", "mention:element#821", False), ("821", "mention:element#820", False),
])
def test_selected_wall_judging(value, evidence, correct):
    task = next(t for t in load_tasks(Path(bench.__file__).with_name("tasks.yml")) if t["id"] == "wall-from-selection")
    refs = [{"kind": "element", "id": 820}]
    bindings = [{"name": k, "value": v} for k, v in task["expect"]["params"].items()]
    bindings.append({"name": "reference_id", "value": value, "evidence": evidence})
    proposal = {"spec": {"action": {"kind": "run_tool", "tool": task["expect"]["tool"]}, "parameters": bindings}}
    assert evaluate(task, [proposal], [], "card", 1, mentions=refs)["correct"] is correct


# from bench/tests/test_host_run.py::test_the_supervisor_tasks_file_is_valid
def test_supervisor_tasks_file():
    tasks = load_tasks(Path(bench.__file__).with_name("tasks-supervisor.yml"))
    assert [t["id"] for t in tasks] == ["wall-validator-failed", "wall-refused"]
    assert tasks[0]["execution"]["validation"]["passed"] is False and tasks[1]["execution"]["refused"] is True


# from bench/tests/test_harness_modes.py::test_recorded_review_counts_in_usage_and_compare
def test_review_counts_in_usage_and_compare():
    profiles = []
    for review in ([], [("reviewer", 70)]):
        run = synthetic_run([[("planner", 100), *review, ("supervisor", 100)]])
        profiles.append({"summary": summarize([run])})
    assert profiles[1]["summary"]["by_role"]["reviewer"]["input"]["median"] == 70
    diff, = compare_runs(*profiles)
    assert diff["tokens"]["calls"]["delta"] == 1 and diff["tokens"]["input"]["delta"] == 70
