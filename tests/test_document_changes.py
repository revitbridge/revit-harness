"""Wire measurements and mutations of the document-change protocol."""
import json
from collections import Counter
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from revit_bridge.evidence.ledger import Ledger
from revit_bridge.execution import DOCUMENT_PROBE
from revit_bridge.mention_cache import DOCUMENT_STAMP
from revit_bridge.snapshot.query import LEVELS_CODE
from revit_bridge.spec.models import projection_hash

from revit_harness.cards import stored_spec
from revit_harness.confirm_reads import ConfirmReads
from revit_harness.document_changes import read_status
from revit_harness.errors import ApiError
from revit_harness.lean_context import Reads
from revit_harness.service import Service
from revit_harness.snapshots import VIEW_CODE, batch_snapshots, project_snapshot
from tests.fake_model import text_turn, tool_turn
from tests.fake_revit import LEVELS_RESULT, SNAPSHOT_RESULT, WALL, model_handler, with_check_code
from tests.test_assistant_selection import read_positions
from tests.test_engine import data, harness
from tests.test_lean import run
from tests.test_mcp_server import anyio_backend, call, connect, server
from tests.test_service import completed
from tests.test_snapshot_reuse import levels
from tests.test_write_code import ARGS, MARK


STATE = "get_document_state"
CHANGES = "get_document_changes"
CAPS = "get_bridge_capabilities"
CODE = "send_code_to_revit"
FLOOR = {"type_name": "Generic slab", "level_name": "L1", "x": 0, "y": 0, "width": 1000, "length": 2000}


def snapshots(fake):
    return sum("CategoryNames" in r["params"].get("code", "") for r in fake.requests)


def floors(fake):
    original = fake.handler

    def handle(request):
        code = request.get("params", {}).get("code", "")
        if code.startswith("var types = ") and "typeof(FloorType)" in code:
            return fake.code_result(request["id"], [{"Name": "Generic slab", "Id": 10}])
        if "Exists = exists" in code:
            return fake.code_result(request["id"], [{"Id": 4242, "Exists": True, "Matches": True, "Category": "Floors"}])
        return original(request)

    fake.handler = handle


def change_snapshot_fingerprint(fake, field):
    original = fake.handler
    document = SNAPSHOT_RESULT["Document"]
    levels = LEVELS_RESULT
    if field == "title":
        document = {**document, "Title": "Renamed project"}
    else:
        levels = [levels[0], {**levels[1], "ElevationMm": 3700.}]

    def edited(request):
        code = request["params"].get("code", "")
        if "CategoryNames" in code:
            return fake.code_result(request["id"], {**SNAPSHOT_RESULT, "Document": document, "Levels": levels})
        if code == DOCUMENT_PROBE:
            return fake.code_result(request["id"], document)
        if code == LEVELS_CODE:
            return fake.code_result(request["id"], levels)
        return original(request)

    fake.handler = edited


def confirm(h, runner, session):
    receipt, = data(runner.run(h.collect(h.confirm, session)), "execution")
    assert receipt["success"] and receipt["validation"]["passed"], receipt
    return receipt


@pytest.mark.parametrize("watch", [False, True])
@pytest.mark.parametrize("kind", ["wall", "code"])
def test_document_switch_in_the_write_request_skips_body(watch, kind, harness, runner, revit):
    """Mutation: check the document only before sending approved pack or client-written code."""
    revit.document_changes = watch
    h = harness()
    session = h.session()
    original = with_check_code(revit.handler)
    marker = "Wall.Create(" if kind == "wall" else MARK
    bodies = []

    def model(request):
        code = request["params"].get("code", "")
        if code == DOCUMENT_STAMP:
            return revit.code_result(request["id"], {"document": revit.document_id})
        if request["method"] == CODE and marker in code:
            bodies.append(code)
        return original(request)

    revit.handler = model
    if kind == "wall":
        runner.run(h.collect(h.prepare_call, session, "create_wall", WALL))
    else:
        runner.run(h.collect(h.prepare_code, session, ARGS))
    spec = h.pending(session)
    assert spec["snapshot_document_id"] == "doc-1" and spec["snapshot_fingerprint"]
    assert ("snapshot_document_state" in spec) == watch
    original_answer = revit._answer

    def switched_on_arrival(request):
        if marker in request["params"].get("code", ""):
            revit.switch_document()
        return original_answer(request)

    revit._answer = switched_on_arrival
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.confirm, session))
    assert caught.value.payload["error"] == "card_changed"
    assert not bodies and not h.pending(session)
    row = Ledger().get(caught.value.payload["evidence_id"])
    assert row["success"] is False and h.ports.revit.store.load(ARGS["name"]) is None


@pytest.mark.parametrize("watch", [False, True])
def test_client_code_binds_the_current_project_and_refuses_a_preconfirm_switch(watch, harness, runner, revit):
    """Mutation: omit legacy code-card identity or reuse the previously active project when proposing code."""
    revit.document_changes = watch
    h = harness()
    original = with_check_code(revit.handler)

    def in_project(request):
        if request["params"].get("code") == DOCUMENT_STAMP:
            return revit.code_result(request["id"], {"document": revit.document_id})
        return original(request)

    revit.handler = in_project
    levels(h, runner)
    revit.switch_document()
    session = h.session()
    runner.run(h.collect(h.prepare_code, session, ARGS))
    assert h.pending(session)["snapshot_document_id"] == revit.document_id
    revit.switch_document()
    revit.requests.clear()
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.confirm, session))
    assert caught.value.payload["error"] == "card_changed"
    assert all(MARK not in r["params"].get("code", "") for r in revit.requests)


