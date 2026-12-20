"""Save lifecycle through the in-memory MCP client, fake monitor and fake Revit."""
import asyncio

import pytest

from revit_harness.scheduling import MonitorSlots
from tests.test_mcp_server import anyio_backend
from tests.test_write_code import compiling

pytestmark = pytest.mark.anyio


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
