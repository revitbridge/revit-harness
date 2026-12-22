"""Closing checks by document, connection and tool."""
import pytest

from tests.test_clients import GRID_CALL
from tests.fake_model import FAKE_KEY
from tests.test_document_changes import floors
from tests.test_element_rows import LEVEL, ROWS, Rows
from tests.test_grants_and_review import accepting
from tests.test_late_forms import conversations
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_probe import dry_runs
from tests.test_write_code import call, compiling
from tests.test_write_batch import card_ids, entries

pytestmark = pytest.mark.anyio
CHECKS = ("rows_ok", "count_ok", "nothing_removed", "nothing_moved", "verified")
CLOSING = ("After the last write returns, call harness_status once and write the final report from built and "
           "summary. Do not read the model again, probe to count or list what was built, or look up documentation "
           "for it.")
WALLS = "new FilteredElementCollector(document).OfCategory(BuiltInCategory.OST_Walls).WhereElementIsNotElementType()"


class Project(Rows):
    def __init__(self, revit):
        super().__init__(revit)
        self.checks = []
        self.unavailable = False
        self.fail_write = False

    def handle(self, request):
        params = request.get("params", {})
        if self.fail_write and "var rows = new List<" in params.get("code", ""):
            return self.revit.code_result(request["id"], None, success=False, error="Write failed")
        if "harnessBuilt" in params.get("code", ""):
            ids = params["parameters"][:-1]
            assert params["parameters"][-1] == self.revit.document_id
            self.checks.append(ids)
            return self.revit.code_result(request["id"], None if self.unavailable else
                                          [i for i in ids if i in self.current])
        return super().handle(request)


async def test_built_tables_batch_and_current_ids(server, revit):
    doc = Project(revit)
    host = server()
    async with connect(host, accepting([])) as client:
        doc.category = "OST_Levels"
        assert (await call(client, "code", **LEVEL))["ok"] == 1
        doc.fail[1] = "exception"
        walls = await call(client, "call", tool="create_wall", rows=ROWS[:3])
        doc.fail.clear()
        wall = dict(tool="create_wall", params=ROWS[3])
        result = await call(client, "call", calls=[GRID_CALL, wall, GRID_CALL])
        assert result.get("ok") == 3
        del doc.current[walls["ids"][0]]
        for report in ("brief", "full"):
            status = await call(client, "status", report=report)
            built = status["built"]
            rows = {r["name"]: r for r in built["rows"]}
            assert set(rows) == {"make_storey", "create_grid", "create_wall"}
            assert all(rows["make_storey"][k] and rows["create_grid"][k] for k in CHECKS)
            assert rows["create_grid"]["rows"] == rows["create_grid"]["present"] == 2
            w = rows["create_wall"]
            assert (w["rows"], w["ok"], w["failed"], w["present"]) == (4, 3, [1], 2)
            assert not w["rows_ok"] and w["count_ok"]
            assert built["totals"]["OST_Walls"] == dict(created=3, present=2)
            assert len(doc.checks[-1]) == 6
        assert len(doc.checks) == 2
        doc.unavailable = True
        assert all(r["present"] is None for r in (await call(client, "status"))["built"]["rows"])
        revit.document_id = "doc-2"
        assert (await call(client, "status"))["built"]["rows"] == []
        revit.document_id = "doc-1"
        assert len((await call(client, "status"))["built"]["rows"]) == 3
    async with connect(host) as client:
        assert (await call(client, "status"))["built"]["rows"] == []


async def test_closing_probe_shortcut_and_override(server, revit):
    doc = Project(revit)
    count = f"return {WALLS}.GetElementCount();"
    listing = (f"var sb = new System.Text.StringBuilder(); foreach (var w in {WALLS}) "
               "{ sb.AppendLine(w.Name); } return sb.ToString();")
    probe = dict(probe=True, task="Count")
    async with connect(server(), accepting([])) as client:
        assert (await call(client, "code", code=count, **probe))["rolled_back"]
        assert (await call(client, "call", tool="create_wall", rows=ROWS[:2]))["ok"] == 2
        before = len(dry_runs(revit))
        sensitive = await call(client, "code", code=count + " // " + FAKE_KEY, **probe)
        assert sensitive.get("code") == "secret_in_code"
        for body in (count, listing, "return new FilteredElementCollector(document).OfClass(typeof(Wall)).Count();"):
            result = await call(client, "code", code=body, **probe)
            assert result.get("notice") == "already_verified" and result["built"]["rows"][0]["present"] == 2, result
            assert len(dry_runs(revit)) == before
        for body in (count.replace("OST_Walls", "OST_Doors"),
                     f'foreach (var w in {WALLS}) w.LookupParameter("Mark").Set("A"); return 1;',
                     f'var w = {WALLS}.First(); w.Name = "X"; return 1;',
                     f'var w = {WALLS}.First(); return w.LookupParameter("Mark").AsString();',
                     f'return {WALLS}.Count() + new FilteredElementCollector(document).Count();'):
            assert (await call(client, "code", code=body, **probe))["rolled_back"]
        assert (await call(client, "code", code=count, verify_anyway=True, **probe))["rolled_back"]
        assert len(dry_runs(revit)) == before + 6
        assert len(doc.writes) == 1


