"""Model-call accounting and opt-in request capture for one CLI session."""
import asyncio
import base64
import bisect
import hashlib
import json
import re
import threading
from collections import defaultdict
from contextlib import aclosing
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

from revit_harness import ports
from revit_harness.build import build_identity
from revit_harness.config_file import is_secret_key
from revit_harness.llm import REASONING_TEXT_CHARS, _count as llm_count, clean_surrogates


# Character escapes as code and JSON write them: \uXXXX, \UXXXXXXXX and \x with one to four
# digits (C#) or exactly two (JSON-like text). An escape may start only where a run of
# backslashes starts, so a long run is read once and the search stays linear.
_ESCAPES = tuple(
    re.compile(r"(?<!\\)\\+(?:u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8})|x([0-9a-fA-F]{%s}))" % digits)
    for digits in ("1,4", "2"))
_PARTIAL_ESCAPE = re.compile(r"(?<!\\)\\+(?:u[0-9a-fA-F]{0,3}|U[0-9a-fA-F]{0,7}|x[0-9a-fA-F]{0,3})?\Z")


def unescaped(text, pattern=_ESCAPES[0]):
    """``text`` with its character escapes decoded, and where each decoded escape came from:
    ``(index in the decoded text, start, end in the original)``."""
    parts, marks, position, length = [], [], 0, 0
    for match in pattern.finditer(text):
        point = int(match[1] or match[2] or match[3], 16)
        if point > 0x10FFFF:
            continue
        parts.append(text[position:match.start()])
        length += match.start() - position
        marks.append((length, match.start(), match.end()))
        parts.append(chr(point))
        length += 1
        position = match.end()
    parts.append(text[position:])
    return "".join(parts), marks


def readings(text):
    """The text as written and as each reading of its escapes decodes it."""
    return [text, *(unescaped(text, pattern)[0] for pattern in _ESCAPES)] if "\\" in text else [text]


