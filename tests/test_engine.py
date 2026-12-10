"""Turn behavior through the caller-facing driver and the local fake add-in."""
import asyncio
import threading
from contextlib import aclosing
from pathlib import Path
from types import SimpleNamespace

import pytest
from revit_bridge.spec.gate import GateError

from revit_harness import llm, models, ports
from revit_harness.driver import outcome
from revit_harness.engine import Harness, TurnOptions
from revit_harness.errors import ApiError
from revit_harness.events import Event
from revit_harness.local import LocalRevit
from revit_harness.profiles import Budget, HarnessProfile
from revit_harness.trace import Redactor
from tests.fake_revit import WALL
from tests.fake_model import FAKE_KEY, text_turn, tool_turn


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


def test_message_length_checked_before_turn_lock(harness, runner, model):
    h = harness()
    s = h.session()
    with s.bridge_turn, pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.message, s, "x" * 8001))
    assert (caught.value.status, caught.value.payload["error"]) == (422, "invalid_message")
    assert s.turns == 0 and not model.requests
    model.script("planner", text_turn("OK"))
    assert runner.run(h.collect(h.message, s, "x" * 8000))[-1] == Event("done", None)


@pytest.mark.parametrize("text", ["", " \t\r\n"])
def test_empty_message_rejected_before_lock(harness, runner, text):
    h = harness()
    s = h.session()
    with s.bridge_turn, pytest.raises(ApiError) as exc:
        runner.run(h.collect(h.message, s, text))
    assert exc.value.status == 422 and exc.value.payload == {"error": "invalid_args", "message": "message is empty"}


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


def test_single_cancel_during_confirm_issue_retires_token(harness, runner, monkeypatch, revit):
    h = harness()
    s = h.session()
    gate = h.ports.revit.gate
    issue = gate.issue
    release = threading.Event()

    async def exercise():
        await h.collect(h.prepare_call, s, "create_wall", WALL)
        loop = asyncio.get_running_loop()
        issuing = asyncio.Event()

        def delayed(*args, **kwargs):
            loop.call_soon_threadsafe(issuing.set)
            assert release.wait(5)
            return issue(*args, **kwargs)

        monkeypatch.setattr(gate, "issue", delayed)
        worker = asyncio.create_task(h.collect(h.confirm, s))
        try:
            await asyncio.wait_for(issuing.wait(), 3)
            worker.cancel()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await worker

    runner.run(exercise())
    assert not any("Wall.Create(document" in r.get("params", {}).get("code", "") for r in revit.requests)
    token, = gate._tokens
    with pytest.raises(GateError, match="already redeemed"):
        gate.verify(token)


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


def test_only_turn_options_accept_direct_run_limit():
    with pytest.raises(TypeError, match="direct_run_limit"):
        LocalRevit(direct_run_limit=1)
    with pytest.raises(ValueError, match="direct_run_limit"):
        TurnOptions(direct_run_limit=-1)


def test_caller_owns_binding_and_concurrent_scopes(local, runner):
    barrier = asyncio.Barrier(2)

    class IsolatedModels:
        async def resolve(self, role):
            return llm.ModelTarget(llm.LLMSettings("https://fake.example", role, FAKE_KEY))

        async def stream(self, target, context, **kwargs):
            await barrier.wait()
            yield (await asyncio.to_thread(ports.current)).revit.scope

    other = LocalRevit()
    other.scope = "other"
    first, second = [Harness(ports.Ports(device, IsolatedModels()), profile="lean") for device in (local, other)]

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


def test_seconds_budget(harness, runner, model):
    now = 100.0
    h = harness("lean", budget=Budget(seconds=10), clock=SimpleNamespace(monotonic=lambda: now))

    def first(body):
        nonlocal now
        now += 10
        return tool_turn(("query", {"kind": "levels"}))

    model.script("planner", first)
    out = runner.run(h.collect(h.message, h.session(), "levels?"))
    assert len(model.requests) == 1 and "seconds = 10" in out[-1].data["detail"]
    assert data(out, "usage")[0]["ms"] == 10000


@pytest.mark.parametrize("language,head", [("en", "Output limit used up"), ("zh", "已用完输出额度")])
def test_output_limit_and_port_advice(harness, runner, model, language, head):
    h = harness("lean", options=TurnOptions(llm_max_tokens=712),
                limit_advice=lambda t: f"advice({t.model},{t.max_tokens})")
    model.script("planner", {"finish": "length"})
    out = runner.run(h.collect(h.message, h.session(), "Hi", language=language))
    assert len(model.requests) == 1 and model.requests[0]["max_tokens"] == 712
    assert out[-1].name == "error"
    assert head in out[-1].data["detail"] and out[-1].data["detail"].endswith("advice(main-model,712)")


def test_outcome_without_transport(harness, runner, model):
    h = harness()
    s = h.session()
    model.script("planner", tool_turn(("run", {"tool": "create_wall", "params": WALL, "task": "Wall"}), content="Ready."))
    events = runner.run(h.collect(h.message, s, "Build a wall."))
    redactor = Redactor(FAKE_KEY)
    card, = data(events, "spec")
    assert outcome(h, s, iter(events), redactor=redactor) == {
        "session_id": s.session_id, "state": "card", "text": "Ready.", "card": card}
    errors = [Event("error", {"detail": "Earlier failure"}), Event("error", {"detail": FAKE_KEY})]
    assert outcome(h, s, errors, redactor=redactor) == {
        "session_id": s.session_id, "state": "error", "text": "[redacted]", "code": "turn_error",
        "errors": [{"detail": "Earlier failure"}, {"detail": "[redacted]"}]}