@pytest.mark.usefixtures("individual_entries")
async def test_individual_builtin_batch_is_recorded(server, revit):
    revit.document_changes = True
    floors(revit)
    async with connect(server(), accepting([])) as client:
        card = await call(client, "call", calls=entries(2))
        result = await call(client, "confirm", **card_ids(card))
        assert result["state"] == "answered", result
        built = (await call(client, "status"))["built"]
        row, = built["rows"]
        assert row["name"] == "create_floor" and row["rows"] == row["ok"] == 2
        assert set(CHECKS) <= row.keys()
        assert built["totals"]["OST_Floors"]["created"] == 1  # both fake writes return 4242


async def test_saved_element_function_with_single_params(server, revit):
    doc = Project(revit)
    doc.category = "OST_Levels"
    handle = revit.handler

    def single(request):
        if request["method"] == "send_code_to_revit" and "// Element body" in request["params"].get("code", ""):
            doc.current[43] = [43, "OST_Levels", "Level 2", None]
            revit.outside_edit(added=[43])
            return revit.code_result(request["id"], dict(ElementId=43))
        return handle(request)

    revit.handler = single
    async with connect(server(), accepting([])) as client:
        assert (await call(client, "code", **LEVEL))["ok"] == 1
        await call(client, "call", tool=LEVEL["name"], params=dict(height=2000))
        row, = (await call(client, "status"))["built"]["rows"]
        assert row["ok"] == row["rows"] == row["present"] == 2, row
        assert row["count_ok"] and doc.checks == [[42, 43]]


async def test_built_overflow_keeps_pages(server, revit, conversations):
    from revit_harness.status_report import wire
    Project(revit)
    async with connect(server(), accepting([])) as client:
        await call(client, "call", tool="create_wall", rows=ROWS[:1])
        history, = conversations[-1].unattended.values()
        for i in range(130):
            history.built.add(dict(name=f"other_{i}", rows=1, ok=1, failed=[], categories={},
                                   **dict.fromkeys(CHECKS, True)))
        result = await call(client, "status", report="full")
        assert len(wire(result)) <= 12000 and result["built"]["total"] == 131
        page = await call(client, "status", section="built", offset=120)
        assert len(page["entries"]) == 11 and page["entries"][-1]["name"] == "create_wall"
        brief = await call(client, "status")
        assert len(wire(brief)) <= 20000 and "section built" in brief["built"]["next"]


async def test_failed_table_and_bounded_presence(server, revit, conversations):
    doc = Project(revit)
    async with connect(server(), accepting([])) as client:
        doc.fail_write = True
        failed = await call(client, "call", tool="create_wall", rows=ROWS[:2])
        assert not failed["execution"]["success"], failed
        row, = (await call(client, "status"))["built"]["rows"]
        assert row["failed"] == [0, 1] and not row["rows_ok"] and row["ok"] == 0
        history, = conversations[-1].unattended.values()
        history.built.add(dict(name="large", rows=5001, ok=5001, failed=[],
                               categories=dict.fromkeys(range(1, 5002), "OST_Walls"), **dict.fromkeys(CHECKS, True)))
        report = (await call(client, "status"))["built"]
        assert report["totals"]["OST_Walls"] == {"created": 5001, "present": None}
        assert not doc.checks


async def test_closing_guidance_and_chat_only_fields(server):
    for opt_out in (True, False):
        async with connect(server(no_chat_approval=opt_out)) as client:
            text = (await client.initialize()).instructions
            assert len(text) < 2500 and (CLOSING in text) != opt_out
            tools = {t.name: t for t in (await client.list_tools()).tools}
            for name in ("harness_call", "harness_code"):
                assert ("typed_rows_reason" in tools[name].input_schema["properties"]) != opt_out
            assert ("verify_anyway" in tools["harness_code"].input_schema["properties"]) != opt_out
            assert ("built" in tools["harness_status"].output_schema["properties"]) != opt_out
            if not opt_out:
                guide, = (await call(client, "tools", names=["planning"]))["tools"]
                assert CLOSING in guide["rules"]


@pytest.mark.parametrize("extra", [
    "var v = document.Title;",
    'var a = $"changed {p.Set(1)}";', "w.Name ??= name;", "w.Id.Value |= 8;", "Mutate<Wall>(w);",
    "var u = new XYZ(1, 2, 3);", "var other = 40 / 2;", "document.Create.NewOpening(w,a,b);",
])
async def test_only_collector_tokens_shortcut(extra):
    from revit_harness.built import categories
    assert not categories(f"{extra} return {WALLS}.GetElementCount();")


