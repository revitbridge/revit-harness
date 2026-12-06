"""Replay complete turns against the request bodies and SSE events recorded from the host."""
import hashlib
import json
import logging
from pathlib import Path

import pytest

from revit_harness import captures, models, plans, ports, profiles, questions, tools
from revit_harness.engine import Harness
from revit_harness.events import to_sse
from tests import parity_cases as cases
from tests.looker_model import looker_model, model, reviewer_model, scout_model
from tests.test_tools import spec_for

GOLD = json.loads(Path(__file__).with_name("host_parity_golden.json").read_text(encoding="utf-8"))


def test_golden_manifest():
    names = [f"{mode}/{kind}" for mode, kind in cases.CASES]
    assert GOLD["header"] == {"host_commit": "c35d5c8", "scenarios": [
        {"name": name, "source": cases.RECIPES[kind]} for name, (_, kind) in zip(names, cases.CASES)]}
    assert list(GOLD["recordings"]) == names


@pytest.mark.parametrize(("mode", "kind"), cases.CASES, ids=["/".join(case) for case in cases.CASES])
def test_matches_host(mode, kind, local, runner, looker_model, monkeypatch, caplog):
    monkeypatch.setenv("R2B_FAKE_KEY", cases.FAKE_KEY)
    cases.fixed_sources(monkeypatch, plans, questions, tools, captures)
    log = ports.MemoryCallLog()
    library = models.parse_models(cases.MODELS, Path("models.yml"))
    registry = profiles.parse_harness({"profiles": cases.PROFILES}, Path("harness.yml"))
    h = Harness(ports.Ports(local, ports.FileModels(library), log, cases.CLOCK), profile=mode, harness=registry,
                options=ports.TurnOptions(entry=ports.Entry.web()))
    s = h.session()
    cases.seed_session(s, kind)
    message = cases.script(looker_model, mode, kind, spec_for)
    caplog.set_level(logging.DEBUG)
    turns = [runner.run(h.collect(h.message, s, message))]
    if kind == "confirm":
        turns.append(runner.run(h.collect(h.confirm, s)))
    if kind == "questions":
        form, = [e.data for e in turns[0] if e.name == "questions"]
        turns.append(runner.run(h.collect(h.message, s, "1. Base level? L1", answers=cases.answer(form))))
    if kind == "use_workflow":
        turns.append(runner.run(h.collect(h.message, s, cases.WORKFLOW_FOLLOWUP)))
    expected = GOLD["recordings"][f"{mode}/{kind}"]
    assert not looker_model.left()
    assert [cases.canonical(body).encode("utf-8") for body in looker_model.requests] == [
        body.encode("utf-8") for body in expected["requests"]]
    assert cases.canonical([[[e.name, e.data] for e in turn] for turn in turns]) == cases.canonical(expected["turns"])
    assert [hashlib.sha256("".join(map(to_sse, turn)).encode()).hexdigest() for turn in turns] == expected["sse_sha256"]
    if kind == "confirm":
        assert cases.FAKE_KEY not in repr(turns) + repr(log.rows) + caplog.text + repr(local.ledger.recent())
    if kind == "looker":
        # from tests/test_looker.py::test_described_pictures_and_private_handoff
        sent = looker_model.requests_of("planner")[0]["messages"][-1]
        assert s.history[0] == sent and "Walls on the left." in sent["content"]
    if kind == "pass":
        # from tests/test_reviewer.py::test_pass_only_adds_the_review_frames
        pos = next(i for i, e in enumerate(turns[0]) if e.name == "spec")
        assert turns[0][pos - 1].data == {"verdict": "pass", "note": "Looks right."}
    if kind == "revise":
        # from tests/test_reviewer.py::test_one_send_back_closes_calls_and_only_releases_the_second_card
        card, = [e.data["spec"] for e in turns[0] if e.name == "spec"]
        assert card["task"] == "Second wall" and s.spec == card
        review, = [e.data for e in turns[0] if e.name == "review"]
        assert review == {"verdict": "revise", "note": "Check the wall.", "sent_back": True}
