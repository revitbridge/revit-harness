"""Exercise the guarded reads and journal decisions through the fake bridge."""
import pytest

from tests.test_after_review import BODY, CALL, CODE, NAME, walls
from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_chat_approval import asked
from tests.test_grants_and_review import accepting
from tests.test_late_forms import conversations
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, REJECT, brief, monitored, reply
from tests.test_probe import dry_runs
from tests.test_write_code import call, compiling, publication

pytestmark = pytest.mark.anyio
START = "C:0,0,0/3000,0,0@7"
END = "C:0,0,0/3200,0,0@7"
WALL = [41, "OST_Walls", "West wall", START]
DOOR = [42, "OST_Doors", "Front door", "P:500,0,0/0@7"]
PLACE = dict(CODE, task="Add a door", code="// LabelMarker\nreturn 42;",
             expect=[dict(category="OST_Doors", added=1)])
EDIT = dict(CODE, task="Move the west wall end", code="// LabelMarker\nreturn 41;",
            expect=[dict(category="OST_Walls", unchanged=True)])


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


async def test_door_touch_and_moved_wall(monitored, model, revit, conversations):
    doc = Model(revit)
    model.turns.extend([reply(**APPROVE), reply(**APPROVE)])
    async with connect(monitored()) as client:
        await unattended(client)
        ids = unattended_card(await call(client, "code", **PLACE))
        first = await call(client, "confirm", **ids, **AUTO)
        assert first.get("monitor") == "after", first
        await conversations[-1].after.wait(2)
        status = await call(client, "status")
        assert status["marks_baseline"] and not status["marks_full"]
        for row in (first, status["unattended_report"]["runs"][-1]):
            assert row["classes"] == dict(added=1, touched=1, moved=0, removed=0)
            assert row["moved"] == row["removed"] == []
        assert "notices" not in brief(model.requests[0])
        doc.edit(modified=[[*WALL[:3], END]])
        second = await call(client, "code", **EDIT)
        assert second.get("monitor") == "after", second
        await conversations[-1].after.wait(2)
        status = await call(client, "status", report="full")
        notice = {"id": 41, "category": "OST_Walls", "name": WALL[2], "from": START, "to": END}
        for row in (second, status["unattended_report"]["runs"][-1]):
            assert row["classes"] == dict(added=0, touched=0, moved=1, removed=0)
            assert row["moved"] == [notice]
        request = next(r for r in model.requests if brief(r).get("task") == EDIT["task"])
        data = brief(request)
        assert next(k for k in data if k != "operation") == "notices"
        assert data["notices"]["moved"] == [notice] and "touched" not in data
        assert "task names" in request["messages"][0]["content"]
        assert len(dry_runs(revit)) == 2 and status["run_first"]["enabled"]
        assert [r[0] for r in doc.reads] == ["baseline", "write", "positions", "write", "positions"]
        base, follow = doc.reads[0][1], doc.reads[2][1]
        assert all(t in base for t in ("WhereElementIsNotElementType", "ViewSpecific", "LocationPoint",
                                     "LocationCurve", "GetEndPoint", "Rotation", "LevelId", "304.8", "50000"))
        assert follow == doc.reads[-1][1] and "FAMILY_TOP_LEVEL_OFFSET_PARAM" in follow
        assert doc.reads[2][2] == [1, 42, 41] and doc.reads[-1][2] == [0, 41]


@pytest.mark.parametrize("baseline,full", [(None, False), ({"full": True}, True)])
async def test_missing_baseline_learns_marks_and_resets_on_reconnect(server, revit, baseline, full):
    doc = Model(revit)
    doc.baseline = baseline
    async with connect(server(), accepting([])) as client:
        first = await call(client, "code", **PLACE)
        assert first.get("classes") == dict(added=1, touched=1, moved=0, removed=0), first
        status = await call(client, "status")
        assert status["marks_baseline"] is False and status["marks_full"] is full
        doc.edit(modified=[[*WALL[:3], END], [*DOOR[:3], "P:500,0,0/1@7"]])
        second = await call(client, "code", **EDIT)
        assert second["classes"]["moved"] == 2
        assert len([r for r in doc.reads if r[0] == "baseline"]) == 1
        revit.restart_bridge()
        doc.baseline = list(doc.current.values())
        assert (await call(client, "code", **EDIT))["classes"]["touched"] == 2
        assert (await call(client, "status"))["marks_baseline"] is True
        assert len([r for r in doc.reads if r[0] == "baseline"]) == 2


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


