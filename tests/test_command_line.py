"""R3 acceptance through the real argument parser, TCP fake and HTTP mock transport."""
import io
import json
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import auto, captures, plans, ports, questions, roles, tools
from revit_harness.cli import build, main
from revit_harness.engine import Harness, answers_for
from revit_harness.events import Event, from_json, to_json
from revit_harness.session import Session
from revit_harness.trace import ObservedModels
from tests import parity_cases as cases
from tests.fake_model import USAGE_SHAPES, json_turn, text_turn, tool_turn
from tests.reviewer_model import model
from tests.test_provider_compat import provider
from tests.test_tools import WALL, spec_for


BRIEF = "Build a wall, " + ", ".join(f"{k}={v}" for k, v in WALL.items())


def draft(**changes):
    spec = spec_for("create_wall", **WALL)
    for p in spec["parameters"]:
        p["evidence"] = f"{p['name']}={p['value']}"
    return {**spec, **changes}


def proposal(spec=None, **args):
    return tool_turn(("propose_spec", {"spec": spec or draft(), **args}))


class Terminal(io.StringIO):
    def isatty(self):
        return True


@pytest.fixture
def cli(tmp_path, revit, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_BASE_URL", "https://api.x.ai/v1")
    monkeypatch.setenv("LLM_MODEL", "example-model")
    monkeypatch.setenv("LLM_API_KEY", cases.FAKE_KEY)
    for var in ("AUTO_RUN_EXCLUDE", "AUTO_RUN_MAX_STEPS"):
        monkeypatch.delenv(var, raising=False)

    def invoke(*args, stdin="", tty=False):
        source = (Terminal if tty else io.StringIO)(stdin)
        code = main(list(args), reader=SimpleNamespace(readline=source.readline, isatty=source.isatty))
        out, err = capsys.readouterr()
        assert cases.FAKE_KEY not in out + err
        events = [from_json(s) for s in out.splitlines()] if "--json" in args else []
        states = [e.data for e in events if e.name == "cli"]
        if "--json" in args:
            assert states[-1]["state"] == "final" and states[-1]["exit_code"] == code
        return SimpleNamespace(code=code, out=out, err=err, events=events, states=states)
    return invoke


def writes(fake):
    return [r for r in fake.requests if "Wall.Create(document" in r.get("params", {}).get("code", "")]


def test_stdin_and_environment_example(cli, model):
    model.script("planner", text_turn("There are two levels."))
    result = cli("run", "-", stdin="Which levels are in this model?\n")
    assert result.code == 0 and "There are two levels." in result.out
    assert "Which levels are in this model?" in str(model.requests[0])
    assert "planner  example-model" in result.out and "usage planner" in result.out


@pytest.mark.parametrize("flags,tty,reply,who", [
    ([], False, "", None), (["--confirm", "ask"], False, "y\n", None),
    (["--confirm", "ask"], True, "y\n", "designer:cli"),
    (["--confirm", "ask"], True, "no\n", None), (["--yes"], False, "", "designer:cli-yes"),
    (["--confirm", "yes"], False, "", "designer:cli-yes"),
])
def test_run_card_modes(cli, model, revit, flags, tty, reply, who):
    model.script("planner", proposal(), text_turn("Review this."))
    if who:
        model.script("supervisor", json_turn(cases.DONE))
    result = cli("run", BRIEF, *flags, stdin=reply, tty=tty)
    assert result.code == 0
    assert "create_wall" in result.out and "Reconcile: ready" in result.out and "level_name" in result.out
    assert ("Run this? [y/N]" in result.err) == tty
    assert len(writes(revit)) == int(bool(who))
    rows = Ledger().recent()
    if who:
        row, = rows
        assert (row["confirmed_by"], row["channel"], row["host"]) == (who, "host_ui", "harness")
        assert cases.DONE["report"] in result.out and "Execution:" in result.out
    else:
        assert not rows


def test_nonterminal_form_and_error(cli, model, tmp_path):
    model.script("planner", tool_turn(("ask_designer", cases.FORM)))
    result = cli("run", "place wall")
    assert result.code == 3 and "1. Base level?" in result.out and "2) L2" in result.out
    failed = cli("run", "hello", "--json", "--trace", "calls")
    assert failed.code == 4 and "script of planner exhausted" in failed.err
    assert json.loads((tmp_path / "calls").read_text())["failed"] is True


def test_unreachable_and_unknown_profile(cli):
    # Reserve a non-listening TCP port for this test, so it cannot reach an add-in.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        result = cli("run", "test", "--host", "127.0.0.1", "--port", str(sock.getsockname()[1]), "--json")
    assert result.code == 5 and result.err and "Traceback" not in result.err
    result = cli("chat", "--profile", "unknown", "--json")
    assert result.code == 2 and "Unknown harness profile" in result.err


@pytest.mark.parametrize("wire", [True, False])
def test_chat_full_session(cli, model, revit, wire):
    model.script("planner", tool_turn(("ask_designer", cases.FORM)), proposal(), text_turn("Ready."))
    model.script("supervisor", json_turn(cases.DONE))
    actions = [{"profile": "roles"}, {"message": "build"}, {"answers": ["1"]}, {"confirm": True}, {"quit": True}]
    lines = [json.dumps(obj) for obj in actions] if wire else [
        "/profile roles", "build", "1", "/card", "/plan", "/yes", "/usage", "/quit"]
    result = cli("chat", *(["--json"] if wire else []), stdin="\n".join(lines))
    assert result.code == 0 and cases.DONE["report"] in result.out
    assert len(writes(revit)) == 1 and Ledger().recent()[0]["confirmed_by"] == "designer:cli"
    assert "Base level?: L1" in str(model.requests_of("planner")[1])
    if wire:
        assert [s["state"] for s in result.states] == [
            "config", "ready", "profile", "ready", "form", "ready", "card", "ready", "confirmation", "ready", "final"]
        assert len([e for e in result.events if e.name == "execution"]) == 1
    else:
        assert "calls=3" in result.out and "calls=1" in result.out and "No plan" in result.out


@pytest.mark.parametrize("wire", [False, True])
def test_chat_resumes_after_error(cli, model, tmp_path, wire):
    model.script("planner", {"finish": "length"}, text_turn("Recovered."))
    lines = ['{"message":"first"}', '{"message":"second"}', '{"quit":true}'] if wire else ["first", "second", "/quit"]
    result = cli("chat", *(["--json"] if wire else []), "--trace", "calls", stdin="\n".join(lines), tty=not wire)
    assert result.code == 0 and "max_tokens" in result.err
    if wire:
        assert "".join(e.data for e in result.events if e.name == "token") == "Recovered."
        error = next(i for i, e in enumerate(result.events) if e.name == "error")
        assert result.events[error + 1] == Event("cli", {"state": "ready"})
        assert result.states[-1]["outcome"] == "quit"
    else:
        assert result.err.count("harness> ") == 3 and "Recovered." in result.out
    failed, recovered = [json.loads(line) for line in (tmp_path / "calls").read_text().splitlines()]
    assert failed["failed"] is True and not recovered.get("failed")


def test_chat_decline_switch_profile_and_default(cli, model, tmp_path, revit):
    (tmp_path / "harness.yml").write_text("profiles: {short: {base: single}}\ndefault: short\n")
    model.script("single", proposal(), text_turn("Card."))
    model.script("planner", text_turn("new profile"))
    result = cli("chat", stdin="wall\n/no\n/card\n/profile roles\nhello\n/usage\n/quit\n")
    assert result.code == 0 and "No ready card" in result.out and "new profile" in result.out
    assert "Profile: roles" in result.out and model.roles == ["single", "single", "planner"]
    assert not writes(revit) and not Ledger().recent()


def test_interrupted_turn_releases_lock_and_closes_stage(cli, model, monkeypatch, tmp_path):
    original = ObservedModels.stream
    once = True
    def interrupt(self, *args, **kwargs):
        nonlocal once
        if once:
            once = False
            raise KeyboardInterrupt
        return original(self, *args, **kwargs)
    monkeypatch.setattr(ObservedModels, "stream", interrupt)
    model.script("planner", text_turn("Still here."))
    result = cli("chat", "--json", "--trace", "calls", stdin='{"message":"first"}\n{"message":"second"}\n{"quit":true}')
    assert result.code == 0 and "".join(e.data for e in result.events if e.name == "token") == "Still here."
    assert [e.data["status"] for e in result.events if e.name == "stage"] == ["start", "end", "start", "end"]
    assert [s["state"] for s in result.states].count("ready") == 3
    interrupted, recovered = [json.loads(line) for line in (tmp_path / "calls").read_text().splitlines()]
    assert interrupted["failed"] is True and not recovered.get("failed")


def test_json_matches_direct_engine(cli, local, runner, model, monkeypatch):
    # Pin time and event IDs, as in the host parity fixture. Compare serialized lines without normalization.
    cases.fixed_sources(monkeypatch, plans, questions, tools, captures)
    make_ports = ports.Ports
    monkeypatch.setattr(ports, "Ports", lambda *a, **kw: make_ports(*a, **kw, clock=cases.CLOCK))
    h = Harness(ports.Ports(local), language="en")
    def script():
        model.script("planner", proposal(), text_turn("Card."))
    script()
    expected = runner.run(h.collect(h.message, h.session(), BRIEF))
    script()
    result = cli("run", BRIEF, "--json")
    assert result.code == 0
    assert [line for line in result.out.splitlines() if from_json(line).name != "cli"] == [to_json(e) for e in expected]


def test_trace_matches_calls_and_requests(cli, model, tmp_path):
    trace = tmp_path / "calls.jsonl"
    directory = tmp_path / "requests"
    message = "Project-specific private question"
    for _ in range(2):
        model.script("planner", tool_turn(("list_tools", {})), text_turn("Private reply", usage=USAGE_SHAPES["openai"][0]))
        result = cli("run", message, "--label", "test", "--json", "--trace", str(trace), "--trace-requests", str(directory))
        assert result.code == 0 and result.err.count("contain the conversation") == 1
        rows = [json.loads(s) for s in trace.read_text(encoding="utf-8").splitlines()]
        usage = [e.data for e in result.events if e.name == "usage"]
        assert len(usage) == 2
        for row, event in zip(rows[-2:], usage):
            assert {k: row[k] for k in event} == event
            assert (row["profile"], row["run_label"], row["entry"]) == ("roles", "test", "environment")
            assert row["time"] and row["session_id"] and row["turn"] == 1
    assert len(rows) == 4 and message not in str(rows) and "Private reply" not in str(rows)
    files = [p.read_text(encoding="utf-8") for p in sorted(directory.glob("*.json"))]
    assert [json.loads(f)["request"] for f in files] == model.requests
    assert json.loads(files[1])["reply"] == "Private reply"
    assert cases.FAKE_KEY not in "".join(files) + str(rows)
    assert all("Authorization" not in json.loads(f)["request"] for f in files)


def test_redacts_key_in_inputs_diagnostics_and_dumps(cli, model, tmp_path):
    model.script("planner", tool_turn(("list_tools", {})), text_turn("ok"))
    result = cli("run", "Remember " + cases.FAKE_KEY, "--trace", "calls", "--label", cases.FAKE_KEY,
                 "--trace-requests", "requests", "--debug", "--json")
    assert result.code == 0 and all(cases.FAKE_KEY not in p.read_text(encoding="utf-8")
                                    for p in [tmp_path / "calls", *(tmp_path / "requests").glob("*.json")])
    result = cli("run", "hi", "--models", cases.FAKE_KEY, "--json", "--debug")
    assert result.code == 2 and "Traceback" in result.err


def test_json_tokens_redact_another_entry_across_three_deltas(cli, model, tmp_path, monkeypatch):
    key = "test-only-secondary-secret"
    monkeypatch.setenv("EXAMPLE_OTHER_KEY", key)
    (tmp_path / "models.yml").write_text(
        "models:\n"
        "  main: {base_url: https://fake.example/v1, model: main, api_key_env: LLM_API_KEY}\n"
        "  other: {base_url: https://fake.example/v1, model: other, api_key_env: EXAMPLE_OTHER_KEY}\n"
        "roles: {planner: main}\n", encoding="ascii")
    model.pieces = 3
    model.script("planner", text_turn("[" + key + "] test-"))
    result = cli("run", "hello", "--json")
    assert result.code == 0
    assert "".join(e.data for e in result.events if e.name == "token") == "[[redacted]] test-"
    assert key not in result.out + result.err


def test_json_token_boundaries_when_prefix_is_harmless(capsys):
    from revit_harness.console import Output
    from revit_harness.trace import Redactor
    output = Output(SimpleNamespace(json=True, debug=False), Redactor("test-only-secondary-secret"))
    events = [Event("token", v) for v in ("a test-", "only-", "example\ud800", "test-")]
    events += [Event("done", None), Event("token", "tail test-")]
    for event in events:
        output.event(event)
    output.end_text()
    assert capsys.readouterr().out.splitlines() == [to_json(e) for e in events]


def test_build_returns_shared_ports_redactor_and_trace(cli, tmp_path, revit, monkeypatch):
    monkeypatch.setenv("REVIT_BRIDGE_TOKEN", "fake-bridge-token")
    options = SimpleNamespace(models=None, harness=None, profile="single", lang="en", host="127.0.0.1",
                              port=revit.port, allow_http=False, trace=tmp_path / "calls", trace_requests=None)
    h, redactor, trace = build(options)
    assert (h.profile.name, h.language) == ("single", "en")
    assert redactor.keys == {cases.FAKE_KEY, "fake-bridge-token"}
    assert trace.redactor is redactor and h.ports.call_log is h.ports.models.trace is trace
    assert trace.path == tmp_path / "calls" and not revit.requests


def test_first_plan_card_only(cli, model, revit):
    model.script("planner", tool_turn(("set_plan", {"steps": cases.STEPS})), proposal(step_id="wall"), text_turn("Card"))
    model.script("supervisor", json_turn(cases.DONE))
    result = cli("run", BRIEF, "--yes", "--json")
    assert result.code == 0 and len(writes(revit)) == 1 and len(Ledger().recent()) == 1
    state, = [s for s in result.states if s["state"] == "plan"]
    assert "first card" in state["note"] and [s["status"] for s in state["plan"]["steps"]] == ["done", "pending"]


def test_event_unicode_and_ordered_multiple_answers():
    assert from_json(to_json(Event("token", "\u5899\ud800"))) == Event("token", "\u5899\ufffd")
    assert "\\u5899" not in to_json(Event("token", "\u5899"))
    q = questions.DesignerForm.model_validate({"questions": [
        {**cases.FORM["questions"][0], "multiple": True},
        {**cases.FORM["questions"][0], "id": "other"}]}).event()
    assert answers_for(q, ["2,1", "elsewhere"]) == {"ask_id": q["ask_id"], "items": [
        {"id": "level", "label": "L2", "value": 2}, {"id": "level", "label": "L1", "value": 1},
        {"id": "other", "label": "elsewhere", "value": "elsewhere"}]}


# from tests/test_auto_run.py::test_excluded_tool_and_unverified_value_wait_for_click
# from tests/test_auto_run.py::test_host_confirmed_assumptions_even_if_model_claims_approval
# from tests/test_auto_run.py::test_budget_reverts_to_card
# from tests/test_auto_run.py::test_closing_failed_plan_waits_for_click_until_new_request
@pytest.mark.parametrize("reason", ["excluded_tool", "unverified_evidence", "unconfirmed_interpretation",
                                    "not_ready", "step_limit", "previous_failure"])
def test_yes_refuses_without_issuing_confirmation(cli, model, revit, monkeypatch, reason):
    spec = draft()
    if reason == "excluded_tool":
        monkeypatch.setenv("AUTO_RUN_EXCLUDE", "create_wall")
    elif reason == "unverified_evidence":
        spec["parameters"][3]["evidence"] = "estimated"
    elif reason == "unconfirmed_interpretation":
        spec["interpretations"] = [{"param": "height", "text": "Assumed height.", "confirmed": True}]
    elif reason == "not_ready":
        spec["parameters"][0].update(value="missing-level")
    else:
        # Seed the guards after the new designer message resets them.
        original = Session.next_turn
        def seeded(s):
            if reason == "step_limit":
                s.auto_count = 8
            else:
                s.auto_pause_reason = reason
            return original(s)
        monkeypatch.setattr(Session, "next_turn", seeded)
    model.script("planner", proposal(spec), text_turn("Review the card."))
    result = cli("run", BRIEF, "--yes", "--json")
    assert result.code == 6 and any(e.name == "spec" for e in result.events)
    assert reason in result.err
    decision, = [s for s in result.states if s["state"] == "confirmation"]
    assert decision["decision"] == "refused" and decision["reason"] == reason and decision["confirmed_by"] is None
    assert not writes(revit) and not Ledger().recent() and not any(e.name == "execution" for e in result.events)


def test_form_on_terminal_resumes_same_request(cli, model):
    model.script("planner", tool_turn(("ask_designer", cases.FORM)), text_turn("Chose L2."))
    result = cli("run", "Which level?", stdin="2\n", tty=True)
    assert result.code == 0 and "Chose L2." in result.out
    assert "Base level?: L2" in str(model.requests[1])


def test_long_form_caps_visible_message_and_keeps_all_verified_items(cli, model):
    options = [{"label": str(i) * 500, "value": i} for i in range(1, 7)]
    form = {"questions": [{"id": name, "text": "Which options?", "multiple": True, "options": options}
                          for name in ("first", "second", "third")]}
    model.script("planner", tool_turn(("ask_designer", form)), text_turn("Received."))
    result = cli("run", "Choose", tty=True, stdin="1,2,3,4,5,6\n" * 3)
    assert result.code == 0
    message = model.requests[1]["messages"][-1]["content"]
    summary, verified = message.split("\n\n" + roles.ANSWERS_PREFIX + " ")
    assert len(summary) == 8000 and len(json.loads(verified.splitlines()[0])["items"]) == 18


def test_form_limit_counts_browser_utf16_units(cli, model):
    label = "\U0001f642" * 500
    options = [{"label": label, "value": i} for i in range(4)]
    questions = [{"id": str(i), "text": "Choices?", "multiple": True, "options": options} for i in range(2)]
    model.script("planner", tool_turn(("ask_designer", {"questions": questions})), text_turn("Received."))
    result = cli("run", "Choose", tty=True, stdin="1,2,3,4\n" * 2)
    assert result.code == 0
    summary = model.requests[1]["messages"][-1]["content"].split("\n\n", 1)[0]
    expected = "\n".join(f"{i}. Choices?: " + ", ".join([label] * 4) for i in (1, 2))
    assert summary == expected.encode("utf-16-le")[:16000].decode("utf-16-le", errors="replace")


@pytest.mark.parametrize("supported", [False, True])
def test_yes_form_label_cannot_support_another_binding(cli, model, revit, monkeypatch, supported):
    inspected_messages = []
    inspect = auto.inspect

    def record(card, session, user_message, policy):
        inspected_messages.append(user_message)
        return inspect(card, session, user_message, policy)

    monkeypatch.setattr(auto, "inspect", record)
    card = draft()
    card["parameters"][0]["evidence"] = "L1"
    message = BRIEF if supported else BRIEF.replace("level_name=L1, ", "")
    model.script("planner", tool_turn(("ask_designer", cases.FORM)), proposal(card), text_turn("Review."))
    model.script("supervisor", json_turn(cases.DONE))
    result = cli("run", message, "--yes", "--json", tty=True, stdin="1\n")
    assert "Base level?: L1" in str(model.requests[1])
    assert result.code == (0 if supported else 6)
    assert len(writes(revit)) == len(Ledger().recent()) == int(supported)
    assert inspected_messages and all(message is None for message in inspected_messages)
    if not supported:
        assert "unverified_evidence" in result.err


@pytest.mark.parametrize("bad_index", [0, 1, None], ids=["first-bad", "second-bad", "both-supported"])
def test_yes_stops_at_first_card(cli, model, revit, bad_index):
    cards = [draft(task="First wall"), draft(task="Second wall")]
    if bad_index is not None:
        cards[bad_index]["parameters"][3]["evidence"] = "estimated"
    model.script("planner", tool_turn(*[("propose_spec", {"spec": card}) for card in cards]))
    if bad_index != 0:
        model.script("supervisor", json_turn(cases.DONE))
    result = cli("run", BRIEF, "--yes", "--json")
    assert [e.data["spec"]["task"] for e in result.events if e.name == "spec"] == ["First wall"]
    assert len(writes(revit)) == len(Ledger().recent()) == int(bad_index != 0)
    assert result.code == (6 if bad_index == 0 else 0)
    assert ("unverified_evidence" in result.err) == (bad_index == 0)
    assert not model.left()


def test_yes_refusal_ends_run_before_a_later_form(cli, model, revit):
    card = draft()
    card["parameters"][3]["evidence"] = "estimated"
    model.script("planner", tool_turn(("propose_spec", {"spec": card}), ("ask_designer", cases.FORM)))
    result = cli("run", BRIEF, "--yes", "--json", tty=True, stdin="1\n")
    assert result.code == 6 and "unverified_evidence" in result.err
    assert not any(e.name == "questions" for e in result.events)
    assert len(model.requests) == 1 and not writes(revit) and not Ledger().recent()


@pytest.mark.parametrize("cite_result", [True, False])
def test_yes_wall_from_level_and_type_reads(cli, model, revit, cite_result):
    original = revit.handler
    wall_type = "OST_Walls-TypeA"
    def handler(request):
        if "types.Take(limit)" in request.get("params", {}).get("code", ""):
            return revit.code_result(request["id"], {"Category": "OST_Walls", "Total": 1, "Returned": 1,
                                                     "Items": [{"Family": "Basic", "Name": wall_type, "Id": 9}]})
        return original(request)
    revit.handler = handler

    def wall_from_reads(body):
        reads = [json.loads(m["content"]) for m in body["messages"] if m["role"] == "tool"]
        levels, types = reads
        assert levels["success"] and types["success"]
        wall = draft()
        for binding in wall["parameters"][1:]:
            binding["source"] = "designer"
        wall["parameters"][0].update(value=levels["result"][0]["Name"], source="tool",
                                     evidence=f"result:{levels['evidence_id']}#0.Name" if cite_result else "tool:query:levels")
        wall["parameters"].append({"name": "type_name", "value": types["result"]["Items"][0]["Name"],
                                   "source": "tool", "evidence": f"result:{types['evidence_id']}#Items.0.Name"})
        return proposal(wall)

    model.script("planner", tool_turn(("propose_spec", {"spec": spec_for("query_levels")}),
                                      ("propose_spec", {"spec": spec_for("list_types", category="OST_Walls")})),
                 wall_from_reads)
    if cite_result:
        model.script("supervisor", json_turn(cases.DONE))
    result = cli("run", BRIEF.replace("level_name=L1, ", ""), "--yes", "--json")
    assert not model.left()
    assert result.code == (0 if cite_result else 6)
    assert ("unverified_evidence" in result.err) != cite_result
    rows = Ledger().recent()
    assert sorted(row["confirmed_by"] for row in rows) == sorted(
        ["host:read-only"] * 2 + (["designer:cli-yes"] if cite_result else []))
    assert len(writes(revit)) == int(cite_result)
    assert "/yes" in model.requests[0]["messages"][0]["content"]


def test_python_profile_and_language_overrides(local, runner, model, monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "https://fake.example/v1")
    monkeypatch.setenv("LLM_API_KEY", cases.FAKE_KEY)
    monkeypatch.setenv("LLM_MODEL", "example-model")
    from revit_harness.profiles import BUILTINS
    h = Harness(ports.Ports(local), profile="roles_analyst", language="en")
    session = h.session()
    model.script("single", proposal(), text_turn("Card."))
    first = runner.run(h.collect(h.message, session, "build", profile="single"))
    pending = h.pending(session)
    assert pending == next(e.data["spec"] for e in first if e.name == "spec") and pending["language"] == "en"
    pending["task"] = "edited after delivery"
    assert h.pending(session)["task"] != pending["task"]
    model.script("supervisor", json_turn(cases.DONE))
    second = runner.run(h.collect(h.confirm, session, profile=BUILTINS["roles"], language="zh"))
    assert second[0].name == "execution" and h.pending(session) is None and session.language == "zh"
    assert h.profile.name == "roles_analyst" and h.language == "en"


def test_profile_repair_uses_actual_entry_in_trace(cli, tmp_path, model, monkeypatch):
    from tests.parity_cases import MODELS
    import yaml
    (tmp_path / "models.yml").write_text(yaml.safe_dump(MODELS), encoding="ascii")
    (tmp_path / "harness.yml").write_text(
        "profiles: {tuned: {base: roles_analyst, escalate: {analyst: eyes}}}\ndefault: tuned\n")
    monkeypatch.setenv("R2B_FAKE_KEY", cases.FAKE_KEY)
    model.script("analyst", text_turn("invalid"), json_turn({"route": "chat", "note": "Hello"}))
    result = cli("run", "Hi", "--trace", "calls", "--trace-requests", "requests", "--json")
    assert result.code == 0 and result.states[0]["profile"] == "tuned"
    rows = [json.loads(line) for line in (tmp_path / "calls").read_text(encoding="utf-8").splitlines()]
    assert [(r["role"], r["entry"], r["model"]) for r in rows] == [
        ("analyst", "main", "main-model"), ("analyst", "eyes", "vision-model")]
    assert all(r["profile"] == "tuned" for r in rows)
    assert [json.loads(p.read_text(encoding="utf-8"))["request"] for p in
            sorted((tmp_path / "requests").glob("*.json"))] == model.requests


def test_json_usage_and_configuration_errors_stay_on_their_channels(cli):
    result = cli("run", "hello", "--models", "absent", "--json")
    assert result.code == 2 and [e.name for e in result.events] == ["cli"] and result.err
    result = cli("chat", "--json", stdin='{"confirm":"false"}\n{"confirm":true}\n{"quit":true}')
    assert result.code == 0 and [s["state"] for s in result.states].count("invalid") == 2


@pytest.mark.parametrize("shell", ["powershell", "bash", "python"])
def test_readme_commands(shell, cli, monkeypatch, tmp_path):
    """Execute the documented snippets unchanged against an HTTP mock and the TCP fixture."""
    import os
    import re
    import shlex
    import shutil
    import subprocess
    root = Path(__file__).resolve().parents[1]
    section = (root / "README.md").read_text(encoding="utf-8").split("## Command line\n")[1].split("## Configuration")[0]
    snippet = re.search(r"^```" + shell + r"\n(.*?)^```", section, re.M | re.S)[1]
    if shell == "python":
        assert len(snippet.splitlines()) == 12
        command = [sys.executable, "-c", snippet]
    elif shell == "bash" and os.name == "nt":
        # Native Windows can execute the example's argv/env even without a POSIX shell.
        command = shlex.split(snippet.replace("\\\n", ""))
    else:
        exe = shutil.which(shell) or (shutil.which("pwsh") if shell == "powershell" else None)
        if not exe:
            pytest.skip(f"{shell} is unavailable on this platform")
        command = [exe, "-NoProfile", "-Command", snippet] if shell == "powershell" else [exe, "-c", snippet]
    monkeypatch.setenv("XAI_API_KEY", cases.FAKE_KEY)
    monkeypatch.setenv("XAI_MODEL", "example-model")
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    for key in ("LLM_MODEL", "LLM_API_KEY", "LLM_BASE_URL"):
        if shell != "python":
            monkeypatch.delenv(key)
    if shell == "bash" and os.name == "nt":
        while command and "=" in command[0]:
            name, value = command.pop(0).split("=", 1)
            monkeypatch.setenv(name, os.path.expandvars(value))
    # Install the mock in the child interpreter before the console script imports the transport.
    (tmp_path / "sitecustomize.py").write_text(
        "import httpx\nfrom tests.fake_model import RoleScriptedModel, text_turn\n"
        "fake = RoleScriptedModel()\nfake.script('planner', text_turn('Two levels.'))\n"
        "client = httpx.AsyncClient\n"
        "httpx.AsyncClient = lambda *a, **kw: client(*a, **kw, transport=fake.transport)\n",
        encoding="ascii")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(tmp_path), str(root)]))
    result = subprocess.run(command, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
    assert cases.FAKE_KEY not in result.stdout + result.stderr
    assert result.returncode == 0 and "Two levels." in result.stdout, result.stderr


def test_trace_request_retry(cli, monkeypatch, tmp_path):
    from tests.fake_model import FakeModel
    from tests.test_llm_usage import use_model
    fake = use_model(monkeypatch, FakeModel([text_turn("Done.")], refuse_usage_option=True))
    result = cli("run", "read", "--trace", "calls", "--trace-requests", "requests")
    assert result.code == 0
    records = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((tmp_path / "requests").glob("*.json"))]
    assert [r["request"] for r in records] == fake.refused + fake.requests
    assert [r["reply"] for r in records] == ["", "Done."]
    assert len((tmp_path / "calls").read_text(encoding="utf-8").splitlines()) == 1
    assert cases.FAKE_KEY not in str(records)


