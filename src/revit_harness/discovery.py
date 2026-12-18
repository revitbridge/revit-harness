"""Host-local comparison and extraction, handed off after the MCP reply."""
import asyncio
import contextvars
from collections import deque
from types import SimpleNamespace

from revit_harness import generalize, generalize_checks as checks, helpers, monitor, new_tools, run_history, written_code
from revit_harness.cards import unattended_code
from revit_harness.errors import ApiError
from revit_harness.packs import name_taken, pack_origin
from revit_harness.trace import Redactor


DISCOVER_REPEATS = False


def nearest(items, run):
    ranked = written_code.relation_matches(items, run["description"], run["task"])
    unique = {}
    for item in ranked:
        unique.setdefault(item.name, item)
    return list(unique.values())[:3]


def candidates(revit, ident, saving):
    history = run_history.read(revit.new_tools)
    earlier = {}
    for run in history:
        if run["id"] == ident:
            break
        if run_history.eligible(run):
            earlier[run["id"]] = run
    else:
        return None
    if not run_history.eligible(run):
        return None
    index = [SimpleNamespace(name=k, description=r["description"], source_query=r["task"],
                             failure_count=0, validation_errors=[]) for k, r in earlier.items()]
    rows = {i.name: earlier[i.name] for i in nearest(index, run)}
    store = revit.store
    users = [t for t in saving.include(store.list_tools()) if not getattr(t, "helper_error", None)
             and t.name.casefold() not in getattr(store, "hidden_names", ())
             and (getattr(t, "saving", False) or pack_origin(store, t.name)[0] == "user")]
    tools = {t.name: t for t in nearest(users, run)}
    return run, rows, tools


def publish(revit, saved, answer, run, ids, keys, verified):
    registry, store = revit.new_tools, revit.store
    units = new_tools.fixed_units(saved.parameters)
    offsets = written_code.brace_escapes(saved, answer.code)
    defaults = written_code.scene_defaults(answer.code, saved.parameters)
    redactor = Redactor(*keys)
    with registry.file.locked(required=True), new_tools.pack_lock(store, saved.name):
        rows = run_history.read(registry, limit=run_history.COMPACT_AFTER)
        examples = [row for row in rows if row["id"] in ids]
        if len(examples) != 2 or not all(map(run_history.eligible, examples)):
            raise checks.Failed("examples_unavailable")
        for row in examples:
            row["extracted_as"] = saved.name
        run_history.write_locked(registry, rows, redactor)
        try:
            written_code.install(store, registry, saved, run["task"], {}, fixed=False, offsets=offsets, size=None,
                                 defaults=defaults, units=units, document_id=run["document_id"], extracted_from=ids,
                                 verified=verified)
        except Exception:
            for row in examples:
                del row["extracted_as"]
            run_history.write_locked(registry, rows, redactor)
            raise
    return units


