"""Exercise the guarded reads and journal decisions through the fake bridge."""
import pytest

from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_run_first import BODY, CODE, walls
from tests.test_grants_and_review import accepting
from tests.test_late_forms import conversations
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, REJECT, monitored, reply
from tests.test_probe import dry_runs
from tests.test_write_code import call, compiling

pytestmark = pytest.mark.anyio
START = "C:0,0,0/3000,0,0@7"
END = "C:0,0,0/3200,0,0@7"
WALL = [41, "OST_Walls", "West wall", START]
DOOR = [42, "OST_Doors", "Front door", "P:500,0,0/0@7"]
PLACE = dict(CODE, task="Add a door", code="// LabelMarker\nreturn 42;",
             expect=[dict(category="OST_Doors", added=1)])


class Model:
    def __init__(self, revit):
        revit.document_changes = True
        self.revit, self.original = revit, revit.handler
        revit.handler = self.handle
        self.baseline = [WALL]
        self.current = {41: WALL}
        self.reads = []
        self.edit(added=[DOOR], modified=[WALL])

    def edit(self, *, added=(), modified=(), deleted=()):
        self.new, self.modified, self.deleted = added, modified, deleted

    def handle(self, request):
        r, ident = self.revit, request["id"]
        params = request.get("params", {})
        code = params.get("code", "")
        if request["method"] == "dry_run_code_in_revit" and "LabelMarker" in code:
            category = "OST_Doors" if '"OST_Doors"' in code else "OST_Walls"
            count = sum(x[1] == category for x in self.new)
            changes = dict(added=dict(count=len(self.new)), modified=dict(count=len(self.modified)),
                           deleted=dict(count=len(self.deleted)))
            return r.ok(ident, dict(success=True, rolled_back=True, changes=changes,
                                   result=dict(HarnessDocument=r.document_id, Before=[0], After=[count])))
        if request["method"] == "send_code_to_revit":
            if "harnessBaseline" in code:
                self.reads.append(("baseline", code))
                if self.baseline is None:
                    return r.error(ident, -32000, "No baseline")
                return r.code_result(ident, self.baseline)
            if "harnessPositions" in code:
                self.reads.append(("positions", code, params["parameters"][:-1]))
                ids = params["parameters"][1:-1]
                return r.code_result(ident, dict(positions=[self.current[i] for i in ids if i in self.current],
                                                 offsets=[]))
            if "GetElementCount" in code and "Enum.Parse" in code:
                return r.code_result(ident, sum(f'"{x[1]}"' in code for x in self.current.values()))
            if "LabelMarker" in code:
                self.reads.append(("write", code))
                self.current.update({x[0]: x for x in [*self.new, *self.modified]})
                for i in self.deleted:
                    self.current.pop(i, None)
                r.outside_edit(added=[x[0] for x in self.new], modified=[x[0] for x in self.modified],
                               deleted=self.deleted)
                return r.code_result(ident, dict(ElementId=42))
        return self.original(request)


@pytest.mark.parametrize("autonomy", [False, True])
async def test_use_rows_without_dry_run_rolls_back_inside_write(monitored, model, revit, monkeypatch, autonomy):
    host = monitored(review_first=True)

    async def switched(*args):
        return dict(success=True, rolled_back=True, result=dict(Changed=True, HarnessDocument="other"),
                    changes=dict(added=0, modified=0, deleted=0))

    monkeypatch.setattr(host.h.ports.revit, "dry_run_code", switched)
    original = revit.handler
    writes = []

    def handle(request):
        code = request.get("params", {}).get("code", "")
        if request["method"] == "send_code_to_revit" and "LabelMarker" in code:
            writes.append(code)
            if "HarnessRowLimit" in code and "RollBack()" in code:
                return revit.code_result(request["id"], dict(HarnessRowLimit="OST_Walls", Count=7, RolledBack=True))
        return original(request)

    revit.handler = handle
    async with connect(host, accepting([])) as client:
        if autonomy:
            await unattended(client)
            model.turns.append(reply(**APPROVE))
        result = await call(client, "code", task="Place walls", code=PLACE["code"])
        if autonomy:
            result = await call(client, "confirm", **unattended_card(result), **AUTO)
        assert result.get("code") == "use_rows" and result["tool"]["name"] == "create_wall", result
        example, = result["call"]["rows"]
        assert example["level_name"] and example["start_x"] != example["end_x"]
        assert result["status"] == 422 and len(writes) == 1 and "SubTransaction" in writes[0]