async def test_counting_loops_and_interpolated_lists():
    from revit_harness.built import categories
    assert categories(f'int n=0; foreach (var e in {WALLS}) n++; return $"Count {{n}}";') == {"OST_Walls"}
    assert categories(f'var names = new List<string>(); foreach (var e in {WALLS}) names.Add(e.Name); return names;') == {"OST_Walls"}
    assert categories("return new FilteredElementCollector(document).OfClass(typeof(WallType)).Count();") == {"OST_Walls"}
    assert categories(f"return {WALLS.replace('IsNot', 'Is')}.GetElementCount();") == {"OST_Walls"}


async def test_require_actual_collector_and_only_listing():
    from revit_harness.built import categories
    assert not categories("return BuiltInCategory.OST_Walls;")
    assert not categories(f"var w = {WALLS}.ToList(); return w[0].Name;")
    assert not categories(f"var w = {WALLS}.ToList(); w[0].Name = \"Mark\"; return w;")


async def test_literal_category_loop_and_unknown_selector():
    from revit_harness.built import categories
    loop = ("var counts = new List<int>(); foreach (var c in new [] { BuiltInCategory.OST_Walls, "
            "BuiltInCategory.OST_Levels }) { counts.Add(new FilteredElementCollector(document)"
            ".OfCategory(c).GetElementCount()); } return counts;")
    assert categories(loop) == {"OST_Walls", "OST_Levels"}
    assert not categories(loop.replace("BuiltInCategory.OST_Levels", "unknown"))
    assert not categories(loop.replace("OfCategory(c)", "OfCategory(other)"))


async def test_probe_of_table_built_categories_hears_the_fixed_checks_once(server, revit):
    """Task book 32 N4: a hint, once per connection, never a refusal; not for other categories."""
    from revit_harness.mcp_server import BUILT_HINT
    doc = Project(revit)
    probe = dict(probe=True, task="Read the marks")
    marks = f'var w = {WALLS}.First(); return w.LookupParameter("Mark").AsString();'
    levels = (f"var sb = new System.Text.StringBuilder(); foreach (var w in {WALLS}) "
              "{ sb.Append(document.GetElement(w.LevelId).Name); } return sb.ToString();")
    grids = 'return new FilteredElementCollector(document).OfClass(typeof(Grid)).Select(g => g.Name).ToList();'
    async with connect(server(), accepting([])) as client:
        before = await call(client, "code", code=marks, **probe)
        assert before["rolled_back"] and BUILT_HINT not in before.get("hint", "")
        assert (await call(client, "call", tool="create_wall", rows=ROWS[:2]))["ok"] == 2
        assert (await call(client, "call", **GRID_CALL)).get("ok", 1)
        doors = await call(client, "code", code=marks.replace("OST_Walls", "OST_Doors"), **probe)
        # A grid from a single call is not a fixed-check table.
        single = await call(client, "code", code=grids, **probe)
        assert all(BUILT_HINT not in r.get("hint", "") for r in (doors, single)) and doors["rolled_back"]
        revit.document_id = "doc-2"  # another document is open
        other = await call(client, "code", code=levels, **probe)
        assert other["rolled_back"] and BUILT_HINT not in other.get("hint", "")
        revit.document_id = "doc-1"
        first = await call(client, "code", code=levels, **probe)
        assert first["rolled_back"] and BUILT_HINT in first["hint"], first
        again = await call(client, "code", code=marks, **probe)
        assert again["rolled_back"] and BUILT_HINT not in again.get("hint", "")
    assert len(doc.writes) == 1
    # A built-in's verifier counts for every kind. A user function without one counts only for the kinds in KINDS.
    beam = dict(task="Place beams", name="lay_beam", description="Places one beam at an x position.",
                code="return document.Create.NewFamilyInstance(new XYZ(row.x / 304.8, 0, 0), "
                     "TypeByName<FamilySymbol>(document, \"B\"), LevelByName(document, \"L1\"), StructuralType.Beam);",
                parameters=[dict(name="x", type="double", unit="mm", description="position", default=0)],
                uses=["TypeByName", "LevelByName"], rows=[dict(x=0), dict(x=1000)],
                own_function_reason="This checks a function that brings no verify body.")
    for category, tool, args, heard in (
            ("OST_Levels", "call", dict(tool="create_level", rows=[dict(name="L7", elevation=9000)]), True),
            ("OST_StructuralFraming", "code", beam, False)):
        doc.category = category
        async with connect(server(), accepting([])) as client:
            made = await call(client, tool, **args)
            assert made.get("ok") == len(args["rows"]), made
            result = await call(client, "code", code=marks.replace("OST_Walls", category), **probe)
            assert result["rolled_back"] and (BUILT_HINT in result.get("hint", "")) == heard, result
