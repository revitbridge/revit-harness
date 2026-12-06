"""Turn behavior through the caller-facing driver and the local fake add-in."""
import asyncio
import json
from contextlib import aclosing
from pathlib import Path
from types import SimpleNamespace

import pytest

from revit_harness import llm, models, ports, roles
from revit_harness.driver import outcome
from revit_harness.engine import Harness, TurnOptions
from revit_harness.errors import ApiError
from revit_harness.events import Event
from revit_harness.local import LocalRevit
from revit_harness.profiles import Budget, HarnessProfile
from revit_harness.trace import Redactor
from tests import parity_cases as cases
from tests.fake_model import json_turn, text_turn, tool_turn
from tests.fake_revit import model_handler
from tests.scout_model import model, reviewer_model, scout_model
from tests.test_tools import WALL, spec_for


@pytest.fixture
def harness(local, monkeypatch):
    monkeypatch.setenv("R2B_FAKE_KEY", cases.FAKE_KEY)
    library = models.parse_models(cases.MODELS, Path("models.yml"))

    def make(base="roles", *, extra=(), escalate=None, budget=Budget(), options=TurnOptions(), **dependencies):
        dependencies.setdefault("call_log", ports.MemoryCallLog())
        return Harness(ports.Ports(local, ports.FileModels(library), **dependencies),
                       profile=HarnessProfile("test", base, extra, escalate or {}, budget), options=options)
    return make


def data(events, name):
    return [event.data for event in events if event.name == name]


def wall(*additional_calls):
    return tool_turn(("propose_spec", {"spec": spec_for("create_wall", **WALL)}), *additional_calls)


def test_outcome_without_transport(harness, runner, model):
    h = harness()
    s = h.session()
    model.script("planner", wall(), text_turn("Ready."))
    events = runner.run(h.collect(h.message, s, "Build a wall."))
    redactor = Redactor(cases.FAKE_KEY)
    card, = data(events, "spec")
    assert outcome(h, s, iter(events), redactor=redactor) == {
        "session_id": s.session_id, "state": "card", "text": "Ready.", "card": card}
    errors = [Event("error", {"detail": "Earlier failure"}), Event("error", {"detail": cases.FAKE_KEY})]
    assert outcome(h, s, errors, redactor=redactor) == {
        "session_id": s.session_id, "state": "error", "text": "[redacted]", "code": "turn_error",
        "errors": [{"detail": "Earlier failure"}, {"detail": "[redacted]"}]}


def test_message_length_checked_before_turn_lock(harness, runner, model):
    h = harness()
    s = h.session()
    with s.bridge_turn, pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.message, s, "x" * 8001))
    assert (caught.value.status, caught.value.payload["error"]) == (422, "invalid_message")
    assert s.turns == 0 and not model.requests
    model.script("planner", text_turn("OK"))
    assert runner.run(h.collect(h.message, s, "x" * 8000))[-1] == Event("done", None)


# from tests/test_harness_turns.py::test_budget_stops_before_repair_and_resets_next_request
def test_call_budget_and_reset(harness, runner, model):
    h = harness("roles_analyst", budget=Budget(model_calls=1), clock=cases.CLOCK)
    s = h.session()
    model.script("analyst", text_turn("bad json"), json_turn({"route": "chat", "note": "ok"}))
    first = runner.run(h.collect(h.message, s, "hi"))
    assert [e.name for e in first][-3:] == ["usage", "stage", "error"]
    assert "model_calls = 1" in first[-1].data["detail"]
    second = runner.run(h.collect(h.message, s, "again"))
    assert second[-1] == Event("done", None)
    assert [r["round"] for r in h.ports.call_log.rows] == [1, 1]


# from tests/test_harness_turns.py::test_seconds_checked_between_calls
def test_seconds_budget(harness, runner, model):
    now = 100.0
    h = harness("single", budget=Budget(seconds=10), clock=SimpleNamespace(monotonic=lambda: now))

    def first(body):
        nonlocal now
        now += 10
        return tool_turn(("query", {"kind": "levels"}))

    model.script("single", first)
    out = runner.run(h.collect(h.message, h.session(), "levels?"))
    assert model.roles == ["single"] and "seconds = 10" in out[-1].data["detail"]
    assert data(out, "usage")[0]["ms"] == 10000


