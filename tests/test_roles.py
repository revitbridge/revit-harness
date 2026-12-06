import json

import pytest

from revit_harness import handoffs as roles
from revit_harness.catalogue import TOOL_DEFINITIONS
from revit_harness.entry import Entry


FAILED = {"success": False, "tool": "create_wall", "error": "Level 'L9' not found", "evidence_id": "ev_1",
          "warnings": []}


VALIDATION_FAILED = {
    "success": False, "tool": "create_wall", "error": "validation_failed", "evidence_id": "ev_2",
    "result": {"Status": "Success", "ElementId": 4242},
    "validation": {"validator": "element_count", "passed": False,
                   "checks": [{"name": "count", "passed": False, "detail": "walls 1 -> 1, expected 2"},
                              {"name": "level", "passed": True, "detail": "on L1"}],
                   "before": {"walls": 1}, "after": {"walls": 1}},
    "warnings": []}


OK = {"success": True, "tool": "create_wall", "error": None, "evidence_id": "ev_3",
      "result": {"Status": "Success", "ElementId": 4242},
      "validation": {"validator": "element_count", "passed": True,
                     "checks": [{"name": "count", "passed": True, "detail": "walls 1 -> 2"}],
                     "before": {"walls": 1}, "after": {"walls": 2}}, "warnings": []}


def test_workbench_instruction_requires_the_exact_link():
    web = Entry.web()
    assert f"with exactly this Markdown link: {web.workbench_link}" in web.host_lines("planner")[0]


@pytest.mark.parametrize("verdict, execution, phrase", [
    ("done", {"success": True, "validation": {"passed": False, "checks": [{"name": "rows", "passed": False}]}},
     "rows (未通过)"),
    ("done", {"refused": True}, "Revit 工具拒绝了输入"),
    ("done", {"success": False, "evidence_id": "e"}, "Revit 未报告执行成功"),
    ("retry", {"success": True}, "Revit 已报告成功"),
    ("retry", {"success": False, "evidence_id": "e"}, "仍未成功"),
])
def test_chinese_supervisor_reports(verdict, execution, phrase):
    outcome = roles.enforce(roles.Verdict(verdict, "报告", fix="建议"), execution, roles.MAX_RETRIES, chinese=True)
    assert outcome.verdict == "ask" and phrase in outcome.report and "？" in outcome.question


def test_chinese_unreadable_supervisor_report():
    output = roles.fallback_verdict({"success": False, "error": "bad", "refused": True, "evidence_id": "ev-7",
                                     "validation": {"validator": "rows", "passed": False}}, chinese=True)
    for part in ("未能读取监督员回复", "执行成功：false", "错误：bad", "工具已拒绝执行", "校验器 rows：未通过", "证据：ev-7"):
        assert part in output.report
    assert output.question == "接下来要怎么做？"


def test_a_failure_that_ran_may_be_sent_back():
    """The other failures - Revit threw, the validator found the model unchanged - stay retry."""
    for execution in (FAILED, VALIDATION_FAILED):
        assert roles.refusal_kind(execution) is None
        assert roles.enforce(roles.Verdict("retry", "r", fix="f"), execution, 0).verdict == "retry"


def test_role_definitions_are_constant_and_follow_the_table():
    assert roles.ROUTE_TOOLS == {"query": ("get_project_snapshot", "query", "ask_designer", "ask_selection", "open_view", "capture_view_image"),
                                 "tool": ("get_project_snapshot", "query", "list_tools", "get_tool_choices",
                                          "missing_params", "reconcile", "propose_spec", "ask_designer", "set_plan",
                                          "ask_selection", "open_view", "capture_view_image", "use_workflow")}
    assert roles.SUPERVISOR_TOOLS == ("query",)
    assert roles.ROUTE_DEFINITIONS["tool"] == TOOL_DEFINITIONS
    assert all(d in TOOL_DEFINITIONS for d in roles.ROUTE_DEFINITIONS["query"] + roles.SUPERVISOR_DEFINITIONS)


