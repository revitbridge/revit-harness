"""Host-owned, serialized background rewrites. No session, card or Revit lock crosses the handoff."""
import asyncio
import contextvars
import secrets
import time
from collections import deque
from contextlib import contextmanager

from revit_harness import generalize_store as disk, written_code
from revit_harness.cards import unattended_code
from revit_harness.code_checks import change_counts
from revit_harness.generalize_checks import Failed, choose_writer, clean_result, verify
from revit_harness.generalize_progress import Progress


SAVED = ("Saved as single-use because it holds scene values. A generalized version is being prepared; "
         "see tool_changes in harness_status.")
RAN = "a generalized version is being prepared; this code was run and not stored"
OPTIONS = {
    "wait": "Do other parts of the task first if the order allows, then come back. Check with harness_status "
            "(tool_changes) or call harness_tools with names and wait_s.",
    "proceed": "To use the current version now, repeat this call with on_generalizing: 'proceed'.",
}
NEXT = "Decide from your own plan: reorder and wait if other work is independent of this tool, otherwise proceed."
HEARTBEAT_SECONDS = 25


class Queue:
    """One running job across MCP hosts on the server loop. Never queue foreground operations."""
    def __init__(self):
        self.running = None
        self.waiting = deque()
        self.jobs = {}
        self.halted = False

    def enqueue(self, job):
        self.jobs[job.token] = job
        self.waiting.append(job)
        job.queued = job.record(event="generalize_queued", state="generalizing")
        job.heartbeat = asyncio.create_task(job.keep_alive(), context=contextvars.Context())
        if self.halted:
            job.stop("generalization_stopped")
            return
        self.advance()
        if len(self.waiting) > 3:
            self.waiting[0].stop("queue_limit")

    def advance(self):
        if not self.halted and self.running is None and self.waiting:
            self.running = self.waiting.popleft()
            context = contextvars.Context()
            context.run(unattended_code.set, self.running.unattended)
            self.running.task = asyncio.create_task(self.running.run(), context=context)

    def halt(self):
        self.halted = True
        for job in tuple(self.waiting):
            job.stop("generalization_stopped")

    def finished(self, job):
        self.jobs.pop(job.token, None)
        job.owner.jobs.discard(job)
        if self.running is job:
            self.running = None
        self.advance()


QUEUE = Queue()


class Job:
    def __init__(self, request, writer, spec, stamp, execution, probes, options):
        self.owner = request.state
        self.output = request.host.output
        self.h = request.host.h
        self.revit = self.h.ports.revit
        self.writer = writer
        self.unattended = unattended_code.get()
        self.label = request.host.label
        self.name, self.stamp, self.spec = spec.save.name, stamp, spec
        self.author_template = options["author_template"]
        self.sid, self.turn = options["session_id"], options["turn"]
        self.profile, self.budget = options["profile"], options["budget"]
        self.evidence_id = execution.get("evidence_id")
        self.changes = change_counts(execution.get("changes"))
        self.result, self.probes = clean_result(execution.get("result")), clean_result(probes)
        self.token = secrets.token_hex(16)
        self.ready = request.returned
        self.followup = self.finishing = self.sent = False
        self.dispatched = False
        self.example = self.task = self.cancelled = None
        self.check = "writer"
        self.details = {}
        self.progress = self.estimate()

    def estimate(self):
        target = self.writer.target
        return Progress(self.spec.action.code, target.model if target else "sampling",
                        clock=self.h.ports.clock.monotonic,
                        streaming=bool(target and target.api != "responses"),
                        monitor=getattr(self.h.ports.models, "monitor_configured", False))

    def record(self, **fields):
        row = {"name": self.name, "state": "stored", "version": self.stamp.version, "via": self.writer.via,
               "progress": self.progress.snapshot(), **fields}
        if not self.unattended or fields.get("check") == "dry_run_not_rolled_back":
            self.revit.new_tools.changes.append(row)
        return row

    async def keep_alive(self):
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            try:
                await asyncio.to_thread(disk.update_stage, self)
            except (Failed, OSError):
                self.stop("superseded")
                return

    def check_cancelled(self):
        if self.cancelled:
            raise asyncio.CancelledError

    async def enter(self, stage):
        self.check_cancelled()
        self.progress.enter(stage)
        self.queued["progress"] = self.progress.snapshot()
        await asyncio.to_thread(disk.update_stage, self, stage)
        self.check_cancelled()
        if stage == "writing":
            self.sent = True

    def stop(self, reason):
        if self.cancelled:
            return
        self.cancelled = reason
        if self in QUEUE.waiting:
            QUEUE.waiting.remove(self)
            self.task = asyncio.create_task(self.complete(None, reason), context=contextvars.Context())
        elif not self.finishing:
            # Also handles cancellation before the task first gets control.
            self.ready.set()
            if not self.dispatched and (self.sent or self.progress.stage != "queued"):
                self.task.cancel()

    async def run(self):
        outcome = failure = None
        try:
            await self.ready.wait()
            if not self.cancelled:
                async with self.h.bound():
                    outcome = await verify(self)
        except asyncio.CancelledError:
            failure = "cancelled"
        except TimeoutError:
            failure = "timeout"
        except Failed as exc:
            failure = str(exc)
        except Exception:
            failure = self.check
        if failure == "dry_run_not_rolled_back":
            QUEUE.halt()
            instruction = "Include this in the final report." if self.unattended else "Tell the designer."
            self.owner.background_notice = f"A background check may have left changes in the model: {self.name}. {instruction}"
            self.output.diagnostic(self.owner.background_notice)
            self.cancelled = None  # Preserve the safety failure even if shutdown overlapped dispatch.
        await self.complete(outcome, self.cancelled or failure)

    async def complete(self, outcome, failure):
        self.finishing = True
        self.heartbeat.cancel()
        await asyncio.gather(self.heartbeat, return_exceptions=True)
        try:
            fields = await asyncio.to_thread(disk.finish, self, outcome, failure)
        except Exception:
            fields = {"event": "generalize_failed", "check": "publication"}
        follow = fields.pop("followup", False)
        self.progress.history.finish(fields["event"] == "generalized")
        self.progress.enter("finished")
        self.queued.update(state="finished", progress=self.progress.snapshot())
        fields["state"] = "finished"
        self.record(**fields, **self.details)
        QUEUE.finished(self)
        if follow:
            self.followup, self.sent, self.finishing = True, False, False
            self.details = {}
            self.progress = self.estimate()
            self.owner.jobs.add(self)
            QUEUE.enqueue(self)
            if self.cancelled:
                self.cancelled = None
                self.stop("cancelled")


