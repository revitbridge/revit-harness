"""Scoring and comparisons for lean measurements."""
import json

import pytest

from revit_harness.bench.metrics import compare_exit_code, compare_runs, equal_value, evaluate
from revit_harness.bench.tasks import load_tasks
from revit_harness.cli import main


def spec(tool="create_wall", **changes):
    return {"spec": {"action": {"kind": "run_tool", "tool": tool},
                     "parameters": [{"name": "height", "value": 3000.0}]},
            "errors": [], "reconcile": {"ready": True}, **changes}


def task(task_id="wall", **changes):
    return {"id": task_id, "kind": "tool", "message": "Make a wall",
            "expect": {"tool": "create_wall", "params": {"height": 3000}, "max_turns": 3}, **changes}


def test_params_compare_numerically_without_boolean_or_string_coercion():
    assert equal_value(3000, 3000.0)
    assert equal_value({"x": [1, 2]}, {"x": [1.0, 2]})
    assert not equal_value(True, 1)
    assert not equal_value("3000", 3000)
    assert not equal_value({"x": 1}, {"x": 1, "y": 2})


def test_task_file_validation(tmp_path):
    path = tmp_path / "tasks.yml"
    for data in ([], [task(), task()], [task(kind="invalid")], [task(expect={"max_turns": 0})],
                 [task(answers="answer")], [task(unknown=True)],
                 [task(requires="basic-tools")], [task(requires=["Basic Tools"])],
                 [task(placeholder_ids="yes")], [task(execution="failed")], [task(execution={"error": "x"})],
                 [task(execution={"success": "no"})]):
        path.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(ValueError):
            load_tasks(path)


def test_expect_text_token_boundaries():
    query = {"kind": "query", "expect_text": ["3"]}
    assert not evaluate(query, [], [], "Elevation 1.3 m.", 1)["correct"]


def summary_task(task_id="a", correct=1, runs=1, tokens=100, skipped=None, failed=0, **fields):
    metrics = {field: {"median": value, "min": value, "max": value}
               for field, value in {"calls": 1, "input": tokens, "output": 10, "cache_read": None,
                                    "cache_write": 0, **fields}.items()}
    return {"id": task_id, "kind": "tool", "requires": [], "skipped": skipped, "runs": 0 if skipped else runs,
            "correct": correct, "failed": failed, "errors": [], "metrics": metrics, "by_role": {}}


def results(*tasks):
    return {"summary": {"tasks": list(tasks)}}


def test_compare_missing_and_new_tasks():
    rows = compare_runs(results(summary_task()), results(summary_task("new")))
    assert rows[0]["status"] == "regression" and rows[0]["reasons"] == ["task missing"]
    assert rows[1]["status"] == "new"


def test_compare_exit_code_prefers_regression_over_uncomparable():
    rows = compare_runs(results(summary_task("a"), summary_task("b", tokens=100)),
                        results(summary_task("a", correct=0), summary_task("b", tokens=None)))
    assert [row["status"] for row in rows] == ["regression", "uncomparable"]
    assert compare_exit_code(rows) == 1


def test_task_scoring():
    query = task(kind="query", expect={"params": {}})
    proposed = {"type": "spec", **spec("query_levels")}
    assert evaluate(query, [proposed], [], "", 1)["correct"]


def test_compare_incomplete_before_first_profile(tmp_path, capsys):
    path = tmp_path / "partial.json"
    path.write_text(json.dumps({"version": 3, "incomplete": True, "runs": []}), encoding="utf-8")
    assert main(["bench", "compare", str(path), str(path)]) == 3
    assert "NOTE: incomplete" in capsys.readouterr().out
