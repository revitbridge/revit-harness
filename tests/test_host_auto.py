"""Replay the host's run=auto requests at the HTTP transport boundary."""
import json
from pathlib import Path

import pytest

from revit_harness import captures, models, plans, ports, questions, tools
from revit_harness.engine import Harness
from tests import parity_cases as cases
from tests.reviewer_model import model
from tests.test_tools import spec_for


GOLD = json.loads(Path(__file__).with_name("host_auto_golden.json").read_text(encoding="utf-8"))


def test_manifest():
    names = ["/".join(case) for case in cases.AUTO_CASES]
    assert GOLD["header"] == {"host_commit": "c35d5c8", "scenarios": names}
    assert list(GOLD["recordings"]) == names


@pytest.mark.parametrize(("mode", "kind"), cases.AUTO_CASES)
def test_host_auto(mode, kind, model, local, runner, monkeypatch):
    cases.fixed_sources(monkeypatch, plans, questions, tools, captures)
    monkeypatch.setenv("R2B_FAKE_KEY", cases.FAKE_KEY)
    library = models.parse_models(cases.MODELS, Path("models.yml"))
    h = Harness(ports.Ports(local, ports.FileModels(library), clock=cases.CLOCK), profile=mode,
                options=ports.TurnOptions(entry=ports.Entry.web(), unattended=True))
    session = h.session()
    bodies = cases.capture_wire(model)
    message = cases.auto_script(model, mode, kind, spec_for)
    turn = runner.run(h.collect(h.message, session, message))
    expected = GOLD["recordings"][f"{mode}/{kind}"]
    frames = [[e.name, e.data] for e in turn]
    if kind != "read":
        end = next(i for i, event in enumerate(turn) if event.name == "spec")
        assert [e.name for e in turn[end + 1:]] == ["stage", "done"]
        assert json.loads(session.history[-1]["content"]) == {"error": "card_pending"}
        assert session.history[-1]["tool_call_id"] == session.history[-3]["tool_calls"][1]["id"]
        frames = frames[:end + 1]
    assert frames == expected["events"]
    if kind == "accepted":
        assert len(bodies) == len(expected["requests"]) - 1
        report = runner.run(h.collect(h.confirm, session))
        assert any(e.name == "execution" and e.data["success"] for e in report)
        assert model.roles[-1] == "supervisor"
    assert not model.left()
    assert [b.encode("utf-8") for b in bodies] == [b.encode("utf-8") for b in expected["requests"]]