# from tests/test_harness_turns.py::test_only_the_retry_planner_segment_uses_the_library_target
def test_planner_retry_escalates_after_a_failed_execution(harness, runner, model, revit):
    h = harness(escalate={"planner": "eyes"})
    s = h.session()
    revit.handler = model_handler(walls_after=1)
    model.script("planner", wall(), text_turn("Card."), tool_turn(("query", {"kind": "levels"})), text_turn("Revised."))
    model.script("supervisor", json_turn({"verdict": "retry", "report": "Failed.", "fix": "Try L1."}))
    runner.run(h.collect(h.message, s, "Build the wall"))
    out = runner.run(h.collect(h.confirm, s, confirmed_by="designer:test", run_label="report"))
    assert out[0].name == "execution" and not out[0].data["success"]
    assert [r["model"] for r in model.requests_of("planner")] == ["main-model"] * 2 + ["vision-model"] * 2
    assert [r["model"] for r in data(out, "usage")] == ["main-model", "vision-model", "vision-model"]
    assert h.ports.revit.ledger.recent()[0]["confirmed_by"] == "designer:test"
    assert [row["run_label"] for row in h.ports.call_log.rows] == [None, None, "report", "report", "report"]


# from tests/test_harness_turns.py::test_json_repair_uses_saved_entry_or_warns_and_falls_back
def test_json_repair_escalates(harness, runner, model):
    h = harness("roles_analyst", escalate={"analyst": "eyes"})
    model.script("analyst", text_turn("bad json"), json_turn({"route": "chat", "note": "hello"}))
    out = runner.run(h.collect(h.message, h.session(), "hi"))
    assert [r["model"] for r in data(out, "usage")] == ["main-model", "vision-model"]
    assert model.requests[-1]["messages"][-1]["content"] == roles.REPAIR_INSTRUCTION
    assert out[-1] == Event("done", None)


# from tests/test_reviewer.py::test_disconnect_during_review_closes_tool_history_before_next_request
@pytest.mark.parametrize("boundary", ["tool", "stage"])
def test_interrupt_review_before_release(harness, runner, reviewer_model, boundary):
    h = harness(extra=("reviewer",))
    s = h.session()
    reviewer_model.script("planner", wall(("list_tools", {})), text_turn("next"))

    async def interrupt():
        async with h.bound(), aclosing(h.message(s, "Build")) as stream:
            async for e in stream:
                if e.name == boundary and (e.data.get("role") == "reviewer" or e.data.get("status") == "ok"):
                    break
            else:
                pytest.fail("review was never reached")

    runner.run(interrupt())
    assert not s.bridge_turn.locked() and s.spec is None and s.ready_card is None
    results = [m for m in s.history if m["role"] == "tool"]
    assert [json.loads(m["content"])["error"] for m in results] == ["card_withheld", "card_pending"]
    assert [m["tool_call_id"] for m in results] == ["call_0", "call_1"]
    assert runner.run(h.collect(h.message, s, "Continue"))[-1].name == "done"


# from tests/test_reviewer.py::test_reviewer_model_failure_releases_card
def test_reviewer_fails_open(harness, runner, reviewer_model, caplog):
    h = harness(extra=("reviewer",))
    reviewer_model.script("planner", wall(), text_turn("Ready."))
    out = runner.run(h.collect(h.message, h.session(), "Build"))
    assert data(out, "spec")[0]["reconcile"]["ready"] and not data(out, "review")
    assert out[-1].name == "done" and "reviewer unavailable (LLMError)" in caplog.text


def test_unattended_stops_on_release_and_does_not_change_cached_role_prompts(harness, runner, reviewer_model):
    h = harness("roles_analyst", extra=("reviewer",))
    session = h.session()
    reviewer_model.script("analyst", json_turn(cases.ROUTING_TOOL), json_turn(cases.ROUTING_QUERY))
    reviewer_model.script("planner", wall(), wall(), text_turn("L1."))
    reviewer_model.script("reviewer", json_turn({"verdict": "revise", "note": "Check again.", "fix": "Use L1."}),
                          json_turn({"verdict": "pass", "note": ""}))
    turn = runner.run(h.collect(h.message, session, "Build a wall.", unattended=True))
    assert len(data(turn, "spec")) == 1 and data(turn, "review")[0]["sent_back"]
    runner.run(h.collect(h.message, session, "Which levels exist?"))
    marker = "automatically runs eligible ready cards"
    assert [marker in r["messages"][0]["content"] for r in reviewer_model.requests] == [
        False, True, False, True, False, False, False]
    assert not reviewer_model.left()


