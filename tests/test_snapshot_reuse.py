"""Wire costs and freshness at the public structured-call and confirmation boundaries."""
from types import SimpleNamespace

import pytest
import yaml
from revit_bridge.evidence.ledger import Ledger

from revit_harness.errors import ApiError
from revit_harness.lean_context import current_selection
from revit_harness.service import Service
from tests.fake_revit import SNAPSHOT_RESULT, WALL, model_handler, with_check_code
from tests.fake_model import tool_turn
from tests.test_lean import run
from tests.test_engine import data, harness
from tests.test_mcp_server import anyio_backend, call, connect, server
from tests.test_service import completed
from tests.test_write_code import ARGS, MARK


def levels(h, runner):
    events = runner.run(h.collect(h.prepare_call, h.session(), "query_levels", {}))
    receipt, = data(events, "execution")
    assert receipt["success"], receipt
    return receipt


def test_cold_read_takes_one_narrow_snapshot_and_warm_read_reexecutes_once(harness, runner, revit):
    """Mutations: rebuild either reconcile snapshot, fetch default types, or return the previous receipt."""
    h = harness()
    first = levels(h, runner)
    assert revit.request_counts == {"get_bridge_capabilities": 1, "send_code_to_revit": 2}
    assert "CategoryNames" in revit.requests[1]["params"]["code"]
    second = levels(h, runner)
    assert revit.request_counts == {"get_bridge_capabilities": 1, "send_code_to_revit": 3}
    assert first["evidence_id"] != second["evidence_id"]
    assert second["validation"]["after"]["delta"] == 0
    assert Ledger().recent()[0]["validation"] == second["validation"]


@pytest.mark.parametrize("size", [20, 28])
def test_slow_batch_keeps_one_snapshot_and_never_shares_receipts(size, harness, runner, revit):
    """Mutations: expire the in-flight batch, reset the cache per entry, or coalesce identical readers."""
    now = [0.]
    h = harness(clock=SimpleNamespace(monotonic=lambda: now[0]))
    original = revit.handler

    def slow_read(request):
        if "CultureInfo.InvariantCulture" in request.get("params", {}).get("code", ""):
            now[0] += 6
        return original(request)

    revit.handler = slow_read
    entries = [SimpleNamespace(tool="query_levels", params={}, derived=[]) for _ in range(size)]
    result = runner.run(completed(Service(h).read_batch(entries)))
    assert len({r["execution"]["evidence_id"] for r in result["results"]}) == size
    assert revit.request_counts == {"get_bridge_capabilities": 1, "send_code_to_revit": size + 1}
    levels(h, runner)
    assert revit.request_counts == {"get_bridge_capabilities": 1, "send_code_to_revit": size + 3}


def test_age_limit_includes_five_seconds_but_not_the_next_tick(harness, runner, revit):
    """Mutations: refresh at five seconds, reset the ledger age on a hit, or use wall time."""
    now = [17.]
    h = harness(clock=SimpleNamespace(monotonic=lambda: now[0]))
    levels(h, runner)
    now[0] += 5
    levels(h, runner)
    assert len(revit.requests) == 4
    assert Ledger().recent()[0]["document"]["document_basis"] == {"source": "snapshot", "age_seconds": 5}
    now[0] += 0.001
    levels(h, runner)
    assert len(revit.requests) == 6


def test_card_reuses_facts_but_preconditions_and_counts_run_live_and_invalidate_other_sessions(harness, runner, revit):
    """Mutations: retake the card snapshot, replay the previous preconditions, or keep the cache after a write."""
    h = harness()
    levels(h, runner)
    session = h.session()
    before = len(revit.requests)
    runner.run(h.collect(h.prepare_call, session, "create_wall", WALL))
    assert len(revit.requests) == before
    receipt, = data(runner.run(h.collect(h.confirm, session)), "execution")
    assert receipt["success"] and receipt["validation"]["after"]["delta"] == 1
    assert sum("CategoryNames" in r["params"].get("code", "") for r in revit.requests[before:]) == 1
    before = len(revit.requests)
    levels(h, runner)
    assert len(revit.requests) == before + 2