def test_old_unbound_client_code_card_requires_a_new_proposal(harness, runner, revit):
    """Mutation: confirm a historical client code card that has no document identity to verify."""
    revit.handler = with_check_code(revit.handler)
    h = harness()
    session = h.session()
    runner.run(h.collect(h.prepare_code, session, ARGS))
    old = session.ready_card[1]
    for name in ("snapshot_document_id", "snapshot_fingerprint"):
        old.pop(name)
    revit.requests.clear()
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.confirm, session))
    assert caught.value.payload["error"] == "card_changed" and not revit.requests and not h.pending(session)


def test_switch_after_a_successful_body_keeps_the_failed_validation_receipt(harness, runner, revit):
    """Mutation: report card_changed and drop the receipt for a write that actually ran."""
    revit.document_changes = True
    h = harness()
    session = h.session()
    runner.run(h.collect(h.prepare_call, session, "create_wall", WALL))
    original = revit.handler
    bodies = []

    def switch_after_write(request):
        reply = original(request)
        if "Wall.Create(" in request["params"].get("code", ""):
            bodies.append(revit.document_id)
            revit.switch_document()
        return reply

    revit.handler = switch_after_write
    receipt, = data(runner.run(h.collect(h.confirm, session)), "execution")
    assert bodies == ["doc-1"] and receipt["error"] == "validation_failed"
    assert Ledger().get(receipt["evidence_id"])["validation"]["passed"] is False


def test_confirm_probes_in_different_documents_cannot_be_combined(harness, runner, revit):
    """C3: accept two probes from different documents when the card ID is one of them."""
    h = harness()
    session = h.session()
    revit.handler = with_check_code(revit.handler)
    runner.run(h.collect(h.prepare_code, session, ARGS))
    original = revit.handler
    document = "doc-1"
    probes = []

    def switch_between_probes(request):
        nonlocal document
        code = request["params"].get("code", "")
        if code == DOCUMENT_STAMP:
            return revit.code_result(request["id"], {"document": document})
        if code in (DOCUMENT_PROBE, LEVELS_CODE):
            probes.append(document)
            document = "other" if code == DOCUMENT_PROBE else "doc-1"
        return original(request)

    revit.handler = switch_between_probes
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.confirm, session))
    assert probes == ["doc-1", "other"] and caught.value.payload["error"] == "card_changed"
    assert not Ledger().recent() and not h.pending(session)


def test_reconnect_after_confirm_probes_stops_the_write(harness, runner, revit, monkeypatch):
    """C6: drop the connection-generation check between confirm verification and dispatch."""
    h = harness()
    session = h.session()
    runner.run(h.collect(h.prepare_call, session, "create_wall", WALL))
    original = ConfirmReads.send_code

    async def reconnect(self, code, *args, **kwargs):
        if "Wall.Create(" in code:
            assert not self.pending and not self.replies
            await self.client.disconnect()
            await self.client.ensure_connected()
        return await original(self, code, *args, **kwargs)

    monkeypatch.setattr(ConfirmReads, "send_code", reconnect)
    receipt, = data(runner.run(h.collect(h.confirm, session)), "execution")
    assert not receipt["success"] and "interrupted" in receipt["error"]
    assert not any("Wall.Create(" in r["params"].get("code", "") for r in revit.requests)


def test_observed_watcher_restart_before_dispatch_refuses_same_document_id(harness, runner, revit):
    """Mutation: authorize a card from a previous watcher when its document ID and fingerprint recur."""
    revit.document_changes = True
    h = harness()
    session = h.session()
    runner.run(h.collect(h.prepare_call, session, "create_wall", WALL))
    revit.restart_bridge()
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.confirm, session))
    assert caught.value.payload["error"] == "card_changed"
    assert not any("Wall.Create(" in r["params"].get("code", "") for r in revit.requests)


@pytest.mark.parametrize("watch", [False, True])
def test_aged_snapshot_uses_only_the_watch_or_the_five_second_fallback(watch, harness, runner, revit):
    """Mutation: expire a proven snapshot, trust an old legacy snapshot, or skip the reader."""
    revit.document_changes = watch
    now = [10.]
    h = harness(clock=SimpleNamespace(monotonic=lambda: now[0]))
    levels(h, runner)
    revit.requests.clear()
    now[0] += 600
    levels(h, runner)
    assert revit.request_counts == ({STATE: 1, CODE: 1} if watch else {CODE: 2})
    doc = Ledger().recent()[0]["document"]
    assert doc["document_basis"] == {"source": "snapshot", "age_seconds": 600 if watch else 0}
    if watch:
        assert doc["document_state"] == dict(watch_id=revit.watch_id, document_id="doc-1", change_seq=0, basis="unchanged")
    else:
        assert "document_state" not in doc


