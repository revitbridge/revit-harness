"""Task book 31 M1: an optional read never cancels a Revit request in flight, a cancelled exchange leaves the
next request its own reply, and one unverified document is read again before a write is refused."""
import asyncio

import pytest
from revit_bridge.execution import DOCUMENT_PROBE

from revit_harness.cards import stored_spec
from revit_harness.document_changes import document_state
from revit_harness.read_client import OPTIONAL_READS
from revit_harness.errors import ApiError, ProjectCheckError
from revit_harness.typed_sources import SourceCache
from tests.fake_revit import WALL
from tests.test_assistant_selection import BOX, propose
from tests.test_engine import data, harness
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_row_sources import Drawing
from tests.test_typed_matcher import DOOR, FT, corridor_edges
from tests.test_write_code import call


def room_edges_read(request):
    return ((request.get("params", {}).get("parameters") or [None])[0] == "room_edges"
            and "// revit-harness: row source" in request["params"].get("code", ""))


def edge_reads(revit):
    """(source, page offset, arguments) of each room_edges request."""
    return [tuple(r["params"]["parameters"][:-1]) for r in revit.requests if room_edges_read(r)]


def busy_addin(revit):
    """An add-in that answers a request with an error while it still runs one the client abandoned
    (assumed from the run; the add-in's own source was not read)."""
    return lambda request: revit.error(request["id"], -32000, "Revit is busy with another request.")


def doors(shift):
    return [dict(x=round((10 * r + 5) * FT + shift, 1), y=10 * FT, level_name="L1", type_name=DOOR) for r in range(22)]


@pytest.mark.anyio
async def test_slow_source_check_lets_the_write_proceed(server, revit):
    doc = Drawing(revit)
    corridor_edges(doc)
    revit.delay = lambda request: .9 if room_edges_read(request) else 0
    revit.while_busy = busy_addin(revit)
    host = server()
    async with connect(host, accepting([])) as client:
        result = await call(client, "call", tool="create_door_on_wall", rows=doors(600))
        assert result.get("code") != "revit_unreachable", result
        assert doc.writes and result["rows_typed"], result
        # Each page asked once and never abandoned: the connection was not dropped.
        reads = edge_reads(revit)
        assert reads and len(reads) == len(set(reads)) and revit.connections == 1


@pytest.mark.anyio
async def test_abandoned_check_finishes_into_the_cache(server, revit):
    doc = Drawing(revit)
    corridor_edges(doc)
    revit.delay = lambda request: .9 if room_edges_read(request) else 0
    host = server()
    async with host.h.bound():
        ports = host.h.ports
        stamp = await document_state(await ports.revit.client(), ports.writes)
        cache = SourceCache()
        loop = asyncio.get_running_loop()
        answers = []
        for _ in range(3):
            start = loop.time()
            answers.append(await cache.match(doors(0), stamp, set(), "OST_Doors"))
            assert loop.time() - start < .8  # the write is not held up by the check
            if cache.background:
                await asyncio.wait(cache.background, timeout=3)
    # The slow read (the level's room edges, M6: the only one for openings) was sent once, finished after its
    # check was abandoned and served the next checks.
    reads = edge_reads(revit)
    assert len(reads) == len(set(reads)) and len({r[2:] for r in reads}) == 1, reads
    assert answers[0] is None and [a["source"] for a in answers[1:]] == ["room_edges"] * 2, answers


@pytest.mark.anyio
async def test_cancelled_exchange_leaves_the_next_request_its_own_reply(server, revit):
    """The bridge client drops a connection whose exchange was cancelled; the next request opens a new one."""
    original = revit.handler

    def answer(request):
        code = request.get("params", {}).get("code", "")
        if code in ("return 1;", "return 2;"):
            return revit.code_result(request["id"], int(code[7]))
        return original(request)

    revit.handler = answer
    revit.delay = lambda request: .5 if request.get("params", {}).get("code") == "return 1;" else 0
    host = server()
    async with host.h.bound():
        client = await host.h.ports.revit.client()
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(.1):
                await client.send_code("return 1;")
        reply = await client.send_code("return 2;")
        await asyncio.sleep(.6)
        later = await client.send_code("return 2;")
    assert reply.success and reply.result == 2 and later.result == 2