@pytest.mark.parametrize("mutation", ["rpc_error", "reconnect", "partial_snapshot"])
def test_failure_or_changed_connection_discards_the_snapshot(mutation, harness, runner, revit, local):
    """Mutations: cache partial replies, ignore RPC refusals, or key reuse only by client object."""
    h = harness()
    levels(h, runner)
    if mutation == "reconnect":
        runner.run(local.disconnect())
    else:
        original = revit.handler

        def broken(request):
            code = request.get("params", {}).get("code", "")
            if mutation == "rpc_error" and "CultureInfo.InvariantCulture" in code:
                return revit.error(request["id"], -32000, "Fake read failure")
            if mutation == "partial_snapshot" and "CategoryNames" in code:
                return revit.code_result(request["id"], {**SNAPSHOT_RESULT, "Warnings": ["grids: unreadable"]})
            return original(request)

        revit.handler = broken
        if mutation == "partial_snapshot":
            runner.run(local.disconnect())
        runner.run(h.collect(h.prepare_call, h.session(), "query_levels", {}))
        revit.handler = original
    before = len(revit.requests)
    levels(h, runner)
    assert len(revit.requests) == before + 2 + (mutation == "reconnect")


@pytest.mark.parametrize("change", ["same_title_new_document", "levels_changed"])
def test_confirm_rejects_project_change_before_dispatch(change, harness, runner, revit):
    """Mutations: trust the card snapshot, compare title alone, or ignore a changed level elevation."""
    h = harness()
    session = h.session()
    runner.run(h.collect(h.prepare_call, session, "create_wall", WALL))
    original = model_handler(document_id="other" if change == "same_title_new_document" else "doc-1")

    def switched(request):
        if change == "levels_changed" and "CategoryNames" in request.get("params", {}).get("code", ""):
            return revit.code_result(request["id"], {**SNAPSHOT_RESULT, "Levels": [
                {**lv, "ElevationMm": lv["ElevationMm"] + 100} for lv in SNAPSHOT_RESULT["Levels"]]})
        return original(request)

    revit.handler = switched
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.confirm, session))
    assert caught.value.payload["error"] == "card_changed"
    assert h.pending(session) is None and not Ledger().recent()
    assert not any("Wall.Create(" in r["params"].get("code", "") for r in revit.requests)
    before = len(revit.requests)
    levels(h, runner)
    assert len(revit.requests) == before + 2


def test_warm_reader_refuses_an_unobserved_switch_before_its_body(harness, runner, revit):
    """R1: run the reader and then report the document mismatch."""
    h = harness()
    levels(h, runner)
    switched = model_handler(document_id="new")
    bodies = []

    def record_body(request):
        if "CultureInfo.InvariantCulture" in request["params"].get("code", ""):
            bodies.append(request)
        return switched(request)

    revit.handler = record_body
    with pytest.raises(ApiError) as caught:
        levels(h, runner)
    assert caught.value.payload["error"] == "document_changed"
    assert not bodies
    callback = revit.requests[-1]["params"]["code"]
    assert callback.index("if (harnessDoc !=") < callback.rindex("HarnessValue()")
    before = len(revit.requests)
    levels(h, runner)
    assert len(revit.requests) == before + 2


def test_non_inline_reader_checks_document_inside_its_callback(harness, runner, revit, monkeypatch):
    """N34: dispatch an unguarded reader when its probes run in separate callbacks."""
    from revit_harness import direct_reads

    h = harness()
    revit.document_changes = True
    levels(h, runner)
    monkeypatch.setattr(direct_reads, "inline_reader", lambda snapshot, pack: False)
    original = revit._answer
    handler = revit.handler
    bodies = []

    def switch_on_dispatch(request):
        if "CultureInfo.InvariantCulture" in request["params"].get("code", ""):
            revit.switch_document()
        return original(request)

    def record(request):
        if "CultureInfo.InvariantCulture" in request["params"].get("code", ""):
            bodies.append(request)
        return handler(request)

    revit._answer, revit.handler = switch_on_dispatch, record
    with pytest.raises(ApiError) as caught:
        levels(h, runner)
    assert (caught.value.status, caught.value.payload["error"]) == (409, "document_changed")
    assert not bodies


