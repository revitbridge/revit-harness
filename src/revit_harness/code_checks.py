"""Count expectations on an approved execute_code call, including its single ledger record."""
from revit_bridge.validators import Check, ValidationReport, ValidatorError, get_validator

from revit_harness.cards import Added, Deleted
from revit_harness.read_client import ClientAdapter


def expected_counts(spec):
    return [{"category": item.category, "expected": item.added if isinstance(item, Added)
             else -item.deleted if isinstance(item, Deleted) else 0} for item in spec.expect]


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

    async def send_code(self, code, *args, **kwargs):
        # The bridge also uses send_code for the ledger's document probes before consuming the token.
        if code != self.spec.action.code or "confirm" not in kwargs:
            return await self.client.send_code(code, *args, **kwargs)
        validator = get_validator("count_delta")
        try:
            before = [await validator.before(self.client, self.spec, cfg) for cfg in self.configs]
        except Exception as exc:
            self.error = "validator_before_failed"
            raise ValidatorError("Could not read the starting category counts. No code ran.") from exc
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

    def verdict(self, success):
        if self.report is not None:
            if not success:
                return {"validation": self.report}  # Never override an executor failure.
            return {"success": self.report.passed, "error": self.error, "validation": self.report}
        if self.error or success:
            # A port that bypasses the approved dispatch cannot attest to the count changes.
            return {"success": False, "error": self.error or "expect_unverified"}
        return {}


class CountedLedger:
    """The bridge writes its execute_code record before returning the ExecutionResult."""

    def __init__(self, ledger, client):
        self.ledger = ledger
        self.client = client

    def append(self, record):
        verdict = self.client.verdict(record["success"])
        if report := verdict.get("validation"):
            verdict["validation"] = report.model_dump()
        return self.ledger.append({**record, **verdict})
