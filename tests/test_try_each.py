"""One transaction per loop, with a private TCP fake for the guarded callbacks."""
import asyncio
import re
from pathlib import Path

import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import after_review, board, guides, loop_results, mcp_server, run_history
from tests.fake_revit import WALL
from tests.test_async_calls import collect
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server, status_entries
from tests.test_monitor import APPROVE, monitored, reply
from tests.test_write_batch import card_ids
from tests.test_write_code import ARGS, call, compiling


pytestmark = pytest.mark.anyio
LOOP = dict(ARGS, task="Create the scheduled levels", parameters=[], uses=["TryEach"],
            code="// MakeLevels\nreturn TryEach(document, Enumerable.Range(0, 38).ToArray(), "
                 "i => Level.Create(document, i * 12.0));",
            expect=[{"category": "OST_Levels", "added": 38}])


def failures(n):
    return [dict(index=i, row=str(i), error="bad input " + str(i), check="exception") for i in range(n)]


def fake_loop(revit, n=36, k=2, *, hosted=(), warned=None, missing=(), hosts=None, unavailable=False, raw=False):
    original = revit.handler
    ids = list(range(100, 100 + n))
    state = dict(reads=[], kept=[], writes=[])

    def handle(request):
        code = request.get("params", {}).get("code", "")
        rid = request["id"]
        if request["method"] == "send_code_to_revit":
            if "MakeLevels" in code:
                state["writes"].append(code)
                result = dict(created=ids, failed=failures(k))
                if not raw:
                    result.update(rows=n + k, hosted=list(hosted))
                    if warned is not None:
                        result["warned"] = list(warned)
                if "HarnessLoopCounts" in code:
                    # Model the in-transaction count check, before any ids can disappear on commit.
                    expected = int(re.search(r"var harnessExpected = new int\[\] \{ (\d+)", code)[1])
                    rollback = (n > expected or n + k < expected) and ".RollBack()" in code
                    if not rollback:
                        state["kept"] = ids
                    result = dict(HarnessLoopCounts=[n], RolledBack=rollback, Value=result)
                else:
                    state["kept"] = ids
                return revit.code_result(rid, result)
            if "var harnessCreated =" in code:
                state["reads"].append(code)
                return revit.code_result(rid, [dict(id=i, host=(hosts or {}).get(i)) for i in ids if i not in missing],
                                         success=not unavailable)
            if "GetElementCount" in code and "Enum.Parse(typeof(BuiltInCategory)" in code:
                return revit.code_result(rid, len(state["kept"]))
        return original(request)

    revit.handler = handle
    return state


@pytest.fixture
def confirm_after_commit(monkeypatch):
    monkeypatch.setattr(loop_results, "CONFIRM_AFTER_COMMIT", True)


async def test_loop_partial_is_approved_with_evidence(server, compiling, revit, confirm_after_commit):
    host = server()
    state = fake_loop(revit, raw=True)
    async with connect(host, accepting([])) as client:
        result = await call(client, "code", **LOOP)
        assert result["state"] == "answered" and result["partial"], result["text"]
        assert result["text"] == "Created 36 of 38. 2 rows failed."
        assert result["failed"] == failures(2) and result["checks"][0]["passed"]
        assert result["checks"][0]["actual"] == 36 and len(state["kept"]) == 36
        assert len(state["writes"]) == len(state["reads"]) == 1
        evidence = Ledger().get(result["execution"]["evidence_id"])
        assert evidence["success"] and evidence["partial"] and evidence["failed"] == result["failed"]
        example, = run_history.read(host.h.ports.revit.new_tools)
        assert example["partial"] and run_history.eligible(example)
        assert len((await call(client, "state"))["repairs"]) == 2


@pytest.mark.parametrize("expect", [True, False])
async def test_loop_counts_hosting_without_post_commit_reads(server, compiling, revit, expect):
    hosted = [dict(id=i, host=7, hosting=kind) for i, kind in enumerate(("floor", "face", "wall", "wall"), 100)]
    state = fake_loop(revit, 38, 0, hosted=hosted, missing=[104], hosts={102: 8})
    args = LOOP.copy()
    if not expect:
        del args["expect"]
    async with connect(server(), accepting([])) as client:
        result = await call(client, "code", **args)
        assert result["state"] == ("answered" if expect else "check") and len(state["writes"]) == 1
        assert not state["reads"]
        calls = [r["params"]["code"] for r in revit.requests if r["method"] == "send_code_to_revit"]
        assert "MakeLevels" in calls[-1]
        assert result["hosted"] == {"floor": 1, "face": 1, "wall": 2}
        execution = result["execution"]
        assert execution["result"]["hosted"] == hosted and execution["result"]["created"] == list(range(100, 138))
        for item in (result, execution, execution["result"], Ledger().get(execution["evidence_id"])):
            assert not {"partial", "warned", "created_unverified", "host_changed"}.intersection(item)
            assert not item.get("failed")
        assert not (await call(client, "state"))["repairs"]


