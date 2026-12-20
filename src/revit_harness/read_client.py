"""Collect the bridge's direct-read probes in the same add-in callback as the reader."""
import asyncio
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace

from revit_bridge.execution import DOCUMENT_PROBE
from revit_bridge.host_functions import ACTIVATE_VIEW
from revit_bridge.revit import RevitResponse
from revit_bridge.revit.probe import CHECK_PROBE
from revit_bridge.revit.capabilities import CAPABILITIES_METHOD, DRY_RUN_METHOD
from revit_bridge.snapshot.query import CATEGORY_RE, LEVELS_CODE, element_id_or_none
from revit_bridge.validators import BUILTIN_VALIDATORS, ValidatorError, get_validator

from revit_harness.models import configured_keys
from revit_harness.ports import bound_writes, current
from revit_harness.call_timing import ExecutionTiming, timed
from revit_harness.errors import ApiError
from revit_harness.revit_dialogs import Dialogs

before_background_dry_run = ContextVar("before_background_dry_run", default=None)
review_dry_run = ContextVar("review_dry_run", default=False)
current_wait = ContextVar("bridge_wait", default=None)
CHECK_AFTER = 5.
# Optional reads left running past their time (task book 31 M1). A Revit request once sent is never
# cancelled for an optional check: cancelling drops the bridge connection while Revit still runs the
# request, and the next request (a write's own document probe) can then be refused.
OPTIONAL_READS = set()
DIALOG_CACHE_SECONDS = 10.
DIALOG_OPEN = "revit_dialog_open"
DIALOG_TEXT = "A Revit dialog is blocking the bridge."


class DialogObservations:
    """One MCP connection. Only blocked bridge exchanges populate the short-lived cache."""

    def __init__(self):
        self.record = None
        self.observed = 0.
        self.writing = set()

    def recent(self, now):
        if 0 <= now - self.observed < DIALOG_CACHE_SECONDS:
            return self.record

    def refresh(self, scan, now, *, blocked=False):
        """Explicit inspections update an existing block without starting one."""
        if scan.record is None:
            self.record = None
        elif scan.opened and (blocked or self.recent(now)):
            self.record, self.observed = scan.record, now

    def answered(self, record, cancelled):
        self.record = None
        # The window can be answered before the dispatch reaches the five-second check.
        for wait in self.writing:
            wait.record = record
            wait.cancelled_dialog |= cancelled


class BridgeWait:
    """Per invocation, shared with producer tasks and best-effort bridge probes."""

    def __init__(self, secrets, *, early=True, observations=None, clock=None):
        self.secrets = secrets
        self.early = early
        self.observations = observations
        self.clock = clock
        self.record = None
        self.cancelled_dialog = False
        self.blocked = self.timed_out = self.sent_write = False

    @contextmanager
    def bound(self):
        token = current_wait.set(self)
        try:
            yield self
        finally:
            current_wait.reset(token)

    def check_cached(self):
        if self.observations and self.observations.record:
            record = self.observations.recent(self.clock.monotonic())
            if record:
                if not self.cancelled_dialog:
                    self.record = record
                self.blocked = True
        if self.blocked:
            raise ApiError(409, DIALOG_OPEN, DIALOG_TEXT, revit_dialog=self.record)

    def observe(self, scan):
        if self.observations:
            self.observations.refresh(scan, self.clock.monotonic(), blocked=True)
        if scan.opened and not self.sent_write and self.early:
            self.blocked = True
        if not self.cancelled_dialog and (not self.sent_write or scan.record is not None):
            self.record = scan.record

    async def timeout(self, dialogs):
        self.timed_out = True
        self.observe(await dialogs.read(self.secrets()))

    def attach(self, result):
        if self.timed_out or self.record is not None:
            result["revit_dialog"] = self.record
        if self.blocked and not self.sent_write:
            result.update(state="error", code=DIALOG_OPEN, text=DIALOG_TEXT, status=409,
                          errors=[{"error": DIALOG_OPEN, "revit_dialog": self.record}])
        return result

    async def request(self, dialogs, method, args, kwargs, writing):
        if self.blocked or writing or self.sent_write:
            self.check_cached()
        self.sent_write |= writing
        start = asyncio.get_running_loop().time()
        task = asyncio.create_task(method(*args, **kwargs))
        if writing and self.observations:
            self.observations.writing.add(self)
        try:
            done, _ = await asyncio.wait([task], timeout=CHECK_AFTER)
            if not done and self.early:
                scan = await dialogs.read(self.secrets())
                if scan.opened and (writing or not task.done()):
                    self.observe(scan)
                    if not writing:
                        # The bridge discards a cancelled exchange's stream.
                        # A sent write retains its receipt, even on a blocked post-check.
                        if self.sent_write:
                            return RevitResponse(success=False, error=DIALOG_TEXT)
                        raise ApiError(409, DIALOG_OPEN, DIALOG_TEXT, revit_dialog=self.record)
                elif self.observations:
                    self.observations.refresh(scan, self.clock.monotonic())
            reply = await asyncio.shield(task) if writing else await task
        except asyncio.CancelledError:
            # The bridge wraps some probes in its own five-second wait_for.
            if not writing and asyncio.get_running_loop().time() - start >= CHECK_AFTER - .01:
                await self.timeout(dialogs)
                self.blocked = self.early and bool(self.record and "dialog_digest" in self.record)
            raise
        except OSError as exc:
            if isinstance(exc, TimeoutError) or isinstance(exc.__cause__, TimeoutError):
                await self.timeout(dialogs)
            raise
        finally:
            if writing and self.observations:
                self.observations.writing.discard(self)
            if not task.done():
                if not writing:
                    task.cancel()
                await asyncio.shield(asyncio.gather(task, return_exceptions=True))
        if reply.success and self.observations:
            self.observations.record = None
        elif not reply.success and str(reply.error).startswith("Timeout after "):
            await self.timeout(dialogs)
        return reply


