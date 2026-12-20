"""T73 regression checks through the fake bridge and scripted model."""
import asyncio
import json

import httpx
import pytest

from revit_harness import code_literals, generalize_checks, generalize_store as disk, written_code
from revit_harness.cards import code_too_long
from tests.test_autonomy import unattended
from tests.test_generalize import ARGS, BODY, EXECUTED, NAME, NEW, pause, rewrite, wait
from tests.test_grants_and_review import accepting, relay
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, brief, monitored, reply
from tests.test_unattended_code import save
from tests.test_write_code import call, compiling, level_counts, ran


def test_wrap_opaque_tokens():
    opaque = '"a || b"'
    body = "if (" + "active || " * 44 + "ready) return " + opaque + "; // a || b"
    folded = written_code.wrapped(body)
    assert not code_too_long(folded) and opaque in folded and "// a || b" in folded
    assert code_literals.same_tokens(body, folded)
    unsplittable = 'return "' + " || " * 102 + '";'
    assert written_code.wrapped(unsplittable) == unsplittable
    assert not written_code.card_size(unsplittable)


@pytest.mark.anyio
async def test_writer_retries_once_per_cause_and_uses_connection_probes(monitored, model, level_counts, tmp_path):
    path = tmp_path / "roles.yml"
    path.write_text(path.read_text().replace("model: planner", "model: planner, reasoning_effort: high"))
    host = monitored(no_chat_approval=True)

    def interrupted(request):
        raise httpx.ReadError("lost stream")

    model.turns.extend([dict(rewrite(), finish="length"), interrupted, rewrite(code=BODY), reply(**APPROVE)])
    async with connect(host, accepting([])) as client:
        probe = await call(client, "code", task="Read title", code="return document.Title;", probe=True)
        result = await call(client, "code", **ARGS)
        assert probe["session_id"] != result["session_id"]
        await wait(client)
        assert len(model.requests) == 4
        for request in model.requests[:3]:
            assert request["reasoning_effort"] == "low" and request["max_tokens"] == generalize_checks.WRITER_TOKENS
            data = json.loads(request["messages"][1]["content"])
            assert data["code"] == BODY and data["executed_body"] == EXECUTED
            assert data["probes"]["results"] == [json.dumps("Project1")]
        assert host.h.ports.revit.store.load(NAME).version == "1.1.0"
        assert brief(model.requests[-1])["single_use"]


@pytest.mark.anyio
async def test_startup_retries_once(server, model, level_counts, monkeypatch):
    failure = "dead"
    host = server(no_chat_approval=True)
    port = host.h.ports.revit
    cut = dict(rewrite(), finish="length")

    def error(request):
        raise httpx.ReadError("transport failed")

    if failure in ("dead", "missing", "cancelled"):
        entered, release = pause(monkeypatch)
    else:
        model.turns.extend([cut if failure == "output_cut" else error] * 2)
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        if failure in ("dead", "missing", "cancelled"):
            await asyncio.wait_for(entered.wait(), 5)
            marker = disk.marker(port.store, NAME)
            data = marker.read()
            pending = port.new_tools.pending()
            assert data["inputs"]["body"] == EXECUTED
        else:
            await wait(client)
            info = port.new_tools.pending()[0]["rewrite"]
            assert info["cause"] == failure and info["via"] == "planner" and info["ms"] >= 0
    if failure in ("dead", "missing", "cancelled"):
        release.set()
        if failure in ("dead", "missing"):
            marker.write(dict(data, pid=0))
            port.new_tools.file.write({"tools": pending})
    model.turns.extend([cut, cut])
    count = len(model.requests)
    async with connect(server(no_chat_approval=True)) as client:
        await wait(client)
        assert len(model.requests) == count + 2
        assert port.new_tools.pending()[0]["rewrite"]["cause"] == "output_cut"
    async with connect(server()) as client:
        await wait(client)
        assert len(model.requests) == count + 2
        model.turns.append(rewrite())
        result = await relay(client, retry=[NAME])
        assert result["retried"] == [NAME]
        await wait(client)
        assert port.new_tools.pending()[0]["proposal"]["save"]["code_template"] == NEW


@pytest.mark.anyio
async def test_restart_checks_original_document_before_probe(server, model, level_counts, monkeypatch, revit):
    host = server(no_chat_approval=True)
    model.turns.extend([dict(rewrite(), finish="length")] * 2)
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        await wait(client)

    async def changed(client):
        return "different"

    monkeypatch.setattr(generalize_checks, "active_document_id", changed)
    model.turns.append(rewrite())
    async with connect(server(no_chat_approval=True)) as client:
        await wait(client)
        review = await call(client, "review_tools")
        info = review["tools_to_review"][0]["rewrite"]
        assert info["reason"] == "document_changed" and info["cause"] == "refused_check"
        assert "original document" in review["text"]
        assert len(ran(revit)) == 1 and host.h.ports.revit.store.load(NAME).version == "1.0.0"


@pytest.mark.anyio
@pytest.mark.usefixtures("saving_cards")
async def test_unattended_invalid_writer_reply_has_cause_and_next_step(monitored, model, level_counts):
    host = monitored()
    async with connect(host) as client:
        await unattended(client)
        await save(client, model, following=[reply(**APPROVE)])  # wrong function for the writer
        await wait(client)
        review = await call(client, "review_tools")
        info = review["tools_to_review"][0]["rewrite"]
        assert info["cause"] == "invalid_reply" and info["via"] == "planner" and info["ms"] >= 0
        assert "invalid reply" in review["text"] and "designer review" in review["text"]
        assert len(model.requests) == 2
        assert "retry_inputs" not in str(review)


@pytest.mark.anyio
async def test_rewrite_budget_includes_both_bodies_before_dry_run(monitored, model, level_counts, monkeypatch, revit):
    from revit_harness import monitor
    from tests.test_probe import dry_runs

    host = monitored(no_chat_approval=True)
    measured = []
    original = monitor.required_size

    def measure(data, *, rewrite=False):
        size = original(data, rewrite=rewrite)
        if rewrite:
            measured.append(data.copy())
            monkeypatch.setattr(monitor, "MONITOR_BRIEF_CHARS", size - 1)
        return size

    monkeypatch.setattr(monitor, "required_size", measure)
    model.turns.append(rewrite())
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        await wait(client)
        assert not dry_runs(revit) and len(model.requests) == 1
        assert "{source_id}" in str(measured[0]["old_body"]) and NEW in str(measured[0]["new_body"])
        assert host.h.ports.revit.new_tools.pending()[0]["rewrite"]["cause"] == "brief_too_large"
