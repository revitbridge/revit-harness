"""Measured, rollback-only qualification and post-execution monitor reviews."""
import asyncio
import contextvars
from collections import Counter
from dataclasses import dataclass, field
from statistics import median

from revit_bridge.capabilities.store import SolidifiedTool
from revit_bridge.validators.base import extract_ids

from revit_harness import ablation
from revit_harness import element_rows, generalize, generalize_checks, helpers, loop_results, monitor, ports, rules, template_review, written_code
from revit_harness.call_timing import Activity
from revit_harness.cards import CodeSpec, careful_code, unattended_code
from revit_harness.code_checks import change_counts, expected_counts
from revit_harness.document_changes import DocumentHeader, append_batch_record, document_state
from revit_harness.errors import ApiError
from revit_harness.packs import ApprovedPackStore
from revit_harness.read_client import callback, count_query, review_dry_run
from revit_harness.write_batch import execution_ok


DECISION = ("Keep the change, undo it in Revit, or ask the agent to remove the listed elements. "
            "Removal is a separate change requiring its own approval.")
DIFFERS = "run_differs_from_dry_run"
# Some dependants have model category metadata, or no category. Never
# exempt a category explicitly counted by the caller.
DEPENDANTS = frozenset({
    "(none)", "(types)", "OST_SketchLines", "OST_SketchPlanes", "OST_Sketch",
    "OST_Dimensions", "OST_Constraints", "OST_PreviewComponents", "OST_PreviewElements",
})


@dataclass
class History:
    active: set = field(default_factory=set)
    records: set = field(default_factory=set)
    journal: bool = False
    runs: int = 0
    review_first_because: Counter[str] = field(default_factory=Counter)
    blocked: set = field(default_factory=set)
    disputed: set = field(default_factory=set)
    problems: list = field(default_factory=list)
    review_ms: list[int] = field(default_factory=list)
    functions: dict = field(default_factory=dict)  # row function identity -> its approving review

    def threshold(self):
        return median(self.review_ms) / 3000 if len(self.review_ms) >= 3 else 5

    def stop_reason(self, host):
        if host.review_first:
            return "owner_flag"
        if host.run_differs:
            return DIFFERS
        if generalize.QUEUE.halted:
            return "dry_run_not_rolled_back"

    def status(self, host):
        reason = self.stop_reason(host)
        if not reason and not self.journal:
            reason = "no_change_journal"
        result = dict(enabled=reason is None, after=self.runs, review_first_because=dict(self.review_first_because))
        if reason:
            result["disabled_because"] = reason
        return result

    def reason(self, key, tool):
        if key in self.blocked or tool in self.blocked:
            return "prior_review"
        if sum((key in job.keys or tool in job.keys) and not job.finished for job in self.active) >= 3:
            return "three_unfinished"

    async def wait(self, seconds):
        jobs = [job for job in self.active if not job.expired]
        if jobs:
            await asyncio.wait([job.task for job in jobs], timeout=seconds)
            for job in jobs:
                job.expire()

    def expire_all(self):
        for job in tuple(self.active):
            job.expire()

    async def drain_records(self):
        # Do not spend the ledger's shutdown budget waiting for the provider.
        if self.records:
            await asyncio.wait(tuple(self.records), timeout=1)


def source_for(spec, tool):
    """Render exactly as the guarded write does, with the approved helper pins."""
    if isinstance(spec, CodeSpec):
        return spec.source(), spec.action.code_parameters, None
    revit = ports.current().revit
    pack = revit.pack_for(spec)
    if not template_review.safe_template(pack):
        return None, None, "careful_code"
    body, errors = ApprovedPackStore(revit.store, pack).render_body(tool, spec.execution_projection()["params"])
    if not body or errors:
        return None, None, "invalid_tool"
    return helpers.Source(body, helpers.pinned(getattr(pack, "uses", {}))), [], None


def table_reason(plan):
    """Why a row table keeps the review before its run. The rows' own checks need no expect."""
    if plan["builtin"] or not plan["publish"]:
        return "installed_tool"
    if plan["calls"] or plan.get("siblings"):
        return "batch"
    if plan["derived"]:
        return "derived_values"
    if len(plan["programs"]) != 1:
        return "several_programs"  # the counts of a second program depend on the first