def test_other_host_generated_chinese_questions():
    assert roles.fallback_verdict(FAILED, chinese=True).question == "接下来要怎么做？"
    retry = roles.Verdict("retry", "r", fix="L2")
    assert roles.enforce(retry, OK, 0, chinese=True).question == "需要调整吗？监督员建议：L2"
    assert roles.enforce(retry, FAILED, roles.MAX_RETRIES, chinese=True).question == "需要调整什么？上次建议：L2"
    assert roles.enforce(roles.Verdict("done", "r"), FAILED, 0, chinese=True).question == "接下来要怎么做？"


@pytest.mark.parametrize("text, problem", [
    ("", "empty reply"), ("no json", "no JSON object"), ("[1, 2]", "not a JSON object"),
    ('{"route": "maybe"}', "route"), ('{"route": "chat"}', "note is missing"),
    ('{"route": "chat", "note": "  "}', "note is empty"),
    ('{"route": "query", "facts_needed": "level", "note": ""}', "facts_needed"),
    ('{"route": "tool", "tool": "nope", "note": ""}', "tool is not a name"),
    ('{"route": "tool", "tool": 5, "note": ""}', "tool is not text"),
])
def test_routing_parse_refusals(text, problem):
    with pytest.raises(roles.RoleOutputError, match=problem):
        roles.parse_routing(text, ["create_wall"])


def test_routing_parse_accepts_the_shape_and_drops_what_does_not_apply():
    r = roles.parse_routing('{"route": "query", "tool": "create_wall", "note": "read", "extra": 1}', ["create_wall"])
    assert (r.route, r.tool, r.facts_needed, r.note) == ("query", None, [], "read")
    r = roles.parse_routing('{"route": "tool", "tool": "create_wall", "facts_needed": [" level ", ""], "note": null}',
                            ["create_wall"])
    assert r.handoff() == {"route": "tool", "tool": "create_wall", "facts_needed": ["level"], "note": ""}


@pytest.mark.parametrize("text, problem", [
    ('{"verdict": "maybe", "report": "x"}', "verdict"), ('{"verdict": "done"}', "report is missing"),
    ('{"verdict": "retry", "report": "x"}', "fix is missing"), ('{"verdict": "done", "report": 3}', "report is not text"),
])
def test_verdict_parse_refusals(text, problem):
    with pytest.raises(roles.RoleOutputError, match=problem):
        roles.parse_verdict(text)


def test_verdict_parse_keeps_fix_and_question_where_they_belong():
    v = roles.parse_verdict('{"verdict": "done", "report": "ok", "fix": "x", "question": "y"}')
    assert (v.fix, v.question, v.reply()) == (None, None, "ok")
    v = roles.parse_verdict('{"verdict": "ask", "report": "r", "question": "q?"}')
    assert v.reply() == "r\n\nq?"
    v = roles.parse_verdict('{"verdict": "ask", "report": "r"}')
    assert v.reply() == "r"


def test_a_failed_validator_keeps_its_own_words():
    execution = {"success": False, "error": "validation_failed",
                 "validation": {"validator": "v", "passed": False,
                                "checks": [{"name": "ratio", "passed": False, "detail": "expected 1: "},
                                           {"name": "bare", "passed": False, "detail": ""}]}}
    forced = roles.enforce(roles.Verdict("done", "ok"), execution, 0)
    assert forced.report == ("The validator did not pass, so this is not done:\n"
                             "- ratio (failed): expected 1: \n- bare (failed)")


def test_the_execution_summary_cuts_the_result_and_drops_the_samples():
    big = {**OK, "result": {"ids": list(range(2000))}, "unknown_field": "x" * 50}
    summary = roles.execution_summary(big)
    assert isinstance(summary["result"], str) and summary["result"].endswith(" characters)")
    assert len(summary["result"]) < roles.RESULT_KEEP + 50
    assert "unknown_field" not in summary and "before" not in summary["validation"]
    assert roles.execution_summary({"success": True}) == {"success": True}


def test_a_spec_too_large_for_the_message_goes_as_its_head():
    spec = {"task": "t" * 50_000, "parameters": []}
    message = roles.supervisor_message(spec, OK, 0)
    assert len(message) <= roles.MESSAGE_KEEP
    payload = json.loads(message.split("\n", 1)[1])
    assert isinstance(payload["confirmed_spec"], str) and payload["confirmed_spec"].endswith(" characters)")
    assert payload["execution"]["evidence_id"] == "ev_3"
