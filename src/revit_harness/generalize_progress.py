"""Duration estimates from structured output deltas and this process's completed work."""
import re
import time
from collections import defaultdict, deque
from statistics import median

from revit_harness.cards import csharp_lines


class History:
    def __init__(self):
        self.seconds = defaultdict(list)
        self.rates = defaultdict(list)
        self.finished = self.published = 0

    def finish(self, published):
        self.finished += 1
        self.published += int(published)

    @property
    def success_rate(self):
        return self.published / self.finished if self.finished >= 3 else None


HISTORY = History()


class Progress:
    def __init__(self, body, model, *, clock=time.monotonic, history=HISTORY, streaming=True, monitor=True):
        self.clock, self.history = clock, history
        self.model, self.streaming, self.monitor = model, streaming, monitor
        self.started = self.since = clock()
        self.stage = "queued"
        self.length = len(body)
        self.mean = len(body) / max(1, len(csharp_lines(body)))
        self._reset()

    def _reset(self):
        self.samples = deque()
        self.prefix = ""
        self.received = 0
        self.expected = self.length * 1.3

    def enter(self, stage):
        now = self.clock()
        if self.stage in ("writing", "repairing"):
            if len(self.samples) > 1:
                start, size = self.samples[0]
                end, total = self.samples[-1]
                if end > start and total > size:
                    self.history.rates[self.model].append((total - size) / (end - start))
        elif self.stage in ("checking", "reviewing"):
            self.history.seconds[self.stage].append(now - self.since)
        self.stage, self.since = stage, now
        if stage in ("writing", "repairing"):
            self._reset()

    def delta(self, fragment):
        if not fragment:
            return
        now = self.clock()
        self.received += len(fragment)
        self.samples.append((now, self.received))
        while len(self.samples) > 1 and self.samples[1][0] <= now - 10:
            self.samples.popleft()
        if len(self.prefix) < 100:
            self.prefix += fragment[:100 - len(self.prefix)]
            if match := re.match(r'^\s*\{\s*"planned_lines"\s*:\s*([1-9]\d{0,4})\s*,', self.prefix):
                self.expected = int(match[1]) * self.mean

    def completed(self, size):
        # A non-streaming request still supplies an observed rate for the next request.
        duration = self.clock() - self.since
        if len(self.samples) < 2 and duration > 0 and size:
            self.history.rates[self.model].append(size / duration)

    def _rate(self, now):
        if self.streaming and self.samples:
            while len(self.samples) > 1 and self.samples[1][0] <= now - 10:
                self.samples.popleft()
            start, prior = self.samples[0]
            if now - start >= 3:
                # Retain the cumulative count just before the window, even across a pause.
                elapsed = min(10, now - start)
                if self.received > prior and self.samples[-1][0] > now - 10:
                    return (self.received - prior) / elapsed, "stream"
        rates = self.history.rates[self.model]
        if rates:
            return median(rates), "history"
        return 60, "default"

    def snapshot(self):
        now = self.clock()
        times = self.history.seconds
        seconds = 0
        basis = "default"
        for stage, fallback in (("checking", 3), ("reviewing", 6)):
            if ((stage == "reviewing" and not self.monitor) or (stage == "checking" and self.stage == "reviewing")):
                continue
            if times[stage]:
                basis = "history"
            duration = median(times[stage]) if times[stage] else fallback
            seconds += max(0, duration - (now - self.since if stage == self.stage else 0))
        if self.stage in ("queued", "writing", "repairing"):
            rate, basis = self._rate(now)
            duration = max(0, self.expected - self.received) / rate
            if not self.streaming and self.stage != "queued":
                duration = max(0, duration - (now - self.since))
            seconds += duration
        return {"stage": self.stage, "elapsed_s": round(now - self.started, 2),
                "remaining_s": {"low": round(seconds * .7, 2), "high": round(seconds * 1.6, 2)},
                "basis": basis, "success_rate": self.history.success_rate,
                **({} if self.streaming else {"streaming": False})}