@pytest.mark.parametrize("before", [False, True])
@pytest.mark.usefixtures("saving_cards")
async def test_notices_prevent_template_reuse(monitored, model, revit, conversations, before):
    doc = Model(revit)
    doc.edit(modified=[[*WALL[:3], END]])
    host = monitored(review_first=before)
    host.grants.add("*")
    model.turns.extend([reply(**APPROVE)] * 3)
    async with connect(host, accepting([])) as client:
        first = await call(client, "code", **dict(EDIT, task=CODE["task"], code="// LabelMarker\nreturn document.Title;"))
        assert "execution" in first, first
        await publication(client, first)
        state = conversations[-1]
        await state.after.wait(2)
        assert first.get("classes", {}).get("moved") == 1 and NAME not in state.templates
        doc.edit(deleted=[41])
        args = dict(CALL, expect=[dict(category="OST_Doors", unchanged=True)])
        removed = await call(client, "call", **args)
        assert removed["monitor_reviewed"] and removed["classes"]["removed"] == 1
        assert NAME not in state.templates
        doc.edit()
        again = await call(client, "call", **args)
        assert again.get("monitor") != "template_approved"


async def test_floor_dependants_run_first(monitored, model, walls, monkeypatch, conversations):
    host = monitored()
    host.grants.add("*")
    port = host.h.ports.revit
    real_dry = port.dry_run_code
    original = walls.handler

    async def dry(*args):
        data = await real_dry(*args)
        data["changes"]["added"] = dict(count=13, by_category={
            "OST_Floors": 1, "OST_SketchLines": 8, "OST_Dimensions": 2, "OST_Constraints": 1,
            "OST_PreviewComponents": 1})
        return data

    def handle(request):
        code = request.get("params", {}).get("code", "")
        if request["method"] == "send_code_to_revit":
            if '"OST_Floors"' in code and "GetElementCount" in code:
                return walls.code_result(request["id"], int(bool(walls.events)))
            if "Floor.Create(" in code:
                walls.outside_edit(added=range(1, 13))
        return original(request)

    walls.handler = handle
    monkeypatch.setattr(port, "dry_run_code", dry)
    model.turns.append(reply(**APPROVE))
    async with connect(host, accepting([])) as client:
        floor = dict(CODE, code=BODY.replace("Wall.Create(", "Floor.Create("),
                     expect=[dict(category="OST_Floors", added=1)])
        done = await call(client, "code", **floor)
        assert done.get("monitor") == "after" and done["classes"]["added"] == 13, done
        await conversations[-1].after.wait(2)
        assert (await call(client, "status"))["run_first"]["enabled"]


@pytest.mark.parametrize("grant", [False, True])
async def test_no_expect_runs_first_and_measures(monitored, model, revit, grant):
    doc = Model(revit)
    host = monitored()
    if grant:
        host.grants.add("*")
    model.turns.append(reply(**APPROVE))
    async with connect(host, accepting([]) if grant else None) as client:
        if not grant:
            await unattended(client)
        done = await call(client, "code", **{k: v for k, v in PLACE.items() if k != "expect"})
        if not grant:
            done = await call(client, "confirm", **unattended_card(done), **AUTO)
        assert done.get("monitor") == "after" and done["state"] == "done", done
        assert "no check was defined" not in done["text"]
        assert done["nothing_removed"] and done["nothing_moved"]
        assert len(dry_runs(revit)) == 1 and doc.reads[0][0] == "baseline"
        for row in (done, (await call(client, "status"))["unattended_report"]["runs"][-1]):
            assert row["expect_missing"] is True
            assert row["counts_measured"] == {"OST_Doors": 1, "OST_Walls": 0}


@pytest.mark.parametrize("remove", [True, False])
async def test_no_expect_changes_need_check(monitored, model, revit, remove):
    doc = Model(revit)
    doc.edit(**(dict(deleted=[41]) if remove else dict(modified=[[*WALL[:3], END]])))
    host = monitored()
    host.grants.add("*")
    model.turns.append(reply(**APPROVE))
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", task="Update the wall", code=EDIT["code"])
        assert done["state"] == "check" and "no check was defined" not in done["text"], done
        assert done["nothing_moved"] is remove and done["nothing_removed"] is not remove
        assert done["counts_measured"] == {"OST_Walls": -int(remove)}
        if remove:
            assert done["review_first_because"] == "deleted" and done["monitor_reviewed"]
        else:
            assert done["monitor"] == "after"