class Redactor:
    def __init__(self, *keys):
        self.keys = set()
        self.add(*keys)

    def add(self, *keys):
        self.keys.update(key for key in keys if is_secret_key(key))

    def spelled(self, text):
        """Redact keys written with character escapes. The bridge renders a string default into
        code with some characters as ``\\uXXXX``, so a key with a hyphen would pass the plain search."""
        if "\\" not in text or not self.keys:
            return text
        spans = []
        for pattern in _ESCAPES:
            decoded, marks = unescaped(text, pattern)
            if not marks:
                break
            starts = [mark[0] for mark in marks]

            def original(index, end=False):
                at = bisect.bisect_right(starts, index) - 1
                if at < 0:
                    return index + end
                decoded_at, start, stop = marks[at]
                if index == decoded_at:
                    return stop if end else start
                return stop + (index - decoded_at - 1) + end

            for key in self.keys:
                found = decoded.find(key)
                while found >= 0:
                    spans.append((original(found), original(found + len(key) - 1, end=True)))
                    found = decoded.find(key, found + 1)
        if not spans:
            return text
        parts, position = [], 0
        for start, stop in sorted(spans):
            if start >= position:
                parts.append(text[position:start] + "[redacted]")
            position = max(position, stop)
        return "".join(parts) + text[position:]

    def _may_continue(self, text):
        """Whether more text could still complete a key that ``text`` ends in, written plainly or
        with escapes."""
        if "\\" in text and _PARTIAL_ESCAPE.search(text):
            return True  # an escape is still being written
        return any(reading.endswith(key[:i]) for reading in readings(text) for key in self.keys
                   for i in range(1, min(len(key), len(reading) + 1)))

    def clean_text(self, text, *, final=True):
        if not final and self._may_continue(text):
            return None  # The next delta can still complete a match.
        # Taking one key out can leave another spelled across the gap, partly plain and partly in
        # escapes: repeat until nothing changes. Three passes bound the work.
        for _ in range(REDACTION_PASSES):
            before = text
            for key in sorted(self.keys, key=len, reverse=True):
                text = text.replace(key, "[redacted]")
            text = self.spelled(text)
            if text == before:
                break
        return clean_surrogates(text)

    def _key_tail(self, text):
        """Start of the longest suffix that could still become a known key."""
        start = len(text)
        for key in self.keys:
            for size in range(min(len(key) - 1, len(text)), 0, -1):
                if text.endswith(key[:size]):
                    start = min(start, len(text) - size)
                    break
        return start

    def clean_cut(self, text):
        """Redact complete keys and omit any unfinished key at a capture boundary."""
        text = self.clean_text(text)
        if not self.keys:
            return text
        partial = _PARTIAL_ESCAPE.search(text) if "\\" in text else None
        end = partial.start() if partial else len(text)
        # A short hex escape may already spell a character, or may continue. Check
        # the text with that escape and the prefix before it in the latter case.
        for prefix in (text, text[:end]) if partial else (text,):
            end = min(end, self._key_tail(prefix))
            if "\\" not in prefix:
                continue
            for pattern in _ESCAPES:
                decoded, marks = unescaped(prefix, pattern)
                if not marks:
                    break
                start = self._key_tail(decoded)
                if start < len(decoded):
                    end = min(end, start + sum(b - a - 1 for i, a, b in marks if i < start))
        return text[:end]

    def flush_tokens(self, pending: list[str], *, final: bool) -> list[str]:
        """Drain safe deltas, holding a possible key prefix until more text arrives."""
        if not pending:
            return []
        text = "".join(pending)
        safe = self.clean_text(text, final=final)
        if safe is None:
            return []
        deltas = [clean_surrogates(token) for token in pending] if safe == clean_surrogates(text) else [safe]
        pending.clear()
        return deltas

    def clean(self, value):
        if isinstance(value, str):
            return self.clean_text(value)
        if isinstance(value, dict):
            return {self.clean(k): self.clean(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.clean(v) for v in value]
        return value


def request_projection(value):
    """Copy both wire formats without retaining pixels in request traces."""
    if isinstance(value, list):
        return [request_projection(item) for item in value]
    if isinstance(value, dict):
        if value.get("type") in ("image_url", "input_image") and "image_url" in value:
            url = value["image_url"]
            url = url.get("url") if isinstance(url, dict) else url
            if isinstance(url, str) and url.startswith("data:"):
                try:
                    raw = base64.b64decode(url.partition(",")[2], validate=True)
                except ValueError:
                    return {"type": value["type"], "image_url": "[invalid image]"}
                digest = "sha256:" + hashlib.sha256(raw).hexdigest()
                ref = value["image_url"]
                return {**value, "image_url": {**ref, "url": digest} if isinstance(ref, dict) else digest,
                        "bytes": len(raw)}
        return {key: request_projection(item) for key, item in value.items()}
    return value


REDACTION_PASSES = 3


class CallTrace(ports.MemoryCallLog):
    """Usage and request capture shared by active conversations."""
    include_failed = True
    include_details = True  # takes reasoning, finish and cut for each call

    def __init__(self, path: Path | None, directory: Path | None, redactor: Redactor, *, route=None):
        super().__init__()
        self.path = path
        self.directory = directory
        self.redactor = redactor
        self.route = route
        # asyncio.to_thread copies the calling task's context even if the next
        # turn starts while a cancelled call's trace is still being flushed.
        self.entry = ContextVar("cli_model_entry", default=None)
        self._record_lock = threading.Lock()
        self._failed_rounds = defaultdict(set)
        self.number = 0
        self.on_error = None  # host diagnostic sink for trace failures and monitor timeouts
        self._write_failed = False
        if path:
            with path.open("a", encoding="utf-8"):
                pass
        if directory:
            directory.mkdir(parents=True, exist_ok=True)
            self.number = max((int(p.stem) for p in directory.glob("*.json")
                               if p.stem.isascii() and p.stem.isdecimal() and len(p.stem) <= 12), default=0)

    def _write_row(self, out, row):
        row = dict(row, build=build_identity()["label"])
        out.write(json.dumps(self.redactor.clean(row), ensure_ascii=False) + "\n")

    def record_call(self, *, failed=False, reasoning=None, finish=None, cut=False, monitor=None, **fields):
        with self._record_lock:
            super().record_call(**fields)
            self.rows[-1].update(entry=self.entry.get(), profile=fields.get("mode"),
                                 reasoning=llm_count(reasoning), finish=finish)
            if monitor:
                self.rows[-1].update(monitor)
                if monitor["outcome"] == "timeout":
                    self.diagnostic(f"Monitor timeout ({monitor['operation']}, {monitor['brief_chars']} characters, "
                                    f"attempt {monitor['attempt']}).")
            if cut:
                self.rows[-1]["cut"] = True
            if failed:
                self.rows[-1]["failed"] = True
                if not fields.get("kind"):
                    self._failed_rounds[fields["session_id"]].add((fields["turn"], fields["round"]))
            if not self.path:
                return
            row = self.rows[-1].copy()
            del row["mode"]
            if self.route is not None:
                row["route"] = self.route
            row["time"] = datetime.now(timezone.utc).isoformat()
            try:
                with self.path.open("a", encoding="utf-8") as out:
                    self._write_row(out, row)
                    if row.get("kind") in ("generalize", "extract"):
                        timing = {"event": "timing", "kind": row["kind"], "role": row["role"],
                                  "ms": {"total": row["ms"]}, "route": self.route}
                        self._write_row(out, timing)
            except OSError as exc:
                self._unwritten(exc)

    def _unwritten(self, exc):
        """A trace that cannot be written never fails the model call it describes. Say so once."""
        if self._write_failed:
            return
        self._write_failed = True
        self.diagnostic(f"The trace could not be written ({type(exc).__name__}: {exc}). The model call goes "
                        "on; later trace failures are not reported.")

    def diagnostic(self, message):
        if self.on_error is not None:
            try:
                self.on_error(message)
            except Exception:
                pass

    def monitor_status(self):
        """All connections share these per-attempt rows, even without a trace file."""
        with self._record_lock:
            rows = [row for row in self.rows if row["role"] == "monitor"]
        times = [row["ms"] for row in rows]
        undecided = sum(r.get("outcome") == "undecided" for r in rows)
        return {"calls": len(rows), "approvals": sum(r.get("outcome") == "approve" for r in rows),
                "questions": sum(r.get("outcome") == "ask" for r in rows),
                "rejections": sum(r.get("outcome") == "reject" for r in rows),
                "timeouts": sum(r.get("outcome") == "timeout" for r in rows),
                "reasks": sum(r.get("attempt") == 2 for r in rows),
                "trimmed": 0,  # Retained for clients of the original status schema.
                "median_ms": median(times) if times else 0, "max_ms": max(times, default=0),
                # Only when it happened, so that every other status keeps its bytes.
                **({"undecided": undecided} if undecided else {})}

    def record_ablation(self, rows):
        if self.path:
            now = datetime.now(timezone.utc).isoformat()
            with self._record_lock:
                try:
                    with self.path.open("a", encoding="utf-8") as out:
                        for row in rows:
                            # Event rows carry the time they happened. The start row is written as it happens.
                            self._write_row(out, {"time": now, **row, "route": self.route})
                except OSError as exc:
                    self._unwritten(exc)

    def record_phases(self, report):
        with self._record_lock:
            row = report.row()
            if self.route is not None:
                row["route"] = self.route
            try:
                with self.path.open("a", encoding="utf-8") as out:
                    self._write_row(out, row)
            except OSError as exc:
                self._unwritten(exc)

    def dump(self, request, reply, calls, details=None):
        try:
            while True:
                self.number += 1
                try:
                    out = (self.directory / f"{self.number:06}.json").open("x", encoding="utf-8")
                    break
                except FileExistsError:
                    continue
            with out:
                data = {"request": request_projection(request), "reply": reply}
                if calls:
                    data["tool_calls"] = calls
                if details:
                    data.update(details)
                data["build"] = build_identity()["label"]
                json.dump(self.redactor.clean(data), out, ensure_ascii=False)
        except OSError as exc:
            self._unwritten(exc)

    def failed_rounds(self, session_id):
        with self._record_lock:
            return self._failed_rounds.get(session_id, set()).copy()

    def totals(self, session_id, *, after_turn=0):
        """Session usage by role and model."""
        groups = defaultdict(lambda: defaultdict(int))
        with self._record_lock, self._lock:
            rows = [row for row in self.rows if row["session_id"] == session_id and row["turn"] > after_turn]
        for row in rows:
            total = groups[row["role"], row["model"]]
            total["calls"] += 1
            for field in ("input", "output", "cache_read", "cache_write", "ms"):
                if row[field] is None or total[field] is None:
                    total[field] = None
                else:
                    total[field] += row[field]
            # Thinking tokens where the provider counted them: summed over the calls that report
            # a number, None when none does (most providers report none).
            if row.get("reasoning") is not None:
                total["reasoning"] = (total.get("reasoning") or 0) + row["reasoning"]
            else:
                total.setdefault("reasoning", None)
        return [{"role": role, "model": model, **counts} for (role, model), counts in groups.items()]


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
            ended = "completed"
            try:
                async with aclosing(source):
                    async for item in source:
                        if isinstance(item, str):
                            parts.append(item)
                        else:
                            calls.extend(call.as_message_part() for call in item)
                        yield item
            except (asyncio.CancelledError, GeneratorExit):
                ended = "cancelled"  # stopped from outside: the planner's time budget, a closed stream
                raise
            except BaseException as exc:
                ended = "failed: " + type(exc).__name__
                raise
            finally:
                # What arrived is written whatever ended the call, with the reason it ended.
                text, thinking = "".join(parts), "".join(stats.reasoning_parts)
                if stats.reasoning_chars > REASONING_TEXT_CHARS:
                    thinking = trace.redactor.clean_cut(thinking)
                details = {"reasoning_text": thinking or None, "reasoning_chars": stats.reasoning_chars,
                           "text_chars": len(text), "finish": stats.finish,
                           "ended": "cut" if stats.cut and ended == "completed" else ended,
                           "usage": {**stats.usage.as_dict(), "reasoning": stats.reasoning}}
                for i, body in enumerate(stats.request_bodies):
                    last = i == len(stats.request_bodies) - 1
                    trace.dump(body, text if last else "", calls if last else [], details if last else None)
        return capture()
