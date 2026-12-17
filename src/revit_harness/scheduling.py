"""Connection-local write order and the MCP process's monitor capacity."""
import asyncio
from collections import deque
from contextlib import asynccontextmanager
from contextvars import ContextVar
from itertools import count

from revit_harness.call_timing import activity, set_stage


class WriteOrder:
    """Arrival order survives cancellation of any number of middle waiters."""

    def __init__(self):
        self.numbers = count()
        self.waiters = {}
        self.current = ContextVar("write_turn")

    @asynccontextmanager
    async def enter(self, lock, *, parallel):
        turn = WriteTurn(lock)
        number = next(self.numbers)
        if not self.waiters:
            turn.ready.set()
        self.waiters[number] = turn.ready
        token = self.current.set(turn)
        try:
            if not parallel:
                await turn.ready.wait()
            await turn.acquire()
            yield
        finally:
            turn.release()
            self.current.reset(token)
            del self.waiters[number]
            if self.waiters:
                next(iter(self.waiters.values())).set()


class WriteTurn:
    def __init__(self, lock):
        self.lock = lock
        self.held = False
        self.ready = asyncio.Event()

    async def acquire(self):
        self.held = await self.lock.acquire()

    def release(self):
        if self.held:
            self.held = False
            self.lock.release()

    @asynccontextmanager
    async def outside_lock(self, proposal):
        # The service consumer owns the lock, its producer may temporarily release it.
        # On cancellation or failure the consumer retires this number without reacquiring.
        self.release()
        proposal.reviewing = True
        try:
            yield
            set_stage("queued")
            await self.ready.wait()
            if (call := activity.get()) and call.progress:
                await call.progress.check_dependencies()
            await self.acquire()
        finally:
            proposal.reviewing = False


class MonitorSlots:
    """FIFO within each priority. A cancelled handoff returns its reserved slot."""

    def __init__(self, limit):
        self.limit = limit
        self.free = limit
        self.reviews = deque()
        self.saves = deque()
        self.on_change = None

    def wake(self):
        while self.free and (self.reviews or self.saves):
            waiter = (self.reviews or self.saves).popleft()
            if not waiter.cancelled():
                self.free -= 1
                waiter.set_result(None)
        if self.on_change:
            self.on_change()

    @asynccontextmanager
    async def slot(self, *, save=False):
        waiter = asyncio.get_running_loop().create_future()
        (self.saves if save else self.reviews).append(waiter)
        self.wake()
        returned = False

        def release():
            nonlocal returned
            if not returned and waiter.done() and not waiter.cancelled():
                returned = True
                self.free += 1
                self.wake()

        try:
            await waiter
            yield release
        finally:
            release()
