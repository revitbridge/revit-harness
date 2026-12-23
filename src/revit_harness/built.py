"""Connection-local closing checks. Keep IDs private and independent of report history cuts."""
import asyncio
import re
from collections import defaultdict

from revit_bridge.capabilities.template import CODE
from revit_bridge.validators.base import extract_ids

from revit_harness import code_literals
from revit_harness.read_client import StampedClient


CHECKS = ("rows_ok", "count_ok", "nothing_removed", "nothing_moved", "verified")
MAX_IDS = 5000
PRESENT = """var harnessBuilt = new List<long>();
var deadline = DateTime.UtcNow.AddMilliseconds(180);
for (int i = 0; i < parameters.Length - 1; ++i) {
    if (DateTime.UtcNow >= deadline) return null;
    var id = new ElementId(Convert.ToInt64(parameters[i]));
    if (document.GetElement(id) != null) harnessBuilt.Add(id.Value);
}
return harnessBuilt;"""


async def present_ids(client, document, ids):
    if not ids:
        return set()
    if not client or not document or len(ids) > MAX_IDS:
        return None
    try:
        reader = StampedClient(client, expected=document)
        async with asyncio.timeout(1):
            reply = await reader.send_code(PRESENT, parameters=sorted(ids), guard_parameter=True)
        if (reply.success and not reader.changed and isinstance(reply.result, list)
                and len(reply.result) <= len(ids) and all(type(i) is int and i in ids for i in reply.result)):
            return set(reply.result)
    except Exception:
        pass  # Unknown is distinct from a successful empty result.
    return None


def table(outcome, checks=()):
    """Keep only private IDs, counts, checks and zero-based failure indices. ``checks``: the names of the row
    checks that ran on every successful row (element_rows.fixed_checks)."""
    item = {key: outcome.get(key) for key in ("name", "rows", "ok", *CHECKS)}
    return dict(item, categories=outcome.pop("categories"), failed=[r["index"] for r in outcome["failed"]], table=True, checks=list(checks),
                kind=outcome.get("category"))


def entry(name, category, receipt, success):
    """One ordinary pack invocation, including an individual batch entry."""
    value = receipt.get("result")
    ids = []
    if success and category:
        ids = [value] if type(value) is int and value > 0 else extract_ids(value)
    classes = receipt.get("classes", {})
    return dict(name=name, rows=1, ok=int(success), failed=[] if success else [0], checks=[], kind=category,
                categories=dict.fromkeys(ids, category), rows_ok=success,
                count_ok=bool(ids) if category else None, verified=success,
                nothing_moved=classes.get("moved") == 0 if classes else None,
                nothing_removed=classes.get("removed") == 0 if classes else None)