@pytest.mark.parametrize("edit", ["none", "outside", "harness"])
def test_batch_polls_again_only_after_a_local_write(edit, harness, runner, revit):
    """Mutation: poll per entry, ignore a completed local write, or label reused metadata as current."""
    revit.document_changes = True
    now = [10.]
    h = harness(clock=SimpleNamespace(monotonic=lambda: now[0]))
    original = revit.handler
    reads = 0

    def between_entries(request):
        nonlocal reads
        reply = original(request)
        if "CultureInfo.InvariantCulture" in request["params"].get("code", ""):
            reads += 1
            now[0] += 1
            if edit != "none" and reads == 14:
                revit.outside_edit(added=[93])
                if edit == "harness":
                    with h.ports.writes.attempt(False):
                        pass
            return revit.code_result(request["id"], {"revision_read": revit.change_seq})
        return reply

    revit.handler = between_entries
    entries = [SimpleNamespace(tool="query_levels", params={}, derived=[]) for _ in range(28)]
    result = runner.run(completed(Service(h).read_batch(entries)))
    assert len({r["execution"]["evidence_id"] for r in result["results"]}) == 28
    repoll = int(edit == "harness")
    assert revit.request_counts == Counter({CAPS: 1, STATE: 1 + repoll, CODE: 29 + repoll, CHANGES: repoll})
    last = result["results"][-1]["execution"]
    assert last["result"]["revision_read"] == int(edit != "none")
    doc = Ledger().get(last["evidence_id"])["document"]
    assert doc["document_state"]["change_seq"] == repoll and doc["document_state"]["basis"] == "batch"
    assert doc["document_basis"] == {"source": "snapshot", "age_seconds": 13 if repoll else 27}


def test_batch_document_switch_skips_one_body_then_recovers_with_a_new_state(harness, runner, revit):
    """Mutation: trust the batch's document at dispatch or keep its observation after a mismatch."""
    revit.document_changes = True
    original = revit.handler
    bodies = []

    def switch_after_first(request):
        reply = original(request)
        if "CultureInfo.InvariantCulture" in request["params"].get("code", ""):
            bodies.append(revit.document_id)
            if len(bodies) == 1:
                revit.switch_document()
        return reply

    revit.handler = switch_after_first
    entries = [SimpleNamespace(tool="query_levels", params={}, derived=[]) for _ in range(3)]
    result = runner.run(completed(Service(harness()).read_batch(entries)))
    first, second, third = result["results"]
    assert first["execution"]["success"] and second["error"]["error"] == "document_changed" and third["execution"]["success"]
    assert bodies == ["doc-1", revit.document_id] and revit.request_counts[STATE] == 2
    assert Ledger().get(third["execution"]["evidence_id"])["document"]["document_state"]["document_id"] == bodies[-1]


@pytest.mark.parametrize("watch", [False, True])
@pytest.mark.parametrize("runs", [1, 5])
def test_warm_floor_card_and_consecutive_writes_keep_bridge_checks(watch, runs, harness, runner, revit, monkeypatch):
    """Mutations: repeat harness verification, suppress bridge preconditions/created_ids, or drop the applied cursor."""
    revit.document_changes = watch
    floors(revit)
    h = harness()
    levels(h, runner)
    revit.requests.clear()
    verifies = []
    original = ConfirmReads._verify

    async def checked(self):
        verifies.append(self.spec)
        await original(self)

    monkeypatch.setattr(ConfirmReads, "_verify", checked)
    for i in range(runs):
        session = h.session()
        runner.run(h.collect(h.prepare_call, session, "create_floor", FLOOR))
        spec = h.pending(session)
        if watch:
            assert spec["snapshot_document_state"]["change_seq"] == i
        else:
            assert "snapshot_document_state" not in spec
        receipt = confirm(h, runner, session)
        assert receipt["validation"]["validator"] == "created_ids"
        if watch:
            assert h.ports.writes.snapshot.observed.change_seq == i + 1
            assert h.ports.writes.snapshot.stamp.change_seq == i
            assert Ledger().recent()[0]["document"]["document_state"]["basis"] == "reread"
    assert len(verifies) == runs
    assert revit.request_counts == Counter({CODE: 4 * runs + runs - 1, "get_available_family_types": runs,
                                           STATE: 3 * runs if watch else 0, CHANGES: runs - 1 if watch else 0})


@pytest.mark.parametrize("different", [False, True])
def test_outside_edit_forces_the_historical_confirm_comparison(different, harness, runner, revit):
    """Mutation: compare the harness write counter, or refuse every edited document without comparing the fingerprint."""
    revit.document_changes = True
    floors(revit)
    h = harness()
    session = h.session()
    runner.run(h.collect(h.prepare_call, session, "create_floor", FLOOR))
    revit.outside_edit(modified=[2])
    original = revit.handler

    def edited(request):
        if different and "CategoryNames" in request["params"].get("code", ""):
            return revit.code_result(request["id"], {**SNAPSHOT_RESULT, "Levels": []})
        return original(request)

    revit.handler = edited
    assert h.ports.writes.read_version() == 0
    if different:
        with pytest.raises(ApiError) as caught:
            runner.run(h.collect(h.confirm, session))
        assert caught.value.payload["error"] == "card_changed" and h.pending(session) is None
        assert not Ledger().recent()
    else:
        confirm(h, runner, session)
        assert Ledger().recent()[0]["document"]["document_state"]["basis"] == "reread"
    assert snapshots(revit) == 2