# from tests/test_scout.py::test_four_tool_rounds_refuse_every_unoffered_call
def test_scout_ceiling_and_facts_line(harness, runner, scout_model):
    h = harness("roles_analyst", extra=("scout",))
    scout_model.script("analyst", json_turn(cases.SCOUT_ROUTING))
    denied = [tool_turn(("propose_spec", {})) for _ in range(4)]
    denied[-1]["tool_calls"][0]["raw"] = "broken"
    scout_model.script("scout", *denied, json_turn(cases.FACTS))
    scout_model.script("planner", text_turn("Ready."))
    out = runner.run(h.collect(h.message, h.session(), "Read the model."))
    calls = scout_model.requests_of("scout")
    assert len(calls) == 5 and "tools" not in calls[-1]
    assert all(json.loads(c["messages"][-1]["content"])["error"] == "tool_not_offered" for c in calls[1:])
    line = scout_model.requests_of("planner")[0]["messages"][-1]["content"].split("\n\n")[-1]
    assert line == f"Scout's facts {roles.FROM_HOST}: " + json.dumps(cases.FACTS)
    assert [t["status"] for t in data(out, "tool")] == ["running", "error"] * 4


# from tests/test_harness_turns.py::test_output_limit_never_triggers_repair_or_library_lookup
@pytest.mark.parametrize("language,head", [("en", "Output limit used up"), ("zh", "已用完输出额度")])
def test_output_limit_and_port_advice(harness, runner, model, language, head):
    h = harness("roles_analyst", escalate={"analyst": "eyes"}, options=TurnOptions(llm_max_tokens=712),
                limit_advice=lambda t: f"advice({t.model},{t.max_tokens})")
    model.script("analyst", {"finish": "length"})
    out = runner.run(h.collect(h.message, h.session(), "Hi", language=language))
    assert len(model.requests) == 1 and model.requests[0]["max_tokens"] == 712
    assert out[-1].name == "error"
    assert head in out[-1].data["detail"] and out[-1].data["detail"].endswith("advice(main-model,712)")


# from tests/test_roles.py::test_a_model_error_closes_the_open_stage
def test_model_error_closes_stage_and_releases_session(harness, runner, model):
    h = harness("roles_analyst")
    s = h.session()
    model.script("analyst", json_turn(cases.ROUTING_QUERY))
    out = runner.run(h.collect(h.message, s, "Levels?"))
    assert [e.name for e in out][-3:] == ["stage", "stage", "error"]
    assert data(out, "stage")[-1] == {"role": "planner", "model": "main-model", "status": "end"}
    assert "script of planner exhausted" in out[-1].data["detail"]
    model.script("analyst", json_turn({"route": "chat", "note": "hello"}))
    assert runner.run(h.collect(h.message, s, "Hi"))[-1].name == "done"


# from tests/test_roles.py::test_both_modes_send_a_window_of_40_messages
@pytest.mark.parametrize("mode,role", [("roles", "planner"), ("single", "single")])
def test_history_window(harness, runner, model, mode, role):
    h = harness(mode)
    s = h.session()
    for i in range(30):
        s.add_message("user", f"u{i}")
        s.add_message("assistant", f"a{i}")
    model.script(role, text_turn("ok"))
    runner.run(h.collect(h.message, s, "last"))
    messages = model.requests[-1]["messages"]
    assert len(messages) == 40 and messages[1] == {"role": "user", "content": "u11"}
    assert messages[-1]["content"].startswith("last")


@pytest.mark.parametrize("text", ["", " \t\r\n"])
def test_empty_message_rejected_before_lock(harness, runner, text):
    h = harness()
    s = h.session()
    with s.bridge_turn, pytest.raises(ApiError) as exc:
        runner.run(h.collect(h.message, s, text))
    assert exc.value.status == 422 and exc.value.payload == {"error": "invalid_args", "message": "message is empty"}


