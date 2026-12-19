"""Expectations on submitted code, checked against the private TCP fake."""
import json

import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import mcp_server
from revit_harness.cards import stored_spec
from revit_harness.written_code import hard_coded_targets
from tests.fake_revit import FakeRevit
from tests.test_grants_and_review import relay
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, REJECT, brief, monitored, reply
from tests.test_write_code import ARGS, DELETING, MARK, accepting, call, checked, compiling, ran, publication


EXPECT = [{"category": "OST_Walls", "added": 2}, {"category": "OST_Doors", "deleted": 1},
          {"category": "OST_Floors", "unchanged": True}]


@pytest.mark.anyio
@pytest.mark.parametrize("keep", [False, True])
async def test_wrong_category_and_followup_check(monitored, compiling, revit, model, keep):
    host = monitored()
    host.grants.add("*")
    revit.document_changes = True
    prior = revit.handler
    reads = []

    def handler(request):
        code = request.get("params", {}).get("code", "")
        if request["method"] == "send_code_to_revit":
            if MARK in code:
                revit.outside_edit(added=range(20, 33), modified=[17])
            if "var addedIds =" in code:
                reads.append(code)
                return FakeRevit.code_result(request["id"], ["OST_StructuralFoundation"] * 7
                    + ["OST_Doors", "OST_Windows", "OST_Grids", "OST_Levels", "OST_Columns", "OST_Ceilings"])
            if "Enum.Parse(typeof(BuiltInCategory)" in code and "GetElementCount" in code:
                return FakeRevit.code_result(request["id"], 0)
        return prior(request)

    revit.handler = handler
    model.turns.extend([reply(**APPROVE), reply(**REJECT)])
    floors = [{"category": "OST_Floors", "added": 7}]
    walls = [{"category": "OST_Walls", "unchanged": True}]
    async with connect(host, accepting([])) as client:
        failed = await call(client, "code", **ARGS, expect=floors)
        assert failed["code"] == "expect_mismatch", failed
        assert "changed instead: OST_StructuralFoundation +7" in failed["text"]
        changed = failed["execution"]["changed_instead"]
        assert len(changed) == 5 and len(reads) == 1 and "17" not in reads[0]
        assert "hint" not in failed and "previous_failure" not in brief(model.requests[0])
    async with connect(host, accepting([])) as client:
        next_card = await call(client, "code", **dict(ARGS, code=ARGS["code"] + "\n// revision"),
                               expect=walls + floors if keep else walls)
        data = brief(model.requests[1])
        assert next_card["code"] == "monitor_rejected" and len(ran(revit)) == 1
        previous = next_card["previous_failure"]
        assert previous == data["previous_failure"]
        assert previous["tool"] == brief(model.requests[0])["tool"] and previous["tool"].startswith("run_once_")
        assert previous["document_id"] == revit.document_id
        assert previous["checks"] == failed["checks"] and previous["changed_instead"] == changed
        assert previous["revision"]["change_seq"] == revit.change_seq and previous["time"]
        assert previous["expect"] == floors and mcp_server.PREVIOUS_FAILURE_NEXT in next_card["next"]
        if keep:
            assert "hint" not in next_card and "dropped_checks" not in previous
        else:
            assert "drops a check" in next_card["hint"]
            assert previous["dropped_checks"] == failed["checks"]
            instruction = model.requests[1]["messages"][0]["content"]
            assert "Never reject because of history alone" in instruction and "ask once" in instruction
            assert "a dropped check after a failure as a mismatch" not in instruction


def live_counts(revit, *, fail=None):
    counts = {"OST_Walls": (5, 7), "OST_Doors": (6, 5), "OST_Floors": (1, 1)}
    original, observations = revit.handler, []

    def handler(request):
        code = request.get("params", {}).get("code", "")
        if request["method"] == "send_code_to_revit":
            if MARK in code:
                observations.append("write")
            if "GetElementCount" in code and "Enum.Parse(typeof(BuiltInCategory)" in code:
                category, = [cat for cat in counts if cat in code]
                after = "write" in observations
                observations.append(category)
                if fail == ("after" if after else "before"):
                    return FakeRevit.code_result(request["id"], None, success=False, error="sample failed")
                return FakeRevit.code_result(request["id"], counts[category][after])
        return original(request)

    revit.handler = handler
    return observations


