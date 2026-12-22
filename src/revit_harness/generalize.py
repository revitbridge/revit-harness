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
from revit_harness.generalize_checks import WRITER_TOKENS, Failed, choose_writer, clean_result, verify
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


def rollback_warning(state, output, name, unattended):
    QUEUE.halt()
    instruction = "Include this in the final report." if unattended else "Tell the designer."
    message = f"A background check may have left changes in the model: {name}. {instruction}"
    state.background_notice = " ".join(filter(None, (state.background_notice, message)))
    output.diagnostic(message)


class Job:
    def __init__(self, request, writer, spec, stamp, execution, probes, options):
        self.owner = request.state
        self.output = request.host.output
        self.h = request.host.h
        self.monitor_slots = request.host.monitor_slots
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
        self.shown = None
        self.retried = False
        self.check = "provider_error"
        self.details = {}
        self.progress = self.estimate() if writer else None

    def metrics(self):
        if not self.writer:
            return {"via": None, "model": None, "ms": 0}
        return {"via": self.writer.via, "model": self.progress.model,
                "ms": int(1000 * (self.progress.clock() - self.progress.started))}

    def inputs(self):
        return {"stamp": self.stamp.model_dump(), "document": self.spec.snapshot_document_id,
                "body": self.spec.action.code, "expect": [e.model_dump() for e in self.spec.expect],
                "execution": {"result": self.result, "changes": self.changes, "evidence_id": self.evidence_id},
                "probes": self.probes, "unattended": self.unattended, "retried": self.retried,
                "second": self.example}

    def estimate(self):
        target = self.writer.target
        return Progress(self.spec.action.code, target.model if target else "sampling",
                        clock=self.h.ports.clock.monotonic,
                        streaming=bool(target and target.api != "responses"),
                        monitor=getattr(self.h.ports.models, "monitor_configured", False))

    def record(self, **fields):
        row = {"name": self.name, "state": "stored", "version": self.stamp.version, **self.metrics(),
               "progress": self.progress.snapshot(), **fields}
        if not self.unattended or fields.get("check") == "dry_run_not_rolled_back":
            self.revit.new_tools.changes.append(row)
        return row

    async def keep_alive(self):
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            try:
                await asyncio.to_thread(disk.update_stage, self)
            except (Failed, OSError) as exc:
                self.stop("io" if isinstance(exc, OSError) else "superseded")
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
            failure = "provider_error"
        except OSError:
            failure = "io"
        except Failed as exc:
            failure = str(exc)
        except Exception:
            failure = "provider_error" if self.check == "writer" else self.check
        if failure == "dry_run_not_rolled_back":
            rollback_warning(self.owner, self.output, self.name, self.unattended)
            self.cancelled = None  # Preserve the safety failure even if shutdown overlapped dispatch.
        await self.complete(outcome, self.cancelled or failure)

    async def complete(self, outcome, failure):
        self.finishing = True
        self.heartbeat.cancel()
        await asyncio.gather(self.heartbeat, return_exceptions=True)
        try:
            fields = await asyncio.to_thread(disk.finish, self, outcome, failure)
        except Exception as exc:
            reason = "io" if isinstance(exc, OSError) else "publication"
            fields = {"event": "generalize_failed", "check": reason, "cause": disk.failed(reason)["cause"]}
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
    jobs = tuple(state.jobs)
    for job in jobs:
        job.stop("cancelled")
    if jobs:
        # Never cancel a dispatched rollback check. An interrupted process leaves its durable claim.
        await asyncio.wait([job.task for job in jobs], timeout=1)


class Request:
    """Only this lightweight handoff is inherited by the service producer, never by the worker."""
    def __init__(self, host, state, sampling):
        self.host, self.state, self.sampling = host, state, sampling
        self.returned = asyncio.Event()
        self.proceed = False
        self.waited = set()
        self.sid = None
        self.lineage = None
        self.lineage_token = self.signature = None
        self.row_snapshot = None  # the levels this request already read, for reuse advice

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

    async def recover(self):
        try:
            rows = await asyncio.to_thread(disk.reconcile, self.host.h.ports.revit)
            for row in rows:
                if len(QUEUE.waiting) >= 3:
                    break
                await self.retry(row, automatic=True)
        except (OSError, ValueError):
            self.host.output.diagnostic("Could not reconcile pending tool rewrites. Check the review store.")

    async def retry(self, row, *, automatic=False):
        if not self.host.generalize or QUEUE.halted or not row.get("retry_inputs"):
            return False
        data = row["retry_inputs"]
        token = unattended_code.set(bool(data.get("unattended")))
        try:
            writer = await choose_writer(self.host.h.ports.models, None if unattended_code.get() else self.sampling)
            if not writer:
                return False
            spec, stamp, template = await asyncio.to_thread(disk.restore, self.host.h.ports.revit, row)
            options = dict(session_id=secrets.token_hex(16), turn=1, author_template=template,
                           profile=self.host.h.profile.name, budget=self.host.h.options.monitor_budget)
            async with self.host.h.bound():
                job = Job(self, writer, spec, stamp, data["execution"], data["probes"], options)
            job.example = data.get("second")
            job.shown = row
            job.retried = automatic or data.get("retried", False)
            return await self.queue(job)
        except (ValueError, OSError, TypeError, KeyError, AttributeError):
            return False
        finally:
            unattended_code.reset(token)

    async def submit(self, spec, stamp, execution, probes, options):
        if not stamp:
            return False
        job = None
        if self.host.generalize and spec.expect and not QUEUE.halted:
            writer = await choose_writer(self.host.h.ports.models, None if unattended_code.get() else self.sampling)
            job = Job(self, writer, spec, stamp, execution, list(self.state.probes) or probes, options)
        if job is None or not job.writer or QUEUE.halted:
            reason = ("generalization_stopped" if QUEUE.halted else "disabled" if not self.host.generalize else
                      "missing_expect" if not spec.expect else "writer_not_configured")
            await asyncio.to_thread(disk.unavailable, self.host.h.ports.revit, spec.save.name, stamp, reason, job)
            return False
        return await self.queue(job)

    async def queue(self, job):
        if self.state.closing:
            return False
        try:
            if not await asyncio.to_thread(disk.claim, job):
                return False
        except OSError:
            await asyncio.to_thread(disk.unavailable, job.revit, job.name, job.stamp, "io", job)
            job.record(event="generalize_failed", check="io", cause="io")
            return False
        self.state.jobs.add(job)
        QUEUE.enqueue(job)
        if self.state.closing:  # Shutdown overlapped the final disk claim.
            job.stop("cancelled")
            return False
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