def qualify(spec, tool):
    source, values, reason = source_for(spec, tool)
    if reason:
        return None, reason
    if careful_code(source.code):
        return None, "careful_code"
    if written_code._probe_effect(source.code, source=source):
        return None, "probe_refused"
    expected = expected_counts(spec)
    if any(e["expected"] < 0 for e in expected):
        return None, "expect_not_additive"
    return (source.code, values, expected), None


def categories_added(reply):
    changes = reply.get("changes")
    if not isinstance(changes, dict):
        return None
    added = changes.get("added")
    categories = changes.get("added_by_category")
    if isinstance(added, dict):
        categories = added.get("by_category", added.get("categories", categories))
    return categories


def non_model(payload):
    ignored = set(DEPENDANTS)
    if isinstance(payload, dict) and isinstance(payload.get("NonModel"), list):
        ignored.update(name for name in payload["NonModel"] if isinstance(name, str))
    return ignored


def same_document(reply, payload, document):
    return (not payload.get("Changed") and payload.get("HarnessDocument", reply.get("document_id")) == document
            and reply.get("document_id", document) == document)


async def check_table(host, spec, measured):
    box = host.asking.get()
    if ablation.skipped("no-tables", "measured_table_limit"):
        return
    box["row_measurement"] = False
    if isinstance(measured, str):
        return
    reply, _ = measured
    payload = reply["result"] if isinstance(reply.get("result"), dict) else {}
    if not same_document(reply, payload, spec.snapshot_document_id):
        return
    total = change_counts(reply.get("changes"))["added"]
    if total is not None and total < 5:
        box["row_measurement"] = True
    categories = categories_added(reply)
    if not isinstance(categories, dict):
        return
    ignored = non_model(reply.get("result")) - element_rows.NOT_ROWABLE
    if spec.single_body:
        ignored.update(element_rows.NOT_ROWABLE)
    for name, count in categories.items():
        if name not in ignored and type(count) is int and count >= 5 and rules.refuses("use_rows", unattended_code.get()):
            raise await asyncio.to_thread(element_rows.use_rows, ports.current().revit, name, count)
    if all(type(n) is int and n >= 0 for n in categories.values()) and sum(categories.values()) == total:
        box["row_measurement"] = True


def measured_reason(reply, expected, document, *, preparing=False, internal=False):
    counts = change_counts(reply.get("changes"))
    for field in ("deleted", "modified"):
        if counts[field] is None:
            return "unknown_counts"
        if field == "deleted" and counts[field] and not (preparing or internal):
            return field
    if counts["added"] is None:
        return "unknown_counts"
    # Preparation checks signed deltas even for a modification or deletion.
    # Only positive deltas contribute to the expected addition breakdown.
    wanted = {item["category"]: max(0, item["expected"]) for item in expected}
    total = sum(max(0, item["expected"]) for item in expected)
    if not counts["added"] and total:
        return "no_additions"
    result = reply.get("result")
    payload = result if isinstance(result, dict) else {}
    if not same_document(reply, payload, document) or preparing and "HarnessDocument" not in payload:
        return "document_changed"
    before, after = payload.get("Before", reply.get("before")), payload.get("After", reply.get("after"))
    ignored = set() if preparing else non_model(payload)
    ignored.difference_update(wanted)
    categories = categories_added(reply)
    if categories is not None:
        if not isinstance(categories, dict):
            return "expect_unverified"
        for name, count in categories.items():
            if type(count) is not int or count < 0:
                return "expect_unverified"
            if expected and name not in ignored and count > wanted.get(name, 0):
                return "unexpected_additions"
        if sum(categories.values()) != counts["added"]:
            return "expect_unverified"
        if any(categories.get(name, 0) != count for name, count in wanted.items()):
            return "expect_mismatch"
    elif expected and counts["added"] > total:
        return "unexpected_additions"
    if not expected and not preparing:
        return None
    if isinstance(before, dict) and isinstance(after, dict):
        for name in after.keys() - wanted.keys() - ignored:
            if after[name] != before.get(name, 0):
                return "unexpected_additions"
    if before is None or after is None:
        return "expect_unverified"
    if counts["added"] < total or counts["deleted"] != sum(max(0, -item["expected"]) for item in expected):
        return "expect_mismatch"
    for i, item in enumerate(expected):
        def sample(rows):
            if isinstance(rows, dict):
                return rows.get(item["category"])
            if isinstance(rows, list) and i < len(rows):
                return rows[i]
        first, last = sample(before), sample(after)
        if type(first) is not int or type(last) is not int or last - first != item["expected"]:
            return "expect_mismatch"


