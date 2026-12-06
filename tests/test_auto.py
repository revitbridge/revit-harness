"""Expected decisions obtained by running AutoRun.inspect from host c35d5c8 on these inputs."""
from types import SimpleNamespace

import pytest

from revit_harness import auto, ports
from revit_harness.engine import Harness
from revit_harness.events import Event
from revit_harness.plans import Plan, Step
from revit_harness.session import Session
from tests.test_tools import spec_for


# from tests/test_auto_run.py::test_named_result_is_scoped_to_the_session_and_device
# from tests/test_auto_run.py::test_direct_read_evidence_expires_at_the_next_message
# from tests/test_auto_run.py::test_window_uses_only_the_created_wall_id
# from tests/test_auto_run.py::test_form_value_must_match_the_visible_option
# from tests/test_auto_run.py::test_only_verified_level_pick_supports_the_wall
# from tests/test_auto_run.py::test_selection_provenance_during_clarification
# from tests/test_auto_run.py::test_height_requires_provenance_regardless_of_source
UNVERIFIED = "unverified_evidence"
EXPECT = {
    "default": None, "text": None, "estimate": UNVERIFIED, "answer": None,
    "answer-label": UNVERIFIED, "answer-unit": UNVERIFIED, "answer-id": UNVERIFIED,
    "free-answer": None, "clarification": None, "preference": UNVERIFIED,
    "pick": None, "stale-pick": UNVERIFIED, "absent-pick": UNVERIFIED,
    "result": None, "other-device": UNVERIFIED, "expired": UNVERIFIED,
    "wrong-leaf": UNVERIFIED, "wrong-index": UNVERIFIED, "unknown-reference": UNVERIFIED,
    "boolean": UNVERIFIED, "result-designer": UNVERIFIED, "result-answer": UNVERIFIED,
    "past-step": None, "future-step": UNVERIFIED, "workflow-citation": UNVERIFIED,
    "wall-id": None, "wrong-wall-id": UNVERIFIED, "float-id": UNVERIFIED,
    "stale-selection": UNVERIFIED, "assistant-selection": UNVERIFIED,
    "explicit-target": None, "unsupported-target": UNVERIFIED,
    "delete_elements": "excluded_tool", "delete_selected": "excluded_tool",
    "delete_elements_by_category": "excluded_tool", "unknown-tool": "excluded_tool",
    "questions": "not_ready", "conflicts": "not_ready", "errors": "not_ready", "unready": "not_ready",
    "assumption": "unconfirmed_interpretation", "reconcile-assumption": "unconfirmed_interpretation",
    "failure": "previous_failure", "limit": "step_limit",
}