@pytest.mark.parametrize("n", [36, 30])
async def test_loop_ignores_warning_rows_even_from_older_code(server, compiling, revit, n):
    warned = [dict(id=103, index=3, text="Check constraints")]
    fake_loop(revit, n, warned=warned)
    async with connect(server(), accepting([])) as client:
        result = await call(client, "code", **LOOP)
        execution = result["execution"]
        assert execution["success"] == (n == 36)
        for item in (result, execution, execution["result"], Ledger().get(execution["evidence_id"])):
            assert "warned" not in item
        repairs = (await call(client, "state"))["repairs"]
        assert [r["check"] for r in repairs] == (["exception", "exception"] if n == 36 else [])


@pytest.mark.parametrize("n", [30, 39])
async def test_loop_unexplained_delta_rolls_back_before_commit(server, compiling, revit, n):
    state = fake_loop(revit, n)
    host = server()
    async with connect(host, accepting([])) as client:
        result = await call(client, "code", **LOOP)
        assert result.get("code") == "expect_mismatch" and result["checks"][0]["actual"] == n
        assert result["execution"]["rolled_back"] and "rolled back" in result["next"]
        assert not result["execution"].get("changed_instead") and not host.previous_failures
        assert not state["kept"] and not state["reads"] and len(state["writes"]) == 1
        code, = state["writes"]
        assert "new SubTransaction(document)" in code and "GetElementCount()" in code
        assert "TransactionStatus.RolledBack" in code and "TransactionStatus.Committed" in code
        assert not (await call(client, "state"))["repairs"]


@pytest.mark.parametrize("warnings,confirm", [(False, False), (True, False), (False, True), (True, True)])
def test_repair_checks_switch_independently(monkeypatch, warnings, confirm):
    monkeypatch.setattr(board, "MAP_WARNINGS", warnings)
    monkeypatch.setattr(loop_results, "CONFIRM_AFTER_COMMIT", confirm)
    receipt = dict(failed=failures(1), warned=[dict(id=101, index=1, text="Check constraints")],
                   host_changed=[dict(index=2, row="", error="Changed host", check="host_changed", element_id=102)])
    repairs = board.Repairs()
    repairs.record("c1", "Make levels", receipt, lambda item: item)
    checks = [item["check"] for item in repairs.public()["repairs"]]
    assert checks.count("exception") == 1
    assert ("host_changed" in checks) is confirm
    assert ("warning" in checks) is warnings


@pytest.mark.parametrize("unavailable", [False, True])
async def test_loop_one_document_guard_checks_ids_and_all_hosts(server, compiling, revit, unavailable,
                                                               confirm_after_commit, monkeypatch):
    monkeypatch.setattr(board, "MAP_WARNINGS", True)
    hosted = [dict(id=i, host=7, hosting=kind) for i, kind in enumerate(("floor", "face", "wall", "wall"), 100)]
    warned = [dict(id=103, index=3, text="Check constraints")]
    state = fake_loop(revit, 38, 0, hosted=hosted, missing=[104], hosts={100: 7, 101: 7, 102: 8},
                      warned=warned, unavailable=unavailable)
    async with connect(server(), accepting([])) as client:
        result = await call(client, "code", **LOOP)
        assert len(state["reads"]) == 1
        guard, = [r["params"]["code"] for r in revit.requests if "var harnessCreated =" in r.get("params", {}).get("code", "")]
        assert 'if (harnessDoc != "doc-1")' in guard and ".Host" in guard and "document.GetElement" in guard
        evidence = Ledger().get(result["execution"]["evidence_id"])
        assert evidence["warned"] == warned
        created = result["execution"]["result"]["created"]
        if unavailable:
            assert result["created_unverified"] and len(created) == 38 and not result.get("failed")
        else:
            assert 104 not in created and 102 in created and 103 in created and result["partial"]
            assert result["hosted"] == dict(floor=1, face=1)
            gone, = result["failed"]
            assert gone["index"] == 4 and gone["row"] == "" and gone["check"] == "gone_after_commit"
            assert evidence["failed"] == [gone]
            repairs = (await call(client, "state"))["repairs"]
            assert sorted(r["check"] for r in repairs) == ["gone_after_commit", "host_changed", "host_changed", "warning"]
            warning, = [r for r in repairs if r["check"] == "warning"]
            assert warning["element_id"] == 103 and warning["error"] == "Check constraints"