async def test_single_body_exempts_levels_in_write_guard(monitored, model, revit):
    doc = Model(revit)
    doc.edit(added=[[i, "OST_Levels", "Level", None] for i in range(50, 56)])
    async with connect(monitored(review_first=True)) as client:
        await unattended(client)
        model.turns.append(reply(**APPROVE))
        code = "// LabelMarker\nfor (int i = 1; i <= 6; i++) Level.Create(document, i * 10.0); return 6;"
        card = await call(client, "code", task="Add six levels", code=code, single_body=True)
        await call(client, "confirm", **unattended_card(card), **AUTO)
        body, = [r[1] for r in doc.reads if r[0] == "write"]
        assert '"OST_Levels"' in next(line for line in body.splitlines() if "var harnessIgnored" in line)


def test_subtransaction_counts_new_ids_before_commit(tmp_path):
    from revit_harness.loop_results import guarded_additions
    from tests.test_helpers import compile_standins
    from tests.test_element_source import PRELUDE

    body = guarded_additions("""
document.Items.RemoveAt(0);
for (int i=1; i<=count; i++) document.Items.Add(new Element(i));
for (int i=10; i<18; i++) document.Items.Add(new Element(i, BuiltInCategory.OST_Constraints));
return count;""")
    compile_standins(tmp_path, PRELUDE + """
var doc = new Document();
var denied = JsonSerializer.SerializeToElement(Execute(doc, 5));
if (denied.GetProperty("HarnessRowLimit").GetString() != "OST_Walls" || doc.Items.Count != 1)
    throw new Exception("Must count additions independently of deletions and roll back.");
var allowed = JsonSerializer.SerializeToElement(Execute(doc, 4));
if (allowed.GetProperty("Value").GetInt32() != 4 || doc.Items.Count != 12)
    throw new Exception("Must ignore dependants and commit.");
object Execute(Document document, int count) {
""" + body + """
}
enum BuiltInCategory { OST_Walls, OST_Constraints }
enum CategoryType { Model }
record ElementId(long Value);
record Category(ElementId Id) { public CategoryType CategoryType => CategoryType.Model; }
class Element {
    public ElementId Id;
    public Category Category;
    public Element(long id, BuiltInCategory c=BuiltInCategory.OST_Walls) { Id=new(id); Category=new(new((int)c)); }
}
class ElementType : Element { public ElementType() : base(-1) {} }
class Document {
    public List<Element> Items = new() { new Element(99) };
    public Element GetElement(ElementId id) => Items.Single(x => x.Id == id);
}
record ElementIsElementTypeFilter(bool Invert=false);
record LogicalOrFilter(object A, object B);
class FilteredElementCollector : IDisposable {
    Document doc;
    public FilteredElementCollector(Document d) => doc = d;
    public void WherePasses(object filter) {}
    public IEnumerator<ElementId> GetElementIdIterator() => doc.Items.Select(e=>e.Id).GetEnumerator();
    public void Dispose() {}
}
enum TransactionStatus { Started, Committed, RolledBack }
class SubTransaction : IDisposable {
    Document doc;
    List<Element> items;
    public SubTransaction(Document d) { doc = d; items = new(doc.Items); }
    public TransactionStatus Start() => TransactionStatus.Started;
    public TransactionStatus Commit() => TransactionStatus.Committed;
    public TransactionStatus RollBack() { doc.Items = items; return TransactionStatus.RolledBack; }
    public void Dispose() {}
}
""")