def host_case(case):
    session = Session("auto-case")
    session.turns = 2
    spec = spec_for("create_wall", height=3100)
    binding = spec["parameters"][0]
    binding.update(evidence="height=3100", source="designer")
    session.request_text = "height=3100"
    report = {"ready": True}
    event = {"spec": spec, "reconcile": report, "errors": []}
    if case in ("default", "preference", "estimate"):
        binding.update(value=3000 if case == "default" else 9000, source="preference" if case == "preference" else "tool",
                       evidence="model estimate")
    if case.startswith("answer"):
        binding.update(evidence="form answer", source="answer")
        label = {"answer-label": "310 mm", "answer-unit": "3100 m"}.get(case, "3100 mm")
        session.request_answers = [{"answers": [{"label": label, "value": 3100,
                                                  "id": "width" if case == "answer-id" else "height"}]}]
    if case in ("free-answer", "clarification"):
        session.request_text = ""
        session.request_answers = [{"answers" if case == "free-answer" else "answer": "height=3100"}]
    if case.endswith("pick"):
        binding.update(name="level_name", value="L1", source="tool", evidence="mention:level#1")
        if case != "absent-pick":
            session.picks["local", binding["evidence"]] = {"selection_turn": 2 if case == "pick" else 1}
    if case in ("result", "other-device", "expired", "wrong-leaf", "wrong-index", "unknown-reference",
                "boolean", "result-designer", "result-answer", "past-step", "future-step"):
        result = {"Geometry": [{"Midpoint": 3100.0, "Flag": True}]}
        path = {"wrong-leaf": "Geometry.0.Unknown", "wrong-index": "Geometry.1.Midpoint",
                "boolean": "Geometry.0.Flag"}.get(case, "Geometry.0.Midpoint")
        ref = "unknown" if case == "unknown-reference" else "ev_a"
        binding.update(evidence=f"result:{ref}#{path}", source=case.split("-")[1] if case.startswith("result-") else "tool")
        if case == "boolean":
            binding["value"] = 1
        if case.endswith("-step"):
            previous = Step("a", "Read", status="done", evidence_id=ref, recorded_result=result)
            next_step = Step("b", "Build")
            session.plan = Plan("", [], "local", steps=[previous, next_step] if case == "past-step" else [next_step, previous])
        elif case != "expired":
            session.read_results["other" if case == "other-device" else "local", "ev_a"] = result
    if case in ("wall-id", "wrong-wall-id", "float-id"):
        spec["action"]["tool"] = "create_window_on_wall"
        binding.update(name="wall_id", value="4243" if case == "wrong-wall-id" else "4242",
                       source="tool", evidence="result:ev_wall#ElementId")
        session.read_results["local", "ev_wall"] = {"ElementId": 4242.0 if case == "float-id" else 4242}
    if case == "workflow-citation":
        binding.update(evidence="workflow:saved", source="tool")
    if case.endswith("-selection") or case.endswith("-target"):
        spec["action"]["tool"] = "rotate_elements"
        binding.update(name="angle", value=90, unit=None, evidence="angle=90")
        session.request_text = "angle=90"
        if case == "stale-selection":
            session.selection_messages["local"] = (1, None)
        else:
            session.assistant_selections["local"] = {"ids": ["93", "94"]}
        if case.endswith("-target"):
            spec["parameters"].append({"name": "element_ids", "value": "93,94", "source": "designer",
                                       "evidence": "element_ids=93,94"})
            if case == "explicit-target":
                session.request_text += ", element_ids=93,94"
    if case.startswith("delete_") or case == "unknown-tool":
        spec["action"]["tool"] = case.replace("-", "_")
    if case in ("questions", "conflicts"):
        report[case] = ["reservation"]
    if case == "errors":
        event["errors"] = [{"code": "invalid_spec"}]
    if case == "unready":
        report["ready"] = False
    if case in ("assumption", "reconcile-assumption"):
        (spec if case == "assumption" else report)["interpretations" if case == "assumption" else
                                                   "interpretations_required"] = [
            {"param": "height", "text": "Assume this height.", "confirmed": True}]
    if case == "failure":
        session.auto_pause_reason = "previous_failure"
    if case == "limit":
        session.auto_count = 8
    return session, event


@pytest.mark.parametrize("case,expected", EXPECT.items())
def test_host_inspect(case, expected, local):
    session, event = host_case(case)
    with ports.use(ports.Ports(local)):
        assert auto.inspect(event, session, "") == expected


# from tests/test_auto_run.py::test_original_speech_must_prove_the_parameter
@pytest.mark.parametrize("words,quote,value", [("start_x=125", "25", 25), ("start_x=-25", "25", 25),
                         ("start_x=1.5", "1", 1), ("height=100 mm", "100 mm", 100),
                         ("wall height is 100 mm", "100 mm", 100), ("height: 100", "100", 100)])
def test_original_speech(words, quote, value):
    for v in (value, str(value)):
        b = SimpleNamespace(name="start_x", evidence=quote, value=v)
        assert not auto._supported(b, None, words, [], "double", "mm")
        assert not auto._supported(b, None, "", [{"answers": [{"id": "height", "value": value}]}])