def observe(document_id):
    if writes := bound_writes():
        writes.observe_document(document_id)


class ClientAdapter:
    def __init__(self, client):
        self.client = client

    def __getattr__(self, name):
        return getattr(self.client, name)


class ObservedClient(ClientAdapter):
    """Notice failed RPCs even if a bridge helper converts the failure to a warning."""
    def __init__(self, client, dialogs=None):
        super().__init__(client)
        self.dialogs = dialogs or Dialogs(host=getattr(client, "host", "127.0.0.1"))
        self.snapshot_lock = asyncio.Lock()
        self.document_feature = None

    async def _request(self, method, args, kwargs, *, writing=False):
        writes = bound_writes()
        try:
            gate = ExecutionTiming.current.get()
            writing = writing or bool(gate and gate.writing and gate.dispatching)
            with ExecutionTiming.rpc():
                wait = current_wait.get()
                if wait is None:
                    wait = BridgeWait(current().known_secrets if writes else lambda: configured_keys().values())
                reply = await wait.request(self.dialogs, method, args, kwargs, writing)
                if wait.timed_out or wait.record:
                    reply.revit_dialog = wait.record
        except BaseException:
            if writes:
                writes.forget_snapshot()
            raise
        if not reply.success and writes:
            writes.forget_snapshot()
        return reply

    async def send_code(self, *args, **kwargs):
        reply = await self._request(self.client.send_code, args, kwargs)
        code = args[0] if args else kwargs.get("code")
        if reply.success and code == CHECK_PROBE and isinstance(reply.result, str):
            self.dialogs.document = reply.result
        if reply.success and code == DOCUMENT_PROBE and isinstance(reply.result, dict):
            self.dialogs.document = reply.result.get("Title")
        return reply

    async def send_command(self, *args, **kwargs):
        method = args[0] if args else kwargs.get("method")
        if method == DRY_RUN_METHOD:
            if wait := before_background_dry_run.get():
                await wait()
        reply = await self._request(self.client.send_command, args, kwargs, writing=method == ACTIVATE_VIEW)
        if method == "get_document_state" and reply.success and isinstance(reply.result, dict):
            self.dialogs.document = reply.result.get("title")
        if method == CAPABILITIES_METHOD and reply.success:
            features = reply.result.get("features") if isinstance(reply.result, dict) else None
            if isinstance(features, dict) and type(features.get("document_changes")) is bool:
                self.document_feature = self.connection_generation, features["document_changes"]
        if isinstance(reply.result, dict) and reply.result.get("success") is False:
            if writes := bound_writes():
                writes.forget_snapshot()
        return reply