class Job:
    def __init__(self, work, ident, spec, sid, turn, unattended):
        self.host, self.owner, self.returned = work.host, work.state, work.returned
        self.revit = self.host.h.ports.revit
        self.ident, self.spec = ident, spec.model_copy(deep=True)
        self.unattended = unattended
        self.sampling = None if unattended else work.sampling
        self.sid, self.turn, self.progress = sid, turn, None
        self.label, self.profile = self.host.label, self.host.h.profile.name
        self.options = dict(session_id=sid, turn=turn, budget=self.host.h.options.monitor_budget,
                            profile=self.profile, label=self.label)
        self.operation = "compare"
        self.dispatched = self.publishing = False
        self.name = None

    def record(self, event, **fields):
        change = dict(event=event, **fields)
        self.revit.new_tools.changes.append(change)
        if self.owner.board:
            self.owner.board.record_change(change)

    def check_cancelled(self):
        if self.owner.closing or generalize.QUEUE.halted:
            raise checks.Failed("cancelled")

    async def ask(self, operation, data, **options):
        async with self.host.monitor_slots.slot(save=True):
            self.check_cancelled()
            answer, cause = await monitor.ask(operation, data, **self.options, **options)
        if answer is None:
            raise checks.Failed(cause or "unavailable")
        return answer

    def suggest(self, tool, verified):
        row = dict(name=tool.name, description=tool.description, parameters=tool.parameters)
        if not verified:
            row["verified"] = False
        redactor = Redactor(*self.host.h.ports.known_secrets())
        self.owner.suggestions.add(redactor.clean(row), self.owner.board)

    async def process(self):
        found = await asyncio.to_thread(candidates, self.revit, self.ident, self.host.saves)
        if not found:
            return
        run, earlier, tools = found
        if not earlier and not tools:
            return
        self.check_cancelled()
        self.writer = await checks.choose_writer(self.host.h.ports.models, self.sampling)
        if not self.writer:
            if not self.owner.no_writer_reported:
                self.owner.no_writer_reported = True
                self.record("extract_skipped", reason="no_writer")
            return
        choices = [{k: r[k] for k in ("id", "task", "description", "code", "parameters")} for r in earlier.values()]
        choices.extend(dict(name=t.name, description=t.description, task=t.source_query, code=t.code_template,
                            parameters=t.parameters) for t in tools.values())
        match = (await self.ask("compare", dict(run=run, candidates=choices))).match
        if match is None:
            return
        if match in tools:
            self.record("repeat_seen", tool=match, run=self.ident)
            pending = await asyncio.to_thread(self.revit.new_tools.pending)
            self.suggest(tools[match], not any(r["name"] == match and r.get("verified") is False for r in pending))
            return
        if match not in earlier:
            raise checks.Failed("invalid_match")
        if not run.get("created_categories"):
            self.record("extract_skipped", reason="nothing_created")
            return
        self.operation = "extract"
        ids = [match, self.ident]
        examples = [earlier[match], run]
        repair = None
        for attempt in range(2):
            answer = await checks.write_with_retries(self, repair, examples=examples)
            self.name = answer.name
            try:
                verified, rendered = await self.verify(answer, run)
                break
            except (ApiError, ValueError, checks.Failed) as exc:
                if str(exc) == "dry_run_not_rolled_back":
                    generalize.rollback_warning(self.owner, self.host.output, self.name, self.owner.mode.name == "unattended")
                    raise
                if attempt or str(exc) in ("cancelled", "document_busy", "document_unverified", "dry_run_unavailable"):
                    raise
                repair = dict(failure=str(exc), candidate=answer.model_dump())
        if getattr(self.host.h.ports.models, "monitor_configured", False):
            brief = checks.rewrite_brief(self.spec, self.saved, rendered, answer, examples=examples)
            brief["new_result"] = (dict(rolled_back=True, created_categories=run["created_categories"])
                                   if verified else dict(verified=False))
            review = await self.ask("review", brief, kind="extract_review")
            if review.verdict != "approve":
                raise checks.Failed(review.grounds or "monitor")
        self.check_cancelled()
        self.publishing = True
        units = await asyncio.to_thread(publish, self.revit, self.saved, answer, run, ids,
                                        self.host.h.ports.known_secrets(), verified)
        details = dict(fixed_units=units, note=written_code.unit_note(units)) if units else {}
        if not verified:
            details["verified"] = False
        self.record("extracted", tool=self.name, **{"from": ids}, **details)
        self.suggest(self.saved, verified)

    async def verify(self, answer, run):
        self.revit.require_tool_name(self.name)
        if (self.name.casefold() in self.host.saves.active or
                any(self.name.casefold() == name.casefold() for name in helpers.catalogue.latest)
                or await asyncio.to_thread(name_taken, self.revit.store, self.name)):
            raise checks.Failed("name_taken")
        self.saved, rendered = await checks.candidate(self, answer, extracting=True)
        if not self.saved:
            raise checks.Failed("compile: " + str(rendered))
        return await checks.dry_run(self, rendered, example=run), rendered

    async def run(self):
        try:
            await self.returned.wait()
            async with self.host.h.bound():
                await self.process()
        except (Exception, asyncio.CancelledError) as exc:
            why = str(exc) if isinstance(exc, checks.Failed) else type(exc).__name__
            why = self.host.redactor.clean_text(why)
            details = {}
            if self.operation == "extract":
                details["grounds" if why in monitor.GROUNDS else "cause"] = why
            self.record(self.operation + "_failed", run=self.ident, check=why, **details)


class Discovery:
    """One FIFO worker per host. A later comparison sees the tool made by its predecessor."""
    def __init__(self):
        self.running = None
        self.waiting = deque()

    async def remember(self, work, row, spec, sid, turn, deferred):
        ports = work.host.h.ports
        registry = ports.revit.new_tools
        if deferred:
            row["rejected"] = True if deferred.mismatch else None
        if not await asyncio.to_thread(run_history.append, registry, row, ports.known_secrets()):
            change = dict(event="history_skipped", reason="too_large")
            registry.changes.append(change)
            if work.state.board:
                work.state.board.record_change(change)
            return
        ident = row["id"]
        unattended = unattended_code.get()
        if not deferred:
            self.submit(work, ident, spec, sid, turn, unattended)
            return
        if deferred.mismatch:
            return

        async def finish_example(approved):
            if await asyncio.to_thread(run_history.reviewed, registry, ident, approved) and approved:
                self.submit(work, ident, spec, sid, turn, unattended)

        # A normal review waits for the reply. Shutdown may expire it during the append.
        if deferred.finished:
            await finish_example(deferred.approved)
        else:
            deferred.finish_example = finish_example

    def submit(self, work, ident, spec, sid, turn, unattended):
        if not DISCOVER_REPEATS or not work.host.generalize or work.state.closing or not getattr(work.host.h.ports.models, "monitor_configured", False):
            return
        if len(self.waiting) == 5:
            oldest = self.waiting.popleft()
            oldest.record("compare_dropped", run=oldest.ident)
        self.waiting.append(Job(work, ident, spec, sid, turn, unattended))
        if self.running is None:
            self.advance()

    def advance(self, finished=None):
        self.running = None
        if self.waiting:
            job = self.running = self.waiting.popleft()
            context = contextvars.Context()
            context.run(unattended_code.set, job.unattended)
            job.task = asyncio.create_task(job.run(), context=context)
            job.task.add_done_callback(self.advance)

    async def shutdown(self, state):
        for job in tuple(self.waiting):
            if job.owner is state:
                self.waiting.remove(job)
                job.record("compare_dropped", run=job.ident)
        job = self.running
        if job and job.owner is state:
            if not job.dispatched and not job.publishing:
                job.task.cancel()
            await asyncio.wait([job.task], timeout=1)
