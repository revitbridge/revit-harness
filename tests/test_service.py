"""Contracts shared by all three clients."""
import asyncio
import threading
import pytest
from revit_bridge.evidence.ledger import Ledger
from revit_bridge.spec.gate import GateError
from revit_bridge.spec.models import projection_hash

from revit_harness.errors import ApiError, TURN_ERROR_CODES
from revit_harness.service import CANCEL_RETRY_SECONDS, Approvals, Service
from tests.fake_model import tool_turn
from tests.test_command_line import writes
from tests.test_engine import harness
from tests.test_lean import PARAMS, counts, run
from tests.test_mcp_server import anyio_backend


def test_unattended_service_refuses_a_pending_derived_write_before_engine_confirm(harness, runner, revit):
    """M2d: let a pending derived card pass the service's unattended approval decision."""
    service = Service(harness(), Approvals("person"))

    async def exercise():
        result = await completed(service.call("create_level", {"name": "L3", "elevation": 6000},
                                              derived=["elevation"], dry_run=True))
        sid = result["session_id"]
        revit.requests.clear()
        service.unattended = True
        decision = {"allowed": False, "reason": "lean_needs_person"}
        assert (await service.thread_status(sid))["card"]["confirm"] == decision
        assert (await completed(service.approval_respond(sid, "approve")))["confirm"] == decision
        assert service.has_pending_card(sid) and not revit.requests and not Ledger().recent()

    runner.run(exercise())


def test_unattended_call_reports_selection_target(harness, runner, revit):
    service = Service(harness(), "unattended")

    async def exercise():
        frames = [f async for f in service.call("move_elements", {"x": 50, "y": 0, "z": 0})]
        result = frames[-1]["data"]
        assert result["code"] == "selection_target"
        assert result["refusal"] == "selection_target"
        assert not revit.requests and not Ledger().recent()

    runner.run(exercise())


async def completed(stream):
    frames = [f async for f in stream]
    assert frames[-1]["event"] == "turn_completed"
    return frames[-1]["data"]


def test_selection_bound_before_token(harness, runner, model, revit, selection):
    change = "empty"
    h = harness()
    service = Service(h, "person")
    sid = runner.run(service.thread_start())["thread_id"]
    model.script("planner", tool_turn(run({}, "delete_selected")))
    proposed = runner.run(completed(service.turn_start(sid, "Delete the selected elements.")))
    card = proposed["card"]
    assert card["selection_count"] == 2 and "Selected elements: 2" in card["card"]
    assert card["card_id"] == projection_hash(card["spec"])
    selection.update({
        "reordered": {"ids": ["43", "42"]}, "ids": {"ids": ["42", "44"]},
        "document": {"document_id": "doc-2"}, "empty": {"ids": [], "count": 0},
    }[change])
    result = runner.run(completed(service.approval_respond(sid, "approve", card["card_id"])))
    deletes = [r for r in revit.requests if "document.Delete(selected)" in r.get("params", {}).get("code", "")]
    assert result["code"] == "selection_changed" and result["code"] in TURN_ERROR_CODES
    assert "execution" not in result and not deletes and not Ledger().recent()
    assert not h.ports.revit.gate._tokens
    assert "card" not in runner.run(service.thread_status(sid))
    assert runner.run(completed(service.approval_respond(sid, "approve")))["code"] == "not_ready"
    with pytest.raises(ApiError) as repeat:
        runner.run(h.collect(h.confirm, h.find_session(sid)))
    assert repeat.value.payload["error"] == "not_ready"


@pytest.mark.parametrize("tool,params", [
    ("mirror_elements", {"axis_start_x": 0, "axis_start_y": 0, "axis_end_x": 100, "axis_end_y": 0}),
])
def test_reviewed_direct_call_keeps_5000_live_ids(harness, runner, selection, tool, params):
    """Mutation: count the ID record or its bound parameter against the card at proposal or status."""
    ids = list(range(1000000, 1005000))
    selection.update(ids=list(map(str, ids)), count=len(ids))
    service = Service(harness(), "person")
    result = runner.run(completed(service.call(tool, params, dry_run=True)))
    card = result["card"]
    assert card["selection_count"] == 5000 and card["spec"]["selection"]["element_ids"] == ids
    binding, = [p for p in card["spec"]["parameters"] if p["name"] == "element_ids"]
    assert binding["evidence"] == "tool:current_selection" and binding["value"] == ",".join(map(str, ids))
    assert "4,980 more; 5,000 from the current selection" in card["card"]
    assert card["card_id"] == projection_hash(card["spec"])
    assert runner.run(service.thread_status(result["session_id"]))["card"] == card
    h = service.harness
    with pytest.raises(ApiError) as refused:
        runner.run(h.collect(h.confirm, h.find_session(result["session_id"]), unattended=True))
    assert refused.value.payload["error"] == "lean_needs_person" and not h.ports.revit.gate._tokens


def test_cancel_during_gate_issue_retires_late_token(harness, runner, monkeypatch, revit):
    service = Service(harness(), "person")
    gate = service.harness.ports.revit.gate
    issue = gate.issue
    issuing, release, issued = threading.Event(), threading.Event(), threading.Event()

    def delayed(*args, **kwargs):
        issuing.set()
        assert release.wait(5)
        confirmation = issue(*args, **kwargs)
        issued.set()
        return confirmation

    async def exercise():
        sid = (await completed(service.call("create_wall", PARAMS, dry_run=True)))["session_id"]
        monkeypatch.setattr(gate, "issue", delayed)
        worker = asyncio.create_task(completed(service.approval_respond(sid, "approve")))
        try:
            assert await asyncio.to_thread(issuing.wait, 3)
            assert service.cancel_turn(sid)
            await asyncio.sleep(2 * CANCEL_RETRY_SECONDS)
        finally:
            release.set()
        assert (await worker)["code"] == "turn_interrupted"
        assert service.has_pending_card(sid) and not writes(revit)

    runner.run(exercise())
    assert issued.wait(3)
    token, = gate._tokens
    with pytest.raises(GateError, match="already redeemed"):
        gate.verify(token)


def test_has_thread_does_not_touch_create_or_resurrect(harness, runner, monkeypatch):
    h = harness()
    service = Service(h)
    monkeypatch.setattr("revit_harness.session.MAX_SESSIONS", 1)
    sid = runner.run(service.thread_start())["thread_id"]
    session = h.find_session(sid)
    session.last_active -= 10
    before = session.last_active
    assert service.has_thread(sid) and session.last_active == before
    assert not service.has_thread("missing") and len(h._sessions._sessions) == 1
    runner.run(service.thread_start())
    assert not service.has_thread(sid)  # The evicted session still has a strong reference here.
    sid = runner.run(service.thread_start())["thread_id"]
    h.find_session(sid).last_active = 0
    assert not service.has_thread(sid)