class Built:
    def __init__(self):
        self.tools = {}

    def add(self, item):
        name = item["name"]
        row = self.tools.setdefault(name, dict(name=name, rows=0, ok=0, failed=[], categories={},
                                              **dict.fromkeys(CHECKS, True)))
        # Name a check only when every write that succeeded under this name ran it, so none hides a gap.
        ran = item.get("checks", ())
        if not row["ok"]:
            row["checks"] = list(ran)
        elif item["ok"]:
            row["checks"] = [name for name in row["checks"] if name in ran]
        if item["ok"]:
            # The kind as the write named it, for elements the journal did not confirm.
            row.setdefault("kinds", set()).update(item.get("kinds") or {item.get("kind")} - {None, ""})
        row["failed"].extend(row["rows"] + i for i in item["failed"])
        row["rows"] += item["rows"]
        row["ok"] += item["ok"]
        row["categories"].update(item["categories"])
        if item.get("table") and set(ran) - {"created"} and item["rows_ok"] is not None:
            # Task book 32 N4: categories a checked table created, apart from single calls.
            row.setdefault("table_categories", set()).update(item["categories"].values())
        for check in CHECKS:
            if item[check] is False or row[check] is True:
                row[check] = item[check]

    def extend(self, later):
        for item in later.tools.values():
            self.add(item)

    def categories(self):
        return {category for item in self.tools.values() for category in item["categories"].values()}

    def table_categories(self):
        return set().union(*(item.get("table_categories", ()) for item in self.tools.values()))

    def reads_unchecked(self, code):
        """Whether read-only probe code names a category or an element of a tool that ran no check beyond IsCreated.
        The closing rule sends the caller to read exactly those."""
        rows = [item for item in self.tools.values() if not set(item["checks"]) - {"created"}]
        ids = {str(key) for item in rows for key in item["categories"]}
        kinds = set().union(*(item.get("kinds", set()) | set(item["categories"].values()) for item in rows))
        order = list(code_words(code) or ())
        words = set(order)
        named = {word for word in words if word.startswith("OST_")} | {CLASSES[word] for word in words & CLASSES.keys()}
        # A class this table does not map (Duct, Pipe, Opening, FamilyInstance, a base class) may hold what an
        # unchecked tool built, so the read runs.
        other = any(a == "typeof" and b == "(" and c not in CLASSES for a, b, c in zip(order, order[1:], order[2:]))
        return bool(named & kinds or rows and (other or "FamilyInstance" in words)
                    or {word.rstrip("lL") for word in words} & ids)

    async def report(self, client=None, document=None):
        rows, by_category = [], defaultdict(set)
        for item in self.tools.values():
            for key, category in item["categories"].items():
                by_category[category].add(key)
            row = {k: item[k] for k in ("name", "rows", "ok")}
            if item["rows_ok"] is not None:
                row.update({k: item[k] for k in CHECKS})
            rows.append(dict(row, checks=list(item["checks"]), failed=list(item["failed"]), ids=set(item["categories"])))
        present = await present_ids(client, document, set().union(*by_category.values()))

        def count(ids):
            return None if present is None else len(ids & present)

        for row in rows:
            ids = row.pop("ids")
            row.update(created=len(ids), present=count(ids))
        totals = {k: dict(created=len(ids), present=count(ids)) for k, ids in by_category.items()}
        return dict(rows=rows, totals=totals, total=len(rows))


CLASSES = {"Wall": "OST_Walls", "Floor": "OST_Floors", "Grid": "OST_Grids", "Level": "OST_Levels",
           "Room": "OST_Rooms", "Ceiling": "OST_Ceilings", "RoofBase": "OST_Roofs",
           "WallType": "OST_Walls", "FloorType": "OST_Floors", "CeilingType": "OST_Ceilings", "RoofType": "OST_Roofs"}
TYPE_FILTERS = {"WhereElementIsNotElementType", "WhereElementIsElementType"}
METHODS = frozenset("""
FilteredElementCollector OfCategory OfClass GetElementCount ToElements ToElementIds
Count LongCount ToList ToArray Select Cast ToString StringBuilder Append AppendLine AppendFormat Join Concat Format List Add
foreach for typeof return
""".split()) | TYPE_FILTERS
MEMBERS = METHODS | {"Name", "Id", "Value", "IntegerValue", "Number", "Category", "Text", "Length"}


def literal_loop(words, start, ends):
    """A braced foreach over an inline array of literal built-in categories."""
    if (words[start+1:start+2] != ["("] or words[start+2] not in ("var", "BuiltInCategory")
            or words[start+4:start+9] != ["in", "new", "[", "]", "{"]):
        return
    i = start + 9
    selectors = set()
    while words[i:i+2] == ["BuiltInCategory", "."] and words[i+2].startswith("OST_"):
        selectors.add(i+2)
        i += 3
        if words[i:i+3] == ["}", ")", "{"] and i+2 in ends:
            return words[start+3], ends[i+2], selectors
        if words[i] != ",":
            return
        i += 1