@pytest.mark.parametrize("field", ["title", "elevation"])
@pytest.mark.parametrize("checked_client", [True, False])
@pytest.mark.parametrize("kind", ["floor", "code"])
def test_matching_clock_cannot_hide_changed_fingerprint(field, checked_client, kind, harness, runner, revit, monkeypatch):
    """H1: skip a fresh pack or code fingerprint comparison on a matching stamp in either adapter path."""
    revit.document_changes = True
    floors(revit)
    h = harness()
    if not checked_client:
        monkeypatch.setattr(h.ports.revit, "checked_client", None)
    session = h.session()
    if kind == "code":
        revit.handler = with_check_code(revit.handler)
        runner.run(h.collect(h.prepare_code, session, ARGS))
    else:
        runner.run(h.collect(h.prepare_call, session, "create_floor", FLOOR))
    revit.requests.clear()
    change_snapshot_fingerprint(revit, field)
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.confirm, session))
    assert caught.value.payload["error"] == "card_changed" and h.pending(session) is None
    marker = MARK if kind == "code" else "Floor.Create("
    assert not any(marker in r["params"].get("code", "") for r in revit.requests)


@pytest.mark.parametrize("old_revit", [False, True])
def test_selection_change_without_a_document_edit_refuses_the_card(old_revit, runner, harness, model, revit):
    """Mutation: trust change_seq alone or treat two null selection counters as proof."""
    revit.document_changes = True
    revit.selection_seq = None if old_revit else 0
    revit.change_selection(42)
    h = harness()
    session = h.session()
    model.script("planner", tool_turn(run({}, "get_element_geometry")))
    card, = data(runner.run(h.collect(h.message, session, "Read my selected geometry.")), "spec")
    assert card["spec"]["selection"]["element_ids"] == [42]
    assert card["spec"]["snapshot_document_state"]["selection_seq"] == revit.selection_seq
    revit.change_selection(55)
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.confirm, session))
    assert caught.value.payload["error"] == "selection_changed"


def test_silent_selection_change_binds_live_ids_and_confirms_them_again(harness, runner, model, revit):
    """H2: use the planner snapshot to bind a move, or skip its membership read at confirm."""
    revit.document_changes = True
    revit.change_selection(42)
    h = harness()
    session = h.session()
    levels(h, runner)
    revit.selected = [99]
    model.script("planner", tool_turn(run({"x": 50, "y": 0, "z": 0}, "move_elements")))
    card, = data(runner.run(h.collect(h.message, session, "Move my selection 50 mm.")), "spec")
    assert card["spec"]["selection"]["element_ids"] == [99]
    assert card["spec"]["snapshot_document_state"]["selection_seq"] == revit.selection_seq == 1
    assert len(read_positions(revit)) == 1
    revit.requests.clear()
    receipt, = data(runner.run(h.collect(h.confirm, session)), "execution")
    assert receipt["success"] and Ledger().recent()[0]["document"]["document_state"]["basis"] == "reread"
    assert revit.request_counts[STATE] == 2
    assert len(read_positions(revit)) == 1


def test_selection_read_in_another_document_cannot_bind_to_the_stamp(harness, runner, model, revit, selection):
    """N13+N29: bind a membership read from document B to a move in document A."""
    revit.document_changes = True
    revit.change_selection(42)
    selection.update(document_id="other", count=1, ids=["42"])
    h = harness()
    session = h.session()
    model.script("planner", tool_turn(run({"x": 50, "y": 0, "z": 0}, "move_elements")))
    events = runner.run(h.collect(h.message, session, "Move my selection."))
    assert data(events, "error")[0]["error"] == "card_changed" and not h.pending(session)
    assert not data(events, "spec") and not Ledger().recent()


def test_mixed_document_selection_on_stored_card_refused_at_confirm(harness, runner, model, revit, selection):
    """N29: accept an older card with matching live IDs from a different document than its project."""
    revit.document_changes = True
    revit.change_selection(42)
    selection.update(count=1, ids=["42"])
    h = harness()
    session = h.session()
    model.script("planner", tool_turn(run({"x": 50, "y": 0, "z": 0}, "move_elements")))
    runner.run(h.collect(h.message, session, "Move my selection."))
    session.ready_card[1]["selection"]["document_id"] = selection["document_id"] = "other"
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.confirm, session))
    assert caught.value.payload["error"] == "card_changed" and h.pending(session) is None
    assert not Ledger().recent()


def test_named_view_card_refuses_same_title_document_switch(harness, runner, model, revit):
    """Mutation: dispatch a native command against a different document after approving a view name."""
    revit.document_changes = True
    h = harness()
    session = h.session()
    model.script("planner", tool_turn(("open_view", {"name": "Level 2"})))
    runner.run(h.collect(h.message, session, "Open Level 2"))
    revit.switch_document()
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.confirm, session))
    assert caught.value.payload["error"] == "card_changed" and revit.request_counts["activate_view_in_revit"] == 0


def test_matching_view_stamp_saves_extra_snapshot(harness, runner, model, revit):
    """H1: apply the unconditional pack fingerprint read to native view confirmation."""
    revit.document_changes = True
    h = harness()
    session = h.session()
    model.script("planner", tool_turn(("open_view", {"name": "Level 2"})))
    runner.run(h.collect(h.message, session, "Open Level 2"))
    revit.requests.clear()
    receipt, = data(runner.run(h.collect(h.confirm, session)), "execution")
    assert receipt["success"] and not snapshots(revit) and revit.request_counts["activate_view_in_revit"] == 1
    assert Ledger().recent()[0]["document"]["document_state"]["basis"] == "unchanged"


