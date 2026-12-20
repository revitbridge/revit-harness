"""Dependencies shared by the handlers in one run."""
from __future__ import annotations

import inspect
import os
import threading
import time
import warnings
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path
from typing import Protocol

from revit_bridge.capabilities import ToolStore
from revit_bridge.capabilities.store import SolidifiedTool
from revit_bridge.evidence.ledger import Ledger
from revit_bridge.execution import ExecutionResult
from revit_bridge.revit import RevitClient
from revit_bridge.snapshot.project import ProjectSnapshot
from revit_bridge.spec.gate import Gate
from revit_bridge.spec.models import TaskSpec

from revit_harness import llm, models
from revit_harness.config_file import ConfigError, is_secret_key
from revit_harness.entry import Entry
from revit_harness.document_changes import ChangeHistory
from revit_harness.llm import CallStats, ModelTarget, ProviderMemory, ToolCall
from revit_harness.models import ModelsFile


@dataclass(frozen=True)
class TurnOptions:
    llm_max_tokens: int = llm.DEFAULT_MAX_TOKENS
    direct_run_limit: int = 10
    entry: Entry = Entry.neutral()
    unattended: bool = False
    images: bool = True
    # Seconds all planner and coder calls of one turn may take together; None is no budget. Set by the
    # owner where a calling agent waits on the turn. A client never sets it.
    planner_budget: float | None = None
    delegate: bool = False  # return the planner's conclusions and cards without intermediate read payloads
    monitor_budget: float = models.MONITOR_SECONDS

    def __post_init__(self):
        if self.direct_run_limit < 0:
            raise ValueError("direct_run_limit must be non-negative")
        if self.planner_budget is not None and self.planner_budget <= 0:
            raise ValueError("planner_budget must be positive, or None for no budget")


def stream(target: ModelTarget, context: list[dict], *, tools: list[dict] | None,
           stats: CallStats, memory: ProviderMemory | None) -> AsyncIterator[str | list[ToolCall]]:
    return llm.stream_completion(target.llm, context, tools=tools, stats=stats,
                                 memory=memory, **target.options)


class ModelPort(Protocol):
    async def resolve(self, role: str) -> ModelTarget | None: ...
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

    @property
    def coder_configured(self) -> bool:
        return self.models is not None and models.CODER in self.models.roles

    @property
    def monitor_configured(self) -> bool:
        return self.models is not None and models.MONITOR in self.models.roles

    async def resolve(self, role: str) -> ModelTarget | None:
        if role in (models.LOOKER, models.CODER, models.MONITOR) and (not self.models or role not in self.models.roles):
            return None
        if role not in models.ROLES:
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

    async def client(self) -> RevitClient: ...
    async def capture_active_view(self) -> dict: ...
    async def list_views(self) -> dict:
        """Return Views (Id, Name, Type, Level), Total, Truncated, optional ActiveViewId and DocumentId for IDs."""
        ...
    async def view_id_supported(self) -> bool:
        """Optional capability read for ports accepting view_id."""
        ...
    async def open_view(self, name: str | None = None, *, view_id: int | None = None) -> dict:
        """Activate by exactly one of name or view_id. Return view_id, view_name and view_type or a bridge error."""
        ...
    async def code_supported(self) -> bool:
        """Optional capability read: the add-in compiles code without running it."""
        ...
    async def check_code(self, code: str, parameters: list | None = None) -> dict:
        """Compile C# without running it. Return the bridge's ``check_code`` reply."""
        ...
    async def dry_run_code(self, code: str, parameters: list) -> dict:
        """Run C# only through the bridge's rollback-only dry run and return its reply."""
        ...
    async def run_code(self, *, client: RevitClient, code: str, parameters: list, token: str) -> ExecutionResult:
        """Run approved C# through the bridge's sandbox review, gate and ledger."""
        ...
    async def snapshot_now(self, client: RevitClient, categories: list[str] | None = None) -> ProjectSnapshot: ...
    def list_packs(self, *, catalog: bool = False) -> list[dict]: ...
    def pack_for(self, spec: TaskSpec) -> SolidifiedTool | None: ...
    def pack_origin(self, name: str) -> tuple[str, Path | None]: ...
    def require_tool_name(self, name: object) -> str: ...
    async def run_pack(self, *, store: ToolStore, client: RevitClient, name: str,
                       params: dict, token: str) -> ExecutionResult: ...
    def execution_payload(self, result: ExecutionResult) -> dict: ...