def test_malformed_answers_release_lock_and_preserve_form(harness, runner, model):
    h = harness()
    s = h.session()
    prompt = cases.script(model, "roles", "questions", spec_for)
    form, = data(runner.run(h.collect(h.message, s, prompt)), "questions")
    with pytest.raises(ApiError) as exc:
        runner.run(h.collect(h.message, s, "L1", answers={"ask_id": form["ask_id"]}))
    assert exc.value.status == 422 and exc.value.payload["error"] == "invalid_answers"
    assert not s.bridge_turn.locked() and s.pending_form == form
    events = runner.run(h.collect(h.message, s, "L1", answers=cases.answer(form)))
    assert events[-1] == Event("done", None) and not model.left()


# from tests/test_sketch.py::test_late_refusal_does_not_store_a_picture_and_retry_shows_it_to_the_planner
def test_busy_message_and_confirm_do_not_wait(harness, runner, model):
    h = harness()
    s = h.session()

    async def run():
        async with h.bound(), aclosing(h.message(s, "first")) as stream:
            assert (await anext(stream)).name == "stage"
            for generator in (h.message(s, "second"), h.confirm(s)):
                with pytest.raises(ApiError) as exc:
                    await anext(generator)
                assert (exc.value.status, exc.value.payload["error"]) == (409, "turn_in_progress")
        assert not s.bridge_turn.locked()
        model.script("planner", text_turn("ok"))
        assert (await h.collect(h.message, s, "next"))[-1].name == "done"
    runner.run(run())


# from tests/browser/inline_cards.py::check
def test_decline_neither_dispatches_nor_reports(harness, runner, model):
    h = harness()
    s = h.session()
    model.script("planner", wall(), text_turn("Card."))
    runner.run(h.collect(h.message, s, "Build"))
    history = list(s.history)
    runner.run(h.decline(s))
    assert s.history == history and s.confirmed_spec is None and s.ready_card is None
    assert h.ports.revit.ledger.recent() == [] and model.roles == ["planner", "planner"]
    with pytest.raises(ApiError, match="no ready card"):
        runner.run(h.collect(h.confirm, s))


# from tests/test_multi_step.py::test_closing_the_report_after_its_first_frame_releases_the_session
def test_plan_receipt_retry_never_reruns(harness, runner, model):
    h = harness()
    s = h.session()
    message = cases.script(model, "roles", "plan", spec_for)
    runner.run(h.collect(h.message, s, message))
    with pytest.raises(ApiError) as exc:
        runner.run(h.collect(h.confirm, s, step_id="window"))
    assert exc.value.payload["error"] == "invalid_step" and h.ports.revit.ledger.recent() == []

    async def close_receipt():
        async with h.bound(), aclosing(h.confirm(s, step_id="wall")) as stream:
            receipt = await anext(stream)
            assert receipt.name == "execution" and receipt.data["success"]
        return receipt

    receipt = runner.run(close_receipt())
    assert s.plan.confirmed and not s.plan.reporting and not s.plan.running
    model.script("supervisor", json_turn(cases.DONE))
    model.script("planner", text_turn("Window next."))
    out = runner.run(h.collect(h.confirm, s, step_id="wall"))
    assert out[0] == receipt and len(h.ports.revit.ledger.recent()) == 1
    assert s.plan.current.id == "window" and s.plan.steps[0].status == "done"


