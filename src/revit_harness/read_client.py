"""Collect the bridge's direct-read probes in the same add-in callback as the reader."""
import asyncio
import json
from contextvars import ContextVar
from dataclasses import replace

from revit_bridge.execution import DOCUMENT_PROBE
from revit_bridge.revit import RevitResponse
from revit_bridge.revit.capabilities import CAPABILITIES_METHOD, DRY_RUN_METHOD
from revit_bridge.snapshot.query import CATEGORY_RE, LEVELS_CODE, element_id_or_none
from revit_bridge.validators import BUILTIN_VALIDATORS, ValidatorError, get_validator

from revit_harness.ports import bound_writes
from revit_harness.call_timing import ExecutionTiming, timed

before_background_dry_run = ContextVar("before_background_dry_run", default=None)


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
    def __init__(self, client):
        super().__init__(client)
        self.snapshot_lock = asyncio.Lock()
        self.document_feature = None

    async def _request(self, method, *args, **kwargs):
        writes = bound_writes()
        try:
            with ExecutionTiming.rpc():
                reply = await method(*args, **kwargs)
        except BaseException:
            if writes:
                writes.forget_snapshot()
            raise
        if not reply.success and writes:
            writes.forget_snapshot()
        return reply

    async def send_code(self, *args, **kwargs):
        return await self._request(self.client.send_code, *args, **kwargs)

    async def send_command(self, *args, **kwargs):
        if (args[0] if args else kwargs.get("method")) == DRY_RUN_METHOD:
            if wait := before_background_dry_run.get():
                await wait()
        reply = await self._request(self.client.send_command, *args, **kwargs)
        if (args[0] if args else kwargs.get("method")) == CAPABILITIES_METHOD and reply.success:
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


def callback(code, *, expected=None, count=None, guards=(), counts=()):
    """Stamp the observation. A document switch exits before any pack code sees the new model."""
    parts = ["// revit-harness: document read", "object HarnessValue() {", code, "}",
             "var harnessDoc = document.GetHashCode().ToString();"]
    if expected is not None:
        parts += [f"if (harnessDoc != {json.dumps(expected)})",
                  "    return new { HarnessDocument = harnessDoc, Changed = true };"]
    for i, guard in enumerate(guards):
        parts += [f"bool HarnessChoice{i}() {{", guard, "}", f"if (!HarnessChoice{i}())",
                  "    return new { HarnessDocument = harnessDoc, InvalidChoice = true };"]
    if counts:
        for i, query in enumerate(counts):
            parts += [f"int HarnessCount{i}() {{", query, "}"]
        sample = "new int[] { " + ", ".join(f"HarnessCount{i}()" for i in range(len(counts))) + " }"
        parts += [f"var before = {sample};", "var value = HarnessValue();", f"var after = {sample};",
                  "return new { HarnessDocument = harnessDoc, Value = value, Before = before, After = after };"]
    elif count is not None:
        parts += ["int HarnessCount() {", count, "}", "var before = HarnessCount();",
                  "var value = HarnessValue();", "var after = HarnessCount();",
                  "return new { HarnessDocument = harnessDoc, Value = value, Before = before, After = after };"]
    else:
        parts += ["return new { HarnessDocument = harnessDoc, Value = HarnessValue() };"]
    return "\n".join(parts)


class StampedClient(ClientAdapter):
    """Stamp a callback, optionally requiring a particular document before its body runs."""
    document_id = None
    changed = False

    def __init__(self, client, *, expected=None):
        super().__init__(client)
        self.expected = expected

    async def send_code(self, code, *args, **kwargs):
        expected = self.expected
        reply = await self.client.send_code(callback(code, expected=expected), *args, **kwargs)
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
