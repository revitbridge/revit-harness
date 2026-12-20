"""Fixed, anonymous observations of unattended creating calls. Never replay caller data."""
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
import asyncio
import hashlib
import json
import os
import re
from statistics import median
import time

from revit_bridge.jsonfile import LockedJsonFile

from revit_harness import built, builtin_rows, new_tools, repeat_builds, row_sources
from revit_harness.cards import line_json
from revit_harness.element_rows import CREATING_BUILTINS

VERSION = 1
LIMIT = 5000
AGE = 30 * 86400 * 10**9
OWN = "own function"
TOOLS = CREATING_BUILTINS | set(builtin_rows.HARNESS)
FORMS = {"typed", "table crossed", "generated", "single", "batch", *row_sources.SOURCES}


def enabled():
    return os.getenv("REVIT_HARNESS_EXPERIENCE", "").lower() != "off"


def path():
    return new_tools.default_path().with_name("experience.jsonl")


def form(args):
    source = args.get("rows_from")
    if isinstance(source, dict):
        name = source.get("source")
        if name == "table" and source.get("cross"):
            return "table crossed"
        return name if isinstance(name, str) and name in row_sources.SOURCES else "generated"
    return "typed" if "rows" in args else "batch" if "calls" in args else "single"


def shape(row):
    return tuple(row[k] for k in ("kind", "tool", "digest", "form"))


def score(rows):
    groups = defaultdict(list)
    refusals = defaultdict(Counter)
    for row in rows:
        key = shape(row)
        groups[key].append(row)
        for form_name, errors in row.get("refused_forms", {row["form"]: row["refusals"]}).items():
            refusals[(*key[:3], form_name)].update(errors)
    results, best = [], {}
    for key in sorted(groups.keys() | refusals.keys()):
        kind, tool, digest, style = key
        group = groups[key]
        avoid = sorted(code for code, n in refusals[key].items() if n >= 2)
        if not group and not avoid:
            continue
        credits = sum(r["credit"] for r in group)
        chars = median((r["request"] + r["reply"]) / r["rows"] for r in group) if group else None
        ms = median(r["ms"] for r in group) if group else None
        result = dict(kind=kind, tool=tool, digest=digest, form=style, calls=len(group), connections=credits,
                      rows=sum(r["rows"] for r in group), passed=sum(r["passed"] for r in group),
                      chars_per_row=chars, ms=ms, avoid=avoid, winner=False)
        results.append(result)
        if credits >= 2 and not avoid:
            previous = best.get(kind)
            if not previous or (chars, ms) < (previous["chars_per_row"], previous["ms"]):
                best[kind] = result
    for row in best.values():
        row["winner"] = True
    return results


def valid_errors(errors):
    return isinstance(errors, dict) and all(re.fullmatch("[a-z_0-9]+", code) and type(n) is int and n > 0
                                            for code, n in errors.items())


def read():
    if not enabled():
        return []
    now = time.time_ns()
    valid = []
    try:
        with path().open("rb") as stream:
            lines = deque(stream, maxlen=LIMIT)
    except FileNotFoundError:
        return []
    for line in lines:
        try:
            r = json.loads(line)
            if (r["version"] == VERSION and type(r["time"]) is int and 0 <= now - r["time"] <= AGE
                    and r["form"] in FORMS and r["tool"] in TOOLS | {OWN}
                    and re.fullmatch(r"OST_[A-Za-z0-9_]+|\(types\)|other|mixed", r["kind"])
                    and re.fullmatch(r"(builtin|user|harness|body):[0-9a-f]{64}", r["digest"])
                    and type(r["checks"]) is bool and type(r["credit"]) is bool and valid_errors(r["refusals"])
                    and isinstance(r["refused_forms"], dict)
                    and all(f in FORMS and valid_errors(errors) for f, errors in r["refused_forms"].items())
                    and all(type(r[k]) is int and 0 <= r[k] < 2**63 for k in (
                        "request", "reply", "ms", "rows", "passed", "repairs", "repairs_open", "retries", "repeats"))
                    and r["rows"] > 0):
                valid.append(r)
        except (ValueError, TypeError, KeyError, RecursionError):
            continue
    return valid


def table(revit):
    try:
        rows = read()
        digests = {name: repeat_builds.tool_digest(revit, name) for name in {r["tool"] for r in rows} - {OWN}}
        own = set()
        if any(r["tool"] == OWN for r in rows):
            own = {repeat_builds.tool_digest(revit, t.name) for t in revit.store.list_tools()
                   if t.name not in TOOLS}
        return score(r for r in rows if (r["digest"] in own or r["digest"].startswith("body:")
                     if r["tool"] == OWN else digests.get(r["tool"]) == r["digest"]))
    except (OSError, ValueError, RuntimeError):
        return []


def winners(revit):
    return {r["kind"]: r for r in table(revit) if r["winner"]}


def display(revit):
    yield "kind tool form calls connections passed/rows median_chars/row median_ms winner avoid"
    for row in table(revit):
        costs = f"{row['chars_per_row']:.1f} {row['ms']:.1f}" if row["calls"] else "- -"
        yield (f"{row['kind']} {row['tool']} {row['form']} {row['calls']} {row['connections']} "
               f"{row['passed']}/{row['rows']} {costs} "
               f"{'yes' if row['winner'] else '-'} {','.join(row['avoid']) or '-'}")


