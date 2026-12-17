"""Revit ports for the local TCP add-in and the package's on-disk stores."""
from __future__ import annotations

from revit_bridge import checking, dry_run, view_commands
from revit_bridge.capabilities import ToolStore
from revit_bridge.evidence.ledger import Ledger
from revit_bridge.execution import run_code, run_pack
from revit_bridge.revit import RevitClient, RevitClientPool, RevitSettings
from revit_bridge.revit.capabilities import discover
from revit_bridge.spec.gate import Gate
from revit_bridge.spec.models import TaskSpec

from revit_harness import packs, views
from revit_harness.call_timing import ExecutionTiming, timed
from revit_harness.code_checks import CountedCode, CountedLedger
from revit_harness.errors import ApiError, revit_unreachable
from revit_harness.document_changes import execution_ledger
from revit_harness.direct_reads import DirectReaderStore
from revit_harness.new_tools import NewTools
from revit_harness.ports import bound_writes
from revit_harness.read_client import ObservedClient, before_background_dry_run, current_wait, review_dry_run
from revit_harness.revit_dialogs import Dialogs
from revit_harness.confirm_reads import ConfirmReads


class _DryRunLedger:
    def __init__(self, ledger, action):
        self.ledger = ledger
        self.action = action

    def append(self, record):
        return self.ledger.append({**record, "action": self.action})


class LocalRevit:
    inline_reads = True
    scope = "local"
    host = "harness"
    channel = "host_ui"

    def __init__(self, *, client: RevitClient | None = None, store: ToolStore | None = None,
                 gate: Gate | None = None, ledger: Ledger | None = None, new_tools: NewTools | None = None):
        self._client = client
        self._observed = None
        self.dialogs = Dialogs(host=getattr(client, "host", "127.0.0.1"))
        if type(store) is ToolStore:
            # A plain store supplies directory overrides but drops harness-specific pins on load.
            store = packs.LocalToolStore(user_dir=store.user_dir, builtin_dir=store.builtin_dir)
        self.store = store if store is not None else packs.LocalToolStore()
        self.gate = gate if gate is not None else Gate()
        self.ledger = ledger if ledger is not None else Ledger()
        self.new_tools = new_tools if new_tools is not None else NewTools()

    @property
    def connected(self):
        return bool(self._observed and self._observed.connected)

    @timed("connect")
    async def client(self) -> RevitClient:
        try:
            if self._client is None:
                client = await RevitClientPool.get_client()
            else:
                client = self._client
                await client.ensure_connected()
            if self._observed is None or self._observed.client is not client:
                self.dialogs.host = getattr(client, "host", self.dialogs.host)
                self._observed = ObservedClient(client, self.dialogs)
            return self._observed
        except OSError as exc:
            if writes := bound_writes():
                writes.forget_snapshot()
            endpoint = self._client or RevitSettings.from_env()
            if isinstance(exc, TimeoutError) or isinstance(exc.__cause__, TimeoutError):
                if wait := current_wait.get():
                    await wait.timeout(self.dialogs)
            raise revit_unreachable(exc, endpoint=f"{endpoint.host}:{endpoint.port}") from None

    async def capture_active_view(self):
        return await view_commands.capture_view_image(await self.client(), ledger=self.ledger,
                                                      host=self.host, scope=self.scope)

    async def open_view(self, name: str | None = None, *, view_id: int | None = None) -> dict:
        return await view_commands.open_view(await self.client(), name, view_id=view_id, ledger=execution_ledger(self.ledger),
                                             host=self.host, scope=self.scope)

    async def list_views(self) -> dict:
        return await views.list_views(await self.client(), ledger=self.ledger, host=self.host, scope=self.scope)

    async def view_id_supported(self) -> bool:
        try:
            client = await self.client()
        except ApiError:
            return False
        return await views.view_id_supported(client)

    async def code_supported(self) -> bool:
        try:
            client = await self.client()
        except ApiError:
            return False
        return (await discover(client)).can_check_code

    async def check_code(self, code: str, parameters: list | None = None) -> dict:
        return await checking.check_code(await self.client(), code, parameters)

    async def dry_run_code(self, code: str, parameters: list) -> dict:
        ledger = self.ledger
        if review_dry_run.get():
            ledger = _DryRunLedger(ledger, "review_dry_run")
        elif before_background_dry_run.get():
            ledger = _DryRunLedger(ledger, "generalize_dry_run")
        return await dry_run.dry_run_code(await self.client(), code, parameters, ledger=ledger,
                                          host=self.host, scope=self.scope)

    async def run_code(self, *, client: RevitClient, code: str, parameters: list, token: str):
        ledger = execution_ledger(self.ledger)
        if isinstance(client, CountedCode):
            ledger = CountedLedger(ledger, client)
        with ExecutionTiming.for_gate(self.gate, writing=True) as gate:
            return await run_code(gate=gate, ledger=ledger, client=client, code=code, parameters=parameters,
                                  token=token, host=self.host, scope=self.scope)

    async def disconnect(self):
        if self._client is not None:
            await self._client.disconnect()

    snapshot_now = staticmethod(packs.snapshot_now)
    checked_client = ConfirmReads
    require_tool_name = staticmethod(packs.require_tool_name)
    execution_payload = staticmethod(packs._execution_payload)

    def list_packs(self, *, catalog: bool = False) -> list[dict]:
        return packs.list_packs(self.store, catalog=catalog)

    def pack_for(self, spec: TaskSpec):
        return packs.pack_for(spec, self.store)

    def pack_origin(self, name: str):
        return packs.pack_origin(self.store, name)

    @timed("prepare")
    async def run_pack(self, *, store: ToolStore, client: RevitClient, name: str, params: dict, token: str):
        self.require_tool_name(name)
        ledger = execution_ledger(self.ledger)
        on_consume = None
        if isinstance(client, CountedCode):
            ledger = CountedLedger(ledger, client)
            on_consume = client.pack_consumed
        with ExecutionTiming.for_gate(self.gate, on_consume, writing=not isinstance(store, DirectReaderStore)) as gate:
            return await run_pack(store=store, client=client, gate=gate, ledger=ledger,
                                  name=name, params=params, token=token, host=self.host, scope=self.scope)
