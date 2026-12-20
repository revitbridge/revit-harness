"""History recording and compaction work with repeat discovery off."""
import asyncio
import json

import pytest

from revit_harness import run_history
from revit_harness.build import build_identity
from tests.fake_model import FAKE_KEY
from tests.test_run_first import CODE, walls
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import monitored
from tests.test_write_code import ARGS, LEVEL_DELETED, LEVELS_UNCHANGED, call, compiling, level_counts

pytestmark = pytest.mark.anyio


def wall(i):
    return dict(CODE, code=CODE["code"].replace("XYZ.BasisX", f"XYZ.BasisX * {i}"))


def history(host):
    return host.h.ports.revit.new_tools.file.path.with_name("run_history.jsonl")


def rows(host):
    return [json.loads(line) for line in history(host).read_text(encoding="utf-8").splitlines()]


async def test_run_history_verified_redacted_bounded(server, level_counts, revit):
    revit.document_changes = True
    revit.path_hash = "a" * 64
    host = server()
    async with connect(host, accepting([])) as client:
        result = await call(client, "code", **ARGS, expect=LEVELS_UNCHANGED)
        receipt = result["execution"]
        row, = rows(host)
        assert row["id"] and row["time"] and row["evidence_id"] == receipt["evidence_id"]
        assert row["build"] == build_identity()["label"]
        assert row["document_id"] == revit.path_hash and row["label"] == ARGS["name"]
        assert all(row[k] == ARGS[k] for k in ("task", "description", "code"))
        assert [p["value"] for p in row["parameters"]] == ["L", 2] and row["uses"] == {}
        assert row["expect"] == LEVELS_UNCHANGED and row["checks"] == receipt["checks"]
        assert row["changes"]["added"] is not None
        failed = await call(client, "code", **ARGS, expect=LEVEL_DELETED)
        assert failed["code"] == "expect_mismatch" and rows(host) == [row]
        with history(host).open("ab") as stream:
            for i in range(259):
                stream.write((json.dumps(dict(row, id=str(i), task=FAKE_KEY)) + "\n").encode())
            stream.write(b'\xff\n{}\n[]\n{"id":"partial"}\n')
        assert (await call(client, "code", **ARGS))["execution"]["success"]
        kept = rows(host)
        assert len(kept) == 200 and kept[0]["id"] == "60" and kept[-2]["id"] == "258"
        assert FAKE_KEY not in history(host).read_text(encoding="utf-8")


async def test_pending_verdict_survives_compaction(server, compiling):
    host = server()
    registry = host.h.ports.revit.new_tools
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
    row, = rows(host)
    with history(host).open("ab") as stream:
        for i in range(258):
            stream.write((json.dumps(dict(row, id=str(i))) + "\n").encode())
    for ident in ("accepted", "refused"):
        await asyncio.to_thread(run_history.append, registry, dict(row, id=ident, rejected=None), ())
    pending = rows(host)
    assert len(pending) == 200 and not any(map(run_history.eligible, pending[-2:]))
    for ident, approved in (("accepted", True), ("refused", False)):
        assert await asyncio.to_thread(run_history.reviewed, registry, ident, approved)
    assert not await asyncio.to_thread(run_history.reviewed, registry, "refused", True)
    settled = rows(host)
    assert settled[:-2] == pending[:-2]
    assert run_history.eligible(settled[-2]) and settled[-1]["rejected"] is True


@pytest.mark.parametrize("size", [80000, 80001])
async def test_history_size_limit_keeps_write(monitored, walls, monkeypatch, size):
    host = monitored()
    example = run_history.example

    def padded(*args):
        row = example(*args)
        stored = dict(row, build=build_identity()["label"])
        row["code"] += "x" * (size - len(json.dumps(stored, separators=(",", ":"))))
        return row

    monkeypatch.setattr(run_history, "example", padded)
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **wall(1))
        assert done["execution"]["success"]
        if size == 80000:
            assert len(history(host).read_text().strip()) == size
        else:
            assert not history(host).exists() or not rows(host)
            assert (await call(client, "status"))["tool_changes"] == [dict(event="history_skipped", reason="too_large")]


async def test_history_measured_categories(server, compiling, monkeypatch):
    from revit_harness import run_history
    example = run_history.example

    def measured(spec, source, receipt, *args):
        changes = dict(added=3, added_by_category={"OST_Doors": 1, "OST_Walls": 2, "OST_Rooms": 0, "bad": 1})
        return example(spec, source, dict(receipt, changes=changes), *args)

    monkeypatch.setattr(run_history, "example", measured)
    host = server()
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        assert rows(host)[0]["created_categories"] == ["OST_Doors", "OST_Walls"]