@pytest.mark.anyio
@pytest.mark.parametrize("mismatch", [False, True])
async def test_expect_surrounds_one_approved_write(server, compiling, revit, mismatch):
    host, prompts = server(no_chat_approval=True), []
    observed = live_counts(revit)
    expect = [dict(row) for row in EXPECT]
    if mismatch:
        expect[1]["deleted"] = 3
    async with connect(host, accepting(prompts)) as client:
        result = await call(client, "code", **ARGS, expect=expect)
        assert "execution" in result, result
        assert result["card"]["spec"]["expect"] == expect
        for text in (result["card"]["card"], prompts[0].message):
            for entry in expect:
                assert text.index("Description:") < text.index(json.dumps(entry)) < text.index("Code sha256:")
        categories = [entry["category"] for entry in expect]
        assert observed == [*categories, "write", *categories]
        assert len(ran(revit)) == len(checked(revit)) == 1
        probes = [r["params"]["code"] for r in revit.requests if r["method"] == "send_code_to_revit"
                  and "WhereElementIsNotElementType().GetElementCount();" in r["params"]["code"]]
        assert len(probes) == 6 and all("if (harnessDoc !=" in code for code in probes)
        assert result["checks"] == result["execution"]["checks"] == [
            {"category": category, "expected": wanted, "actual": actual, "passed": wanted == actual}
            for category, wanted, actual in zip(categories, [2, -3 if mismatch else -1, 0], [2, -1, 0])]
        receipt = result["execution"]
        row, = Ledger().recent()
        assert row["validation"] == receipt["validation"]
        assert row["success"] == receipt["success"] == receipt["validation"]["passed"] == (not mismatch)
        port = host.h.ports.revit
        if mismatch:
            assert result["state"] == "error" and result["code"] == row["error"] == "expect_mismatch"
            assert all(word in result["next"] for word in ("model was changed", "not undone", "NOT saved", "Inspect"))
            assert "saved_tool" not in receipt and "new_tools" not in result
            assert not port.new_tools.pending() and port.store.load(ARGS["name"]) is None
            retry = await call(client, "confirm", session_id=result["session_id"])
            assert retry["code"] == "not_ready" and len(ran(revit)) == 1
        else:
            assert result["state"] == "answered" and "passed" in result["text"] and "no check" not in result["text"]
            assert (await publication(client, result))["saved"] and port.store.load(ARGS["name"])
            assert port.new_tools.pending()[0]["name"] == ARGS["name"]


@pytest.mark.anyio
@pytest.mark.parametrize("fail", ["before", "after"])
async def test_unavailable_counts_never_save(server, compiling, revit, fail):
    host = server()
    live_counts(revit, fail=fail)
    async with connect(host, accepting([])) as client:
        result = await call(client, "code", **ARGS, expect=EXPECT[:1])
    assert not result["execution"]["success"] and not host.h.ports.revit.new_tools.pending()
    assert len(ran(revit)) == (fail == "after")
    if fail == "after":
        assert result["code"] == "expect_unverified" and result["checks"][0]["actual"] is None
    else:
        assert result["execution"]["error"] == "validator_before_failed"


@pytest.mark.anyio
async def test_bad_expect_is_refused_before_any_card(server, compiling, revit):
    host, prompts = server(), []
    async with connect(host, accepting(prompts)) as client:
        for invalid in (None, [], EXPECT * 5, "OST_Walls", [{}], [{"added": 2}],
                        [dict(EXPECT[0], category="Walls")], [dict(EXPECT[0], category="OST_Walls\n")],
                        [dict(EXPECT[0], added=-1)], [dict(EXPECT[0], added=True)], [dict(EXPECT[0], added="two")],
                        [dict(EXPECT[0], deleted=0)], [dict(EXPECT[0], extra=True)], [dict(EXPECT[1], deleted=1.5)],
                        [dict(EXPECT[2], unchanged=False)], [dict(EXPECT[2], unchanged=1)]):
            result = await call(client, "code", **ARGS, expect=invalid)
            assert result["code"] == "invalid_arguments" and "expect" in result["text"], invalid
    assert not prompts and not revit.requests


@pytest.mark.anyio
async def test_conversation_missing_expect_requires_review(server, compiling, revit):
    host, prompts = server(), []
    host.grants = {mcp_server.ALL_TOOLS}
    observed = live_counts(revit)
    async with connect(host, accepting(prompts)) as client:
        for args in (ARGS, DELETING):
            pending = await call(client, "code", **args)
            assert pending["code"] == "agent_review_required" and "card" in pending
            await call(client, "decline", session_id=pending["session_id"])
        assert not ran(revit) and not prompts and not host.granted_runs
        held = await call(client, "code", **DELETING, expect=EXPECT)
        assert held["code"] == "agent_review_required" and not ran(revit)
        reviewed = await call(client, "confirm", session_id=held["session_id"], card_id=held["card"]["card_id"],
                              review="approve", review_reason="The designer asked to remove this specific item.")
        assert reviewed["agent_reviewed"] and reviewed["execution"]["success"]
        observed.clear()
        # The first tool may still be visible in the saving catalogue.
        considered = [*ARGS["considered"], "drop_marked: removes levels and cannot label their count"]
        held = await call(client, "code", **dict(ARGS, considered=considered), expect=EXPECT)
        assert held["code"] == "agent_review_required" and held["monitor_cause"] == "not_configured"
        done = await call(client, "confirm", session_id=held["session_id"], card_id=held["card"]["card_id"],
                          review="approve", review_reason="This code uses the requested levels and label.")
        assert done["agent_reviewed"] and done["execution"]["success"] and not prompts
        assert host.granted_runs == 2