def update(new=None, final=None):
    """Serialize writers. Settle each retained observation by its insertion time, without a connection ID."""
    if not enabled():
        return
    file = path()
    with LockedJsonFile(file).locked(required=True):
        rows = read()
        if new:
            new["time"] = max(time.time_ns(), rows[-1]["time"] + 1 if rows else 0)
            rows.append(new)
        if final:
            groups = defaultdict(list)
            for row in rows:
                if row["time"] in final:
                    remaining, wire = final[row["time"]]
                    row["repairs_open"] = remaining
                    if wire is not None:
                        row["reply"] = wire
                    groups[shape(row)].append(row)
            for group in groups.values():
                if all(r["passed"] == r["rows"] and not r["repairs_open"] and r["checks"] for r in group):
                    group[-1]["credit"] = True
        new_tools.publish_bytes(file, b"".join((json.dumps(r, separators=(",", ":")) + "\n").encode("ascii")
                                               for r in rows[-LIMIT:]))
        return new and new["time"]


@dataclass
class Sample:
    tool: str
    kind: str
    rows: int
    passed: int
    checks: bool
    digest: str | None = None
    unpublished: str | None = None


def one_off(spec, receipt, success):
    """A run without rows has one attempt. Only measured or checked additions identify creation."""
    checks = receipt.get("checks") or []
    kinds = {r["category"] for r in checks if (r.get("expected") or 0) > 0}
    kinds.update(k for k, n in (receipt.get("counts_measured") or {}).items() if n > 0)
    if not kinds:
        return
    passed = success and (all(r.get("passed") for r in checks) if checks else
                          all(receipt.get(k) for k in ("nothing_moved", "nothing_removed")))
    digest = hashlib.sha256(spec.action.code.encode("utf-8", "surrogatepass")).hexdigest()
    return Sample(OWN, next(iter(kinds)) if len(kinds) == 1 else "mixed", 1, int(passed), passed,
                  digest="body:" + digest)


def sample(item, category, elements):
    """Only host observations. Never keep names from user packs or copy categories supplied by a caller."""
    name = item["name"]
    if elements and elements["name"] == name:
        name = elements["physical"]
    if not item.get("table") and name not in TOOLS and not category:
        return
    known = (elements or {}).get("files", {}).get(name)
    digest = ":".join(known) if known else None
    kind = category or next(iter(item["categories"].values()), "other")
    checks = all(item[k] is True for k in built.CHECKS) if item.get("table") else item["count_ok"] is True
    unpublished = "body:" + elements["identity"] if elements and elements.get("publish") else None
    return Sample(name, kind, item["rows"], item["ok"], checks, digest, unpublished)


@dataclass
class Connection:
    pending: dict = field(default_factory=dict)
    refused: dict = field(default_factory=lambda: defaultdict(dict))
    repeats: Counter = field(default_factory=Counter)
    observations: deque = field(default_factory=lambda: deque(maxlen=LIMIT))
    winners: dict = field(default_factory=dict)
    collected: dict = field(default_factory=dict)

    async def finish(self, revit, catalogue, repairs, call, args, result, elapsed):
        if not enabled():
            return
        style, size = form(args), len(line_json(args))
        sid = result.get("session_id")
        if result.get("card") and sid and not call.samples and not args.get("session_id"):
            self.pending[sid] = (style, size)
            if len(self.pending) > 64:
                self.pending.pop(next(iter(self.pending)))
        if not call.samples:
            tool = args.get("tool")
            if (result.get("state") == "error" and isinstance(tool, str) and tool in catalogue
                    and re.fullmatch("[a-z_0-9]+", result.get("code") or "")):
                kind = catalogue[tool][0]
                self.refused[kind].setdefault(style, Counter())[result["code"]] += 1
                self.repeats[kind] += int(result.get("repeat", 0) > 1)
            return
        if args.get("session_id") in self.pending:
            style, initial = self.pending.pop(args["session_id"])
            size += initial
        first = call.samples[0]
        kind = first.kind if all(s.kind == first.kind for s in call.samples) else "mixed"
        if kind != "mixed" and kind not in {cat for cat, _ in catalogue.values() if cat.startswith("OST_") or cat == "(types)"}:
            kind = "other"
        tool = first.tool if first.tool in TOOLS else OWN
        digest = first.digest or await asyncio.to_thread(repeat_builds.tool_digest, revit, first.tool) or first.unpublished
        if not digest:
            return
        opened = {r["id"] for r in repairs.history if r["call"] == call.progress.id}
        refused = self.refused.pop(kind, {})
        row = dict(version=VERSION, kind=kind, tool=tool, digest=digest, form=style, request=size,
                   reply=len(line_json(result)), ms=max(0, round(elapsed * 1000)), retries=result.get("retried", 0),
                   refusals=sum(refused.values(), Counter()), refused_forms=refused,
                   repeats=self.repeats.pop(kind, 0) + int(result.get("repeat", 0) > 1),
                   rows=sum(s.rows for s in call.samples), passed=sum(s.passed for s in call.samples),
                   checks=all(s.checks for s in call.samples), repairs=len(opened), repairs_open=len(opened), credit=False)
        stamp = await asyncio.to_thread(update, row)
        self.observations.append((stamp, opened, call.progress.id))

    async def close(self, repairs):
        if self.observations and enabled():
            final = {stamp: (len(opened.intersection(repairs.open)), self.collected.get(key))
                     for stamp, opened, key in self.observations}
            await asyncio.to_thread(update, final=final)