@pytest.mark.parametrize("derived", [False, True])
def test_dispatch_bound_element_refused_when_inline_reads_become_unavailable(derived, harness, runner, revit, monkeypatch):
    """R4: dispatch a reader with tool:element_at_dispatch evidence after inline checks become unavailable."""
    h = harness()
    port = h.ports.revit
    issue = port.gate.issue

    def lose_inline(spec, **kwargs):
        binding = next(p for p in spec.parameters if p.name == "element_id")
        assert (binding.choice_evidence if derived else binding.evidence) == "tool:element_at_dispatch"
        port.inline_reads = False
        return issue(spec, **kwargs)

    monkeypatch.setattr(port.gate, "issue", lose_inline)
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.prepare_call, h.session(), "get_element_geometry", {"element_id": 42},
                             derived=["element_id"] if derived else []))
    assert (caught.value.status, caught.value.payload["error"]) == (409, "not_ready")
    assert not any("string idText =" in r["params"].get("code", "") for r in revit.requests)
    assert not Ledger().recent()


def test_failed_live_count_delta_is_in_the_receipt_and_ledger(harness, runner, revit):
    """Mutations: skip either live validator sample, use a synthetic zero delta, or overwrite the report."""
    h = harness()
    revit.handler = model_handler(walls_before=7, walls_after=9)
    events = runner.run(h.collect(h.prepare_call, h.session(), "count_by_level", {"category": "OST_Walls"}))
    receipt, = data(events, "execution")
    assert receipt["error"] == "validation_failed"
    assert receipt["validation"]["before"]["count"] == 7 and receipt["validation"]["after"]["count"] == 9
    assert Ledger().recent()[0]["validation"] == receipt["validation"]
    assert revit.request_counts == {"get_bridge_capabilities": 1, "send_code_to_revit": 2}


def test_selection_membership_is_read_on_every_observation(harness, runner, revit, selection):
    """Mutation: answer a target selection from the warm snapshot or from a previous membership read."""
    h = harness()
    levels(h, runner)
    session = h.session()

    async def selected():
        async with h.bound():
            return (await current_selection(session))["element_ids"]

    assert runner.run(selected()) == [42, 43]
    selection.update(ids=["51"], count=1)
    assert runner.run(selected()) == [51] and len(revit.requests) == 5


def test_selection_reader_card_and_confirm_read_membership_again(harness, runner, model, revit, selection):
    """Mutation: bind a reader to the snapshot's capped selection or replay its card-time IDs on confirm."""
    h = harness()
    levels(h, runner)
    session = h.session()
    model.script("planner", tool_turn(run({}, "get_element_geometry")))
    events = runner.run(h.collect(h.message, session, "Read the selected geometry."))
    assert data(events, "spec")[0]["spec"]["selection"]["element_ids"] == [42, 43]
    selection.update(ids=["52"], count=1)
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.confirm, session))
    assert caught.value.payload["error"] == "selection_changed"
    assert sum("count = ids.Count," in r.get("params", {}).get("code", "") for r in revit.requests) == 2


def test_timeout_of_an_unrelated_rpc_expires_the_shared_snapshot(harness, runner, revit):
    """Mutation: invalidate only for failed run_pack receipts or only for raised exceptions."""
    h = harness()
    levels(h, runner)
    original = revit.handler

    def no_matching_reply(request):
        if request["method"] == "test_timeout":
            return revit.ok("a-different-request", {})
        return original(request)

    async def timeout():
        async with h.bound():
            client = await h.ports.revit.client()
            reply = await client.send_command("test_timeout", {}, timeout=0.05)
            assert not reply.success and "timeout" in reply.error.lower()
            assert h.ports.writes.snapshot is None

    revit.handler = no_matching_reply
    runner.run(timeout())
    before = len(revit.requests)
    levels(h, runner)
    assert len(revit.requests) == before + 3  # The timeout closed the connection.


def test_failed_native_command_inside_successful_rpc_expires_snapshot(harness, runner, revit):
    """Mutation: treat an RPC envelope as a successful Revit operation despite its failed inner result."""
    h = harness()
    levels(h, runner)
    original = revit.handler

    def failed(request):
        if request["method"] == "dry_run_code_in_revit":
            return revit.ok(request["id"], {"success": False, "error": "Fake native refusal"})
        return original(request)

    async def native():
        async with h.bound():
            client = await h.ports.revit.client()
            await client.send_command("dry_run_code_in_revit", {"code": "return 1;"})

    revit.handler = failed
    runner.run(native())
    before = len(revit.requests)
    levels(h, runner)
    assert len(revit.requests) == before + 2


