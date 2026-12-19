"""Structured-call trace and the file work on its cold path."""
import asyncio
import json
import os

import pytest

from revit_harness import packs
from revit_harness.build import build_identity
from revit_harness.call_timing import ENTRY_PHASES, PHASES, CallPhases
from revit_harness.trace import CallTrace, Redactor
from tests.fake_model import FAKE_KEY
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_write_code import call


def test_non_mcp_timing_omits_route(tmp_path):
    """Mutation: serialize an absent route as null in a non-MCP timing row."""
    path = tmp_path / "timing.jsonl"
    report = CallPhases()
    CallTrace(path, None, Redactor()).record_phases(report)
    assert json.loads(path.read_text(encoding="utf-8")) == dict(report.row(), build=build_identity()["label"])


@pytest.mark.anyio
async def test_each_call_has_one_content_free_row_including_preflight_refusal(server, revit, tmp_path):
    """Mutations: trace only the first entry, drop early exits, leak arguments, or count timing as model usage."""
    path = tmp_path / "trace.jsonl"
    host = server(trace=path)
    revit.document_changes = True
    entry = {"tool": "query_levels", "params": {}}
    async with connect(host) as client:
        batch = await call(client, "call", calls=[entry] * 5, task="private text " + FAKE_KEY)
        assert len(batch["results"]) == 5 and not batch["usage"]
        done, refused = await asyncio.gather(call(client, "call", **entry),
                                             call(client, "call", calls=[{**entry, "params": {"private": 42}}]))
        assert done["execution"]["success"] and refused["state"] == "error"
        await call(client, "tools", limit=1)
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 3
    for row in rows:
        assert row.keys() == {"event", "ms", "entries", "route", "build"} and row["event"] == "harness_call"
        assert row["build"] == build_identity()["label"]
        assert row["route"] == "direct"
        assert row["ms"].keys() == {*PHASES, "total"}
        assert all(type(ms) in (int, float) and ms >= 0 for ms in row["ms"].values())
        assert sum(row["ms"][p] for p in PHASES) <= row["ms"]["total"] + .01
    assert [e["index"] for e in rows[0]["entries"]] == [1, 2, 3, 4, 5]
    for entry in rows[0]["entries"]:
        assert entry.keys() == {*ENTRY_PHASES, "index"} and all(entry[p] > 0 for p in ENTRY_PHASES)
    for p in ("gate", "dispatch", "validate"):
        assert sum(entry[p] for entry in rows[0]["entries"]) == pytest.approx(rows[0]["ms"][p], abs=.004)
    cold, *others = [r["ms"] for r in rows]
    assert all(cold[p] > 0 for p in ("connect", "discover", "state", "snapshot", "prepare", "gate",
                                     "dispatch", "validate", "ledger", "usage", "response_build"))
    assert all(r["discover"] == 0 for r in others)
    assert sum(r["dispatch"] > 0 for r in others) == 1
    assert not host.trace.rows


def test_cached_builtin_parse_rereads_bytes_and_isolates_loaded_values(tmp_path, monkeypatch):
    """Mutations: parse each lookup, trust a timestamp, retain a mutable tool or bypass a new shadow."""
    builtin = tmp_path / "builtin"
    builtin.mkdir()
    store = packs.LocalToolStore(user_dir=tmp_path / "user", builtin_dir=builtin)
    path = builtin / "reader.yaml"
    original = "name: reader\nparameters: [{name: p, type: int, default: 1}]\ncode_template: 'return {p};'\n"
    path.write_text(original, encoding="utf-8")
    parse = packs.normalize_pack
    parsed = []

    def count(data, **kwargs):
        parsed.append(data["name"])
        return parse(data, **kwargs)

    monkeypatch.setattr(packs, "normalize_pack", count)
    packs._parsed_builtin.cache_clear()
    store.load("reader").parameters[0]["default"] = 9
    assert store.load("reader").parameters[0]["default"] == 1 and parsed == ["reader"]
    stamp = path.stat()
    path.write_text(original.replace("default: 1", "default: 2"), encoding="utf-8")
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert store.load("reader").parameters[0]["default"] == 2 and parsed == ["reader", "reader"]
    store.user_dir.mkdir(exist_ok=True)
    (store.user_dir / path.name).write_text(original, encoding="utf-8")
    assert store.path_of("reader").parent == store.user_dir and store.load("reader").parameters[0]["default"] == 1