async def shutdown(state):
    while state.jobs:
        jobs = tuple(state.jobs)
        for job in jobs:
            job.stop("cancelled")
        await asyncio.gather(*(job.task for job in jobs), return_exceptions=True)


class Request:
    """Only this lightweight handoff is inherited by the service producer, never by the worker."""
    def __init__(self, host, state, sampling):
        self.host, self.state, self.sampling = host, state, sampling
        self.returned = asyncio.Event()
        self.proceed = False
        self.sid = None
        self.lineage = None
        self.lineage_token = self.signature = None

    @contextmanager
    def bound(self):
        token = written_code.generalization.set(self)
        try:
            yield
        finally:
            written_code.generalization.reset(token)
            asyncio.get_running_loop().call_soon(self.returned.set)

    def active(self, name):
        # A pending unattended proposal must not change any foreground call
        # into a lineage example or advertise a rewrite outside tool review.
        data = disk.active(self.host.h.ports.revit.store, name)
        if data and not data.get("unattended"):
            return data

    def choice(self, name, data, *, listing=False):
        key = (self.sid, name)
        if self.proceed or key in self.state.choices:
            return
        self.state.choices.add(key)
        if self.signature:
            self.state.matches[self.signature] = name
        job = QUEUE.jobs.get(data["token"])
        progress = job.progress.snapshot() if job else data["progress"].copy()
        if not job:
            progress["elapsed_s"] = round(max(0, time.time() - data["start"]), 2)
        doc = self.host.h.ports.writes.last_document
        return {"session_id": self.sid, "state": "choice", "code": "tool_generalizing", "tool": name,
                "text": f"A generalized version of {name} is being prepared.", "usage": [],
                "elapsed_s": progress["elapsed_s"], "progress": progress,
                "usable_now": doc == data["document"],
                "options": {"wait": OPTIONS["wait"]} if listing else OPTIONS,
                "next": ("Call the published tool with harness_call when needed. " + OPTIONS["wait"]) if listing else NEXT}

    async def submit(self, spec, stamp, execution, probes, options):
        if not stamp:
            return False
        writer = None
        if self.host.generalize and spec.expect and not QUEUE.halted:
            writer = await choose_writer(self.host.h.ports.models, None if unattended_code.get() else self.sampling)
        if not writer or QUEUE.halted:
            if unattended_code.get():
                reason = ("generalization_stopped" if QUEUE.halted else "disabled" if not self.host.generalize else
                          "missing_expect" if not spec.expect else "writer_not_configured")
                await asyncio.to_thread(disk.unavailable, self.host.h.ports.revit, spec.save.name, stamp, reason)
            return False
        job = Job(self, writer, spec, stamp, execution, probes, options)
        if not await asyncio.to_thread(disk.claim, job):
            if job.unattended:
                await asyncio.to_thread(disk.unavailable, job.revit, job.name, stamp, "queue")
            return False
        self.state.jobs.add(job)
        QUEUE.enqueue(job)
        return not QUEUE.halted

    async def contribute(self, spec, execution):
        name = spec.generalizing
        await asyncio.to_thread(disk.contribute, self.host.h.ports.revit.store, name, spec.lineage_token,
                                spec.action.code, spec.snapshot_document_id, clean_result(execution.get("result")))


def changes(registry):
    for job in tuple(QUEUE.jobs.values()):
        if job.revit.new_tools is registry:
            job.queued["progress"] = job.progress.snapshot()
    return list(registry.changes)


async def wait_for_tools(store, names, seconds):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    names = {name.casefold() for name in names}
    # Publication can invalidate the marker before the worker has recorded the final status.
    while (any(job.name in names and job.revit.store.user_dir == store.user_dir for job in QUEUE.jobs.values())
           or await asyncio.to_thread(lambda: any(disk.active(store, name) for name in names))):
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        await asyncio.sleep(min(.1, remaining))
