"""Count expectations on an approved code or user tool call, including its single ledger record."""
from collections import Counter

from revit_bridge.execution import document_info
from revit_bridge.snapshot.query import CATEGORY_RE
from revit_bridge.validators import Check, ValidationReport, ValidatorError, get_validator

from revit_harness.cards import Added, Deleted
from revit_harness.call_timing import ExecutionTiming
from revit_harness.document_changes import document_changes, document_state
from revit_harness.read_client import ClientAdapter, StampedClient


def expected_counts(spec):
    return [{"category": item.category, "expected": item.added if isinstance(item, Added)
             else -item.deleted if isinstance(item, Deleted) else 0} for item in spec.expect or ()]


async def failure_fingerprint(client, document_id):
    """Collect only document metadata and levels on a legacy bridge, after the failed check."""
    try:
        info = await document_info(StampedClient(client, expected=document_id), [])
        return info.get("fingerprint")
    except Exception:
        return None  # Missing evidence makes the reminder stale. Keep the execution verdict.


def failure_stale(record, spec, history):
    """Use the card's observation and bounded journal only. Never re-execute to verify a warning."""
    if record["document_id"] != spec.snapshot_document_id:
        return True
    revision = record.get("revision")
    if not revision:
        return not record.get("fingerprint") or record["fingerprint"] != spec.snapshot_fingerprint
    state = spec.snapshot_document_state
    return (not state or state.watch_id != revision["watch_id"] or state.document_id != record["document_id"]
            or not history.verifies_write(state, revision["since"], revision["change_seq"]))


async def _added_categories(client, writes, before, after):
    """Resolve only this write's journal ids. A deleted id cannot be looked up after the write."""
    if not after or not after.same_document(before) or after.change_seq <= before.change_seq:
        return {}
    report = await document_changes(client, before.change_seq, after, writes)
    if (not report or not report.same_project(after) or not report.complete
            or any(change.truncated for change in report.changes)):
        return {}
    ids = set()
    for change in report.changes:
        if not ids.issuperset(change.deleted):
            # A pre-existing element disappeared. Additions alone cannot prove a net delta.
            return {}
        ids.difference_update(change.deleted)
        ids.update(change.added)
    if not ids or len(ids) > 2000 or any(not 0 < i < 2**63 for i in ids):
        return {}
    reader = StampedClient(client, expected=after.document_id)
    counts = Counter()
    ids = sorted(ids)
    for start in range(0, len(ids), 100):
        batch = ids[start:start + 100]
        code = "var addedIds = new long[] { " + ", ".join(map(str, batch)) + """ };
return addedIds.Select(id => document.GetElement(new ElementId(id)))
    .Where(e => e != null && !(e is ElementType) && e.Category != null)
    .Select(e => ((BuiltInCategory)e.Category.Id.Value).ToString()).ToList();"""
        answer = await reader.send_code(code)
        rows = answer.result
        if not answer.success or not isinstance(rows, list) or len(rows) > len(batch):
            return {}
        counts.update(c for c in rows if isinstance(c, str) and CATEGORY_RE.fullmatch(c))
    return counts if after.same_project(await document_state(client, writes)) else {}


async def changed_instead(client, writes, before, after, checks):
    try:
        changes = await _added_categories(client, writes, before, after)
    except Exception:
        # Diagnostics must never hide an executed write or change its verdict.
        changes = {}
    for row in checks:
        if row["actual"] is not None:
            changes[row["category"]] = row["actual"]
    ordered = sorted(changes.items(), key=lambda pair: (-abs(pair[1]), pair[0]))
    return [f"{name} {delta:+d}" for name, delta in ordered if delta][:5]


def change_counts(raw):
    result = {}
    for key in ("added", "modified", "deleted"):
        part = raw.get(key) if isinstance(raw, dict) else None
        count = part.get("count") if isinstance(part, dict) else part
        result[key] = count if type(count) is int and count >= 0 else None
    return result


class CountedCode(ClientAdapter):
    """Wrap only the approved dispatch. Probes use the same verified client as the body."""

    def __init__(self, client, spec):
        super().__init__(client)
        self.spec = spec
        self.configs = expected_counts(spec)
        self.report = None
        self.error = None
        self.pack_dispatch = False

    def pack_consumed(self):
        # run_pack sends its one rendered body immediately after consuming the token.
        self.pack_dispatch = True

    async def send_code(self, code, *args, **kwargs):
        # The bridge also uses send_code for the ledger's document probes before consuming the token.
        if not self.pack_dispatch and ("confirm" not in kwargs or code != self.spec.execution_projection().get("code")):
            return await self.client.send_code(code, *args, **kwargs)
        self.pack_dispatch = False
        validator = get_validator("count_delta")
        # The gate was consumed before these samples. Only the body is a sent write.
        gate = ExecutionTiming.current.get()
        if gate:
            gate.dispatching = False
        try:
            before = [await validator.before(self.client, self.spec, cfg) for cfg in self.configs]
        except Exception as exc:
            self.error = "validator_before_failed"
            raise ValidatorError("Could not read the starting category counts. No code ran.") from exc
        if gate:
            gate.dispatching = True
        reply = await self.client.send_code(code, *args, **kwargs)
        if not reply.success:
            return reply
        checks, rows = [], []
        for cfg, baseline in zip(self.configs, before):
            try:
                report = await validator.after(self.client, self.spec, cfg, baseline, reply.result)
                actual = report.after["delta"]
                check, = report.checks
            except Exception:
                # The write happened. Never retry it or turn a missing sample into a zero.
                actual = None
                check = Check(name="count_delta", passed=False,
                              detail=f"{cfg['category']}: could not read the final count, expected {cfg['expected']}")
            checks.append(check)
            rows.append({**cfg, "actual": actual, "passed": check.passed})
        self.report = ValidationReport(validator="count_delta", passed=all(c.passed for c in checks),
                                       checks=checks, before={"counts": before}, after={"checks": rows})
        if not self.report.passed:
            self.error = ("expect_mismatch" if any(not row["passed"] and row["actual"] is not None for row in rows)
                          else "expect_unverified")
        return reply

    def verdict(self, success, validation=None):
        if self.report is not None:
            report = self.report
            if validation is not None:
                # Preserve the installed validator's samples and verdict alongside the caller's counts.
                original = ValidationReport.model_validate(validation)
                report = ValidationReport(validator=original.validator + "+count_delta",
                                          passed=original.passed and report.passed,
                                          checks=[*original.checks, *report.checks],
                                          before={"pack": original.before, **report.before},
                                          after={"pack": original.after, **report.after})
            if not success:
                return {"validation": report}  # Never override an executor failure.
            return {"success": report.passed, "error": self.error, "validation": report}
        if self.error or success:
            # A port that bypasses the approved dispatch cannot attest to the count changes.
            return {"success": False, "error": self.error or "expect_unverified"}
        return {}


class CountedLedger:
    """The bridge writes its execution record before returning the ExecutionResult."""

    def __init__(self, ledger, client):
        self.ledger = ledger
        self.client = client

    def append(self, record):
        verdict = self.client.verdict(record["success"], record.get("validation"))
        if report := verdict.get("validation"):
            verdict["validation"] = report.model_dump()
        return self.ledger.append({**record, **verdict})