# from tests/test_auto_run.py::test_spoken_dimensions_match_the_declared_unit
@pytest.mark.parametrize("words,height,ok", [("墙高3100", 3100, True), ("3100mm", 3100, True),
                         ("高度 3 米", 3000, False), ("高度 3 米", 3, False), ("宽度3100mm", 3100, False),
                         ("窗台高度3100", 3100, False), ("高度 3 千米", 3, False)])
def test_spoken_units(words, height, ok):
    binding = SimpleNamespace(name="height", value=height, evidence=words)
    assert auto._supported(binding, None, words, [], "double", "mm") is ok


# from tests/test_auto_run.py::test_revising_assumption_cannot_be_bypassed_by_omitting_it
def test_same_projection_retains_unapproved_interpretation(local):
    session, event = host_case("assumption")
    with ports.use(ports.Ports(local)):
        assert auto.inspect(event, session, "") == "unconfirmed_interpretation"
        del event["spec"]["interpretations"]
        assert auto.inspect(event, session, "") == "unconfirmed_interpretation"


# from tests/test_auto_run.py::test_height_requires_provenance_regardless_of_source
@pytest.mark.parametrize("source", ["answer", "preference", "tool"])
@pytest.mark.parametrize("height,expected", [(3000, None), (9000, UNVERIFIED)])
def test_only_declared_default_needs_no_citation(local, source, height, expected):
    session, event = host_case("estimate")
    event["spec"]["parameters"][0].update(source=source, value=height)
    with ports.use(ports.Ports(local)):
        assert auto.inspect(event, session, "") == expected


# from tests/test_auto_run.py::test_exclude_adds_to_permanent_deletion_tools
def test_exclusions_add_to_permanent_list(local):
    policy = auto.Policy.from_env({"AUTO_RUN_EXCLUDE": "copy_elements,Change_Type", "AUTO_RUN_MAX_STEPS": "3"},
                                  store=local.store)
    assert policy.max_steps == 3 and policy.excluded == {
        "copy_elements", "change_type", "delete_elements", "delete_selected", "delete_elements_by_category"}


# from tests/test_auto_run.py::test_invalid_auto_run_settings_fail_at_startup
@pytest.mark.parametrize("name,value", [("AUTO_RUN_EXCLUDE", "missing_tool"), ("AUTO_RUN_MAX_STEPS", "0"),
                                       ("AUTO_RUN_MAX_STEPS", "21"), ("AUTO_RUN_MAX_STEPS", "many")])
def test_invalid_auto_settings(local, name, value):
    with pytest.raises(auto.ConfigError, match=name):
        auto.Policy.from_env({name: value}, store=local.store)


@pytest.mark.parametrize("supported_at_proposal", [False, True], ids=["late-evidence", "lost-evidence"])
def test_decide_requires_evidence_at_proposal_and_confirmation(local, runner, supported_at_proposal):
    session, card = host_case("text")
    h = Harness(ports.Ports(local))
    session.ready_card = (local.scope, card["spec"])

    async def turn_events():
        session.request_text = "height=3100" if supported_at_proposal else ""
        yield Event("spec", card)
        session.request_text = "" if supported_at_proposal else "height=3100"
        yield Event("done", None)

    async def decision():
        async with h.bound():
            return await auto.decide(h, session, turn_events(), None, auto.Policy())

    assert runner.run(decision()) == UNVERIFIED


def test_decide_refuses_replacement_even_when_both_cards_are_supported(local, runner):
    session, card = host_case("text")
    h = Harness(ports.Ports(local))
    session.request_text = "height=3100"
    session.ready_card = (local.scope, card["spec"])

    async def manual_turn():
        yield Event("spec", card)
        yield Event("spec", card)
        yield Event("done", None)

    async def decision():
        async with h.bound():
            assert auto.inspect(card, session, None) is None
            return await auto.decide(h, session, manual_turn(), None, auto.Policy())

    assert runner.run(decision()) == "not_ready"