async def test_loop_legacy_does_not_accept_shortfalls(server, compiling, revit):
    state = fake_loop(revit)
    async with connect(server(no_chat_approval=True), accepting([])) as client:
        result = await call(client, "code", **LOOP, single_use=True)
        assert result["code"] == "expect_mismatch" and "partial" not in result
        assert not state["reads"] and len(state["kept"]) == 36
        assert "repairs_open" not in await call(client, "status")


async def test_saved_loop_keeps_ids_in_compact_batch(server, compiling, revit, confirm_after_commit):
    host = server()
    port = host.h.ports.revit
    port.store.solidify(name="make_levels", code=LOOP["code"], description="Create scheduled levels.")
    port.new_tools.trust(port.store, "make_levels")
    fake_loop(revit, missing=[101])
    async with connect(host, accepting([])) as client:
        entry = dict(tool="make_levels", params={}, expect=LOOP["expect"])
        card = await call(client, "call", calls=[entry])
        done = await call(client, "confirm", **card_ids(card))
        assert done["state"] == "answered", done["text"]
        assert done["results"] == [dict(index=1, ids=[100, *range(102, 136)])]
        assert (await call(client, "status"))["repairs_open"] == 3


@pytest.mark.parametrize("lost", [0, 1])
async def test_approved_partial_after_review_is_an_example(monitored, compiling, revit, monkeypatch, model, lost,
                                                         confirm_after_commit):
    host = monitored()
    host.grants.add("*")
    revit.document_changes = True
    fake_loop(revit, missing=[135] if lost else [])
    original = revit.handler

    def write(request):
        if request["method"] == "send_code_to_revit" and "MakeLevels" in request["params"]["code"]:
            revit.outside_edit(added=range(100, 136 - lost))
        return original(request)

    async def measured(*args):
        return dict(added=38, modified=0, deleted=0)

    revit.handler = write
    monkeypatch.setattr(after_review, "measure", measured)
    model.turns.append(reply(**APPROVE))
    async with connect(host, accepting([])) as client:
        result = await call(client, "code", **LOOP)
        assert result.get("monitor") == "after" and result["partial"], result["text"]
        async with asyncio.timeout(3):
            while True:
                row, = run_history.read(host.h.ports.revit.new_tools)
                if row.get("rejected") is not None:
                    break
                await asyncio.sleep(.02)
        assert row["partial"] and run_history.eligible(row) and not host.run_differs


async def test_no_expect_switch_on_post_commit_read_preserves_receipt(server, compiling, revit, confirm_after_commit):
    fake_loop(revit)
    previous = revit.handler
    switched = False

    def switch(request):
        nonlocal switched
        code = request.get("params", {}).get("code", "")
        if request["method"] == "send_code_to_revit":
            if "MakeLevels" in code:
                switched = True
            elif switched and "GetHashCode" in code:
                return revit.code_result(request["id"], dict(document="other", modified=False))
        return previous(request)

    revit.handler = switch
    async with connect(server(), accepting([])) as client:
        result = await call(client, "code", **{k: v for k, v in LOOP.items() if k != "expect"})
        assert result["state"] == "check" and result["created_unverified"], result["text"]
        assert len((await call(client, "state"))["repairs"]) == 2


def test_chat_instructions_require_repairs():
    # Task book 32 N2: every write reply carries repairs_open, so the agent reads repairs only when it is above 0.
    text = "Read harness_state.repairs only when a reply shows repairs_open above 0; repair or abandon each item."
    assert text in mcp_server.INSTRUCTIONS and len(mcp_server.instructions_for("direct", True)) < 2500
    assert "Before you report the task as done, read harness_state.repairs" not in mcp_server.INSTRUCTIONS
    assert text not in mcp_server.INSTRUCTIONS_020 and text not in mcp_server.DELEGATE_INSTRUCTIONS


def test_loop_contract_is_documented():
    for name in ("CLAUDE.md", "README.md", "CHANGELOG.md"):
        text = (Path(__file__).parents[1] / name).read_text(encoding="utf-8")
        for token in ("TryEach", "IsCreated", "partial", "repairs_open", "abandon"):
            assert token in text, (name, token)
        if name == "CLAUDE.md":
            assert any("MAP_WARNINGS" in line and "CONFIRM_AFTER_COMMIT" in line and "owner" in line
                       for line in text.splitlines())