def code_words(code):
    """Executable tokens, including interpolation expressions. Literals become #. None if unreadable."""
    try:
        lexer = code_literals.ExpressionLexer(code)
        list(lexer.tokens())
        words = []
        for text in [code, *(expr for _, expr in lexer.expressions)]:
            for t in code_literals.tokens(text):
                if t.context == CODE:
                    words.append(text[t.start:t.end])
                elif "comment" not in t.context:
                    words.append("#")
            words.append(";")
    except (ValueError, RecursionError):
        return None
    return words


# The widened closing rule: collectors, parameter reads, geometry reads and string building only.
# A name that may create, write a parameter, delete, transact, touch files or call by name means a write.
WRITES = frozenset("""
Set Delete Create Regenerate Commit RollBack Start Assimilate Duplicate Move Rotate Mirror Copy Pin Unpin Flip
Import Link Export Save SaveAs Close Open Insert ReInsert Erase Clear ClearValue Invoke InvokeMember Activator
dynamic PostCommand Transaction SubTransaction TransactionGroup ElementTransformUtils JoinGeometryUtils
SolidSolidCutUtils InstanceVoidCutUtils WallUtils PartUtils AdaptiveComponentInstanceUtils FamilyCreate FamilyManager
File Directory Process Exit FailFast Registry WebClient HttpClient Socket Thread Task Timer Dispatcher flipFacing
flipHand Paste Purge Rename Hide Unhide Isolate Override Apply Lock Unlock Load Reload Unload Swap Upgrade Attach
Detach Activate Bind Register Subscribe await delegate unsafe fixed stackalloc goto
""".split())
WRITE_PREFIX = re.compile(
    r"(New|Set|Delete|Create|Add|Remove|Move|Copy|Rotate|Mirror|Flip|Join|Unjoin|Split|Load|Reload|Unload|Import|"
    r"Export|Save|Duplicate|Change|Hide|Unhide|Isolate|Override|Apply|Enable|Disable|Reset|Lock|Unlock|Pin|Unpin|"
    r"Attach|Detach|Activate|Purge|Upgrade|Regenerate|Commit|Insert|Erase|Clear|Swap|Close|Open|Post|Modify|Update|"
    r"Write|Assign|Bind|Register|Unregister|Subscribe|Send|Make|Replace)[A-Z0-9_]")
# Collection and string names that the prefixes above would catch.
READ_NAMES = frozenset("AddRange AddFirst AddLast SetEquals RemoveAll RemoveAt RemoveRange RemoveWhere NewLine".split())
# Static factories of these classes build geometry in memory only.
GEOMETRY = frozenset("""Line Arc Ellipse NurbSpline HermiteSpline CurveLoop Plane Transform Frame XYZ UV Outline
BoundingBoxXYZ GeometryCreationUtilities CylindricalHelix""".split())
ASSIGNMENTS = frozenset("= += -= *= /= %= ??= |= &= ^= >>= <<=".split())


def reads_only(code):
    """Conservative recognizer for read-only probe code. Anything else runs as usual."""
    words = code_words(code)
    if words is None:
        return False
    for i, word in enumerate(words):
        before = words[i-1] if i else ""
        if word in READ_NAMES:
            continue
        if word in WRITES or WRITE_PREFIX.match(word):
            if word.startswith("Create") and before == "." and i >= 2 and words[i-2] in GEOMETRY:
                continue
            return False
        if word in ASSIGNMENTS and i >= 2 and words[i-2] in (".", "?."):
            return False  # A member write. Locals and indexers of local collections are fine.
        if word in ("++", "--") and (i >= 2 and words[i-2] in (".", "?.") or words[i+2:i+3] in ([".",], ["?."])):
            return False
    return True