# from tests/test_multi_step.py::test_wall_result_reaches_window_card_and_final_report
# from tests/test_multi_step.py::test_closing_the_report_after_its_first_frame_releases_the_session
# from tests/test_harness_report.py::test_auto_run_report_survives_stopped_retry
def test_report_checks_plan_card_and_consumed_evidence(harness, runner, model, monkeypatch):
    h = harness()
    s = h.session()
    message = cases.script(model, "roles", "plan", spec_for)
    runner.run(h.collect(h.message, s, message))
    other = {"success": True, "evidence_id": "another-cards-evidence"}
    with monkeypatch.context() as patch:
        patch.delenv("R2B_FAKE_KEY")
        events = runner.run(h.collect(h.report, s, other))
        assert events == [Event("error", {"detail": "No model configured for the planner."})]
        assert s.evidence_id != other["evidence_id"]
    with pytest.raises(ApiError, match="does not match"):
        runner.run(h.collect(h.report, s, other))
    assert not h.ports.revit.ledger.recent()

    async def confirm_then_close():
        async with h.bound(), aclosing(h.confirm(s, step_id="wall")) as stream:
            return (await anext(stream)).data

    receipt = runner.run(confirm_then_close())
    with monkeypatch.context() as patch:
        patch.delenv("R2B_FAKE_KEY")
        events = runner.run(h.collect(h.report, s, {**receipt, "result": {"untrusted": True}}))
        assert events == [Event("execution", receipt), Event("error", {"detail": "No model configured for the planner."})]
    calls = len(model.requests)
    with pytest.raises(ApiError, match="does not match") as caught:
        runner.run(h.collect(h.report, s, other))
    assert caught.value.payload["error"] == "invalid_step" and len(model.requests) == calls
    model.script("supervisor", json_turn(cases.DONE))
    model.script("planner", text_turn("Next step."))
    events = runner.run(h.collect(h.report, s, {**receipt, "result": {"untrusted": True}}, run_label="page"))
    assert events[0] == Event("execution", receipt) and events[-1].name == "done"
    assert s.plan.current.id == "window"
    with pytest.raises(ApiError, match="already been used"):
        runner.run(h.collect(h.report, s, receipt))
    assert len(h.ports.revit.ledger.recent()) == 1


# from tests/test_trace_usage.py::test_an_execution_report_keeps_its_echo_first
# from tests/test_limits.py::test_an_absurd_execution_report_is_refused
def test_report_size_and_unconfirmed_feedback(harness, runner, model):
    from revit_harness.turn import MAX_EXECUTION_CHARS
    h = harness()
    s = h.session()
    with pytest.raises(ApiError, match="too large"):
        runner.run(h.collect(h.report, s, {"result": "x" * MAX_EXECUTION_CHARS}))
    assert s.turns == 0 and not model.requests
    model.script("planner", wall(), text_turn("Card."))
    runner.run(h.collect(h.message, s, "Build a wall"))
    receipt = {"success": True, "result": {"fixture": True}}
    model.script("supervisor", json_turn(cases.DONE))
    events = runner.run(h.collect(h.report, s, receipt))
    assert events[0] == Event("execution", receipt) and events[-1].name == "done"
    sent = model.requests_of("supervisor")[0]["messages"][-1]["content"]
    assert "proposed_spec" in sent and "confirmed_spec" not in sent
    assert not h.ports.revit.ledger.recent()



