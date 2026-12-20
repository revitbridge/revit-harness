"""Turn behavior through the caller-facing driver and the local fake add-in."""
from contextlib import aclosing
from pathlib import Path
import pytest
from revit_harness import llm, models, ports
from revit_harness.engine import Harness, TurnOptions
from revit_harness.errors import ApiError
from revit_harness.events import Event
from revit_harness.profiles import Budget, HarnessProfile
from tests.fake_model import FAKE_KEY, text_turn


@pytest.fixture
def harness(local, monkeypatch):
    monkeypatch.setenv("R2B_FAKE_KEY", FAKE_KEY)
    library = models.parse_models({"models": {"main": {"base_url": "https://fake.example/v1", "model": "main-model",
                                                     "api_key_env": "R2B_FAKE_KEY"}}, "roles": {"planner": "main"}}, Path("models.yml"))

    def make(base="lean", *, budget=Budget(), options=TurnOptions(), **dependencies):
        dependencies.setdefault("call_log", ports.MemoryCallLog())
        return Harness(ports.Ports(local, ports.FileModels(library), **dependencies),
                       profile=HarnessProfile("test", base, budget=budget), options=options)
    return make


def data(events, name):
    return [event.data for event in events if event.name == name]


def test_embedded_short_secret_warns_without_registering_or_rejecting_its_echo(harness):
    """Mutation: warn on every read or only once ever, retain a short key, or exempt an eight-character key."""
    supplied = ["fake007", "fake-key"]
    h = harness(secrets=lambda: supplied)
    with pytest.warns(UserWarning, match="Ports.secrets.*too short") as notes:
        known = h.ports.known_secrets()
        supplied.reverse()
        assert h.ports.known_secrets() == known
        supplied.append("fake-rotated-key")
        assert "fake-rotated-key" in h.ports.known_secrets()
        supplied.pop()
        assert h.ports.known_secrets() == known
    assert len(notes) == 2
    assert all("fake007" not in str(note.message) for note in notes)
    assert "fake007" not in known and "fake-key" in known
    assert not llm.has_credential("view fake007", "fake007") and llm.has_credential("view fake-key", "fake-key")


def test_unattended_confirm_cannot_run_a_prepared_derived_write(harness, runner, revit):
    """M2: bypass the unattended gate by confirming a derived card prepared in person mode."""
    from revit_bridge.evidence.ledger import Ledger

    h = harness()
    session = h.session()
    prepared = runner.run(h.collect(h.prepare_call, session, "create_level", {"name": "L3", "elevation": 3000},
                                    derived=["elevation"]))
    assert data(prepared, "spec")
    before = len(revit.requests)
    with pytest.raises(ApiError) as exc:
        runner.run(h.collect(h.confirm, session, unattended=True))
    assert exc.value.payload["error"] == "lean_needs_person"
    assert len(revit.requests) == before and not Ledger().recent()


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


def test_unconfigured_model_is_an_error_event(local, runner, monkeypatch):
    for name in ("LLM_API_KEY", "LLM_MODEL", "LLM_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    h = Harness(ports.Ports(local))
    assert not runner.run(h.ports.models.resolve("planner")).llm.configured
    s = h.session()
    assert runner.run(h.collect(h.message, s, "Hi")) == [Event("error", {"detail": "No model configured for the planner."})]
    assert not s.bridge_turn.locked()
    monkeypatch.setenv("LLM_BASE_URL", "invalid")
    with pytest.raises(llm.LLMError) as exc:
        runner.run(h.ports.models.resolve("planner"))
    assert exc.value.status == 400
