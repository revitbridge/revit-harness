"""What this connection wrote, one record per row, with the element ids and a status.

A record is added in the step that receives the write result, from the ids that result already carries. Three
bounded views read it: counts per category, counts per level and type, and the rows of one level.
A later row of the same built-in creating tool with the same resolved values is found by its digest and is not
written again while the document change journal shows no change to its elements, or to an element that the row names
by id, except by this session's own creating writes (change_evidence).
Memory only, for one connection; nothing is kept across sessions."""
import asyncio
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
import hashlib
import json

from pydantic import BaseModel, ConfigDict, Field
from revit_bridge.validators.base import extract_ids

from revit_harness import ablation, element_source as cs
from revit_harness.board import identity
from revit_harness.call_timing import activity
from revit_harness.cards import line_json
from revit_harness.change_evidence import Evidence
from revit_harness.typed_sources import ENDS, LEVELS, POINT

DOCUMENTS = 8
RECORDS = 100_000
CATEGORIES = 20
LIMIT = 3000  # one lookup reply on the wire, the same as the progress board
ERROR_CHARS = 120
OVERVIEW = 600  # level 1 inside the progress board's budget
REFERENCES = ("wall_id", "reference_id")  # the fields of the creating built-ins that name an element
IDS_SHOWN = 10  # of one row in level 3
IDS_NAMED = 3  # of one row in a write reply
SHOWN = 5  # row indexes and ids of one notice
NOTE = "Written earlier in this session."
AGAIN = "{rows} written again: {ids}, same values, {why} and still in the model. Delete one if two were not meant."
LEFT = "This session wrote {n} earlier, left as they are. run_again: true builds a second copy."
WOULD = AGAIN.replace("written again", "would be written again")
ALONE = "Send elements without since, wait_s or plan."
SHAPE = ('elements: {"category": "OST_Walls"} for counts per level and type; add "level" for ids and statuses, and '
         '"type" or "at" ({"x": 0, "y": 0} in mm, or {"name": "A"}) to narrow it; "offset" continues at next_offset. {"category": "OST_Walls", "ids_of": 123} lists all ids of the row with that id.')