def test_reused_number_after_an_observed_rollback_cannot_approve_an_older_card(harness, runner, revit):
    """Mutation: distrust just the poll that detected a regression and then approve an old card at its reused number."""
    revit.document_changes = True
    h = harness()
    session = h.session()
    runner.run(h.collect(h.prepare_call, session, "create_wall", WALL))
    revit.outside_edit(added=[17])
    levels(h, runner)
    revit.events.clear()
    revit.change_seq = 0
    levels(h, runner)
    original = revit.handler

    def other_levels(request):
        if "CategoryNames" in request["params"].get("code", ""):
            return revit.code_result(request["id"], {**SNAPSHOT_RESULT, "Levels": []})
        return original(request)

    revit.handler = other_levels
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.confirm, session))
    assert caught.value.payload["error"] == "card_changed"


def test_view_card_at_old_high_water_mark_still_requires_fresh_snapshot(harness, runner, model, revit):
    """N5: use < ceiling and trust a view card stamped at the previous maximum."""
    revit.document_changes = True
    revit.outside_edit(modified=[2])
    h = harness()
    session = h.session()
    model.script("planner", tool_turn(("open_view", {"name": "Level 2"})))
    runner.run(h.collect(h.message, session, "Open Level 2"))
    assert h.pending(session)["snapshot_document_state"]["change_seq"] == 1
    revit.events.clear()
    revit.change_seq = 0
    levels(h, runner)
    revit.outside_edit(modified=[2])
    change_snapshot_fingerprint(revit, "elevation")
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.confirm, session))
    assert caught.value.payload["error"] == "card_changed" and revit.request_counts["activate_view_in_revit"] == 0


@pytest.mark.parametrize("modified,rename", [(4242, False), (2, True)])
def test_non_level_or_renamed_level_requires_full_snapshot(modified, rename, harness, runner, revit):
    """N18b/N19: classify an unknown ID as a level, or apply a rename to levels alone."""
    revit.document_changes = True
    h = harness()
    levels(h, runner)
    revit.requests.clear()
    revit.outside_edit(modified=[modified])
    original = revit.handler

    def edited(request):
        code = request["params"].get("code", "")
        rows = [LEVELS_RESULT[0], {**LEVELS_RESULT[1], "Name": "Upper"}]
        if rename and code == LEVELS_CODE:
            return revit.code_result(request["id"], rows)
        if "CategoryNames" in code:
            return revit.code_result(request["id"], {**SNAPSHOT_RESULT, "Levels": rows if rename else LEVELS_RESULT,
                                                     "Phases": ["New phase"]})
        return original(request)

    revit.handler = edited
    levels(h, runner)
    assert snapshots(revit) == 1 and h.ports.writes.snapshot.value.phases == ["New phase"]
    assert any(LEVELS_CODE in r["params"].get("code", "") for r in revit.requests) == rename


@pytest.mark.parametrize("oldest,seqs", [(1, [1, 3]), (1, [1, 2]), (1, [1, 3, 3]), (1, [1, 3, 4]),
                                        (1, [2, 1, 3]), (2, [2, 3])])
def test_complete_report_requires_each_revision_once_in_order(oldest, seqs, harness, runner, revit):
    """N7/N8: accept a gap, wrong count, duplicate, out-of-range or unordered revision as complete."""
    revit.document_changes = True
    h = harness()
    levels(h, runner)
    revit.requests.clear()
    for _ in range(3):
        revit.outside_edit(modified=[2])
    original = revit.handler

    def broken(request):
        reply = original(request)
        if request["method"] == CHANGES:
            report = reply["result"]
            assert report["complete"]
            report["oldest_seq"] = oldest
            report["changes"] = [{**report["changes"][0], "seq": n} for n in seqs]
        return reply

    revit.handler = broken
    levels(h, runner)
    assert snapshots(revit) == 1 and not h.ports.writes.history.status()["recent_changes"]
    assert h.ports.writes.snapshot.stamp is None


@pytest.mark.parametrize("offset", [1, 2])
def test_oldest_revision_bounds_reuse_at_equal_change_number(offset, harness, runner, revit):
    """N3+N16: accept oldest_seq beyond change_seq+1 or reject the valid empty ring at equality."""
    revit.document_changes = True
    h = harness()
    levels(h, runner)
    revit.requests.clear()
    original = revit.handler

    def header(request):
        reply = original(request)
        if request["method"] == STATE:
            reply["result"]["oldest_seq"] = revit.change_seq + offset
        return reply

    revit.handler = header
    levels(h, runner)
    assert snapshots(revit) == int(offset > 1)
    assert (h.ports.writes.snapshot.stamp is None) == (offset > 1)


@pytest.mark.parametrize("reuse", ["batch", "prepared"])
def test_new_status_observation_invalidates_earlier_state_poll(reuse, harness, runner, revit):
    """N24/snapshots:134: reuse a batch poll or prepared read after status observed a newer project."""
    revit.document_changes = True
    h = harness()

    async def observe():
        async with h.bound():
            with batch_snapshots() if reuse == "batch" else nullcontext():
                entry = await project_snapshot()
                revit.outside_edit(modified=[2])
                await read_status(await h.ports.revit.client(), h.ports.writes)
                revit.requests.clear()
                fresh = await project_snapshot(checked=entry if reuse == "prepared" else None)
                assert fresh.stamp.change_seq == 1 and fresh.basis == "reread"

    runner.run(observe())
    assert revit.request_counts == {STATE: 1, CHANGES: 1, CODE: 1}