@pytest.mark.anyio
async def test_chat_once_optional_then_chat_grant_reviews_missing_expect(server, compiling, revit):
    async with connect(server()) as client:
        pending = await call(client, "code", **ARGS)
        assert pending["code"] == "ask_in_chat" and "expect" not in pending["card"]["spec"]
        done = await call(client, "confirm", session_id=pending["session_id"], card_id=pending["card"]["card_id"],
                          designer_reply="Approve this and future changes", designer_decision="conversation")
        assert done["execution"]["success"] and "no check was defined" not in done["text"]
        assert done["state"] == "check" and done["counts_measured"] is None
        assert (await call(client, "code", **DELETING))["code"] == "agent_review_required"
        assert len(checked(revit)) == 2 and len(ran(revit)) == 1


@pytest.mark.anyio
async def test_chat_confirmation_reports_mismatch(server, compiling, revit):
    live_counts(revit)
    async with connect(server()) as client:
        pending = await call(client, "code", **ARGS, expect=[dict(EXPECT[0], added=0)])
        assert '"added": 0' in pending["text"] and not ran(revit)
        failed = await call(client, "confirm", session_id=pending["session_id"], card_id=pending["card"]["card_id"],
                            designer_reply="Once")
        assert failed["state"] == "error" and failed["code"] == "expect_mismatch" and failed["chat_approved"]
        assert failed["checks"][0]["actual"] == 2 and "NOT saved" in failed["next"]


@pytest.mark.parametrize("body", [
    "new ElementId(7L)", "new Autodesk.Revit.DB.ElementId(/* here */ 1234)",
    "document.GetElement(123)", 'document.GetElement("unique-id")',
    "new XYZ(1234, -2_000.5, 3000d)", "XYZ(1000,0,0); XYZ(1001,1002,0)",
    "new[] {1234, 5678, 9012}", "double[,] a = {{ 1234, 5678 }, { 9012, 0 }}",
])
def test_single_use_literals_regardless_of_parameters(body):
    assert hard_coded_targets(body, [])
    assert hard_coded_targets(body, ARGS["parameters"])


@pytest.mark.parametrize("body", [
    "/* new ElementId(4) */ return 1;", "// XYZ(1111,2222,3333)\nreturn 1;",
    'return "new ElementId(7) GetElement(99) XYZ(1234,5678,9012)";',
    "document.GetElement(id); new ElementId(someId);", "new XYZ(0.1234, 2222, 3333)",
    "Other(1111,2222,3333);", "var a = 1000; var b = 2000; return 3000;",
])
def test_no_fixed_targets(body):
    assert not hard_coded_targets(body, [])


@pytest.mark.anyio
@pytest.mark.usefixtures("saving_cards")
async def test_single_use_review_inspection_keep_and_duplicate_guard(server, compiling, revit):
    host = server()
    args = dict(DELETING, name="aaa_fixed_target", task="Isolate a proprietary fixture",
                description="Isolates a proprietary fixture.", code="// LabelMarker\nreturn document.GetElement(new ElementId({id}));")
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **args)
        assert done["execution"]["success"] and (await publication(client, done))["single_use"] is True
    port = host.h.ports.revit
    row, = port.new_tools.pending()
    assert row["single_use"] is True and port.new_tools.single_use()[args["name"]] == row["code_sha256"]
    async with connect(server()) as client:
        assert (await call(client, "review_tools"))["tools_to_review"][0]["single_use"] is True
        assert (await relay(client, keep=[args["name"]]))["kept"] == [args["name"]]
        for query in ({}, {"query": "proprietary fixture"}):
            result = await call(client, "tools", **query)
            assert args["name"] not in [r["name"] for r in result["tools"] + result.get("nearest", [])]
        inspected = await call(client, "tools", names=[args["name"]])
        assert inspected["tools"][0]["single_use"] is True
        for code in (args["code"], args["code"] + " // second"):
            proposed = await call(client, "code", **dict(args, name="aaa_other_target", code=code))
            assert proposed["code"] == "ask_in_chat", proposed
        assert (await call(client, "code", **args))["code"] == "name_taken"
        port.store.solidify(name=args["name"], code="return 1;", description="A fresh template.")
        fresh = await call(client, "tools", names=[args["name"]])
        assert "single_use" not in fresh["tools"][0]