VIEW_SWITCH_HINT = "This add-in cannot switch views; switch in Revit."
VIEW_ID_HINT = ("this add-in opens views by name only; updating the add-in to 0.7.0 or later lets me open "
                "a view that shares its name")


def _optional_method(revit, stub):
    method = getattr(revit, stub.__name__, None)
    # Older port subclasses can inherit the protocol's empty method.
    if callable(method) and getattr(method, "__func__", None) is not stub:
        return method
    return None


def view_opener(revit: RevitPort):
    return _optional_method(revit, RevitPort.open_view)


def view_lister(revit: RevitPort):
    return _optional_method(revit, RevitPort.list_views)


def view_id_capability(revit: RevitPort):
    return _optional_method(revit, RevitPort.view_id_supported)


def code_checker(revit: RevitPort):
    return _optional_method(revit, RevitPort.check_code)


def code_prober(revit: RevitPort):
    return _optional_method(revit, RevitPort.dry_run_code)


def code_runner(revit: RevitPort):
    return _optional_method(revit, RevitPort.run_code)


async def writes_code(revit: RevitPort) -> bool:
    """Whether this port can compile-check and run written code now. A port without the
    capability read is trusted to have both methods working."""
    if code_checker(revit) is None or code_runner(revit) is None:
        return False
    capability = _optional_method(revit, RevitPort.code_supported)
    if capability is None:
        return True
    try:
        return await capability() is True
    except Exception:
        return False


class CallLog(Protocol):
    def record_call(self, *, session_id: str, turn: int, round: int, role: str, model: str | None,
                    usage: dict, ms: int, run_label: str | None = None, mode: str | None = None,
                    kind: str | None = None) -> None: ...

class NullCallLog:
    def record_call(self, *, session_id: str, turn: int, round: int, role: str, model: str | None,
                    usage: dict, ms: int, run_label: str | None = None, mode: str | None = None,
                    kind: str | None = None) -> None:
        pass

class MemoryCallLog:
    """Usage rows in call order, with the host's nullable token columns."""
    def __init__(self) -> None:
        self.rows: list[dict] = []
        self._lock = threading.Lock()

    def record_call(self, *, session_id: str, turn: int, round: int, role: str, model: str | None,
                    usage: dict, ms: int, run_label: str | None = None, mode: str | None = None,
                    kind: str | None = None) -> None:
        counts = {key: llm._count(usage.get(key)) for key in ("input", "output", "cache_read", "cache_write")}
        row = {"session_id": session_id, "turn": turn, "round": round, "role": role,
               "model": (model or "")[:models.MAX_MODEL_NAME] or None, **counts,
               "ms": llm._count(ms) or 0, "run_label": run_label, "mode": mode}
        if kind:
            row["kind"] = kind
        with self._lock:
            self.rows.append(row)

class Clock(Protocol):
    def monotonic(self) -> float: ...


def limit_advice(target: ModelTarget) -> str:
    return "Increase the model's output limit or request a shorter response."