def test_argument_error_is_redacted_json(cli):
    result = cli("run", "read", "--json", "--lang", cases.FAKE_KEY)
    assert result.code == 2 and len(result.events) == 1 and result.err


def test_sigint_in_tool_preserves_an_answer_for_each_id(cli, model, monkeypatch):
    import signal
    import asyncio
    from revit_harness import turn
    async def cancel_tool(*args, **kwargs):
        signal.raise_signal(signal.SIGINT)
        await asyncio.sleep(0)
        pytest.fail("Tool continued after interrupt")
    monkeypatch.setattr(turn, "call_tool", cancel_tool)
    model.script("planner", tool_turn(("list_tools", {}), ("query", {"kind": "levels"})), text_turn("Recovered"))
    result = cli("chat", "--json", stdin='{"message":"levels?"}\n{"message":"again"}\n{"quit":true}')
    assert result.code == 0 and any(s["state"] == "cancelled" for s in result.states)
    messages = model.requests_of("planner")[1]["messages"]
    assert [m["tool_call_id"] for m in messages if m["role"] == "tool"] == ["call_0", "call_1"]
    assert all(json.loads(m["content"])["error"] == "turn_interrupted" for m in messages if m["role"] == "tool")


def test_responses_trace_matches_provider(cli, provider, tmp_path):
    (tmp_path / "models.yml").write_text(
        "models: {main: {base_url: https://fake.example/v1, model: response-model, api_key_env: LLM_API_KEY, api: responses}}\n"
        "roles: {planner: main}\n", encoding="ascii")
    provider.replies.append({"status": "completed", "output": [
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "OK"}]}]})
    result = cli("run", "Test", "--trace-requests", "requests")
    assert result.code == 0
    dump = (tmp_path / "requests/000001.json").read_text(encoding="utf-8")
    assert json.loads(dump) == {"request": provider.sent[0]["body"], "reply": "OK"}
    assert provider.sent[0]["authorization"] not in dump and cases.FAKE_KEY not in dump