@pytest.mark.anyio
@pytest.mark.parametrize("scope", ["conversation", "project"])
async def test_user_write_requires_expect_and_reports_actual_on_card_and_ledger(server, compiling, revit, scope):
    from tests.test_evolution import NAME, install
    from tests.test_project_grants import URI, choose, designer

    host = server()
    port, _, _ = install(host)
    port.new_tools.trust(port.store, NAME)
    samples = live_counts(revit)
    args = {"tool": NAME, "params": {}}
    if scope == "conversation":
        host.grants.add("*")
    else:
        from revit_harness.project_grants import project_from_roots
        host.project_grants.allow(project_from_roots([URI], str), "Fake designer")
    async with designer(host, choose([], 0), uris=[URI]) as client:
        assert (await call(client, "call", **args))["code"] == "expect_required"
        assert (await call(client, "code", **ARGS))["code"] == "name_taken"
        for invalid in (None, [], [{"category": "Walls", "added": 1}], [{"category": "OST_Walls", "deleted": -2}]):
            assert (await call(client, "call", **args, expect=invalid))["code"] == "invalid_arguments"
        assert not samples and not Ledger().recent()
        expect = [dict(EXPECT[0], added=1)]
        done = await call(client, "call", **args, expect=expect)
        assert done["code"] == "expect_mismatch", done
        assert done["card"]["spec"]["expect"] == expect and "Expect:" in done["card"]["card"]
        row, = Ledger().recent()
        assert row["error"] == "expect_mismatch" and row["validation"] == done["execution"]["validation"]
        assert done["checks"] == [{"category": "OST_Walls", "expected": 1, "actual": 2, "passed": False}]
        assert samples == ["OST_Walls", "write", "OST_Walls"] and len(ran(revit)) == 1
        assert (await call(client, "confirm", session_id=done["session_id"]))["code"] == "not_ready"


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["expect_mismatch", "expect_unverified"])
async def test_user_tool_memory_across_connections_and_only_checked_success_clears(server, compiling, revit, failure):
    from tests.test_evolution import NAME, install
    from tests.test_write_batch import card_ids

    host = server()
    _, path, _ = install(host)
    template = path.read_bytes()
    original = revit.handler
    live_counts(revit, fail="after" if failure == "expect_unverified" else None)
    args = {"tool": NAME, "params": {}}
    expect = [{"category": "OST_Walls", "added": 1}]
    async with connect(host, accepting([])) as client:
        failed = await call(client, "call", **args, expect=expect)
        assert failed["code"] == failure and "previous_failure" not in failed
        assert len(ran(revit)) == 1 and path.read_bytes() == template
    revit.handler = original
    live_counts(revit)
    async with connect(host) as client:
        issued = await call(client, "call", **args)
        record = issued["previous_failure"]
        assert record["error"] == failure and record["checks"] == failed["checks"]
        assert record["expect"] == expect and record["fingerprint"] and not record.get("stale")
        assert mcp_server.PREVIOUS_FAILURE_NEXT in issued["next"] and len(ran(revit)) == 1
        unchecked = await call(client, "confirm", **card_ids(issued), designer_reply="Once")
        assert unchecked["execution"]["success"] and len(ran(revit)) == 2
        issued = await call(client, "call", **args, expect=[{"category": "OST_Walls", "unchanged": True}])
        assert issued["previous_failure"] == record and len(ran(revit)) == 2
        passed = await call(client, "confirm", **card_ids(issued), designer_reply="Once")
        assert passed["execution"]["success"] and passed["checks"][0]["passed"]
        assert "previous_failure" not in await call(client, "call", **args, expect=expect)
        assert len(ran(revit)) == 3 and not host.previous_failures


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["unrelated", "document", "watcher", "regression", "removed", "truncated", "gap"])
async def test_prior_failure_uses_current_journal_without_retry(server, compiling, revit, change):
    host = server()
    revit.document_changes = True
    live_counts(revit)
    original = revit.handler

    def handler(request):
        code = request.get("params", {}).get("code", "")
        if request["method"] == "send_code_to_revit" and MARK in code:
            revit.outside_edit(added=[777])
        if "var addedIds =" in code:
            return revit.code_result(request["id"], ["OST_Doors"])
        return original(request)

    revit.handler = handler
    args = dict(ARGS, expect=[{"category": "OST_Walls", "added": 1}])
    async with connect(host, accepting([])) as client:
        failed = await call(client, "code", **args)
        assert failed["code"] == "expect_mismatch" and revit.change_seq == 1
    if change == "document":
        revit.switch_document()
    elif change == "watcher":
        revit.restart_bridge()
    elif change == "regression":
        revit.change_seq = 0
        revit.events.clear()
    elif change == "removed":
        revit.outside_edit(deleted=[777])
    elif change == "truncated":
        revit.truncate_event()
    elif change == "gap":
        revit.events.clear()
    else:
        revit.outside_edit(modified=[778])
    async with connect(host) as client:
        card = await call(client, "code", **args)
        assert card["state"] == "card" and len(ran(revit)) == 1
        if change == "unrelated":
            assert not card["previous_failure"].get("stale") and mcp_server.PREVIOUS_FAILURE_NEXT in card["next"]
        else:
            assert card["previous_failure"]["stale"] is True and mcp_server.PREVIOUS_FAILURE_NEXT not in card["next"]
            if change == "document":
                assert set(card["previous_failure"]) == {"tool", "stale"}