def read_categories(code):
    """Task book 32 N4: the categories a probe reads, when every collector selects a literal built-in category
    or a class in CLASSES and nothing reads by id. Empty when unsure; only a hint depends on it."""
    words = code_words(code)
    if words is None or "FilteredElementCollector" not in words:
        return set()
    found = {word for word in words if word.startswith("OST_")}
    for i, word in enumerate(words):
        if word == "GetElement":
            # Only the level or the type of an element the probe collected: GetElement(w.LevelId).
            owner = words[i+1:i+2] == ["("] and words[i+2:i+3] and words[i+2].isidentifier()
            if not (owner and (words[i+3:i+6] == [".", "LevelId", ")"]
                               or words[i+3:i+8] == [".", "GetTypeId", "(", ")", ")"])):
                return set()
        if word == "typeof":
            name = words[i+2] if words[i+1:i+2] == ["("] and i + 2 < len(words) else None
            if name not in CLASSES:
                return set()
            found.add(CLASSES[name])
        if word == "FilteredElementCollector" and words[i-1:i] == ["new"]:
            depth, j, chosen = 0, i + 1, False
            while j < len(words) and not (depth == 0 and words[j] in (";", ")", ",", "}", "{")):
                depth += {"(": 1, ")": -1}.get(words[j], 0)
                if depth == 0 and words[j:j+2] in ([".", "OfCategory"], [".", "OfClass"]):
                    chosen = True
                j += 1
                if depth < 0:
                    break
            if not chosen:
                return set()
    return found


def categories(code):
    """Conservative recognizer, not an authorization check. Unrecognized probes take the normal path."""
    words = code_words(code)
    if words is None:
        return set()
    found = set()
    if "return" not in words or "FilteredElementCollector" not in words:
        return found
    ends, _ = code_literals.groups(words)
    loops = {}
    category_tokens = set()
    for i, word in enumerate(words):
        before = words[i-1]
        if word == "foreach" and (loop := literal_loop(words, i, ends)):
            name, end, positions = loop
            loops[name] = end
            category_tokens.update(positions)
            found.update(words[k] for k in positions)
        if word == "new" and words[i+1] not in ("FilteredElementCollector", "System", "StringBuilder", "List", "{", "["):
            return set()
        if word == "FilteredElementCollector":
            # Every collector must select a literal category or an unambiguous class, on this document.
            j = i+4
            if before != "new" or words[i+1:j] != ["(", "document", ")"]:
                return set()
            if words[j:j+1] == ["."] and words[j+1] in TYPE_FILTERS and words[j+2:j+4] == ["(", ")"]:
                j += 4
            if (words[j:j+5] == [".", "OfCategory", "(", "BuiltInCategory", "."]
                    and words[j+6:j+7] == [")"] and words[j+5].startswith("OST_")):
                found.add(words[j+5])
                category_tokens.add(j+5)
            elif (words[j:j+3] == [".", "OfCategory", "("] and words[j+4:j+5] == [")"]
                  and j < loops.get(words[j+3], 0)):
                continue
            elif (words[j:j+5] == [".", "OfClass", "(", "typeof", "("]
                  and words[j+6:j+8] == [")", ")"] and words[j+5] in CLASSES):
                found.add(CLASSES[words[j+5]])
            else:
                return set()
        elif word == "document" and words[max(0, i-2):i] != ["FilteredElementCollector", "("]:
            return set()
        elif word.startswith("OST_"):
            if i not in category_tokens:
                return set()
        elif word == "[" and before != "new":
            return set()
        elif before in (".", "?.") and word not in MEMBERS:
            return set()
        elif word.isidentifier() and word not in METHODS and code_literals.call_open(words, i) is not None:
            return set()
        elif word in ("=", "+=", "++", "--") and (not before.isidentifier() or words[i-2] in (".", "?.")):
            return set()
        elif word in ("-", "*", "/", "%", "-=", "*=", "/=", "%=", "??=", "|=", "&=", "^=", ">>=", "<<=",
                      "->", "::", "\\", "delegate", "await", "throw"):
            return set()
    return found
