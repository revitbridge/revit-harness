"""Concurrent tools/call requests over one SDK session, with a delayed TCP add-in."""
import asyncio
import json
import threading

import pytest

from tests.fake_revit import FakeRevit
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_probe import TITLE
from tests.test_write_code import call, compiling


pytestmark = pytest.mark.anyio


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
    count = 10
    tools = {"first_change": 2, "second_change": 3}
    for name in tools:
        host.h.ports.revit.store.solidify(name=name, description="Make a change.", code=f"// {name}\nreturn 1;")

    def handler(request):
        nonlocal count
        code = request.get("params", {}).get("code", "")
        if request["method"] == "send_code_to_revit":
            if "GetElementCount" in code and "OST_Walls" in code:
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
            assert not first.done() and not second.done() and len(prompts) == 1
        finally:
            release.set()
        results = await asyncio.gather(first, second)
        assert samples == [10, "first_change", 12, 12, "second_change", 15]
        assert len(prompts) == 2
        for done, (name, delta) in zip(results, tools.items()):
            assert done["execution"]["tool"] == name and done["execution"]["success"]
            assert done["checks"] == [{"category": "OST_Walls", "expected": delta, "actual": delta, "passed": True}]