def measured_categories(monkeypatch, host, categories):
    port = host.h.ports.revit
    original = port.dry_run_code

    async def dry(*args):
        reply = await original(*args)
        reply["changes"]["added"] = dict(count=sum(categories.values()), by_category=categories)
        reply["result"]["NonModel"] = ["OST_TextNotes", "OST_Levels"]
        return reply

    monkeypatch.setattr(port, "dry_run_code", dry)


@pytest.mark.parametrize("review_first,expect", [(True, True), (False, True), (False, False)])
async def test_use_rows_before_review(monitored, model, revit, monkeypatch, review_first, expect):
    doc = Model(revit)
    host = monitored(review_first=review_first)
    host.grants.add("*")
    measured_categories(monkeypatch, host, {"OST_SketchLines": 20, "OST_Levels": 7, "OST_Rooms": 5})
    async with connect(host, accepting([])) as client:
        for n in (1, 2):
            result = await call(client, "code", task="Place rooms", code=PLACE["code"], single_body=True,
                                context="Only a loop works.", **({"expect": PLACE["expect"]} if expect else {}))
            assert result.get("code") == "use_rows" and result["status"] == 422, result
            assert result["text"] == "This code creates 5 OST_Rooms. Send them as one element table."
            assert result["tool"]["name"] == "create_room" and result["call"]["tool"] == "create_room"
            fields = result["tool"]["fields"]
            assert dict(name="level_name", type="string", required=True) in fields
            assert dict(name="set", type="object", required=False) in fields
            assert set(result["call"]["rows"][0]) >= {"level_name", "x", "y"}
            assert "ONE element" in result["or_write"] and "5,000" in result["next"]
            assert len(dry_runs(revit)) == n and not doc.reads and not model.requests


@pytest.mark.parametrize("category", ["OST_Levels", "OST_Grids", "OST_Views", "OST_Materials", "(types)"])
async def test_single_body_only_fixed_categories(server, revit, monkeypatch, category):
    doc = Model(revit)
    host = server()
    counts = {"OST_TextNotes": 12, "OST_Constraints": 8, "OST_Dimensions": 15, "OST_Walls": 4, category: 6}
    measured_categories(monkeypatch, host, counts)
    async with connect(host, accepting([])) as client:
        args = dict(task="Create elements", code=PLACE["code"])
        refused = await call(client, "code", **args)
        assert refused.get("code") == "use_rows" and category in refused["text"] and not doc.reads, refused
        allowed = await call(client, "code", single_body=True, **args)
        assert "execution" in allowed, allowed


async def test_use_rows_suggests_saved_category(server, revit, monkeypatch):
    from tests.test_element_rows import LEVEL, Rows
    doc = Rows(revit)
    doc.category = "OST_Furniture"
    host = server()
    measured_categories(monkeypatch, host, {doc.category: 10})
    async with connect(host, accepting([])) as client:
        made = await call(client, "code", **LEVEL)
        assert made["tool"] == LEVEL["name"]
        denied = await call(client, "code", task="Place items", code=PLACE["code"])
        assert denied.get("code") == "use_rows" and denied["tool"]["name"] == made["tool"], denied
        assert "height" in denied["call"]["rows"][0]


@pytest.mark.parametrize("measurement", ["unavailable", "switched"])
async def test_use_rows_without_dry_run_rolls_back_inside_write(server, revit, monkeypatch, measurement):
    host = server()
    async def switched(*args):
        return dict(success=True, rolled_back=True, result=dict(Changed=True, HarnessDocument="other"),
                    changes=dict(added=0, modified=0, deleted=0))

    monkeypatch.setattr(host.h.ports.revit, "dry_run_code", None if measurement == "unavailable" else switched)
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
        result = await call(client, "code", task="Place walls", code=PLACE["code"])
        assert result.get("code") == "use_rows" and result["tool"]["name"] == "create_wall", result
        example, = result["call"]["rows"]
        assert example["level_name"] and example["start_x"] != example["end_x"]
        assert result["status"] == 422 and len(writes) == 1 and "SubTransaction" in writes[0]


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