async def measured_callback(spec, code, expected):
    if elements := getattr(spec, "elements", None):
        # The exact program the write sends. Its row checks replace the expected counts.
        return callback(elements["programs"][0][0], expected=spec.snapshot_document_id, elements=True)
    queries = [await count_query(spec, cfg) for cfg in expected]
    return callback(code, expected=spec.snapshot_document_id, counts=queries, non_model=True)


async def only_internal(state, header, spec, reply):
    """Whether a table's dry run deleted only elements that nothing_removed would call internal."""
    changes = reply.get("changes")
    deleted = changes.get("deleted") if isinstance(changes, dict) else None
    ids = deleted.get("ids") if isinstance(deleted, dict) else None
    if not getattr(spec, "elements", None) or not isinstance(ids, list) or not ids or len(ids) != deleted.get("count"):
        return False
    bound = ports.current()
    marks = await state.marks.before(await bound.revit.client(), header, bound.writes)
    return all(type(key) is int and marks.internal(key) for key in ids)


async def measure(host, state, spec, tool, candidate):
    bound = ports.current()
    # The card's snapshot may predate a reconnect or a failed watcher poll.
    header = await document_state(await bound.revit.client(), bound.writes)
    state.after.journal = isinstance(header, DocumentHeader) and header.document_id == spec.snapshot_document_id
    if not state.after.journal:
        return "no_change_journal"
    run = ports.code_prober(bound.revit)
    if not run:
        return "dry_run_unavailable"
    code, values, expected = candidate
    guarded = await measured_callback(spec, code, expected)
    threshold = state.after.threshold()
    measured = await rollback_run(host, state, tool, run, guarded, values, "review_dry_run")
    if isinstance(spec, CodeSpec) and spec.run_once and host.chat_approval:
        await check_table(host, spec, measured)
    if isinstance(measured, str):
        return measured
    reply, elapsed = measured
    reason = measured_reason(reply, expected, spec.snapshot_document_id,
                             internal=await only_internal(state, header, spec, reply))
    if reason:
        return reason
    if not 0 <= elapsed < threshold:
        return "dry_run_too_slow"
    return change_counts(reply["changes"])


async def require_table(host, state, spec):
    """Keep the separate size check for ask mode. Unattended writes use the in-transaction limit."""
    if (not host.chat_approval or state.mode.name != "ask" or not isinstance(spec, CodeSpec)
            or spec.elements or "row_measurement" in host.asking.get()):
        return
    if not (spec.run_once or spec.replacement) or ablation.skipped("no-tables", "table_dry_run"):
        return
    run = ports.code_prober(ports.current().revit)
    source = spec.source()
    if not run or generalize.QUEUE.halted or careful_code(source.code):
        return
    if await asyncio.to_thread(written_code._probe_effect, source.code, source=source):
        return
    guarded = await measured_callback(spec, source.code, ())
    measured = await rollback_run(host, state, spec.save.name, run, guarded, spec.action.code_parameters, "rows_dry_run")
    await check_table(host, spec, measured)


async def rollback_run(host, state, tool, run, guarded, values, action):
    bound = ports.current()
    if generalize.QUEUE.halted:
        return "dry_run_not_rolled_back"
    token = review_dry_run.set(action)
    started = bound.clock.monotonic()
    try:
        # A dispatched check must account for rollback even if the client goes away.
        task = asyncio.create_task(run(guarded, values))
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = cancelled or asyncio.current_task().cancelling() > 0
            except Exception:
                break
        elapsed = bound.clock.monotonic() - started
        reply = None if task.cancelled() or task.exception() is not None else task.result()
        if not isinstance(reply, dict) or not reply:
            if cancelled:
                raise asyncio.CancelledError
            return "dry_run_failed"
    finally:
        review_dry_run.reset(token)
    try:
        generalize_checks.check_rollback(reply)
    except generalize_checks.Failed as exc:
        if str(exc) == "dry_run_not_rolled_back":
            generalize.rollback_warning(state, host.output, tool, state.mode.name == "unattended")
            bound.revit.new_tools.changes.append(dict(event=action, name=tool, state="failed",
                                                     check=str(exc)))
            raise ApiError(409, str(exc), "Rollback was not confirmed. Check the model before continuing.") from exc
        if cancelled:
            raise asyncio.CancelledError
        return str(exc)
    if cancelled:
        raise asyncio.CancelledError
    return reply, elapsed