def test_refreshed_picker_discards_only_unqualified_selection_choices(harness, runner, revit):
    """lean_context:331: retain stale selected IDs or discard category choices on a selection event."""
    revit.document_changes = True
    h = harness()
    original = revit.handler

    def selected(request):
        if "Selection.GetElementIds().Take(50)" in request["params"].get("code", ""):
            return revit.code_result(request["id"], [{"Id": i} for i in revit.selected])
        return original(request)

    revit.handler = selected
    picker = {"name": "element_id", "type": "int", "choices_from": "elements"}

    async def observe():
        async with h.bound():
            reads = Reads(await project_snapshot())
            reads.element_choices("elements:OST_Walls", [12])
            revit.change_selection(42)
            assert [n for n, _ in await reads.choices(picker)] == [42]
            revit.change_selection(99)
            refreshed = await reads.refreshed()
            assert [n for n, _ in await refreshed.choices(picker)] == [99]
            assert [n for n, _ in await refreshed.choices({**picker, "choices_from": "elements:OST_Walls"})] == [12]

    runner.run(observe())


def test_view_list_from_another_document_cannot_issue_a_named_view_card(harness, runner, model, revit):
    """lean:428: bind a view from another document to the current project's stamp."""
    revit.document_changes = True
    h = harness()
    original = revit.handler
    other = model_handler(document_id="other")
    revit.handler = lambda r: other(r) if r["method"] == "dry_run_code_in_revit" else original(r)
    session = h.session()
    model.script("planner", tool_turn(("open_view", {"name": "Level 2"})), text_turn("Please query again."))
    events = runner.run(h.collect(h.message, session, "Open Level 2"))
    assert any("active document changed" in (e.get("error") or "") for e in data(events, "tool"))
    assert h.pending(session) is None and revit.request_counts["activate_view_in_revit"] == 0


@pytest.mark.parametrize("bad_view", ["view_id", "document", "failed"])
def test_level_increment_with_invalid_view_refresh_collects_full_snapshot(bad_view, harness, runner, revit):
    """snapshots:64/166: accept an invalid UI observation after applying a level increment."""
    revit.document_changes = True
    h = harness()
    levels(h, runner)
    revit.requests.clear()
    revit.outside_edit(modified=[2])
    revit.active_view_id = 4
    original = revit._answer

    def stale_view(request):
        if VIEW_CODE in request["params"].get("code", ""):
            return revit.code_result(request["id"], {
                "HarnessDocument": "other" if bad_view == "document" else revit.document_id,
                "Value": {"id": 3 if bad_view == "view_id" else 4, "name": "Stale", "view_type": "FloorPlan",
                          "level": "L1"}},
                success=bad_view != "failed")
        return original(request)

    revit._answer = stale_view

    async def observe():
        async with h.bound():
            return await project_snapshot(view=True)

    entry = runner.run(observe())
    assert snapshots(revit) == 1 and entry.value.active_view.name == "Level 4"
    assert any(VIEW_CODE in r["params"].get("code", "") for r in revit.requests)


@pytest.mark.parametrize("change", [None, {"document_id": "other"}, {"watch_id": "other"}, {"change_seq": 0}])
def test_after_write_discards_snapshot_without_compatible_revision(change, harness, runner, revit):
    """ports:259: retain a baseline after a missing, switched or regressed post-write observation."""
    revit.document_changes = True
    revit.outside_edit(modified=[2])
    h = harness()
    levels(h, runner)
    writes = h.ports.writes
    state = writes.snapshot.stamp
    assert state.change_seq == 1
    writes.after_write(state.model_copy(update=change) if change else None)
    assert writes.snapshot is None


@pytest.mark.parametrize("mutation", ["restart", "switch", "overflow", "truncated", "backwards", "state_error",
                                     "string_seq", "missing_selection", "changes_error", "missing_event", "oldest",
                                     "wrong_watcher_reply", "incomplete", "wrong_type_id"])
def test_unknown_document_history_gets_a_full_snapshot(mutation, harness, runner, revit):
    """Mutation: reuse facts on an invalid header, a missing event, or an unclassifiable increment."""
    revit.document_changes = True
    revit.outside_edit(modified=[1])
    h = harness()
    levels(h, runner)
    revit.requests.clear()
    if mutation == "restart":
        revit.restart_bridge()
    elif mutation == "switch":
        revit.switch_document()
    elif mutation == "overflow":
        revit.overflow()
    elif mutation == "truncated":
        revit.truncate_event()
    elif mutation == "backwards":
        revit.events.clear()
        revit.change_seq = 0
    elif mutation in ("changes_error", "missing_event", "oldest", "wrong_watcher_reply", "incomplete", "wrong_type_id"):
        revit.outside_edit(modified=[1])
    original = revit.handler

    def broken(request):
        reply = original(request)
        method = request["method"]
        if (method, mutation) in ((STATE, "state_error"), (CHANGES, "changes_error")):
            return revit.error(request["id"], -32000, "Fake document command failure")
        if method == STATE and mutation == "string_seq":
            reply["result"]["change_seq"] = "1"
        if method == STATE and mutation == "missing_selection":
            del reply["result"]["selection_seq"]
        if method == CHANGES:
            if mutation == "missing_event":
                reply["result"]["changes"].clear()
            if mutation == "oldest":
                reply["result"]["oldest_seq"] += 2
            if mutation == "wrong_watcher_reply":
                reply["result"]["watch_id"] = "other"
            if mutation == "incomplete":
                reply["result"]["complete"] = False
            if mutation == "wrong_type_id":
                reply["result"]["changes"][0]["modified"] = [True]
        return reply

    revit.handler = broken
    levels(h, runner)
    assert snapshots(revit) == 1
    assert revit.request_counts[STATE] == 1
    assert Ledger().recent()[0]["document"].get("document_state", {}).get("basis") != "unchanged"