def inline_reader(snapshot, pack):
    return (not snapshot.warnings and snapshot.document.get("document_id")
            and not any("kind" in p for p in pack.preconditions)
            and (not pack.validator or pack.validator.get("kind") == "count_delta"))


def element_guard(parameter, value, snapshot):
    """An exact instance/category membership check for a supplied integer picker."""
    kind, _, category = (parameter.get("choices_from") or "").partition(":")
    if kind != "elements" or type(value) is not int or element_id_or_none(value) is None:
        return None
    if category and not CATEGORY_RE.fullmatch(category):
        return None
    year = str(snapshot.document.get("revit_version", ""))
    if value > 2147483647 and (not year.isdigit() or int(year) < 2024):
        return None
    condition = "element != null"
    if category:
        condition += (f" && !(element is ElementType) && element.Category != null && "
                      f"element.Category.Id.Equals(Category.GetCategory(document, BuiltInCategory.{category})?.Id)")
    return f"var element = document.GetElement(new ElementId({value}));\nreturn {condition};"


def callback(code, *, expected=None, count=None, guards=(), counts=(), non_model=False, guard_parameter=False, elements=False):
    """Stamp the observation. A document switch exits before any pack code sees the new model."""
    suffix = ""
    if elements:
        from revit_harness.element_source import ENTRY
        if not code.startswith(ENTRY):
            raise ValueError("Invalid element entry.")
        code, suffix = ENTRY, code[len(ENTRY):]
    parts = ["// revit-harness: document read", "object HarnessValue() {", code, "}",
             "var harnessDoc = document.GetHashCode().ToString();"]
    if expected is not None:
        guard = "(string)parameters[parameters.Length - 1]" if guard_parameter else json.dumps(expected)
        parts += [f"if (harnessDoc != {guard})",
                  "    return new { HarnessDocument = harnessDoc, Changed = true };"]
    for i, guard in enumerate(guards):
        parts += [f"bool HarnessChoice{i}() {{", guard, "}", f"if (!HarnessChoice{i}())",
                  "    return new { HarnessDocument = harnessDoc, InvalidChoice = true };"]
    if counts or non_model:
        for i, query in enumerate(counts):
            parts += [f"int HarnessCount{i}() {{", query, "}"]
        sample = "new int[] { " + ", ".join(f"HarnessCount{i}()" for i in range(len(counts))) + " }"
        parts += [f"var before = {sample};", "var value = HarnessValue();", f"var after = {sample};"]
        if non_model:
            parts += ["var harnessNonModel = new List<string>();",
                      "foreach (Category cat in document.Settings.Categories)",
                      "    if (cat.CategoryType != CategoryType.Model)",
                      "        harnessNonModel.Add(((BuiltInCategory)cat.Id.Value).ToString());"]
        extra = ", NonModel = harnessNonModel" if non_model else ""
        parts.append("return new { HarnessDocument = harnessDoc, Value = value, Before = before, After = after" + extra + " };")
    elif count is not None:
        parts += ["int HarnessCount() {", count, "}", "var before = HarnessCount();",
                  "var value = HarnessValue();", "var after = HarnessCount();",
                  "return new { HarnessDocument = harnessDoc, Value = value, Before = before, After = after };"]
    else:
        parts += ["return new { HarnessDocument = harnessDoc, Value = HarnessValue() };"]
    return "\n".join(parts) + suffix


class StampedClient(ClientAdapter):
    """Stamp a callback, optionally requiring a particular document before its body runs."""
    document_id = None
    changed = False

    def __init__(self, client, *, expected=None):
        super().__init__(client)
        self.expected = expected

    async def send_code(self, code, *args, guard_parameter=False, elements=False, **kwargs):
        expected = self.expected
        if guard_parameter:
            kwargs["parameters"] = [*kwargs.get("parameters", ()), expected]
        body = callback(code, expected=expected, guard_parameter=guard_parameter, elements=elements)
        reply = await self.client.send_code(body, *args, **kwargs)
        if not reply.success:
            return reply
        value = reply.result
        if not isinstance(value, dict) or not isinstance(value.get("HarnessDocument"), str):
            return replace(reply, success=False, error="Invalid document read from Revit.")
        self.document_id = value["HarnessDocument"]
        observe(self.document_id)
        if expected is not None and self.document_id != expected:
            self.changed = True
            return replace(reply, success=False, result=None,
                           error="InvalidOperationException: REFUSED: The active document changed.")
        if "Value" not in value:
            return replace(reply, success=False, error="Invalid document read from Revit.")
        return replace(reply, result=value["Value"])