class WriteCounter:
    """Shared by all sessions on these ports. An overlapping write also rules out reuse."""
    def __init__(self):
        self._count = 0
        self._active = 0
        self._executing = 0
        self._lock = threading.Lock()
        self.snapshot = None
        self.history = ChangeHistory()
        self._epoch = 0
        self._connection = None
        self._document_id = None

    def _forget(self):
        self.snapshot = None
        self._epoch += 1

    def forget_snapshot(self):
        with self._lock:
            self._forget()

    def observe_document(self, document_id):
        if document_id:
            with self._lock:
                if self._document_id is not None and self._document_id != document_id:
                    self._forget()
                self._document_id = document_id

    @property
    def last_document(self):
        with self._lock:
            return self._document_id

    def snapshot_state(self, connection):
        with self._lock:
            if self._connection != connection:
                self._forget()
                self._connection = connection
                self._document_id = None
            return self.snapshot, self._epoch, self._count if not self._active else None

    def remember_snapshot(self, entry, epoch):
        with self._lock:
            if (self._epoch == epoch and not self._active and entry.write_count == self._count
                    and (self.snapshot is None or self.snapshot.taken <= entry.taken)):
                self.snapshot = entry

    def after_write(self, state):
        with self._lock:
            entry = self.snapshot
            if entry is None:
                return
            if state is None or not state.same_document(entry.stamp) or state.change_seq < entry.stamp.change_seq:
                self._forget()
            else:
                # Keep the applied stamp as the cursor for get_document_changes.
                self.snapshot = replace(entry, observed=state.stamp())

    def read_version(self):
        with self._lock:
            return self._count if not self._active else None

    def idle_version(self):
        """Observe without reserving. A native command or a batch can be between bridge attempts."""
        with self._lock:
            return self._count if not self._active and not self._executing else None

    @contextmanager
    def executing(self):
        with self._lock:
            self._executing += 1
        try:
            yield
        finally:
            with self._lock:
                self._executing -= 1

    @contextmanager
    def attempt(self, read_only):
        if read_only:
            yield self.read_version()
            return
        with self._lock:
            if self.snapshot is None or self.snapshot.stamp is None:
                self._forget()
            else:
                self._epoch += 1
            self._count += 1
            self._active += 1
            version = self._count if self._active == 1 else None
        try:
            yield version
        finally:
            with self._lock:
                self._active -= 1


@dataclass(frozen=True)
class Ports:
    """The dependencies of one harness. Supply host credentials through ``secrets`` when
    they are outside the configured model entries, ``LLM_API_KEY`` and ``REVIT_BRIDGE_TOKEN``.
    ``known_secrets`` guards written code and output for keys of eight or more characters."""
    revit: RevitPort
    models: ModelPort = field(default_factory=FileModels)
    call_log: CallLog = field(default_factory=NullCallLog)
    clock: Clock = time
    secrets: Callable[[], Iterable[str]] = tuple
    limit_advice: Callable[[ModelTarget], str] = limit_advice
    writes: WriteCounter = field(default_factory=WriteCounter, repr=False, compare=False)
    helpers_used: Counter[str] = field(default_factory=Counter, init=False, repr=False, compare=False)
    _warned_key_sets: set[int] = field(default_factory=set, init=False, repr=False, compare=False)
    _warning_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False, compare=False)

    def known_secrets(self) -> frozenset[str]:
        """Key values this harness knows: what the host listed, the two environment keys and the
        keys of the model port's models file, read now so a rotated key is seen."""
        supplied = frozenset(self.secrets())
        if any(isinstance(key, str) and key and not is_secret_key(key) for key in supplied):
            stamp = hash(supplied)  # Do not retain rotated credentials for warning suppression.
            with self._warning_lock:
                warn = stamp not in self._warned_key_sets
                self._warned_key_sets.add(stamp)
            if warn:
                warnings.warn("A key supplied by Ports.secrets is too short to be treated as a secret "
                              "and will not be hidden in output.")
        keys = set(supplied).union(models.configured_keys().values())
        entries = getattr(getattr(self.models, "models", None), "entries", None) or {}
        for entry in entries.values():
            try:
                keys.add(entry.api_key())
            except Exception:  # noqa: BLE001 - a custom entry without a key is not a reason to fail the check
                continue
        return frozenset(key for key in keys if is_secret_key(key))

    @cached_property
    def accepts_view_id(self) -> bool:
        try:
            inspect.signature(view_opener(self.revit)).bind(view_id=1)
        except (TypeError, ValueError):
            return False
        return True


_current: ContextVar[Ports] = ContextVar("revit_harness_ports")


def current() -> Ports:
    try:
        return _current.get()
    except LookupError:
        raise RuntimeError("no ports bound: use harness.bound(), harness.collect(), or ports.use()") from None


def bound_writes():
    bound = _current.get(None)
    return bound.writes if bound is not None else None


@contextmanager
def use(ports: Ports) -> Iterator[Ports]:
    token = _current.set(ports)
    try:
        yield ports
    finally:
        _current.reset(token)