@pytest.mark.parametrize("missing", [STATE, CHANGES])
def test_unknown_method_disables_tracking_until_reconnect(missing, harness, runner, revit, local):
    """Mutation: continually retry an unknown method, or carry the negative cache across a reconnect."""
    revit.document_changes = True
    h = harness()
    original = revit.handler

    def absent(request):
        if request["method"] == missing:
            return revit.error(request["id"], -32601, "Method not found")
        return original(request)

    revit.handler = absent
    levels(h, runner)
    revit.outside_edit(added=[123])
    levels(h, runner)
    levels(h, runner)
    assert revit.request_counts[missing] == 1 and revit.request_counts[CAPS] == 1
    revit.handler = original
    runner.run(local.disconnect())
    levels(h, runner)
    assert revit.request_counts[CAPS] == 2 and h.ports.writes.snapshot.stamp.change_seq == 1


def test_known_level_modification_refreshes_elevations_and_fingerprint_only(harness, runner, revit):
    """Mutation: collect every part for a classified change, or keep stale elevations/fingerprint."""
    revit.document_changes = True
    h = harness()
    levels(h, runner)
    first = h.ports.writes.snapshot.value
    revit.outside_edit(modified=[2], transactions=["Adjust upper level"])
    original = revit.handler

    def raised_level(request):
        if request["params"].get("code") == LEVELS_CODE:
            return revit.code_result(request["id"], [LEVELS_RESULT[0], {**LEVELS_RESULT[1], "ElevationMm": 3900.}])
        return original(request)

    revit.handler = raised_level
    levels(h, runner)
    last = h.ports.writes.snapshot.value
    assert last.levels[1].elevation_mm == 3900 and last.fingerprint != first.fingerprint
    assert last.grids is first.grids and snapshots(revit) == 1


def test_type_choices_reused_for_a_second_floor_card_without_a_write(harness, runner, revit):
    """Mutation: fetch floor type choices again even though no document edit occurred."""
    revit.document_changes = True
    floors(revit)
    h = harness()
    runner.run(h.collect(h.prepare_call, h.session(), "create_floor", FLOOR))
    revit.requests.clear()
    runner.run(h.collect(h.prepare_call, h.session(), "create_floor", FLOOR))
    assert revit.request_counts == {STATE: 1}


def test_boolean_feature_alone_negotiates_the_document_commands(harness, runner, revit):
    """Mutation: require an unrelated protocol field or a listing of both new commands."""
    revit.document_changes = True
    original = revit.handler

    def feature_only(request):
        if request["method"] == CAPS:
            return revit.ok(request["id"], {"features": {"document_changes": True}})
        return original(request)

    revit.handler = feature_only
    h = harness()
    levels(h, runner)
    levels(h, runner)
    assert revit.request_counts == {CAPS: 1, STATE: 2, CODE: 3}


@pytest.mark.parametrize("kind", ["code", "view", "pack"])
def test_every_card_hashes_the_stamp_and_omits_it_for_historical_cards(kind, harness, runner, model, revit):
    """Mutation: omit clock fields on a card path, exclude them from the hash, or serialize historical nulls."""
    revit.document_changes = True
    revit.handler = with_check_code(revit.handler)
    h = harness()
    session = h.session()
    if kind == "code":
        events = runner.run(h.collect(h.prepare_code, session, ARGS))
    elif kind == "view":
        model.script("planner", tool_turn(("open_view", {"name": "Level 2"})))
        events = runner.run(h.collect(h.message, session, "Open Level 2"))
    else:
        events = runner.run(h.collect(h.prepare_call, session, "create_wall", WALL))
    card, = data(events, "spec")
    spec = dict(card["spec"])
    stamp = spec.pop("snapshot_document_state")
    assert stamp == dict(watch_id=revit.watch_id, document_id=spec["snapshot_document_id"],
                         change_seq=0, selection_seq=0, active_view_id=1)
    historical = stored_spec(spec)
    assert historical.model_dump(mode="json") == spec and historical.spec_hash() == projection_hash(spec)
    assert card["card_id"] == projection_hash(card["spec"]) and card["card_id"] != historical.spec_hash()


