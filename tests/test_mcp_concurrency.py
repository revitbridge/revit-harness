"""Concurrent tools/call requests over one SDK session, with a delayed TCP add-in."""
import asyncio
import json
import threading

import pytest

from revit_harness import monitor
from tests.fake_revit import FakeRevit
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, DERIVED, monitored
from tests.test_probe import TITLE
from tests.test_write_code import call, compiling


pytestmark = pytest.mark.anyio


async def test_busy_lookups_bypass_dialog_scan_bridge_and_monitor(monitored, monkeypatch, revit):
    host = monitored()
    host.grants.add("*")
    entered, release = asyncio.Event(), asyncio.Event()
    operations = []

    async def blocked(operation, *args, **kwargs):
        operations.append(operation)
        entered.set()
        await release.wait()
        return monitor.Review(**APPROVE), None

    async def no_scan(*args):
        raise AssertionError("Busy status scanned for a Revit window")

    monkeypatch.setattr(monitor, "ask", blocked)
    async with connect(host, accepting([])) as client:
        assert (await call(client, "status"))["in_flight"] == []
        task = asyncio.create_task(call(client, "call", **DERIVED))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            count = len(revit.requests)
            with monkeypatch.context() as patch:
                patch.setattr(host.h.ports.revit.dialogs, "read", no_scan)
                async with asyncio.timeout(1):
                    status = await call(client, "status")
                    row, = status["in_flight"]
                    assert row["tool"] == DERIVED["tool"] and row["stage"] == "review"
                    assert row["elapsed_ms"] >= 0 and status["revit_reachable"]
                    session = await call(client, "status", session_id=row["session_id"])
                    assert session["in_flight"][0]["stage"] == "review"
                    assert (await call(client, "tools", task="create grid"))["picked_by"] == "lexical"
                assert operations == ["review"] and len(revit.requests) == count
        finally:
            release.set()
        assert (await task)["execution"]["success"]
        assert (await call(client, "status"))["in_flight"] == []


async def test_status_uses_cache_between_lock_holders(server, monkeypatch):
    host = server()
    entered, release = asyncio.Event(), asyncio.Event()
    timed = host._timed_call

    async def delayed(ctx, params):
        if params.name == "harness_call":
            entered.set()
            await release.wait()
        return await timed(ctx, params)

    monkeypatch.setattr(host, "_timed_call", delayed)
    async with connect(host) as client:
        waiting = [asyncio.create_task(call(client, "call", tool="missing", params={})) for _ in range(21)]
        try:
            await asyncio.wait_for(entered.wait(), 2)
            result = await asyncio.wait_for(call(client, "status"), 1)
            assert len(result["in_flight"]) == 20
            assert all(row["stage"] == "queued" for row in result["in_flight"])
            assert not result["revit_reachable"]
        finally:
            release.set()
            await asyncio.gather(*waiting)


@pytest.mark.parametrize("opt_out", [False, True])
async def test_planning_advice_is_chat_only(server, opt_out):
    async with connect(server(no_chat_approval=opt_out)) as client:
        text = (await client.initialize()).instructions
        assert len(text) < 2500
        assert "do not poll harness_status" not in text
        for phrase in ("planning guide", "harness_state"):
            assert (phrase in text) is not opt_out


async def test_reads_and_probes_share_fifo_but_lookups_do_not(server, compiling, revit):
    original = revit.handler
    order = []
    entered, release = threading.Event(), threading.Event()

    def handler(request):
        code = request.get("params", {}).get("code", "")
        if request["method"] == "dry_run_code_in_revit":
            order.append(code)
            if len(order) == 1:
                entered.set()
                assert release.wait(1.8)
            return FakeRevit.ok(request["id"], dict(success=True, rolled_back=True, result=json.dumps(code)))
        if "return levels;" in code:
            order.append("levels")
        return original(request)

    revit.handler = handler
    async with connect(server()) as client:
        probe = dict(TITLE, code="return 123;")
        first = asyncio.create_task(call(client, "code", **TITLE))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            second = asyncio.create_task(call(client, "call", tool="query_levels", params={}))
            third = asyncio.create_task(call(client, "code", **probe))
            helpers, guides = await asyncio.gather(
                call(client, "tools", kind="helpers", names=["Pt"]),
                call(client, "tools", kind="guides", names=["reference-geometry"]))
            assert helpers["tools"][0]["name"] == "Pt" and guides["tools"][0]["name"] == "reference-geometry"
            assert not any(task.done() for task in (first, second, third))
        finally:
            release.set()
        a, b, c = await asyncio.gather(first, second, third)
        assert order == [TITLE["code"], "levels", probe["code"]]
        assert a["execution"]["result"] == TITLE["code"] and c["execution"]["result"] == probe["code"]
        assert b["execution"]["tool"] == "query_levels" and b["execution"]["success"]
        assert len({r["session_id"] for r in (a, b, c)}) == 3


async def test_queued_writes_keep_their_own_count_intervals_and_status_returns(server, revit):
    host = server()
    original = revit.handler
    entered, release = threading.Event(), threading.Event()
    samples = []
    verifying, verified = threading.Event(), threading.Event()
    count = 10
    tools = {"first_change": 2, "second_change": 3}
    for name in tools:
        host.h.ports.revit.store.solidify(name=name, description="Make a change.", code=f"// {name}\nreturn 1;")

    def handler(request):
        nonlocal count
        code = request.get("params", {}).get("code", "")
        if request["method"] == "send_code_to_revit":
            if "GetElementCount" in code and "OST_Walls" in code:
                if len(samples) == 2:
                    verifying.set()
                    assert verified.wait(1.8)
                samples.append(count)
                return FakeRevit.code_result(request["id"], count)
            for name, delta in tools.items():
                if name in code:
                    samples.append(name)
                    if name == "first_change":
                        entered.set()
                        assert release.wait(1.8)
                    count += delta
        return original(request)

    revit.handler = handler
    prompts = []
    async with connect(host, accepting(prompts)) as client:
        async def run(name):
            return await call(client, "call", tool=name, params={},
                              expect=[{"category": "OST_Walls", "added": tools[name]}])

        first = asyncio.create_task(run("first_change"))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            second = asyncio.create_task(run("second_change"))
            status = await asyncio.wait_for(call(client, "status"), 1)
            assert status["revit_reachable"] and "document" not in status
            assert [(r["stage"], r["tool"]) for r in status["in_flight"]] == [
                ("write", "first_change"), ("queued", "second_change")]
            board = await asyncio.wait_for(call(client, "state"), 1)
            assert [(r["stage"], r["tool"]) for r in board["calls"]] == [
                ("write", "first_change"), ("queued", "second_change")]
            assert not first.done() and not second.done() and len(prompts) == 1
        finally:
            release.set()
        try:
            assert await asyncio.to_thread(verifying.wait, 3)
            status = await asyncio.wait_for(call(client, "status"), 1)
            assert status["in_flight"][0]["stage"] == "verify"
        finally:
            verified.set()
        results = await asyncio.gather(first, second)
        assert samples == [10, "first_change", 12, 12, "second_change", 15]
        assert len(prompts) == 2
        for done, (name, delta) in zip(results, tools.items()):
            assert done["execution"]["tool"] == name and done["execution"]["success"]
            assert done["checks"] == [{"category": "OST_Walls", "expected": delta, "actual": delta, "passed": True}]