class Deferred:
    """The request owns this plan until a gate token is actually spent."""
    verdict = "after"
    reason = ""
    notes = ()

    def __init__(self, host, state, tool, key, spec, brief, rejection_keys, measured, **options):
        self.host, self.state, self.mode = host, state, state.mode
        self.tool, self.keys, self.stamp = tool, {key, tool}, getattr(spec, "published", None)
        self.run_once = isinstance(spec, CodeSpec) and spec.run_once
        # A new row function. Its publication waits here for the verdict.
        self.elements = getattr(spec, "elements", None)
        self.save = spec.save if self.elements else None
        self.publish = self.file_sha256 = None
        self.saved = self.shared = False
        self.earlier = None
        if self.elements:
            self.tool = spec.save.name
            self.keys.add(self.tool)
        self.revocations = state.template_revocations[self.tool]
        self.brief, self.options = brief, options
        self.rejection_keys = rejection_keys
        self.measured = measured
        self.mismatch = None
        self.finish_example = None
        self.rows = []
        self.finished = self.approved = self.expired = False
        self.proven = self.stamp is not None

    def published(self, stamp, proven):
        # Publication and the verdict can arrive in either order.
        self.stamp, self.proven = stamp, proven
        if self.finished or self.mismatch:
            self.apply()

    def apply(self):
        history = self.state.after
        if self.mismatch or not self.approved:
            history.blocked.update(self.keys)
            if self.stamp:
                history.disputed.add((self.tool, self.stamp.file_sha256))
            self.state.revoke_template(self.tool)
            self.host.revoke_approval(self.tool)  # a rejection or run_differs_from_dry_run (task book 29 K6)
        elif self.elements:
            if (self.file_sha256 and self.evidence and self.mode is self.state.mode
                    and self.revocations == self.state.template_revocations[self.tool]
                    and self.keys.isdisjoint(history.blocked)):
                evidence = self.state.element_approvals.setdefault(self.elements["identity"], self.evidence)
                self.host.approve_tool(self.tool, evidence, self.file_sha256)
        elif (self.proven and self.success and self.evidence and self.mode is self.state.mode
              and self.revocations == self.state.template_revocations[self.tool]
              and self.keys.isdisjoint(history.blocked)):
            approval = template_review.Approval(self.stamp, self.evidence)
            self.state.templates.setdefault(self.tool, approval)
            self.host.approve_tool(self.tool, self.evidence, self.stamp.file_sha256 if self.stamp else None)

    def hold(self, publish):
        """Keep a new row function under its name, unsaved, until the monitor approves it."""
        self.publish = publish
        earlier = self.state.held.get(self.tool)
        if earlier and earlier.elements["identity"] == self.elements["identity"]:
            self.earlier = earlier
        self.state.held[self.tool] = self

    def preview(self):
        saved = self.save
        tool = SolidifiedTool(saved.name, saved.name, saved.description, saved.code_template, saved.parameters)
        tool.uses, tool.saving = saved.uses, True
        return tool

    async def save_function(self):
        if not self.publish or self.mismatch or not self.keys.isdisjoint(self.state.after.blocked):
            return
        try:
            self.file_sha256 = await asyncio.to_thread(self.publish)
            self.saved = True
        except (OSError, ValueError) as exc:
            self.state.add_notice(self.host.redactor.clean_text(f"{self.tool} was approved but not saved: {exc}"))

    def unhold(self):
        if self.state.held.get(self.tool) is self:
            del self.state.held[self.tool]

    def unneeded(self, row):
        """A table that changed nothing is reported as it is. Its code has nothing to review or to save."""
        self.finished = True
        self.unhold()
        fields = dict(monitor="after", review_state="not_reviewed",
                      monitor_reason="The run changed nothing, so its code was not sent for review.")
        row.update(fields)
        if self.mismatch:
            self.mismatch.update(review_state="not_reviewed")
        if self.state.board:
            self.state.board.touch(self.tool, review="unreviewed")

    def start(self, row, receipt):
        self.row = row
        self.rows.append(row)
        self.evidence = receipt.get("evidence_id")
        self.success = execution_ok(receipt)
        if receipt.get("moved") or receipt.get("removed"):
            notices = {k: row[k] for k in ("moved", "removed") if row[k]}
            for kind in tuple(notices):
                if more := row["classes"][kind] - len(notices[kind]):
                    notices[kind + "_more"] = more
            self.brief = {"notices": notices, **self.brief}
        self.ids = receipt.get("created_ids")
        self.ids_source = "document_changes" if self.ids is not None else "result"
        if self.ids is None:
            self.ids = extract_ids(receipt.get("result"))
        matches = row["changes"] == self.measured
        if not matches and self.success and receipt.get("partial"):
            # A reviewed, verified shortfall only accounts for missing additions.
            # Unknown totals and any other change still trigger the dry-run warning.
            actual = row["changes"]
            checks = receipt.get("checks", [])
            gone = 0
            if loop_results.CONFIRM_AFTER_COMMIT:
                gone = sum(f["check"] == "gone_after_commit" for f in receipt["failed"])
            matches = (bool(checks) and actual["modified"] == actual["deleted"] == 0
                       and self.measured["modified"] == self.measured["deleted"] == 0
                       and all(c["passed"] and c["actual"] is not None and c["actual"] >= 0 for c in checks)
                       and sum(c["actual"] for c in checks) - gone == actual["added"]
                       and sum(c["expected"] for c in checks) == self.measured["added"])
        if not self.success or not matches:
            self.host.run_differs = True
            self.host.output.diagnostic(f"{self.tool} run {self.evidence} requires attention ({DIFFERS}).")
            reason = ("The real change counts are unknown or differ from the dry run." if self.success else
                      f"The real run failed its checks ({receipt.get('error') or 'execution_failed'}).")
            self.mismatch = self.problem(dict(monitor="after", review_state="pending", grounds=DIFFERS,
                                              evidence_id=self.evidence, changes=row["changes"],
                                              dry_run_changes=self.measured), reason)
            self.apply()
        if self.elements and (receipt.get("rolled_back") is True or receipt.get("refused") is True
                              or row["changes"] == dict(added=0, modified=0, deleted=0)):
            self.unneeded(row)
            return
        self.host.after_count += 1
        self.state.after.runs += 1
        if self.state.closing:
            # Shutdown has already swept the active jobs. Record this late receipt now.
            self.expired = True
            self.finish(None, "cancelled")
            return
        self.state.after.active.add(self)
        self.activity = Activity(self.tool, self.host.h.ports.clock.monotonic(), self.options["session_id"], "review")
        self.state.in_flight[self.activity] = None
        ready = written_code.generalization.get().returned
        self.task = asyncio.create_task(self.run(ready), context=contextvars.Context())

    def expire(self):
        if not self.finished:
            # The provider may take arbitrarily long to acknowledge cancellation.
            self.expired = True
            self.finish(None, "cancelled")
            self.task.cancel()

    def problem(self, fields, reason):
        detail = dict(time=self.row["time"], task=self.brief["task"], tool=self.tool, ids=self.ids,
                      ids_source=self.ids_source, reason=reason, next=DECISION, **fields)
        if "build" in self.row:
            detail["build"] = self.row["build"]
        if "notices" in self.brief:
            detail["notices"] = self.brief["notices"]
        if doc := self.row.get("document_id"):
            detail["document_id"] = doc
        if self.elements:
            detail["next"] = f"The function {self.tool} was not saved. " + DECISION
        if self.ids_source == "result":
            detail["next"] = "Only IDs returned by the tool are available. Verify them in Revit. " + detail["next"]
        detail.setdefault("grounds", None)
        detail = self.host.redactor.clean(detail)
        self.state.after.problems.append(detail)
        ground = detail["grounds"] or detail["review_state"]
        notice = f"{self.tool} run {self.evidence or self.row['time']} ran before review ({ground}). See ran_before_review."
        self.state.add_notice(notice)
        return detail

    def finish(self, review, cause):
        self.finished = True
        if review is not None and not self.shared:
            self.state.builtin_since_review = 0
        self.approved = review is not None and review.verdict == "approve"
        if self.approved and self.elements:
            self.state.after.functions[self.elements["identity"]] = review
        if self.approved:
            status = "approved"
        elif review:
            status = "rejected"
            self.host.after_rejected += 1
            for key in self.rejection_keys:
                self.state.code_rejections[key] = self.state.code_rejections.get(key, 0) + 1
        elif cause == "cancelled":
            status = "unreviewed"
        else:
            status = "failed" if cause == "failed" else "unavailable"
        if self.state.board and not self.run_once:
            ended = {}
            if self.state.held.get(self.tool) is self:
                ended["state"] = "ready" if self.saved else "rejected" if status == "rejected" else "failed"
            self.state.board.touch(self.tool, review=status if status in ("approved", "rejected") else "unreviewed", **ended)
        self.unhold()
        reason = review.reason if review else f"The monitor did not complete this review ({cause})."
        fields = dict(monitor="after", review_state=status, monitor_reason=reason,
                      monitor_notes=review.notes if review else [], evidence_id=self.evidence)
        if cause:
            fields["monitor_cause"] = cause
        if review and review.grounds:
            fields["grounds"] = review.grounds
        fields = self.host.redactor.clean(fields)
        self.apply()
        for row in self.rows:
            row.update(fields)
            if "reason" in row:
                row["reason"] = fields["monitor_reason"]
        if self.mismatch:
            self.mismatch.update(fields)
            if "grounds" in fields:
                self.mismatch["monitor_grounds"] = fields["grounds"]
            self.mismatch["grounds"] = DIFFERS
            fields["run_problem"] = DIFFERS
        if not self.approved:
            if not self.mismatch:
                self.problem(fields, reason)
            ground = fields.get("grounds") or fields.get("monitor_cause") or status
            self.host.output.diagnostic(f"After-review of {self.tool} run {self.evidence} {status} ({ground}).")
        # Record expiry even when the provider never acknowledges cancellation.
        self.record_task = asyncio.create_task(self.record(fields), context=contextvars.Context())
        self.state.after.records.add(self.record_task)
        self.record_task.add_done_callback(self.state.after.records.discard)

    async def record(self, fields):
        # The execution row is immutable. Append the final verdict against its evidence ID.
        host = self.host
        revit = host.h.ports.revit
        record = dict(host=revit.host, scope=revit.scope, channel=revit.channel, action="after_review",
                      tool=self.tool, success=self.approved, **fields)
        try:
            async with host.h.bound():
                await asyncio.to_thread(append_batch_record, revit.ledger, record, None)
        except Exception:
            host.output.diagnostic(f"Could not record the after-review for {self.evidence}.")
        if self.finish_example:
            try:
                await self.finish_example(self.approved and not self.mismatch)
            except Exception:
                host.output.diagnostic(f"Could not update the code example for {self.evidence}.")

    async def run(self, ready):
        host = self.host
        try:
            async with host.h.bound():
                try:
                    await ready.wait()
                    if self.earlier:
                        await asyncio.wait([self.earlier.task])
                    if self.elements and (known := self.state.after.functions.get(self.elements["identity"])):
                        # An earlier run's review covered this same function. No model was asked again.
                        review, cause, self.shared = known, None, True
                    else:
                        async with host.monitor_slots.slot(save=True):
                            review, cause = await monitor.ask("review", self.brief, kind="after_review", **self.options)
                except asyncio.CancelledError:
                    review, cause = None, "cancelled"
                except Exception:
                    review, cause = None, "failed"
                if review and review.verdict == "approve" and not self.finished:
                    await self.save_function()
                if not self.finished:
                    self.finish(review, cause)
                await asyncio.shield(self.record_task)
        finally:
            self.state.after.active.discard(self)
            self.state.in_flight.pop(self.activity, None)