@pytest.mark.parametrize("kind", ["count_delta", "param_equals", "created_ids"])
def test_unchanged_card_cannot_hide_failed_live_write_validation(kind, harness, runner, revit):
    """Mutation: synthesize the validator result from an unchanged card stamp."""
    revit.document_changes = True
    floors(revit)
    original = revit.handler
    probes = []

    def mismatch(request):
        code = request["params"].get("code", "")
        if "var rows = new List<object>();" in code and "foreach (var e in collector.OfCategory(" in code:
            return revit.code_result(request["id"], [{"Id": "42", "Name": "Wall"}])
        if kind == "param_equals" and "p.StorageType" in code:
            probes.append("parameter")
            return revit.code_result(request["id"], [{"Id": 42, "Name": "WALL_USER_HEIGHT_PARAM",
                                                       "Kind": "length_mm", "Value": 1.}])
        if kind == "count_delta" and "GetElementCount" in code and "Enum.Parse(typeof(BuiltInCategory)" in code:
            probes.append("count")
            return revit.code_result(request["id"], 7)
        if kind == "created_ids" and "Exists = exists" in code:
            probes.append("existence")
            return revit.code_result(request["id"], [{"Id": 4242, "Exists": False, "Matches": False}])
        return original(request)

    revit.handler = mismatch
    h = harness()
    session = h.session()
    name, params = {"count_delta": ("create_wall", WALL), "param_equals": ("modify_wall_height", {"element_id": 42, "height": 2400}),
                    "created_ids": ("create_floor", FLOOR)}[kind]
    runner.run(h.collect(h.prepare_call, session, name, params))
    receipt, = data(runner.run(h.collect(h.confirm, session)), "execution")
    assert probes == {"count_delta": ["count", "count"], "created_ids": ["existence"], "param_equals": ["parameter"]}[kind]
    assert receipt["error"] == "validation_failed" and not receipt["validation"]["passed"]
    row = Ledger().recent()[0]
    assert row["document"]["document_state"]["basis"] == "reread" and row["validation"] == receipt["validation"]


@pytest.mark.parametrize("watch", ["legacy", "counter", "null_counter"])
def test_planner_never_uses_remembered_selection_after_user_changes_it(watch, harness, runner, model, revit):
    """S15/N21: reuse planner selection facts when membership changes, including with two null counters."""
    revit.document_changes = watch != "legacy"
    if watch == "null_counter":
        revit.selection_seq = None
    original = revit.handler

    def selected(request):
        reply = original(request)
        if watch == "legacy" and "CategoryNames" in request["params"].get("code", ""):
            return revit.code_result(request["id"], {**SNAPSHOT_RESULT, "SelectionCount": len(revit.selected),
                "Selection": [{"Id": i, "Name": "Wall", "Category": "Walls"} for i in revit.selected]})
        return reply

    revit.handler = selected
    h = harness()
    session = h.session()
    for ids in ([21, 22], [31]):
        revit.change_selection(*ids)
        model.script("planner", text_turn("OK"))
        runner.run(h.collect(h.message, session, "Describe the selection"))
        facts = json.loads(model.requests[-1]["messages"][-1]["content"].split("\n\n", 1)[1])
        assert facts["project"]["selection_count"] == len(ids)


def test_planner_reuses_counts_refreshes_only_changed_ui_and_summarizes_transactions(harness, runner, model, revit):
    """Mutations: replay old UI facts, resample stable counts, repeat a previous turn's events, or dump IDs."""
    revit.document_changes = True
    original = revit.handler

    def counts(request):
        if "Category = name, Count = n" in request["params"].get("code", ""):
            return revit.code_result(request["id"], [{"Category": "OST_Walls", "Count": 7}])
        return original(request)

    revit.handler = counts
    h = harness()
    session = h.session()

    def facts():
        model.script("planner", text_turn("OK"))
        runner.run(h.collect(h.message, session, "Describe the project"))
        return json.loads(model.requests[-1]["messages"][-1]["content"].split("\n\n", 1)[1])["project"]

    assert facts()["selection_count"] == 0
    revit.requests.clear()
    assert facts()["counts"]["OST_Walls"] == 7 and revit.request_counts == {STATE: 1}
    revit.active_view_id = 2
    revit.change_selection(91)
    revit.requests.clear()
    changed = facts()
    assert changed["active_view"]["name"] == "Level 2" and changed["selection_count"] == 1
    assert revit.request_counts == {STATE: 1, CODE: 2} and not snapshots(revit)
    revit.outside_edit(added=range(1000, 1100), transactions=["External transaction"])
    assert facts()["changed_since_last_turn"] == dict(events=1, added=100, modified=0, deleted=0,
                                                       transactions=["External transaction"], unavailable_events=0)
    assert facts()["changed_since_last_turn"]["events"] == 0


@pytest.mark.anyio
async def test_harness_status_bounds_events_and_ids_and_deduplicates_polls(server, revit):
    """Mutation: report counts from the capped ID list, omit older events from the total, or append duplicates."""
    revit.document_changes = True
    async with connect(server("never")) as client:
        first = await call(client, "status")
        assert first["document"] == dict(change_seq=0, selection_seq=0, changes_since_start=0, recent_changes=[])
        for _ in range(103):
            revit.outside_edit(modified=range(100, 180))
        revit.change_selection(2)
        brief = (await call(client, "status"))["document"]
        doc = (await call(client, "status", report="full"))["document"]
        assert brief["recent_changes"] == doc["recent_changes"][-5:] and brief["recent_changes_older"] == 95
        assert (doc["change_seq"], doc["selection_seq"], doc["changes_since_start"]) == (103, 1, 103)
        assert [event["seq"] for event in doc["recent_changes"]] == list(range(4, 104))
        event = doc["recent_changes"][-1]
        assert event["counts"]["modified"] == 80 and event["modified"] == list(range(100, 150))
        assert (await call(client, "status", report="full"))["document"] == doc
