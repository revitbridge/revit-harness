"""Revit ports for the local TCP add-in and the package's on-disk stores."""
from __future__ import annotations

from revit_bridge import dry_run, view_commands
from revit_bridge.capabilities import ToolStore
from revit_bridge.evidence.ledger import Ledger
from revit_bridge.execution import run_pack
from revit_bridge.revit import RevitClient, RevitClientPool, RevitSettings
from revit_bridge.spec.gate import Gate
from revit_bridge.spec.models import TaskSpec

from revit_harness import packs
from revit_harness.cards import escape_controls
from revit_harness.errors import ApiError, revit_unreachable
from revit_harness.views import LIST_VIEWS_CODE


class LocalRevit:
    scope = "local"
    host = "harness"
    channel = "host_ui"

    def __init__(self, *, client: RevitClient | None = None, store: ToolStore | None = None,
                 gate: Gate | None = None, ledger: Ledger | None = None):
        self._client = client
        self.store = store if store is not None else ToolStore()
        self.gate = gate if gate is not None else Gate()
        self.ledger = ledger if ledger is not None else Ledger()

    async def client(self) -> RevitClient:
        try:
            if self._client is None:
                return await RevitClientPool.get_client()
            await self._client.ensure_connected()
            return self._client
        except OSError as exc:
            endpoint = self._client or RevitSettings.from_env()
            raise revit_unreachable(exc, endpoint=f"{endpoint.host}:{endpoint.port}") from None

    async def capture_active_view(self):
        return await view_commands.capture_view_image(await self.client(), ledger=self.ledger,
                                                      host=self.host, scope=self.scope)

    async def open_view(self, name: str) -> dict:
        return await view_commands.open_view(await self.client(), name, ledger=self.ledger,
                                             host=self.host, scope=self.scope)

    async def list_views(self) -> dict:
        reply = await dry_run.dry_run_code(await self.client(), LIST_VIEWS_CODE, {}, ledger=self.ledger,
                                           host=self.host, scope=self.scope)
        if isinstance(reply, dict):
            if reply.get("success") is True and reply.get("rolled_back") is True and isinstance(reply.get("result"), dict):
                return reply["result"]
            if reply.get("error") == "no_dry_run":
                raise ApiError(422, "no_dry_run", "This add-in cannot list views because it lacks dry run support.")
            if error := reply.get("error") or reply.get("diagnostics"):
                raise ApiError(422, "views_read_failed", "Could not list Revit views: " +
                               escape_controls(str(error), max_length=500))
        raise ApiError(502, "bad_reply", "The view dry run returned an invalid result.")

    async def disconnect(self):
        if self._client is not None:
            await self._client.disconnect()

    snapshot_now = staticmethod(packs.snapshot_now)
    require_tool_name = staticmethod(packs.require_tool_name)
    execution_payload = staticmethod(packs._execution_payload)

    def list_packs(self, *, catalog: bool = False) -> list[dict]:
        return packs.list_packs(self.store, catalog=catalog)

    def pack_for(self, spec: TaskSpec):
        return packs.pack_for(spec, self.store)

    def pack_origin(self, name: str):
        return packs.pack_origin(self.store, name)

    async def run_pack(self, *, store: ToolStore, client: RevitClient, name: str, params: dict, token: str):
        self.require_tool_name(name)
        options = dict(store=store, client=client, gate=self.gate, ledger=self.ledger,
                       name=name, params=params, token=token, host=self.host, scope=self.scope)
        return await run_pack(**options)