async def test_prior_review_is_per_identity(monitored, walls, model, conversations):
    host = monitored()
    host.grants.add("*")
    model.turns.extend([reply(**REJECT), reply(**APPROVE), reply(**APPROVE)])
    async with connect(host, accepting([])) as client:
        assert (await call(client, "code", **CODE))["monitor"] == "after"
        state = conversations[-1]
        await state.after.wait(2)
        assert state.after.problems[0]["review_state"] == "rejected"
        other = await call(client, "code", **dict(CODE, code=BODY.replace("BasisX", "BasisY")))
        assert other.get("monitor") == "after", other
        await state.after.wait(2)
        same = await call(client, "code", **dict(CODE, name="renamed"))
        assert same["monitor_reviewed"] and same["review_first_because"] == "prior_review"
        assert len(dry_runs(walls)) == 3  # Two qualifications, one size check.


def test_non_model_dry_run_breakdown_and_surplus():
    from revit_harness.after_review import measured_reason

    expected = [{"category": "OST_Floors", "expected": 1}]
    dry = dict(result=dict(Before=[0], After=[1], HarnessDocument="doc", NonModel=["OST_TextNotes"]),
               changes=dict(added=dict(count=3, by_category={"OST_Floors": 1, "OST_TextNotes": 2}),
                            modified=4, deleted=0))
    assert measured_reason(dry, expected, "doc") is None
    dry["changes"]["added"]["by_category"] = {"OST_Floors": 2, "OST_SketchLines": 1}
    assert measured_reason(dry, expected, "doc") == "unexpected_additions"
    dry["changes"]["added"]["by_category"] = {"OST_Floors": 1, "OST_Walls": 1, "OST_SketchLines": 1}
    assert measured_reason(dry, expected, "doc") == "unexpected_additions"


def test_position_callbacks_execute_against_standins(tmp_path):
    from revit_harness.placement_offsets import BASELINE, READ
    from revit_harness.read_client import callback
    from tests.test_helpers import compile_standins

    code = """
using System;
using System.Collections.Generic;
using System.Linq;
enum CategoryType { Model, Annotation }
namespace Autodesk.Revit.Exceptions { class InvalidOperationException : Exception {} }
enum BuiltInCategory { OST_Walls, OST_StructuralColumns, OST_Columns, OST_Rooms }
enum BuiltInParameter { WALL_BASE_OFFSET, FAMILY_BASE_LEVEL_OFFSET_PARAM, WALL_HEIGHT_TYPE,
                        FAMILY_TOP_LEVEL_PARAM, WALL_TOP_OFFSET, FAMILY_TOP_LEVEL_OFFSET_PARAM }
record ElementId(long Value);
record XYZ(double X, double Y, double Z);
record LocationPoint(XYZ Point, double Angle) {
    public double Rotation => double.IsNaN(Angle) ? throw new Autodesk.Revit.Exceptions.InvalidOperationException() : Angle;
}
record LocationCurve(Curve Curve);
class Curve {
    public bool IsBound => true;
    public XYZ GetEndPoint(int i) => new XYZ(i * 10.0, -0.00001, 1.0);
}
class Parameter {
    public bool HasValue => false;
    public double AsDouble() => 0;
    public ElementId AsElementId() => new ElementId(-1);
}
class Category {
    public CategoryType CategoryType = CategoryType.Model;
    public ElementId Id = new ElementId(0);
}
class Element {
    public ElementId Id, LevelId = new ElementId(7);
    public bool ViewSpecific;
    public string Name = "Test";
    public Category Category = new Category();
    public object Location;
    public Parameter get_Parameter(BuiltInParameter p) => null;
}
class ElementType : Element {}
class Document : List<Element> {
    public Element GetElement(ElementId id) => this.Single(e => e.Id == id);
}
class FilteredElementCollector : List<Element> {
    public FilteredElementCollector(Document d) : base(d) {}
    public FilteredElementCollector WhereElementIsNotElementType() => this;
    public FilteredElementCollector WhereElementIsViewIndependent() => this;
}
class Test {
    static object Baseline(Document document, object[] parameters) {
        // BASELINE
    }
    static object Follow(Document document, object[] parameters) {
        // FOLLOW
    }
    static void Main() {
        var point = new LocationPoint(new XYZ(-1, 1.5, 0), -0.00000001);
        var doc = new Document {
            new Element { Id = new ElementId(1), Location = new LocationCurve(new Curve()) },
            new Element { Id = new ElementId(2), Location = point },
            new Element { Id = new ElementId(3) },
            new ElementType { Id = new ElementId(4), Location = point },
            new Element { Id = new ElementId(5), Location = point, ViewSpecific = true },
            new Element { Id = new ElementId(6), Location = point, Category = new Category {
                CategoryType = CategoryType.Annotation } },
            new Element { Id = new ElementId(7), Location = new LocationPoint(point.Point, double.NaN),
                Category = new Category { Id = new ElementId(3) } },
            new Element { Id = new ElementId(8), Category = null },
            new Element { Id = new ElementId(9), Category = new Category { Id = new ElementId(999) } }
        };
        var guard = doc.GetHashCode().ToString();
        dynamic baseline = Baseline(doc, new object[] { guard });
        List<object[]> rows = baseline.Value;
        if (rows.Count != 3 || (string)rows[0][3] != "C:0,0,305/3048,0,305@7"
                || (string)rows[1][3] != "P:-305,457,0/0@7") throw new Exception((string)rows[1][3]);
        doc[1].LevelId = new ElementId(8);
        doc[1].Location = new LocationPoint(point.Point, Math.PI);
        dynamic follow = Follow(doc, new object[] { 1, 2, 3, 4, 7, 8, 9, guard });
        rows = follow.Value.positions;
        if (rows.Count != 6 || (string)rows[0][3] != "P:-305,457,0/3.141593@8" || rows[1][3] != null
                || (string)rows[3][1] != "OST_Rooms" || (string)rows[4][1] != "(none)" || (string)rows[5][1] != "(other)"
                || (string)rows[2][1] != "(types)" || (string)rows[3][3] != "P:-305,457,0/?@7"
                || follow.Value.offsets.Count != 1) throw new Exception();
        dynamic wrong = Follow(doc, new object[] { 1, 999, "other" });
        if (!wrong.Changed) throw new Exception();
    }
}
"""
    compile_standins(tmp_path, code.replace("// BASELINE", callback(BASELINE, expected="d", guard_parameter=True))
                     .replace("// FOLLOW", callback(READ, expected="d", guard_parameter=True)))