async def test_no_expect_without_journal_cannot_pass(server, revit):
    async with connect(server(), accepting([])) as client:
        result = await call(client, "code", task="Place walls", code=PLACE["code"])
        assert result["state"] == "check" and result["counts_measured"] is None
        assert not result["nothing_moved"] and not result["nothing_removed"]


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


@pytest.mark.parametrize("considered", [None, ["short"], ["a: x"], [""]])
async def test_optional_code_fields_and_twelve_expectations(server, considered):
    async with connect(server()) as client:
        args = dict(code=PLACE["code"], task="放置门")
        if considered is not None:
            args["considered"] = considered
        for n in (8, 12, 13):
            categories = ("Walls", "Doors", "Windows", "Floors", "Rooms", "Furniture", "Columns", "Ceilings",
                          "Roofs", "Levels", "Grids", "GenericModel", "Stairs")
            args["expect"] = [dict(category=f"OST_{cat}", unchanged=True) for cat in categories[:n]]
            card = await call(client, "code", **args)
            if n == 13:
                assert card["code"] == "invalid_arguments"
                continue
            assert card.get("code") == "ask_in_chat", card
            assert card["card"]["spec"]["save"]["description"] == args["task"]
            assert card["considered"] == (considered or [])
            assert len(card["card"]["spec"]["expect"]) == n
        probe = await call(client, "code", task="Read title", code="return document.Title;", probe=True)
        assert probe["probe"] and probe["description"] == "Read title"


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


async def test_mark_capacity_keeps_tracking_known_ids(server, revit, monkeypatch):
    from revit_harness import placement_offsets

    assert placement_offsets.MARK_LIMIT == 50000
    monkeypatch.setattr(placement_offsets, "MARK_LIMIT", 1)
    doc = Model(revit)
    async with connect(server(), accepting([])) as client:
        await call(client, "code", **PLACE)
        status = await call(client, "status")
        assert status["marks_baseline"] and status["marks_full"]
        doc.edit(modified=[[*WALL[:3], END], [*DOOR[:3], "P:500,0,0/1@7"]])
        done = await call(client, "code", **EDIT)
        assert done["classes"] == dict(added=0, touched=1, moved=1, removed=0)
        assert done["moved"][0]["id"] == 41


async def test_removal_after_measurement_is_reported(monitored, revit, model, conversations):
    doc = Model(revit)
    doc.edit(deleted=[41])
    host = monitored()
    host.grants.add("*")
    model.turns.append(reply(**APPROVE))
    original = revit.handler

    def change_after_dry(request):
        response = original(request)
        if request["method"] == "dry_run_code_in_revit":
            response["result"]["changes"]["deleted"]["count"] = 0
        return response

    revit.handler = change_after_dry
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **dict(EDIT, expect=[dict(category="OST_Doors", unchanged=True)]))
        assert done.get("monitor") == "after", done
        await conversations[-1].after.wait(2)
        assert brief(model.requests[0])["notices"]["removed"] == done["removed"]
        assert done["removed"] == [dict(id=41, name="West wall", category="OST_Walls")]
        assert (await call(client, "status"))["run_first"]["disabled_because"] == "run_differs_from_dry_run"


async def test_saved_code_fields_and_legacy_limits(monitored, server):
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        for extra in (dict(prepare=True), dict(replaces=NAME)):
            args = {**CODE, **extra}
            del args["description"], args["considered"]
            error = await call(client, "code", **args)
            assert error["code"] == "invalid_arguments" and "missing field: description" in error["text"]
            assert "description, considered" not in error["text"]
            del args["expect"]
            assert (await call(client, "code", **args, description=CODE["description"]))["code"] == "expect_required"
    async with connect(server(no_chat_approval=True), accepting([])) as client:
        for key in ("description", "considered"):
            missing = {k: v for k, v in CODE.items() if k != key}
            assert (await call(client, "code", **missing))["code"] == "invalid_arguments"
        assert (await call(client, "code", **dict(CODE, expect=CODE["expect"] * 6)))["code"] == "invalid_arguments"
        assert (await call(client, "code", **dict(CODE, considered=["x"])))["code"] == "invalid_args"


