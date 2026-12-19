"""Post-reply MCP publication. Only copied card data crosses the request boundary."""
import asyncio
import contextvars
from collections import OrderedDict
from copy import deepcopy
from threading import Lock

from revit_bridge.capabilities.store import SolidifiedTool

from revit_harness import template_review, written_code
from revit_harness.build import build_identity
from revit_harness.call_timing import Activity
from revit_harness.cards import unattended_code
from revit_harness.code_checks import change_counts
from revit_harness.errors import ApiError


class SaveJob:
    def __init__(self, work, spec, options):
        self.work = work
        self.prepare_check = getattr(work, "prepare_check", None)
        self.spec = spec.model_copy(deep=True)
        self.options = deepcopy(options)
        saved = self.spec.save
        self.name = saved.name
        self.params = [p["name"] for p in saved.parameters]
        self.activity = Activity(self.name, work.host.h.ports.clock.monotonic(), options["session_id"], "save")
        self.preview = SolidifiedTool(self.name, self.name, saved.description, saved.code_template,
                                      saved.parameters, source_query=spec.task)
        self.preview.uses = saved.uses
        self.preview.saving = True
        self.pending = dict(name=self.name, description=saved.description, task=spec.task, state="saving",
                            build=build_identity()["label"])
        box = work.host.asking.get() or {}
        if not self.prepare_check and (doc := box.get("document_id")):
            self.pending["document_id"] = self.options["document_id"] = doc
        self.row = box.get("code_run")
        self.mode = work.state.mode
        self.revocations = box.get("template_revocations", {}).get(self.name)
        self.after = box.get("after")
        approved = box.get("monitor_approved") or self.after
        if self.prepare_check:
            # Matching signed deltas allow publication. Reuse also requires additions only.
            counts = change_counts(options["execution"].get("changes"))
            approved = approved and counts["added"] and counts["modified"] == counts["deleted"] == 0
        self.evidence_id = options["execution"].get("evidence_id") if approved else None
        self.gate = Lock()
        self.committing = self.cancelled = False

    async def remember(self, spec, stamp):
        """True when the approval was carried to the published bytes."""
        try:
            store = self.work.host.h.ports.revit.store
            proven = await asyncio.to_thread(template_review.same_defaults, store, spec, stamp)
        except Exception:
            proven = False
        if self.after:
            self.after.published(stamp, proven)
        elif proven and self.revocations == self.work.state.template_revocations[self.name]:
            if self.mode is self.work.state.mode:
                self.work.state.templates[self.name] = template_review.Approval(stamp, self.evidence_id)
            if self.evidence_id:
                # Token-equal defaults carry the approval to the published bytes (task book 29 K6).
                await asyncio.to_thread(self.work.host.approve_tool, self.name, self.evidence_id, stamp.file_sha256)
                return True
        return False

    def commit(self):
        # The file worker cannot be cancelled by cancelling asyncio.to_thread.
        # Either shutdown wins before the first mutation, or the atomic save finishes.
        with self.gate:
            if self.cancelled:
                raise RuntimeError("Save cancelled")
            if self.prepare_check and (self.mode is not self.work.state.mode or self.work.state.closing):
                raise RuntimeError("Preparation is no longer authorized")
            self.committing = True

    def stop(self):
        with self.gate:
            if not self.committing:
                self.cancelled = True
                self.task.cancel()

    async def run(self):
        host = self.work.host
        result = dict(name=self.name, saved=False, error="Save cancelled")
        try:
            await self.work.returned.wait()
            async with host.h.bound():
                result = await written_code.save(host.h.ports.revit, self.spec, job=self, **self.options)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            result["error"] = written_code._failure(exc)
        if not result["saved"]:
            result["error"] = host.redactor.clean_text(result["error"])
            host.h.ports.revit.new_tools.changes.append(dict(event="save_failed", state="failed", **result))
        elif self.row is not None:
            self.row.update({k: result[k] for k in ("oversize", "size", "scene_default") if k in result})
        host.saves.finish(self, result)
        if not result["saved"]:
            host.output.diagnostic(f"Could not save {self.name}: {result['error']}. Submit the code again.")
        return result


class Saves:
    """One in-progress job per name across connections sharing an MCP host."""

    def __init__(self):
        self.active = {}
        self.recent = OrderedDict()

    def start(self, work, spec, **options):
        key = spec.save.name.casefold()
        if key in self.active:
            return dict(name=spec.save.name, saved=False, error="Another save is in progress")
        job = self.active[key] = SaveJob(work, spec, options)
        self.recent.pop(key, None)
        work.state.saves.add(job)
        if work.state.board:
            work.state.board.touch(job.name, state="saving", params=job.params)
        if not job.prepare_check:  # Preparation already has a live call at stage save.
            work.state.in_flight[job.activity] = None
        context = contextvars.Context()
        context.run(unattended_code.set, unattended_code.get())
        context.run(written_code.generalization.set, work)
        if job.prepare_check:
            context.run(work.host.service.connection.set, work.state.connection_id)
        job.task = asyncio.create_task(job.run(), context=context)
        return dict(name=job.name, description=job.preview.description, saved=False, state="saving")

    def finish(self, job, result):
        key = job.name.casefold()
        del self.active[key]
        job.work.state.saves.remove(job)
        job.work.state.in_flight.pop(job.activity, None)
        if job.work.state.board:
            job.work.state.board.touch(job.name, state="ready" if result["saved"] else "failed", params=job.params)
        self.recent[key] = result
        if len(self.recent) > 20:
            self.recent.popitem(last=False)

    def include(self, tools):
        jobs = self.active.copy()
        return [tool for tool in tools if tool.name.casefold() not in jobs] + [j.preview for j in jobs.values()]

    async def result(self, name):
        key = name.casefold()
        if job := self.active.get(key):
            return await asyncio.shield(job.task)
        return self.recent.get(key)

    async def wait(self, work, names):
        turn = work.state.order.current.get(None)
        while waiting := {key: self.active[key] for key in names if key in self.active}:
            work.waited.update(waiting)
            if turn:
                turn.release()
            for name, job in waiting.items():
                await self.require(name, job)
            if turn:
                await turn.acquire()

    async def require(self, name, job):
        self.check(name, await asyncio.shield(job.task))

    @staticmethod
    def check(name, result):
        if result and not result["saved"]:
            raise ApiError(409, "save_failed", f"Could not save {name}: {result['error']}. Submit the code again.")


async def shutdown(state):
    jobs = tuple(state.saves)
    if jobs:
        await asyncio.wait([job.task for job in jobs], timeout=1)
        for job in tuple(state.saves):
            job.stop()
        await asyncio.sleep(0)
