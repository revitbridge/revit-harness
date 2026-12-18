"""Save lifecycle through the in-memory MCP client, fake monitor and fake Revit."""
import asyncio

import pytest

from revit_harness import monitor
from revit_harness.scheduling import MonitorSlots
from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, monitored
from tests.test_parameterize import PARAMS, REQUEST
from tests.test_write_code import LEVELS_UNCHANGED, call, compiling, level_counts, ran

pytestmark = pytest.mark.anyio
NAME = REQUEST["name"]


@pytest.mark.parametrize("failure", [False, True])
@pytest.mark.usefixtures("saving_cards")
async def test_confirm_returns_before_save_and_call_waits(monitored, monkeypatch, level_counts, revit, failure):
    host = monitored()
    store = host.h.ports.revit.store
    entered, finished = asyncio.Event(), asyncio.Event()

    async def answer(operation, brief, **kwargs):
        if operation == "review":
            return monitor.Review(**APPROVE), None
        assert operation == "parameterize"
        entered.set()
        await asyncio.sleep(.5)
        finished.set()
        return monitor.Parameterization(parameters=PARAMS, leave=[]), None

    def full_disk(**kwargs):
        raise OSError("Simulated disk failure")

    monkeypatch.setattr(monitor, "ask", answer)
    if failure:
        monkeypatch.setattr(store, "solidify", full_disk)
    async with connect(host) as client:
        await unattended(client)
        ids = unattended_card(await call(client, "code", **REQUEST, expect=LEVELS_UNCHANGED))
        done = await call(client, "confirm", **ids, **AUTO)
        saved = done["execution"]["saved_tool"]
        assert saved["name"] == NAME and not saved["saved"] and saved["state"] == "saving"
        await asyncio.wait_for(entered.wait(), 1)
        assert not finished.is_set() and not store.path_of(NAME)
        pending = asyncio.create_task(call(client, "call", tool=NAME, params={"x": "22"}, expect=LEVELS_UNCHANGED))
        status = await call(client, "status")
        assert any(r["tool"] == NAME and r["stage"] == "save" and r["session_id"] == done["session_id"]
                   for r in status["in_flight"])
        assert status["unattended_report"]["tools_to_review"][0]["state"] == "saving"
        assert not pending.done()
        result = await pending
        assert finished.is_set()
        change = (await call(client, "status"))["tool_changes"][0]
        if failure:
            assert result["code"] == "save_failed" and "Simulated disk failure" in str(result)
            assert "Submit the code again" in result["next"] and change["event"] == "save_failed"
            assert not store.path_of(NAME) and len(ran(revit)) == 1
        else:
            assert result["execution"]["success"], result
            assert "XYZ(22," in ran(revit)[-1]["params"]["code"] and len(ran(revit)) == 2
            assert change["parameterization"] == "applied"


@pytest.mark.usefixtures("saving_cards")
async def test_saving_preview_pending_duplicate_relation_and_wait(monitored, monkeypatch, compiling):
    host = monitored(monitor_budget=.05)
    release = asyncio.Event()
    compared = []

    async def answer(operation, brief, **kwargs):
        if operation == "relation":
            compared.extend(t["name"] for t in brief["candidates"])
            return monitor.Relation(relation="new", tool=None, why="It needs different inputs"), None
        assert operation == "parameterize"
        await asyncio.wait_for(release.wait(), 4)
        return monitor.Parameterization(parameters=PARAMS, leave=[]), None

    monkeypatch.setattr(monitor, "ask", answer)
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **REQUEST)
        assert done["new_tools"][0]["state"] == "saving"
        row, = (await call(client, "tools", names=[NAME]))["tools"]
        assert row["state"] == "saving" and row["pending_review"]
        pending = await call(client, "review_tools")
        assert pending["still_pending"] == [NAME] and pending["tools_to_review"][0]["state"] == "saving"
        other = dict(REQUEST, name="different_label")
        assert (await call(client, "code", **other))["code"] == "duplicate_code"
        assert NAME in compared
        lookup = asyncio.create_task(call(client, "tools", names=[NAME], wait_s=3))
        await asyncio.sleep(.05)
        assert not lookup.done()
        release.set()
        stored, = (await lookup)["tools"]
        assert stored["state"] == "stored" and "x" in [p["name"] for p in stored["parameters"]]
        assert (await call(client, "code", **REQUEST))["code"] == "name_taken"


@pytest.mark.usefixtures("saving_cards")
async def test_different_names_save_concurrently_outside_write_lock(monitored, compiling, monkeypatch):
    host = monitored(monitor_parallel=2)
    release, both = asyncio.Event(), asyncio.Event()
    started = []

    async def blocked(operation, brief, **kwargs):
        assert operation == "parameterize"
        started.append(kwargs["session_id"])
        if len(started) == 2:
            both.set()
        await asyncio.wait_for(release.wait(), 4)
        return monitor.Parameterization(parameters=PARAMS, leave=[]), None

    monkeypatch.setattr(monitor, "ask", blocked)
    other = dict(REQUEST, name="second_label", code=REQUEST["code"].replace("Concrete", "Steel"),
                 considered=[*REQUEST["considered"], NAME + ": this run needs a different floor type"])
    async with connect(host, accepting([])) as client:
        for args in (REQUEST, other):
            done = await call(client, "code", **args)
            assert "execution" in done, done["text"]
            assert done["execution"]["saved_tool"]["state"] == "saving"
        await asyncio.wait_for(both.wait(), 1)
        names = [NAME, other["name"]]
        assert {row["tool"] for row in (await call(client, "status"))["in_flight"]} == set(names)
        release.set()
        rows = (await call(client, "tools", names=names, wait_s=3))["tools"]
        assert [row["state"] for row in rows] == ["stored", "stored"]


@pytest.mark.usefixtures("saving_cards")
async def test_save_shutdown_cancels_without_publication(monitored, compiling, monkeypatch):
    host = monitored()
    entered, cancelled = asyncio.Event(), asyncio.Event()
    messages = []
    monkeypatch.setattr(host.output, "diagnostic", messages.append)

    async def blocked(operation, brief, **kwargs):
        assert operation == "parameterize"
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(monitor, "ask", blocked)
    async with connect(host, accepting([])) as client:
        await asyncio.wait_for(call(client, "code", **REQUEST), 3)
        await asyncio.wait_for(entered.wait(), 1)
    assert cancelled.is_set() and not host.saves.active
    assert not host.h.ports.revit.store.path_of(NAME)
    assert any(NAME in line and "cancel" in line.lower() for line in messages)


async def test_monitor_slot_prefers_waiting_review_to_save():
    slots = MonitorSlots(1)
    order = []

    async def run(save):
        async with slots.slot(save=save):
            order.append("save" if save else "review")

    async with slots.slot():
        save = asyncio.create_task(run(True))
        await asyncio.sleep(0)
        review = asyncio.create_task(run(False))
        await asyncio.sleep(0)
        assert not order
    await asyncio.gather(save, review)
    assert order == ["review", "save"] and slots.free == 1