def test_chat_advice_matches_optional_fields():
    from revit_harness.mcp_server import INSTRUCTIONS
    assert "considered is optional" in INSTRUCTIONS


async def test_intervening_edit_is_not_the_writes_move(server, revit):
    doc = Model(revit)
    async with connect(server(), accepting([])) as client:
        await call(client, "code", **PLACE)
        doc.current[41] = [*WALL[:3], END]
        revit.outside_edit(modified=[41])
        doc.edit(modified=[doc.current[41]])
        result = await call(client, "code", **EDIT)
        assert result["classes"]["touched"] == 1 and not result["moved"]
        doc.edit(modified=[WALL])
        again = await call(client, "code", **EDIT)
        assert again["moved"][0]["from"] == END


async def test_unchanged_without_journal_event_matches_zero_dry_run(monitored, model, revit, conversations):
    doc = Model(revit)
    doc.edit()
    revit.outside_edit = lambda **kw: None
    host = monitored()
    host.grants.add("*")
    model.turns.append(reply(**APPROVE))
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **EDIT)
        assert done["monitor"] == "after" and not any(done["classes"].values())
        await conversations[-1].after.wait(2)
        assert (await call(client, "status"))["run_first"]["enabled"]


async def test_follow_up_is_guarded_and_compiled_once_across_documents(server, revit):
    doc = Model(revit)
    async with connect(server(), accepting([])) as client:
        await call(client, "code", **PLACE)
        revit.document_id = "5678"
        doc.edit(modified=[WALL])
        await call(client, "code", **EDIT)
        for name in ("harnessBaseline", "harnessPositions"):
            reads = [r["params"] for r in revit.requests if name in r.get("params", {}).get("code", "")]
            assert len(reads) == 2
            assert reads[0]["code"] == reads[1]["code"] and "harnessDoc !=" in reads[1]["code"]
            assert "5678" in reads[1]["parameters"]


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


async def test_personal_write_and_twelve_checks_survive_confirmation(server, revit):
    doc = Model(revit)
    doc.edit(modified=[[*WALL[:3], END]])
    categories = ("Walls", "Doors", "Windows", "Floors", "Rooms", "Furniture", "Columns", "Ceilings",
                  "Roofs", "Levels", "Grids", "GenericModel")
    expected = [dict(category=f"OST_{cat}", unchanged=True) for cat in categories]
    async with connect(server()) as client:
        ids = asked(await call(client, "code", code=EDIT["code"], task=EDIT["task"], expect=expected))
        done = await call(client, "confirm", **ids, designer_reply="Yes", designer_decision="once")
        assert done["execution"]["success"] and len(done["execution"]["checks"]) == 12
        status = await call(client, "status")
        row = status["chat_approved"][-1]
        assert row["classes"] == done["classes"] and row["classes"]["moved"] == 1
        assert row["moved"] == done["moved"] and not row["removed"]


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


@pytest.mark.parametrize("deleted,internal", [([339844], True), ([41], False), ([60], False)])
async def test_unknown_uncategorised_deletion_is_internal(monitored, model, revit, deleted, internal):
    """Task book 30 L3: Revit replaces internal elements when a family symbol is duplicated."""
    doc = Model(revit)
    host = monitored()
    host.grants.add("*")
    model.turns.extend([reply(**APPROVE)] * 3)
    async with connect(host, accepting([])) as client:
        if deleted == [60]:  # created by this connection, without a position mark
            doc.edit(added=[[60, "(types)", "OST_Doors", None]])
            first = await call(client, "code", task="Add a door type", code=EDIT["code"])
            assert first["classes"]["added"] == 1, first
        doc.edit(deleted=deleted)
        done = await call(client, "code", task="Duplicate the door types", code=EDIT["code"])
        if internal:
            assert done["classes"] == dict(added=0, touched=0, moved=0, removed=0, internal=1), done
            assert done["nothing_removed"] and done["removed"] == [] and done["state"] == "done"
            assert done["notices"][0] == "Revit replaced 1 internal element; no model element was removed."
            assert done["counts_measured"] == {}
        else:
            assert done["classes"]["removed"] == 1 and "internal" not in done["classes"], done
            assert not done["nothing_removed"] and done["removed"][0]["id"] == deleted[0]