def test_unconfigured_model_is_an_error_event(local, runner, monkeypatch):
    for name in ("LLM_API_KEY", "LLM_MODEL", "LLM_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    h = Harness(ports.Ports(local))
    assert not runner.run(h.ports.models.resolve("scout")).llm.configured
    s = h.session()
    assert runner.run(h.collect(h.message, s, "Hi")) == [Event("error", {"detail": "No model configured for the planner."})]
    assert not s.bridge_turn.locked()
    monkeypatch.setenv("LLM_BASE_URL", "invalid")
    with pytest.raises(llm.LLMError) as exc:
        runner.run(h.ports.models.resolve("planner"))
    assert exc.value.status == 400


# from tests/test_reviewer.py::test_missing_reviewer_logs_once_and_releases_both_cards
# from tests/test_scout.py::test_no_facts_planner_keeps_ordinary_message
# from tests/test_looker.py::test_ineligible_turns_keep_the_original_capture_preamble
@pytest.mark.parametrize("role", ["reviewer", "scout", "looker"])
def test_optional_role_with_an_unconfigured_target_is_skipped(local, runner, model, monkeypatch, role):
    monkeypatch.setenv("R2B_FAKE_KEY", cases.FAKE_KEY)
    monkeypatch.delenv("R2B_MISSING_KEY", raising=False)
    entries = {**cases.MODELS["models"], "missing": {**cases.MODELS["models"]["eyes"], "api_key_env": "R2B_MISSING_KEY"}}
    library = models.parse_models({"models": entries, "roles": {"planner": "main", role: "missing"}}, Path("models.yml"))
    profile = HarnessProfile("optional", "roles_analyst", (role,))
    h = Harness(ports.Ports(local, ports.FileModels(library)), profile=profile)
    s = h.session()
    if role == "looker":
        cases.seed_session(s, "looker")
    model.script("analyst", json_turn(cases.ROUTING_TOOL))
    if role == "reviewer":
        model.script("planner", wall())
    model.script("planner", text_turn("Ready."))
    out = runner.run(h.collect(h.message, s, "Check the model."))
    assert out[-1].name == "done" and role not in [s["role"] for s in data(out, "stage")]
    assert role not in model.roles
    if role == "reviewer":
        assert data(out, "spec")[0]["reconcile"]["ready"]
    if role == "looker":
        assert data(out, "image_notice") == [{"reason": "vision_unavailable"}]


def test_only_turn_options_accept_direct_run_limit():
    with pytest.raises(TypeError, match="direct_run_limit"):
        LocalRevit(direct_run_limit=1)
    with pytest.raises(ValueError, match="direct_run_limit"):
        TurnOptions(direct_run_limit=-1)


# from tests/test_direct_reads.py::test_limit_is_per_designer_message
def test_direct_run_limit_resets_for_each_message(harness, runner, model):
    h = harness(options=TurnOptions(direct_run_limit=1))
    s = h.session()
    read = ("propose_spec", {"spec": spec_for("get_element_geometry", element_id=72)})
    for _ in range(2):
        model.script("planner", tool_turn(read, read), text_turn("Read."))
        events = runner.run(h.collect(h.message, s, "Read the element."))
        assert sum("read" in t for t in data(events, "tool")) == 1
        success, refused = model.requests_of("planner")[-1]["messages"][-2:]
        assert json.loads(success["content"])["success"]
        assert json.loads(refused["content"])["error"] == "read_limit"
        assert s.direct_reads == 1 and s.direct_run_limit is None


# from tests/test_roles.py::test_the_planner_tools_switch_gives_it_all_seven
def test_planner_tool_mode(harness, runner, model):
    h = harness("roles_analyst", options=TurnOptions(roles_planner_tools="all"))
    model.script("analyst", json_turn(cases.ROUTING_QUERY))
    model.script("planner", text_turn("ok"))
    runner.run(h.collect(h.message, h.session(), "Levels?"))
    assert [t["function"]["name"] for t in model.requests_of("planner")[0]["tools"]] == list(roles.ROUTE_TOOLS[roles.TOOL])


# from tests/test_looker.py::test_ineligible_turns_keep_the_original_capture_preamble
def test_capture_context_disabled(harness, runner, model):
    h = harness(extra=("looker",), options=TurnOptions(capture_context=False))
    s = h.session()
    cases.seed_session(s, "looker")
    model.script("planner", text_turn("ok"))
    events = runner.run(h.collect(h.message, s, "Describe."))
    assert [e.name for e in events[:3]] == ["capture_context", "image_notice", "stage"]
    assert events[1].data == {"reason": "context_disabled"}
    assert model.roles == ["planner"] and cases.PNG not in repr(model.requests)


def test_caller_owns_binding_and_concurrent_scopes(local, runner):
    barrier = asyncio.Barrier(2)

    class IsolatedModels:
        async def resolve(self, role):
            return llm.ModelTarget(llm.LLMSettings("https://fake.example", role, cases.FAKE_KEY))

        async def stream(self, target, context, **kwargs):
            await barrier.wait()
            yield (await asyncio.to_thread(ports.current)).revit.scope

    other = LocalRevit()
    other.scope = "other"
    first, second = [Harness(ports.Ports(device, IsolatedModels()), profile="single") for device in (local, other)]

    async def check():
        s = first.session()
        for stream in (first.message(s, "hi"), first.confirm(s)):
            with pytest.raises(RuntimeError, match="no ports bound:"):
                await anext(stream)

        async def bound():
            async with first.bound(), aclosing(first.message(s, "hello")) as stream:
                with pytest.raises(RuntimeError, match="wrong ports bound"):
                    await anext(second.message(second.session(), "Hi"))
                items = []
                async for event in stream:
                    assert ports.current() is first.ports
                    items.append(event)
                return items

        a, b = await asyncio.gather(bound(), second.collect(second.message, second.session(), "hello"))
        assert data(a, "token") == ["local"] and data(b, "token") == ["other"]
        with pytest.raises(RuntimeError, match="no ports bound"):
            ports.current()

    runner.run(check())