@pytest.mark.parametrize("name", ["structural", "type_name"])
def test_confirm_rereads_bound_and_omitted_pack_defaults(name, harness, runner, local, revit):
    """Mutations: reuse a pack object between card and confirm or compare only unbound defaults."""
    h = harness()
    store = local.store
    path = store.path_of("create_wall")
    pack = yaml.safe_load(path.read_text(encoding="utf-8"))
    store.user_dir.mkdir(exist_ok=True, parents=True)
    path = store.user_dir / path.name
    path.write_text(yaml.safe_dump(pack), encoding="utf-8")
    session = h.session()
    runner.run(h.collect(h.prepare_call, session, "create_wall", WALL))
    param = next(p for p in pack["parameters"] if p["name"] == name)
    param["default"] = True if name == "structural" else "changed type"
    path.write_text(yaml.safe_dump(pack), encoding="utf-8")
    before = len(revit.requests)
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.confirm, session))
    assert caught.value.payload["error"] == "card_changed" and len(revit.requests) == before


@pytest.mark.parametrize("warm", [False, True])
def test_floor_card_and_confirm_collect_preconditions_only_once(warm, harness, runner, revit):
    """Mutations: repeat the precondition snapshot for fingerprinting or reuse the card's family data on confirm."""
    h = harness()
    if warm:
        levels(h, runner)
    original = revit.handler

    def floors(request):
        code = request.get("params", {}).get("code", "")
        if code.startswith("var types = ") and "typeof(FloorType)" in code:
            return revit.code_result(request["id"], [{"Name": "Generic slab", "Id": 10}])
        if "Exists = exists" in code:
            return revit.code_result(request["id"], [{"Id": 4242, "Exists": True, "Matches": True, "Category": "Floors"}])
        return original(request)

    revit.handler = floors
    revit.requests.clear()
    session = h.session()
    runner.run(h.collect(h.prepare_call, session, "create_floor", {
        "type_name": "Generic slab", "level_name": "L1", "x": 0, "y": 0, "width": 1000, "length": 2000}))
    assert revit.request_counts == ({"send_code_to_revit": 1} if warm else {"get_bridge_capabilities": 1, "send_code_to_revit": 2})
    revit.requests.clear()
    receipt, = data(runner.run(h.collect(h.confirm, session)), "execution")
    assert receipt["success"] and receipt["validation"]["passed"]
    assert revit.request_counts == {"send_code_to_revit": 3, "get_available_family_types": 1}


@pytest.mark.parametrize("tool,params,wrong_category", [
    ("get_element_geometry", {"element_id": 42}, False),
    ("get_element_parameters", {"element_id": 42}, False),
    ("elements_in_link", {"link_id": 42, "category": "OST_Walls"}, True),
])
def test_inline_element_picker_validates_live_target_before_the_reader(tool, params, wrong_category,
                                                                      harness, runner, revit):
    """Mutations: skip the targeted ID/category check, execute on an invalid ID, or make a separate choice RPC."""
    h = harness()
    levels(h, runner)
    original = revit.handler
    targets = [{"id": 42, "category": "OST_RvtLinks"}]
    bodies = []

    def lookup(request):
        code = request.get("params", {}).get("code", "")
        if "var ids = new ElementId[]" in code:
            return revit.code_result(request["id"], {"document_id": "doc-1", "items": targets})
        if 'string idText =' in code or 'string linkText =' in code or 'element_id' in code.lower():
            bodies.append(code)
            return revit.code_result(request["id"], {"Id": 42})
        return original(request)

    revit.handler = lookup
    before = len(revit.requests)
    runner.run(h.collect(h.prepare_call, h.session(), tool, params))
    assert len(revit.requests) == before + 1
    targets[:] = [{"id": 42, "category": "OST_Walls"}] if wrong_category else []
    bodies.clear()
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.prepare_call, h.session(), tool, params))
    assert caught.value.payload["error"] == "invalid_choice" and not bodies
    assert len(revit.requests) == before + 2