@pytest.mark.anyio
async def test_autonomy_monitor_sees_unverified_check_but_can_approve(monitored, model, compiling, revit):
    from tests.test_autonomy import AUTO, unattended
    from tests.test_write_batch import card_ids

    host = monitored()
    model.turns.extend([reply(**APPROVE), reply(**APPROVE)])
    original = revit.handler
    live_counts(revit, fail="after")
    async with connect(host) as client:
        await unattended(client)
        first = await call(client, "code", **ARGS, expect=EXPECT[:1])
        failed = await call(client, "confirm", **card_ids(first), **AUTO)
        assert failed["code"] == "expect_unverified" and failed["autonomous"]
        assert len(ran(revit)) == 1 and len(model.requests) == 1
        revit.handler = original
        live_counts(revit)
        passed = await call(client, "code", **ARGS, expect=EXPECT[:1])
        assert passed["execution"]["success"] and passed["autonomous"] and len(ran(revit)) == 2
        assert passed["previous_failure"] == brief(model.requests[1])["previous_failure"]
        assert passed["previous_failure"]["error"] == "expect_unverified"
        assert mcp_server.PREVIOUS_FAILURE_NEXT in passed["next"] and not host.previous_failures
        assert (await call(client, "status"))["unverified_writes"]["count"] == 1


@pytest.mark.anyio
async def test_last_twenty_failed_tool_document_pairs_only(server, compiling, revit):
    host = server()
    live_counts(revit)
    async with connect(host, accepting([])) as client:
        failed = await call(client, "code", **ARGS, expect=[{"category": "OST_Walls", "added": 1}])
    spec = stored_spec(failed["card"]["spec"])
    for n in [*range(19), 0, 19, 20]:
        item = spec.model_copy(update={"snapshot_document_id": str(n)})
        host.record_check(item, ARGS["name"], str(n), failed["execution"], None, None, spec.snapshot_fingerprint)
    assert [doc for _, doc in host.previous_failures] == [*map(str, range(2, 19)), "0", "19", "20"]
    assert not server().previous_failures and len(ran(revit)) == 1


@pytest.mark.anyio
@pytest.mark.usefixtures("individual_entries")
async def test_partial_batch_counts_once_and_reports_previous_failure_by_entry(server, revit, compiling):
    from tests.test_evolution import NAME, install
    from tests.test_write_batch import card_ids

    host = server()
    port, _, _ = install(host)
    port.new_tools.trust(port.store, NAME)
    live_counts(revit)
    entry = {"tool": NAME, "params": {}, "expect": EXPECT[:1]}
    async with connect(host, accepting([])) as client:
        issued = await call(client, "call", calls=[entry] * 3)
        partial = await call(client, "confirm", **card_ids(issued))
        assert partial["results"][0] == dict(index=1, ids=[4242])
        assert [r["status"] for r in partial["results"][1:]] == ["failed", "not_run"]
        assert partial["counts"] == {"OST_Walls": 2} and partial["text"] == "Completed 1 of 3 writes. Failed: 2."
        status = await call(client, "status")
        assert status["unverified_writes"]["count"] == 1
        assert "expect_mismatch" in status["unverified_writes"]["recent"][0]["error"]
        issued = await call(client, "call", calls=[entry, entry])
        assert [f["entry"] for f in issued["previous_failure"]] == [1, 2]
        assert mcp_server.PREVIOUS_FAILURE_NEXT in issued["next"] and len(ran(revit)) == 2
