"""Revit ports for the local TCP add-in and the package's on-disk stores."""
from __future__ import annotations

import asyncio

from revit_bridge.capabilities import ToolStore
from revit_bridge.evidence.ledger import Ledger
from revit_bridge.execution import run_pack
from revit_bridge.revit import RevitClient, RevitClientPool, RevitSettings
from revit_bridge.spec.gate import Gate
from revit_bridge.spec.models import TaskSpec

from revit_harness import packs
from revit_harness.errors import revit_unreachable
from revit_harness.mention_check import bound_picks, changed_pick
from revit_harness.selection import DeviceSelection, SELECTION_WRITERS
from revit_harness.session import Session


class LocalRevit:
    scope = "local"
    host = "harness"
    channel = "host_ui"

    def __init__(self, *, client: RevitClient | None = None, store: ToolStore | None = None,
                 gate: Gate | None = None, ledger: Ledger | None = None, direct_run_limit: int = 10):
        if direct_run_limit < 0:
            raise ValueError("direct_run_limit must be non-negative")
        self._client = client
        self.store = store if store is not None else ToolStore()
        self.gate = gate if gate is not None else Gate()
        self.ledger = ledger if ledger is not None else Ledger()
        self.device_selection = DeviceSelection()
        self.direct_run_limit = direct_run_limit

    async def client(self) -> RevitClient:
        try:
            if self._client is None:
                return await RevitClientPool.get_client()
            await self._client.ensure_connected()
            return self._client
        except OSError as exc:
            endpoint = self._client or RevitSettings.from_env()
            raise revit_unreachable(exc, endpoint=f"{endpoint.host}:{endpoint.port}") from None

    snapshot_now = staticmethod(packs.snapshot_now)
    parse_snapshot = staticmethod(packs.parse_snapshot)
    require_tool_name = staticmethod(packs.require_tool_name)
    execution_payload = staticmethod(packs._execution_payload)

    def list_packs(self, *, directory: bool = False, catalog: bool = False) -> list[dict]:
        return packs.list_packs(self.store, directory=directory, catalog=catalog)

    def pack_for(self, spec: TaskSpec):
        return packs.pack_for(spec, self.store)

    def pack_origin(self, name: str):
        return packs.pack_origin(self.store, name)

    async def recheck_picks(self, spec: TaskSpec, session: Session):
        # TODO(mentions): read each bound pick again. Until then it cannot be verified.
        return [changed_pick(binding, selected, None)
                for binding, selected in bound_picks(spec, session.picks_for(self.scope))]

    async def run_pack(self, *, store: ToolStore, client: RevitClient, name: str, params: dict, token: str):
        self.require_tool_name(name)
        options = dict(store=store, client=client, gate=self.gate, ledger=self.ledger,
                       name=name, params=params, token=token, host=self.host, scope=self.scope)
        if name not in SELECTION_WRITERS:
            return await run_pack(**options)
        device = self.device_selection
        device.writes += 1
        device.generation += 1
        device.last_read = 0.0
        try:
            result = await run_pack(**options)
            if result.success:
                await device.mark_write(client)
            return result
        except (Exception, asyncio.CancelledError):
            # A command in flight may already have changed the selection.
            device.assistant, device.after_write = True, None
            raise
        finally:
            device.writes -= 1
            device.last_read = 0.0