class _CaptureCount(Exception):
    pass


class _CountQuery:
    async def send_code(self, code):
        raise _CaptureCount(code)


async def count_query(spec, cfg):
    try:
        await get_validator("count_delta").before(_CountQuery(), spec, cfg)
    except _CaptureCount as requested:
        return requested.args[0]
    raise ValidatorError("Missing count_delta query.")


class _CountSample:
    def __init__(self, query, count):
        self.query = query
        self.count = count

    async def send_code(self, code):
        if code != self.query or type(self.count) is not int:
            raise ValidatorError("Missing the live count for this validator query.")
        return RevitResponse(success=True, result=self.count)


class InlineCountDelta:
    """Use the public count_delta validator's own query, config checks and verdict."""
    kind = "harness_inline_count_delta"

    @timed("validate")
    async def before(self, client, spec, cfg):
        if not isinstance(client, DirectReadClient):
            raise ValidatorError("Inline counts require the built-in direct reader.")
        client.count_query = await count_query(spec, cfg)
        return {}

    @timed("validate")
    async def after(self, client, spec, cfg, before, result):
        validator = get_validator("count_delta")
        baseline = await validator.before(_CountSample(client.count_query, client.before), spec, cfg)
        return await validator.after(_CountSample(client.count_query, client.after), spec, cfg, baseline, result)


INLINE_COUNT = InlineCountDelta()


class DirectReadClient(ClientAdapter):
    """Supply ledger metadata from the reconciled snapshot. Dispatch the gated reader once."""
    def __init__(self, client, snapshot, guards):
        super().__init__(client)
        self.snapshot = snapshot
        self.phase = "document"
        self.count_query = self.before = self.after = None
        self.guards = guards
        self.invalid_choice = self.changed = False

    async def send_code(self, code):
        doc = self.snapshot.document
        if self.phase == "document" and code == DOCUMENT_PROBE:
            self.phase = "levels"
            return RevitResponse(success=True, result={"Title": doc["title"], "RevitVersion": doc["revit_version"]})
        if self.phase == "levels" and code == LEVELS_CODE:
            self.phase = "reader"
            rows = [{"Id": lv.id, "Name": lv.name, "ElevationMm": lv.elevation_mm} for lv in self.snapshot.levels]
            return RevitResponse(success=True, result=rows)
        if self.phase != "reader":
            raise ValidatorError("Unexpected request during direct-read document verification.")
        self.phase = "done"
        reply = await self.client.send_code(callback(code, expected=doc["document_id"], count=self.count_query,
                                                     guards=self.guards))
        if not reply.success:
            return reply
        data = reply.result
        if isinstance(data, dict):
            observe(data.get("HarnessDocument"))
            self.changed = data.get("HarnessDocument") != doc["document_id"]
            if data.get("InvalidChoice") is True:
                self.invalid_choice = True
                return replace(reply, success=False, error="InvalidOperationException: REFUSED: "
                               "The supplied element ID is not a valid choice in this model.")
            if self.changed:
                return replace(reply, success=False, error="InvalidOperationException: REFUSED: "
                               "The active document changed. Request the read again.")
            if not self.changed and "Value" in data:
                self.before, self.after = data.get("Before"), data.get("After")
                return replace(reply, result=data["Value"])
        return replace(reply, success=False, error="The active document changed or could not be verified.")


def register_inline_validator():
    if BUILTIN_VALIDATORS.setdefault(INLINE_COUNT.kind, INLINE_COUNT) is not INLINE_COUNT:
        raise RuntimeError("The direct-read validator name is already registered.")


def leave_running(awaitable, tasks=OPTIONAL_READS):
    """Start an optional read that is never cancelled once sent, keeping it referenced until it ends."""
    task = asyncio.ensure_future(awaitable)
    tasks.add(task)

    def ended(task):
        tasks.discard(task)
        if not task.cancelled():
            task.exception()  # retrieved: an optional read's failure is nobody's error

    task.add_done_callback(ended)
    return task


async def within(task, seconds):
    """The task's result if it ends within seconds, else TimeoutError. The task keeps running either way."""
    done, _ = await asyncio.wait({task}, timeout=max(0., seconds))
    if not done:
        raise TimeoutError
    return task.result()