def test_snapshot_in_flight_cannot_repopulate_cache_after_an_overlapping_write(harness, runner, local, monkeypatch):
    """Mutation: stamp a snapshot with the write count at completion or publish it during an active write."""
    import asyncio
    from revit_harness.snapshots import project_snapshot

    h = harness()
    started, release = asyncio.Event(), asyncio.Event()
    snapshot_now = local.snapshot_now

    async def delayed(*args):
        snap = await snapshot_now(*args)
        started.set()
        await release.wait()
        return snap

    monkeypatch.setattr(local, "snapshot_now", delayed)

    async def overlap():
        async with h.bound():
            reading = asyncio.create_task(project_snapshot())
            await started.wait()
            with h.ports.writes.attempt(False):
                release.set()
                await reading
                await project_snapshot()
            assert h.ports.writes.snapshot is None

    runner.run(overlap())


@pytest.mark.parametrize("watch", [False, True])
def test_completed_write_during_collection_cannot_publish_old_snapshot(watch, harness, runner, local, revit, monkeypatch):
    """W2: remove both epoch and write-count checks after an intervening write has finished."""
    from revit_harness.snapshots import project_snapshot

    revit.document_changes = watch
    h = harness()
    original = local.snapshot_now

    async def write_before_return(*args):
        old = await original(*args)
        with h.ports.writes.attempt(False):
            pass
        return old

    monkeypatch.setattr(local, "snapshot_now", write_before_return)

    async def collect():
        async with h.bound():
            await project_snapshot()

    runner.run(collect())
    assert h.ports.writes.read_version() == 1 and h.ports.writes.snapshot is None


def test_document_observed_by_selection_clears_cached_snapshot(harness, runner, selection):
    """S2/S17: ignore an observed document switch until an RPC fails or the snapshot expires."""
    h = harness()
    levels(h, runner)
    assert h.ports.writes.snapshot is not None
    selection.update(document_id="other")

    async def select():
        async with h.bound():
            return await current_selection(h.session())

    assert runner.run(select())["document_id"] == "other"
    assert h.ports.writes.snapshot is None


def test_dispatch_reconciles_again_after_a_write_during_gate_issue(harness, runner, revit, local, monkeypatch):
    """R4: skip the dispatch reconcile and send a reader reconciled against the old document."""
    h = harness()
    levels(h, runner)
    original = local.gate.issue

    def issue(*args, **kwargs):
        token = original(*args, **kwargs)
        with h.ports.writes.attempt(False):
            revit.handler = model_handler(document_id="other")
        return token

    monkeypatch.setattr(local.gate, "issue", issue)
    revit.requests.clear()
    events = runner.run(h.collect(h.prepare_call, h.session(), "query_levels", {}))
    refusal, = data(events, "execution")
    assert refusal["error"] == "document_changed"
    assert len(revit.requests) == 1 and "CategoryNames" in revit.requests[0]["params"]["code"]


def test_failed_written_code_in_another_session_invalidates_a_direct_read(harness, runner, revit):
    """Mutation: count only structured pack writes or wait for a successful receipt to drop the snapshot."""
    h = harness()
    revit.handler = with_check_code(revit.handler)
    levels(h, runner)
    original = revit.handler

    def refuse(request):
        if request["method"] == "send_code_to_revit" and MARK in request["params"]["code"]:
            return revit.code_result(request["id"], None, False, "Fake execution failure")
        return original(request)

    revit.handler = refuse
    session = h.session()
    runner.run(h.collect(h.prepare_code, session, ARGS))
    receipt, = data(runner.run(h.collect(h.confirm, session)), "execution")
    assert not receipt["success"] and h.ports.writes.read_version() == 1
    before = len(revit.requests)
    levels(h, runner)
    assert len(revit.requests) == before + 2


@pytest.mark.anyio
async def test_batch_task_is_descriptive_and_single_call_fields_still_refuse(server, revit):
    """Mutations: reject the batch description, use its text as an entry task, or accept mixed call shapes."""
    entries = [{"tool": "query_levels", "params": {}}]
    async with connect(server("never")) as client:
        for extra in ({"tool": None}, {"params": {}}, {"derived": []}):
            mixed = await call(client, "call", calls=entries, task="Levels", **extra)
            assert mixed["code"] == "invalid_args" and not revit.requests
        result = await call(client, "call", calls=entries, task="Everything above L2")
        assert result["results"][0]["execution"]["success"]
        assert revit.request_counts == {"get_bridge_capabilities": 1, "send_code_to_revit": 2}