def test_guides_explain_the_creation_check():
    assert all("TryEach" not in rule for rule in guides.catalogue["planning"].rules)
    assert any("run-once" in rule and "TryEach" in rule for rule in guides.catalogue["code"].rules)
    example = guides.catalogue["code"].example
    for phrase in ("IsCreated(", "sub-transaction", "valid element", "rolled back", "failed"):
        assert phrase in example


async def test_repairs_before_async_collection_and_overflow(monitored, compiling, revit, model):
    host = monitored(review_first=True)
    host.grants.add("*")
    fake_loop(revit, n=0, k=53)
    model.turns.append(reply(**APPROVE))
    async with connect(host, accepting([])) as client:
        ticket = await call(client, "code", **LOOP, wait=False)
        assert ticket["accepted"]
        async with asyncio.timeout(4):
            board = await call(client, "state")
            while not board["done"]:
                board = await call(client, "state", since=board["seq"], wait_s=2)
        assert len(board["repairs"]) == 50 and board["repairs_more"] == 3
        assert all(r["call"] == ticket["id"] and r["task"] == LOOP["task"] for r in board["repairs"])
        assert len({r["id"] for r in board["repairs"]}) == 50
        assert (await call(client, "status"))["repairs_open"] == 53
        assert (await collect(client, ticket))["partial"]
        report = (await call(client, "status", report="full"))["unattended_report"]
        repairs = await status_entries(client, "repairs")
        assert len(repairs) == 53 and {r["outcome"] for r in repairs} == {"open"}
        assert report["repairs"] == repairs[:5][::-1]
        assert report["runs"][-1]["partial"] and report["runs"][-1]["success"]


@pytest.mark.parametrize("tool", ["call", "code"])
async def test_repairs_require_same_connection_success_or_reason(server, compiling, revit, tool):
    host = server()
    fake_loop(revit)
    reason = "The owner removed this row from the schedule."
    async with connect(host, accepting([])) as client, connect(host, accepting([])) as other:
        await call(client, "code", **LOOP)
        a, b = (await call(client, "state"))["repairs"]
        assert {k: a[k] for k in failures(1)[0]} == failures(1)[0]
        assert (await call(other, "state"))["repairs"] == []
        for peer, why in ((client, " too short "), (other, reason)):
            bad = await call(peer, tool, abandon=[dict(id=b["id"], reason=why)])
            assert bad["state"] == "error" and bad["status"] == 422
        wrong = await call(client, "code", **ARGS, expect=LOOP["expect"], repairs=[a["id"]])
        assert wrong["code"] == "expect_mismatch" and (await call(client, "status"))["repairs_open"] == 2
        if tool == "call":
            from tests.test_builtin_review import wall_calls
            work = dict(tool="create_wall", params=WALL)
            wall_calls(revit, 1)
        else:
            work = ARGS
        done = await call(client, tool, **work, repairs=[a["id"]])
        assert done["execution"]["success"], done
        assert (await call(client, "state"))["repairs"] == [b]
        count = len(revit.requests)
        assert (await call(client, tool, abandon=[dict(id=b["id"], reason=reason)]))["state"] == "answered"
        board = await call(client, "state")
        assert len(revit.requests) == count and not board["repairs"]
        assert board["done"][-1]["ok"]
        for mode in ("brief", "full"):
            status = await call(client, "status", report=mode)
            assert status["repairs_open"] == 0
            assert a["build"] == b["build"] == status["build"]["label"]
            assert status["unattended_report"]["repairs"] == [dict(a, outcome="repaired"),
                                                               dict(b, outcome="abandoned", reason=reason)]


async def test_repair_plan_follows_the_card_through_chat_confirmation(server, compiling, revit):
    fake_loop(revit)
    async with connect(server()) as client:
        async def approve(card):
            return await call(client, "confirm", session_id=card["session_id"], card_id=card["card"]["card_id"],
                              designer_reply="Approve this once", designer_decision="once")

        await approve(await call(client, "code", **LOOP))
        a, b = (await call(client, "state"))["repairs"]
        reason = "No corresponding level in this phase."
        card = await call(client, "code", **ARGS, repairs=[a["id"]], abandon=[dict(id=b["id"], reason=reason)])
        assert card["code"] == "ask_in_chat"
        assert (await call(client, "state"))["repairs"] == [a, b]
        assert (await approve(card))["execution"]["success"]
        assert not (await call(client, "state"))["repairs"]
