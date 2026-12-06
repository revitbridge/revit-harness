"""Dependencies shared by the handlers in one run."""
from __future__ import annotations

import os
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from revit_bridge.capabilities import ToolStore
from revit_bridge.capabilities.store import SolidifiedTool
from revit_bridge.evidence.ledger import Ledger
from revit_bridge.execution import ExecutionResult
from revit_bridge.revit import RevitClient
from revit_bridge.snapshot.project import ProjectSnapshot
from revit_bridge.spec.gate import Gate
from revit_bridge.spec.models import TaskSpec
from revit_bridge.spec.rules import SpecError

from revit_harness import llm, models
from revit_harness.config_file import ConfigError
from revit_harness.entry import Entry
from revit_harness.llm import CallStats, ModelTarget, ProviderMemory, ToolCall
from revit_harness.models import ModelsFile
from revit_harness.selection import DeviceSelection
from revit_harness.session import Session


if TYPE_CHECKING:
    from revit_harness.auto import Policy


@dataclass(frozen=True)
class TurnOptions:
    capture_context: bool = True
    roles_planner_tools: str = "route"
    llm_max_tokens: int = llm.DEFAULT_MAX_TOKENS
    direct_run_limit: int = 10
    entry: Entry = Entry.neutral()
    unattended: bool = False
    auto_policy: Policy | None = None

    def __post_init__(self):
        if self.direct_run_limit < 0:
            raise ValueError("direct_run_limit must be non-negative")


def stream(target: ModelTarget, context: list[dict], *, tools: list[dict] | None,
           stats: CallStats, memory: ProviderMemory | None) -> AsyncIterator[str | list[ToolCall]]:
    return llm.stream_completion(target.llm, context, tools=tools, stats=stats,
                                 memory=memory, **target.options)


class ModelPort(Protocol):
    async def resolve(self, role: str) -> ModelTarget: ...
    async def resolve_entry(self, name: str) -> ModelTarget | None: ...

    def stream(self, target: ModelTarget, context: list[dict], *, tools: list[dict] | None,
               stats: CallStats, memory: ProviderMemory | None) -> AsyncIterator[str | list[ToolCall]]:
        return stream(target, context, tools=tools, stats=stats, memory=memory)


@dataclass(frozen=True)
class FileModels:
    models: ModelsFile | None = None
    title: str | None = None
    allow_http: bool = False
    stream = staticmethod(stream)

    async def resolve(self, role: str) -> ModelTarget:
        if role not in models.ALL_ROLES:
            raise llm.LLMError("Unknown model role", 400)
        if self.models is None and not any(os.environ.get(k) for k in ("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY")):
            return ModelTarget(llm.LLMSettings("", "", ""), title=self.title)
        try:
            target = models.resolve(role, self.models, allow_http=self.allow_http)
        except ConfigError as exc:
            raise llm.LLMError(str(exc), 400) from None
        except KeyError:
            raise llm.LLMError("Cannot resolve the model for this role", 400) from None
        return replace(target, title=self.title)

    async def resolve_entry(self, name: str) -> ModelTarget:
        try:
            target = models.resolve_entry(name, self.models, allow_http=self.allow_http)
        except ConfigError as exc:
            raise llm.LLMError(str(exc), 400) from None
        if target is None:
            raise llm.LLMError("Unknown model entry", 400)
        return replace(target, title=self.title)


class RevitPort(Protocol):
    scope: str
    host: str
    channel: str
    store: ToolStore
    gate: Gate
    ledger: Ledger
    device_selection: DeviceSelection

    async def client(self) -> RevitClient: ...
    async def snapshot_now(self, client: RevitClient, categories: list[str] | None = None) -> ProjectSnapshot: ...
    def list_packs(self, *, directory: bool = False, catalog: bool = False) -> list[dict]: ...
    def pack_for(self, spec: TaskSpec) -> SolidifiedTool | None: ...
    def pack_origin(self, name: str) -> tuple[str, Path | None]: ...
    def require_tool_name(self, name: object) -> str: ...
    def parse_snapshot(self, data: dict | None) -> ProjectSnapshot | None: ...
    async def recheck_picks(self, spec: TaskSpec, session: Session) -> list[SpecError]: ...
    async def run_pack(self, *, store: ToolStore, client: RevitClient, name: str,
                       params: dict, token: str) -> ExecutionResult: ...
    def execution_payload(self, result: ExecutionResult) -> dict: ...


class CallLog(Protocol):
    def record_call(self, *, session_id: str, turn: int, round: int, role: str, model: str | None,
                    usage: dict, ms: int, run_label: str | None = None, mode: str | None = None,
                    plan_id: str | None = None, step_id: str | None = None) -> None: ...

    def mark_auto(self, session_id: str, turn: int, label: str) -> None: ...


class NullCallLog:
    def record_call(self, *, session_id: str, turn: int, round: int, role: str, model: str | None,
                    usage: dict, ms: int, run_label: str | None = None, mode: str | None = None,
                    plan_id: str | None = None, step_id: str | None = None) -> None:
        pass

    def mark_auto(self, session_id: str, turn: int, label: str) -> None:
        pass


class MemoryCallLog:
    """Usage rows in call order, with the host's nullable token columns."""
    def __init__(self) -> None:
        self.rows: list[dict] = []
        self._lock = threading.Lock()

    def record_call(self, *, session_id: str, turn: int, round: int, role: str, model: str | None,
                    usage: dict, ms: int, run_label: str | None = None, mode: str | None = None,
                    plan_id: str | None = None, step_id: str | None = None) -> None:
        counts = {key: llm._count(usage.get(key)) for key in ("input", "output", "cache_read", "cache_write")}
        row = {"session_id": session_id, "turn": turn, "round": round, "role": role,
               "model": (model or "")[:models.MAX_MODEL_NAME] or None, **counts,
               "ms": llm._count(ms) or 0, "run_label": run_label, "mode": mode,
               "plan_id": plan_id, "step_id": step_id, "run": None}
        with self._lock:
            self.rows.append(row)

    def mark_auto(self, session_id: str, turn: int, label: str) -> None:
        with self._lock:
            for row in self.rows:
                if row["session_id"] == session_id and row["turn"] == turn:
                    row["run"] = "auto"
                    if row["run_label"] is None:
                        row["run_label"] = label


class Clock(Protocol):
    def monotonic(self) -> float: ...
    def time(self) -> float: ...


# TODO(limit_advice): a caller can supply guidance for its own model settings.
def limit_advice(target: ModelTarget) -> str:
    return "Increase the model's output limit or request a shorter response."


@dataclass(frozen=True)
class Ports:
    revit: RevitPort
    models: ModelPort = field(default_factory=FileModels)
    call_log: CallLog = field(default_factory=NullCallLog)
    clock: Clock = time
    limit_advice: Callable[[ModelTarget], str] = limit_advice
    allow_direct_ui: bool = True


_current: ContextVar[Ports] = ContextVar("revit_harness_ports")


def current() -> Ports:
    try:
        return _current.get()
    except LookupError:
        raise RuntimeError("no ports bound: use harness.bound(), harness.collect(), or ports.use()") from None


@contextmanager
def use(ports: Ports) -> Iterator[Ports]:
    token = _current.set(ports)
    try:
        yield ports
    finally:
        _current.reset(token)