async def test_table_limits_and_set_in_guidance(server):
    async with connect(server()) as client:
        instructions = (await client.initialize()).instructions
        tools = {t.name: t for t in (await client.list_tools()).tools}
        rules = (await call(client, "tools", kind="guides", names=["planning", "code"]))["tools"]
        guide = {t["name"]: t for t in rules}
        # Task book 29: the built-in route comes first, then the row function.
        text = ("Five or more of one kind go as one table: a built-in creating tool takes rows (1 to 500) or rows_from "
                "(up to 5,000) with per-row set: {parameter: value} in one harness_call, no review. Only if none "
                "creates the kind, use harness_code for a row function. Code creating them in its own loop is refused.")
        assert text in instructions and len(instructions) < 2500
        rule = text.replace(" Only if none creates the kind, use harness_code for a row function.", "")
        assert rule in guide["planning"]["rules"] and "set:" in guide["code"]["example"]
        for where in (instructions, tools["harness_code"].description):
            assert "rows (1 to 500) or rows_from (up to 5,000)" in where
        assert "single_body" in tools["harness_code"].input_schema["properties"]


async def test_unique_ids_and_notice_limit(server, revit):
    doc = Model(revit)
    doc.baseline = [[i, *WALL[1:]] for i in range(1, 45)]
    doc.edit(added=[DOOR], modified=[[i, *WALL[1:3], END] for i in range(1, 23)] + [DOOR, WALL],
             deleted=[*range(23, 45), 42])
    async with connect(server(), accepting([])) as client:
        done = await call(client, "code", **{k: v for k, v in PLACE.items() if k != "expect"})
        assert done.get("classes") == dict(added=1, touched=0, moved=22, removed=21), done
        assert len(done["moved"]) == len(done["removed"]) == 20
        assert done["removed"][0] == dict(id=23, name=WALL[2], category=WALL[1])