def failing_probes(revit, count):
    original = revit.handler
    failed = []

    def answer(request):
        code = request.get("params", {}).get("code", "")
        if (code == DOCUMENT_PROBE or "CategoryNames" in code) and len(failed) < count:
            failed.append(request["id"])
            return revit.error(request["id"], -32000, "Revit is busy with another request.")
        return original(request)

    revit.handler = answer
    return failed


def test_one_unverified_document_is_read_again(harness, runner, revit):
    h = harness()
    session = h.session()
    runner.run(h.collect(h.prepare_call, session, "create_wall", WALL))
    failed = failing_probes(revit, 1)
    receipt, = data(runner.run(h.collect(h.confirm, session)), "execution")
    assert receipt["success"] and len(failed) == 1, receipt
    assert any("Wall.Create(" in r["params"].get("code", "") for r in revit.requests)


def test_two_unverified_documents_refuse_before_the_write(harness, runner, revit):
    h = harness()
    session = h.session()
    runner.run(h.collect(h.prepare_call, session, "create_wall", WALL))
    failed = failing_probes(revit, 2)
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.confirm, session))
    assert caught.value.payload == {"error": "revit_unreachable", "message": ProjectCheckError.FINGERPRINT}
    assert len(failed) == 2
    assert not any("Wall.Create(" in r["params"].get("code", "") for r in revit.requests)


def test_review_check_reads_an_unverified_document_again(harness, runner, revit):
    h = harness()
    session = h.session()
    runner.run(h.collect(h.prepare_call, session, "create_wall", WALL))
    spec = stored_spec(session.spec)
    failed = failing_probes(revit, 1)

    async def check():
        async with h.bound():
            await h.check_review_document(spec)

    runner.run(check())
    assert len(failed) == 1
    failing_probes(revit, 2)
    with pytest.raises(ApiError) as caught:
        runner.run(check())
    assert caught.value.payload == {"error": "revit_unreachable", "message": ProjectCheckError.FINGERPRINT}


@pytest.mark.anyio
async def test_snapshot_without_a_fingerprint_is_taken_again(monkeypatch):
    from types import SimpleNamespace
    from revit_harness import confirm_reads, engine
    monkeypatch.setattr(confirm_reads, "REREAD_PAUSE", 0)
    monkeypatch.setattr(engine, "REREAD_PAUSE", 0)
    good = SimpleNamespace(warnings=[], document={"title": "P", "revit_version": "2026"}, fingerprint="f")
    bad = SimpleNamespace(warnings=["document: busy"], document={}, fingerprint="")
    taken = []

    async def snapshot_now(client, categories):
        taken.append(client)
        return [bad, good, bad, bad][len(taken) - 1]

    revit = SimpleNamespace(snapshot_now=snapshot_now)
    assert await engine._verified_snapshot(revit, "client") is good
    assert await engine._verified_snapshot(revit, "client") is bad and len(taken) == 4


def test_slow_selection_readback_is_left_to_finish(harness, runner, propose, selection, revit, monkeypatch):
    from revit_harness import lean_context
    monkeypatch.setattr(lean_context, "SELECTION_READBACK_SECONDS", .1)
    revit.delay = lambda request: .6 if "count = ids.Count," in request.get("params", {}).get("code", "") else 0
    revit.while_busy = busy_addin(revit)
    h = harness()
    session = h.session()
    earlier = set(OPTIONAL_READS)
    for corner in ("900,900,900", "1200,900,900"):
        propose(h, session, "select_in_box", dict(BOX, corner2_mm=corner))
        events = runner.run(h.collect(h.confirm, session))
        assert data(events, "execution")[0]["success"] and not data(events, "error"), events
        assert session.assistant_selection is None
    assert revit.connections == 1  # never abandoned, so never reconnected
    if mine := OPTIONAL_READS - earlier:
        runner.run(asyncio.wait(mine, timeout=3))
    assert not OPTIONAL_READS - earlier
