"""Model-call accounting and opt-in request capture for one CLI session."""
import json
import threading
from collections import defaultdict
from contextlib import aclosing
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from revit_harness import ports
from revit_harness.llm import clean_surrogates


class Redactor:
    def __init__(self, *keys):
        self.keys = set()
        self.add(*keys)

    def add(self, *keys):
        self.keys.update(key for key in keys if key)

    def clean_text(self, text, *, final=True):
        for key in sorted(self.keys, key=len, reverse=True):
            if not final and any(text.endswith(key[:i]) for i in range(1, min(len(key), len(text) + 1))):
                return None  # The next delta can still complete a match.
            text = text.replace(key, "[redacted]")
        return clean_surrogates(text)

    def clean(self, value):
        if isinstance(value, str):
            return self.clean_text(value)
        if isinstance(value, dict):
            return {self.clean(k): self.clean(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.clean(v) for v in value]
        return value


class CallTrace(ports.MemoryCallLog):
    """Usage and request capture shared by active conversations."""
    include_failed = True

    def __init__(self, path: Path | None, directory: Path | None, redactor: Redactor):
        super().__init__()
        self.path = path
        self.directory = directory
        self.redactor = redactor
        # asyncio.to_thread copies the calling task's context even if the next
        # turn starts while a cancelled call's trace is still being flushed.
        self.entry = ContextVar("cli_model_entry", default=None)
        self._record_lock = threading.Lock()
        self.number = 0
        if path:
            with path.open("a", encoding="utf-8"):
                pass
        if directory:
            directory.mkdir(parents=True, exist_ok=True)
            self.number = max((int(p.stem) for p in directory.glob("*.json")
                               if p.stem.isascii() and p.stem.isdecimal() and len(p.stem) <= 12), default=0)

    def record_call(self, *, failed=False, **fields):
        with self._record_lock:
            super().record_call(**fields)
            self.rows[-1].update(entry=self.entry.get(), profile=fields.get("mode"))
            if failed:
                self.rows[-1]["failed"] = True
            if not self.path:
                return
            row = self.rows[-1].copy()
            del row["run"]
            del row["mode"]
            row["time"] = datetime.now(timezone.utc).isoformat()
            with self.path.open("a", encoding="utf-8") as out:
                out.write(json.dumps(self.redactor.clean(row), ensure_ascii=False) + "\n")

    def dump(self, request, reply, calls):
        while True:
            self.number += 1
            try:
                out = (self.directory / f"{self.number:06}.json").open("x", encoding="utf-8")
                break
            except FileExistsError:
                continue
        with out:
            data = {"request": request, "reply": reply}
            if calls:
                data["tool_calls"] = calls
            json.dump(self.redactor.clean(data), out, ensure_ascii=False)

    def totals(self, session_id=None, *, after_turn=0, run_label=None):
        """Session usage by role/model, or one bench label split by actual model entry as well."""
        groups = defaultdict(lambda: defaultdict(int))
        with self._record_lock, self._lock:
            rows = [row for row in self.rows if (session_id is None or row["session_id"] == session_id)
                    and (run_label is None or row["run_label"] == run_label) and row["turn"] > after_turn]
        for row in rows:
            total = groups[row["role"], row["model"], row["entry"] if run_label is not None else None]
            total["calls"] += 1
            for field in ("input", "output", "cache_read", "cache_write", "ms"):
                if row[field] is None or total[field] is None:
                    total[field] = None
                else:
                    total[field] += row[field]
        return [{"role": role, "model": model, **({"entry": entry} if run_label is not None else {}), **counts}
                for (role, model, entry), counts in groups.items()]


@dataclass(frozen=True, kw_only=True)
class ObservedModels(ports.FileModels):
    trace: CallTrace

    def stream(self, target, context, *, tools, stats, memory):
        trace = self.trace
        trace.entry.set(target.entry)
        trace.redactor.add(target.api_key)
        source = ports.stream(target, context, tools=tools, stats=stats, memory=memory)
        if trace.directory is None:
            return source

        async def capture():
            stats.request_bodies = []
            parts = []
            calls = []
            try:
                async with aclosing(source):
                    async for item in source:
                        if isinstance(item, str):
                            parts.append(item)
                        else:
                            calls.extend(call.as_message_part() for call in item)
                        yield item
            finally:
                for i, body in enumerate(stats.request_bodies):
                    last = i == len(stats.request_bodies) - 1
                    trace.dump(body, "".join(parts) if last else "", calls if last else [])
        return capture()