class Lookup(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    category: str = Field(min_length=1)
    level: str | None = None
    type: str | None = None
    at: dict[str, float | int | str] | None = Field(None, min_length=1)
    offset: int = Field(0, ge=0)
    ids_of: int | None = None

    @property
    def wide(self):
        """Level 2: the category alone."""
        return self.level is None and self.type is None and self.at is None and self.ids_of is None


@dataclass(eq=False)
class Record:
    tool: str
    digest: str
    category: str
    level: str
    type: str
    identity: tuple | None
    ids: tuple
    status: str  # as the write reported it: written, existing or failed
    call: str | None = None
    error: str | None = None
    since: tuple | None = None  # the journal position right before the write
    named: tuple = ()  # ids of other elements that the row refers to

    def place(self):
        if not self.identity:
            return None
        return dict(name=self.identity[1]) if self.identity[0] == "name" else dict(self.identity[1])

    def at(self, wanted):
        """A name, or coordinates within 1 mm. x and y also find either end of a two-ended row."""
        place = self.place() or {}
        ends = [place, *({"x": place[f"{end}_x"], "y": place[f"{end}_y"]} for end in ("start", "end")
                         if f"{end}_x" in place)]
        return any(all(k in item and same(item[k], v) for k, v in wanted.items()) for item in ends)

    def public(self, status, *, kind):
        """at_mm: x and y, or the start and then the end of a two-ended row. A name instead for a named kind."""
        place = self.place() or {}
        spot = [int(v) if v == int(v) else round(v, 1) for k in (*ENDS, *POINT, "elevation") if (v := place.get(k)) is not None]
        row = dict(id=self.ids[0] if self.ids else None, status=status, name=place.get("name"),
                   type=self.type or None if kind else None, at_mm=spot or None, call=self.call, error=self.error)
        if len(self.ids) > 1:
            row["ids"] = list(self.ids[:IDS_SHOWN])
            if len(self.ids) > IDS_SHOWN:
                row["ids_total"] = len(self.ids)
        return {k: v for k, v in row.items() if v is not None}


def same(a, b):
    if isinstance(a, str) or isinstance(b, str):
        return a == b
    return abs(a - b) <= 1


def value(item):
    """Numbers compare by value, and an empty optional text is the same as none."""
    if isinstance(item, bool):
        return item
    if isinstance(item, (int, float)):
        return round(float(item), 6) + 0.0
    if isinstance(item, dict):
        return {k: value(v) for k, v in item.items()}
    if isinstance(item, list):
        return [value(v) for v in item]
    return None if item == "" else item


def digest(parameters, row):
    """The resolved values as the tool receives them: a default counts as given. set is part of them.
    An omitted offset_along_wall stays omitted, because the point then decides it."""
    filled = {p["name"]: p["default"] for p in parameters if "default" in p and p["name"] != "offset_along_wall"}
    filled.update((k, v) for k, v in row.items() if k != "set" or v)
    text = json.dumps(value(filled), sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def named(row):
    """The ids of other elements that a row refers to: the wall of a door, the element a wall is made from."""
    return tuple(v for k in REFERENCES if type(v := row.get(k)) is int and v > 0)


def installed(plan):
    """A mixed batch lowers plan["builtin"] for all its tools, so read the origin of this one."""
    return plan["files"].get(plan["physical"], [None])[0] in ("builtin", "harness")


def tool_key(plan):
    """Another body under the same name is another tool."""
    return plan["name"] if installed(plan) else f"{plan['name']}:{plan.get('own_identity', plan['identity'])}"


def call_id():
    call = activity.get()
    return getattr(call.progress, "id", None) if call else None


def level_of(row):
    return next((v for k, v in row.items() if isinstance(v, str)
                 and k.replace("_", "").lower().removesuffix("name") in LEVELS), "")


def type_of(row):
    return next((v for k, v in row.items() if isinstance(v, str)
                 and k.lower().removesuffix("_name") in ("type", "wall_type", "pipe_type", "duct_type")), "")


@dataclass
class Document:
    records: OrderedDict = field(default_factory=OrderedDict)  # record -> None, oldest first
    equal: dict = field(default_factory=dict)  # (tool, digest) -> its written records, oldest first
    failed: dict = field(default_factory=dict)  # (tool, identity) -> the open failed records
    counts: tuple = None, None  # (what they were counted from, category -> Counter of statuses)

    def drop(self, record):
        if record in self.records:
            del self.records[record]
            for index, key in ((self.equal, (record.tool, record.digest)), (self.failed, repair_key(record))):
                if record in index.get(key, ()):
                    index[key].remove(record)
                    if not index[key]:
                        del index[key]

    def add(self, record):
        index, key = ((self.failed, repair_key(record)) if record.status == "failed"
                      else (self.equal, (record.tool, record.digest)))
        index.setdefault(key, []).append(record)
        self.records[record] = None
        while len(self.records) > RECORDS:
            self.drop(next(iter(self.records)))


def repair_key(record):
    return record.tool, record.identity or record.digest


class Table:
    """All documents this connection wrote to, by document_key(): another Revit session gives another watch_id,
    so its document cannot meet the records of an earlier one with the same document id."""
    def __init__(self):
        self.documents = OrderedDict()
        self.evidence = Evidence(DOCUMENTS)
        self.added = 0

    def document(self, ident):
        found = self.documents.setdefault(ident, Document())
        self.documents.move_to_end(ident)
        while len(self.documents) > DOCUMENTS:
            self.documents.popitem(last=False)
        return found

    def add(self, document, tool, parameters, rows, call=None, since=None):
        """rows: row, status, category, ids and error of each outcome. Equal rows are records of their own. A written
        row without a confirmed id is not kept."""
        known = self.document(document)
        self.added += 1
        # A row that is written now or fails again closes one earlier failure, not one of its own table.
        earlier = {}
        for item in rows:
            if item["status"] == "written" and not item["ids"]:
                continue
            row, category = item["row"], item.get("category") or tool.partition(":")[0]
            record = Record(tool, digest(parameters, row), category, level_of(row), type_of(row), identity(category, row),
                            tuple(item["ids"]), item["status"], call, item.get("error"), since, named(row))
            key = repair_key(record)
            if key not in earlier:
                earlier[key] = [r for r in known.failed.get(key, ()) if call is None or r.call != call]
            if earlier[key]:
                known.drop(earlier[key].pop(0))
            if record.status != "existing" or (tool, record.digest) not in known.equal:
                known.add(record)

    async def proof(self, client, writes, document):
        """The chain through the document's present number, or None. One read per call, a retry included. After it
        only what the write path itself has read counts."""
        call = activity.get()
        if call and call.journal_read:
            return self.evidence.observed(writes, document) if call.journal_read == "done" else None
        chain = await self.evidence.current(client, writes, document)
        if call:
            call.journal_read = "done" if chain else "failed"
        return chain

    async def existing(self, client, writes, document, tables):
        """For each (tool, parameters, rows): position -> ids of the rows this session wrote, with no change since
        except by its own creating writes. Nothing for a row without proof. No read when no row matches."""
        known = self.documents.get(document)
        if not known:
            return [{} for _ in tables]
        matches = await asyncio.to_thread(lambda: [
            {i: equal for i, row in enumerate(rows) if (equal := known.equal.get((tool, digest(parameters, row))))}
            for tool, parameters, rows in tables])
        if not any(matches):
            return matches
        chain = await self.proof(client, writes, document)
        if chain is None:
            return [{} for _ in tables]
        result, left = [], {}
        for found in matches:
            ids = {}
            for position, equal in found.items():
                # Two equal rows need two elements.
                if id(equal) not in left:
                    left[id(equal)] = iter([r for r in equal if self.unchanged(chain, r) == "written"])
                if record := next(left[id(equal)], None):
                    ids[position] = record.ids
            result.append(ids)
        return result

    @staticmethod
    def unchanged(chain, record):
        """written only when neither the elements nor the one that the row names changed. removed is about the
        elements alone."""
        status = record.ids and chain.status(record.ids, record.since)
        if status == "written" and record.named:
            named = chain.status(record.named, record.since)
            return "changed" if named == "removed" else named
        return status

    def again(self, history, document, tool, parameters, rows, form=AGAIN):
        """What to say of rows (position -> row) that are written although this session wrote equal ones that were
        changed since and that are still in the model, or None. From memory. Creating built-ins only."""
        from revit_harness.element_rows import CREATING_BUILTINS
        known, chain = self.documents.get(document), self.evidence.known(document, history)
        if not known or not chain or tool not in CREATING_BUILTINS or ablation.on("no-row-checks"):
            return None
        found = {i: [r for r in known.equal.get((tool, digest(parameters, row)), ())
                     if self.unchanged(chain, r) == "changed"] for i, row in rows.items()}
        positions = [i for i, ids in found.items() if ids]
        records = list(dict.fromkeys(r for equal in found.values() for r in equal))
        if not records:
            return None
        own = all(chain.status(r.ids, r.since) == "changed" for r in records)
        return form.format(rows=several("Row", positions), ids=several("element", [r.ids[0] for r in records]),
                           why="changed since" if own else "changed since or placed by an element that did")

    def reader(self, history, document):
        """The status of a record from what was already read, and the chain that gave it."""
        chain = self.evidence.known(document, history)

        def status(record):
            return (chain and record.status == "written" and chain.status(record.ids, record.since)) or record.status
        return status, chain

    def level_has(self, history, document, tool, level):
        """This session wrote elements with this tool on this level, as far as it knows they are still there."""
        known = self.documents.get(document)
        status, _ = self.reader(history, document)
        return bool(known) and any(r.level == level and r.tool.partition(":")[0] == tool
                                   and status(r) in ("written", "existing") for r in known.records)

    def overview(self, history, document):
        """Level 1: counts by status per category, or None when nothing was recorded."""
        known = self.documents.get(document)
        if not known or not known.records:
            return None
        status, chain = self.reader(history, document)
        basis = self.added, chain and (chain.start, chain.seq)
        if known.counts[0] != basis:
            counts = {}
            for record in known.records:
                counts.setdefault(record.category, Counter())[status(record)] += 1
            known.counts = basis, counts
        rows = {category: dict(written=counts["written"], failed=counts["failed"],
                               **{k: counts[k] for k in ("existing", "removed", "changed") if counts[k]})
                for category, counts in known.counts[1].items()}
        shown, size = {}, 40
        for category, counts in rows.items():
            size += len(line_json({category: counts}))
            if size > OVERVIEW:
                shown["more"] = len(rows) - len(shown)
                break
            shown[category] = counts
        return dict(shown, as_of=chain.seq) if chain else shown

    def lookup(self, history, document, args):
        """Level 2 with a category alone, level 3 with more. From memory: as_of is the change number it is current to."""
        known = self.documents.get(document) or Document()
        status, chain = self.reader(history, document)
        records = [r for r in known.records if r.category == args.category]
        head = dict(category=args.category, **({"as_of": chain.seq} if chain else {}))
        if not records and known.records:
            head["categories"] = sorted({r.category for r in known.records})[:CATEGORIES]
        if args.wide:
            groups = {}
            for r in records:
                groups.setdefault((r.level, r.type), Counter())[status(r)] += 1
            rows = [dict(level=level, type=kind, **counts) for (level, kind), counts in groups.items()]
            return page(head, "groups", rows, args.offset)
        head.update({k: v for k in ("level", "type", "at") if (v := getattr(args, k)) is not None})
        if args.ids_of is not None:
            head["ids_of"] = args.ids_of
            record = next((r for r in reversed(records) if args.ids_of in r.ids), None)
            return page(head, "ids", list(record.ids) if record else [], args.offset)
        records = [r for r in records if (args.level is None or r.level == args.level)
                   and (args.type is None or r.type == args.type) and (args.at is None or r.at(args.at))]
        # A type that all rows share is named once.
        kinds = {r.type for r in records}
        if len(kinds) == 1 and (kind := next(iter(kinds))):
            head["type"] = kind
        return page(head, "rows", [dict(r.public(status(r), kind=len(kinds) > 1),
                                        **({"level": r.level} if args.level is None else {})) for r in records], args.offset)


def page(head, name, rows, offset):
    """As many rows as fit one reply. total counts them all."""
    reply = dict(head, total=len(rows), **{name: []})
    size = len(line_json(reply)) + 60  # next_offset and the reply's own fields
    for row in rows[offset:]:
        size += len(line_json(row)) + 2
        if size > LIMIT and reply[name]:
            reply["next_offset"] = offset + len(reply[name])
            break
        reply[name].append(row)
    return reply


def guarded(plan):
    """Only the harness's own creating tools: nobody knows what an equal row of another function means the second
    time. The ensure tools report an existing name themselves."""
    from revit_harness.element_rows import CREATING_BUILTINS
    return (installed(plan) and plan["name"] in CREATING_BUILTINS and not plan.get("existing") and not plan.get("run_again")
            and not ablation.skipped("no-row-checks", "written_rows"))


def created(revit, spec, pack, value):
    """The ids that a write of a guarded built-in creating tool returned, or nothing for any other write."""
    from revit_harness.element_rows import CREATING_BUILTINS
    from revit_harness.repeat_builds import creating_single
    if plan := getattr(spec, "elements", None):
        if not installed(plan) or plan["name"] not in CREATING_BUILTINS:
            return ()
        return value.get("created", ()) if isinstance(value, dict) else ()
    if pack is None or not creating_single(revit, pack.name):
        return ()
    return [value] if type(value) is int else extract_ids(value)


def skip_rows(code, positions):
    """The loop of a rendered row program without the given rows. The other rows keep their index."""
    before, head, after = code.rpartition(cs.LOOP_HEAD)
    if not head:
        raise ValueError("The row program has no loop.")
    listed = ", ".join(map(str, sorted(positions)))
    return (before + "var harnessWritten = new HashSet<int> { " + listed + " };\n" + head
            + "    if (harnessWritten.Contains(index)) continue;\n" + after)


def several(word, items):
    """Five of them, then a count."""
    more = f" and {len(items) - SHOWN} more" if len(items) > SHOWN else ""
    return f"{word}{'s' * (len(items) > 1)} {', '.join(map(str, items[:SHOWN]))}{more}"


def skipped(found):
    """The receipt items of rows that were left alone. A long array row gives one id and the number of its ids:
    harness_state lists them by ids_of."""
    return [{"index": i, "id": ids[0], "error": NOTE, "check": "exists",
             **({} if len(ids) == 1 else {"ids": list(ids)} if len(ids) <= IDS_NAMED else {"ids_total": len(ids)})}
            for i, ids in found.items()]


def left(existing):
    """What to say of rows that were not written. The harness's own named kinds were found, not written."""
    ours = sum("id" in item for item in existing)
    named = len(existing) - ours
    texts = [f"{named} already existed and were left as they are."] if named else []
    return texts + [LEFT.format(n=ours)] if ours else texts


def outcomes(rows, part, plan, skip=()):
    """Row, status, category, ids and error for each row of one write result. Rows whose outcome the result does
    not state are left out, so nothing is recorded as written that the result does not name."""
    data = part.get("result")
    failed = {item["index"]: item for item in data["failed"]}
    done = [i for i in range(len(rows)) if i not in failed]
    additions = part.get("addition_ids", {})
    category = plan["category"] or data.get("category") or part.get("first_category") or ""
    made = data["created"] or [key for key, kind in additions.items() if kind == category]
    sizes = data.get("sizes")
    if isinstance(sizes, list) and len(sizes) == len(done) and sum(sizes) == len(made):
        ids = iter(made)
        groups = [[next(ids) for _ in range(size)] for size in sizes]
    elif len(done) == 1:
        groups = [made]
    else:
        groups = [[key] for key in made] if len(made) == len(done) else [[] for _ in done]
    # Without a journal only a creating built-in's own ids count: another tool may return an element it changed.
    trusted = installed(plan) and "additions" not in part or ablation.on("no-row-checks")
    result = []
    for position, group in zip(done, groups):
        kind = next((additions[key] for key in group if str(additions.get(key)).startswith("OST_")), category)
        known = group and (trusted or all(key in additions for key in group))
        result.append(dict(row=rows[position], status="written", ids=group if known else [], category=kind))
    for position, item in failed.items():
        if position in skip:
            continue
        found = item["check"] == "exists"
        result.append(dict(row=rows[position], status="existing" if found else "failed", ids=[], category=category,
                           error=None if found else f"{item['check']}: {item['error']}"[:ERROR_CHARS]))
    return result
