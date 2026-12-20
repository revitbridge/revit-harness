"""One library across MCP, model calls, approved execution, probes and saved packs."""
import hashlib
import json
import re

import pytest
import yaml
from revit_bridge.revit import sandbox

from revit_harness import cards, guides, helpers, monitor, written_code
from revit_harness.generalize_checks import messages
from revit_harness.helpers.manifest import SHIPPED_BODIES
from scripts import check_geometry_helpers
from tests.fake_revit import COMPILE_ERROR, FakeRevit
from tests.test_autonomy import unattended
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, REJECT, brief, monitored, reply
from tests.test_parameterize import param
from tests.test_probe import TITLE, dry_runs
from tests.test_generalize import ID, rewrite, wait
from tests.test_write_batch import card_ids
from tests.test_write_code import ARGS, LEVELS_UNCHANGED, call, checked, compiling, level_counts, ran, publication


ITEMS = helpers.catalogue.latest
BODY = "// LabelMarker\nreturn Pt(350, 0).X;"
REQUEST = dict(ARGS, code=BODY, parameters=[], uses=["Pt"], expect=LEVELS_UNCHANGED)
PINS = {"Ft": 1, "Pt": 1}
LIBRARY = "trusted library source"
STOREY = {"LevelElements", "CopyToLevel", "TopsNotAtALevel"}
ORIGINAL = set("ArcOf AreaM2 ById CurveInfo DuplicateType Ft IdOf LevelByName LocationCurve LoopFrom LoopOf "
               "MaterialByName Mm OffsetLoop Pt SetSingleLayer TypeByName WallLines".split())
VERSIONS = {"SetSingleLayer": 2, "OffsetLoopEach": 5, "OffsetLoopEachOn": 4, "UnionStatus": 8, "OuterBoundary": 7, "LinkedElements": 2,
            "CircuitLoops": 2, "PlanFootprint": 2, "RoomLoops": 2, "BoundaryOffsetsMm": 3, "TryEach": 2,
            "HostWallAt": 2}
ROOM_REFERENCE = dict(referenceM2=100.0, levelId=23, exteriorIds=list(range(101, 115)), width=200 / 304.8,
                      verticesMm=[[0, 0], [10000, 0], [10000, 10000], [0, 10000]])


def test_every_shipped_helper_body_is_versioned():
    assert {key: hashlib.sha256(helper.body.encode()).hexdigest()
            for key, helper in helpers.catalogue.versions.items()} == SHIPPED_BODIES


def test_try_each_executes_with_nested_rollback_and_warning_standins(tmp_path):
    from revit_harness.loop_results import guarded_loop

    # Run the actual generated C# with reversible edits and no Revit assemblies.
    make = helpers.Source("", helpers.catalogue.resolve(["TryEach"])).code + """
if (ordinary) return new { HarnessLoopCounts = new[] { 99 } };
return TryEach(document, new[] { 1, 2, 3, 4, 5 }, i => {
    document.Ids.Add(i);
    if (i == 2) return null;
    if (i == 3) throw new InvalidOperationException("wrong level");
    if (i == 4) return new Element(i) { IsValidObject = false };
    return new FamilyInstance(i);
});"""
    queries = ["return document.Ids.Count;", "return 1;"]
    def guarded(second):
        return guarded_loop(make, queries, [{"expected": 5}, {"expected": second}], [{"count": 0}, {"count": 0}])

    program = """
using System;
using System.Linq;
using System.Collections.Generic;
using System.Text.Json;
var document = new Document();
object Run(bool ordinary) {
// RUN
}
object Reject(bool ordinary) {
// REJECT
}
object WithWarnings(bool ordinary) {
// WITH_WARNINGS
}
JsonElement Data(object result) => JsonSerializer.SerializeToElement(result);
var rejected = Data(Reject(false));
if (!rejected.GetProperty("RolledBack").GetBoolean() || document.Ids.Any()) throw new Exception("second count");
var run = Data(Run(false)).GetProperty("Value");
var failed = run.GetProperty("failed");
if (!document.Ids.SequenceEqual(new[] { 1, 5 }) || failed.GetArrayLength() != 3 ||
    failed[0].GetProperty("check").GetString() != "not_created" ||
    failed[1].GetProperty("error").GetString() != "wrong level" ||
    failed[2].GetProperty("index").GetInt32() != 3 ||
    failed[2].GetProperty("check").GetString() != "not_created" ||
    run.GetProperty("hosted")[0].GetProperty("hosting").GetString() != "face" ||
    run.TryGetProperty("warned", out _) || document.WarningReads != 0)
    throw new Exception("incorrect row evidence");
if (!Data(Run(true)).TryGetProperty("Value", out var payload) ||
    payload.GetProperty("HarnessLoopCounts")[0].GetInt32() != 99) return 1;
document = new Document();
var warned = Data(WithWarnings(false)).GetProperty("warned");
if (document.WarningReads != 2 || warned.GetArrayLength() != 1 || warned[0].GetProperty("index").GetInt32() != 4)
    throw new Exception("incorrect warning mapping when re-enabled");
return 0;
class Document {
    public List<int> Ids = new();
    public int WarningReads;
    public IEnumerable<FailureMessage> GetWarnings() {
        WarningReads++;
        return Ids.Prepend(1).Distinct().Select(i => new FailureMessage(i));
    }
}
record ElementId(long Value);
record FailureMessage(int Id) {
    public (Guid Guid, int Code) GetFailureDefinitionId() => (Guid.Empty, 0);
    public ElementId[] GetFailingElements() => new[] { new ElementId(Id), new ElementId(77) };
    public string GetDescriptionText() => "same warning text";
}
enum BuiltInParameter { FAMILY_HOSTING_BEHAVIOR }
class Element {
    public ElementId Id;
    public bool IsValidObject = true;
    public Element(int id) { Id = new ElementId(id); }
}
class FamilyInstance : Element {
    public FamilyInstance(int id) : base(id) {}
    public Element Host => new Element(10);
    public FamilyInstance Symbol => this;
    public FamilyInstance Family => this;
    public FamilyInstance get_Parameter(BuiltInParameter p) => this;
    public int AsInteger() => 5;
}
enum TransactionStatus { Initial, Started, RolledBack, Committed }
class SubTransaction : IDisposable {
    Document doc;
    int start;
    TransactionStatus status;
    public SubTransaction(Document d) { doc = d; }
    public TransactionStatus Start() { start = doc.Ids.Count; return status = TransactionStatus.Started; }
    public TransactionStatus GetStatus() => status;
    public TransactionStatus Commit() => status = TransactionStatus.Committed;
    public TransactionStatus RollBack() {
        doc.Ids.RemoveRange(start, doc.Ids.Count - start);
        return status = TransactionStatus.RolledBack;
    }
    public void Dispose() { if (status == TransactionStatus.Started) throw new Exception("open scope"); }
}
"""
    # Only the test's second copy restores the commented warning code.
    with_warnings = re.sub(r"(?m)^( *)// (?!Off by the owner)", r"\1", make)
    program = program.replace("// RUN", guarded(3)).replace("// REJECT", guarded(0))
    compile_standins(tmp_path, program.replace("// WITH_WARNINGS", with_warnings))


def test_geometry_helpers_have_pinned_v1_bodies_and_rollback_checks():
    from scripts import check_helpers

    names = {"CopyBy", "JoinLoop", "MoveBy", "OffsetCurve", "OffsetLoopEach", "SetLocationCurve",
             "SplitCurve", "TypeOfCategory"}
    loops = {"RoomLoops", "FaceLoops", "CircuitLoops", "OffsetLoopOn", "OffsetLoopEachOn", "BoundaryOffsetsMm"}
    experimental = {"ElementSolids", "LinkedElements", "UnionStatus", "OuterBoundary", "PlanFootprint", "LoopRoles",
                    "SlabRegions"}
    previous = set(ITEMS) - set(check_geometry_helpers.CHECKS)
    creation = {"IsCreated", "TryEach", "HostWallAt"}
    assert previous == ORIGINAL | names | loops | experimental | STOREY | creation == set(check_helpers.CHECKS)
    bodies = "".join(helpers.catalogue.versions[name, 1].body for name in sorted(names))
    assert hashlib.sha256(bodies.encode()).hexdigest() == (
        "7df8b8c491ffaf6143fac5528914479a7fb13eafa460f519689ef3a0c0110d5e")
    for name in names | loops | experimental | STOREY | creation:
        request = check_helpers.request(name, "doc-1", ROOM_REFERENCE)
        source = helpers.Source(request["code"], helpers.catalogue.resolve(request["uses"]))
        assert request["probe"] and source.pins[name] == VERSIONS.get(name, 1)
        assert not written_code._too_long(source.body, probe=True) and len(source.code) <= cards.COMBINED_CHARS
        assert helpers.pinned(source.pins) == source.functions
        assert sandbox.review(source.code) == (True, [])
        assert not written_code.probe_careful(source) and not written_code._probe_effect(source.code)
        assert not written_code.scene_literals(ITEMS[name].body)


def test_boundary_checks_fit_and_keep_deletion_out_of_caller_probes():
    from scripts import check_helpers

    isolated = {"straight_bridged", "missing_span_between_columns", "core_inside_open_perimeter"}
    assert set(check_helpers.CASES) == {"shortened_corner", "shortened_corner_bridged", "deleted_wall", "column_corner", *isolated}
    assert check_helpers.BOUNDARIES == {"OuterBoundary", *check_helpers.CASES}
    for name in check_helpers.BOUNDARIES:
        req = check_helpers.request(name, "fixture", ROOM_REFERENCE)
        source = helpers.Source(req["code"], helpers.catalogue.resolve(req["uses"]))
        assert not written_code._too_long(source.body, probe=True)
        assert len(source.code) <= cards.COMBINED_CHARS
        pins = dict.fromkeys(["ElementSolids", "LinkedElements", "FaceLoops", "Ft", "Mm"], 1)
        if name in isolated:
            assert "Level.Create(document,z)" in source.body and check_helpers.REMOVE_SPAN in source.body
        elif name in check_helpers.CASES:
            pins["LocationCurve"] = 1
            assert "var ends = exterior.Where" in source.body
        assert req["probe"] and source.pins == dict(pins, LinkedElements=2, PlanFootprint=2, UnionStatus=8, OuterBoundary=7)
        arg = ", gapMm: 600" if name.endswith("_bridged") else ""
        assert f"OuterBoundary(document, level, false{arg});" in source.body
        assert "r.failed, r.failure, r.skippedComponents, outerCount = r.outer.Count" in source.body
        assert source.body.index('checkDoc != "fixture"') < source.body.index("var outlineIds")
        assert source.body.index("double referenceM2 = 100.0d") < source.body.index("OuterBoundary(")
        assert "outlineIds.Select(" in source.body and "w.LevelId.Value !=" in source.body and "w.Width" in source.body
        assert "r.bridges, r.gaps, referenceM2" in source.body
        assert helpers.pinned(source.pins) == source.functions
        assert sandbox.review(source.code) == (True, [])
        assert not written_code._probe_effect(source.code)
        assert bool(written_code.probe_careful(source)) == (name == "deleted_wall")
    assert "BooleanOperationsType.Union" not in ITEMS["UnionStatus"].body
    assert "BooleanOperationsType.Union" in ITEMS["OuterBoundary"].body
    old = helpers.catalogue.versions["OffsetLoopEach", 1]
    assert "straight edges" in old.body and "OffsetLoopEachOn(loop, mm, XYZ.BasisZ)" in ITEMS["OffsetLoopEach"].body
    assert helpers.pinned({h.name: h.version for h in helpers.catalogue.resolve([old.name], root=old)})[-1] is old


def test_offset_bodies_against_standins(tmp_path):
    """Compile the exact current and pinned C# locally when an SDK is already installed."""
    from pathlib import Path
    from scripts import check_helpers

    functions = helpers.catalogue.resolve(["LoopOf", "OffsetLoopEach", "BoundaryOffsetsMm"])
    old = helpers.catalogue.versions["OffsetLoopEachOn", 3].body.replace("OffsetLoopEachOn(", "Previous(")
    template = Path(__file__).with_name("offset_standins.cs").read_text(encoding="utf-8")
    local = (ITEMS["SlabRegions"], ITEMS["TilingCheck"])
    code = template.replace("// HELPERS", helpers.Source(old, (*functions, *local)).code)
    code = code.replace("// SLAB FIXTURE", check_helpers.CHECKS["SlabRegions"][0])
    compile_standins(tmp_path, code)


def test_copy_storey_against_standins(tmp_path):
    from pathlib import Path
    from scripts import check_helpers

    template = Path(__file__).with_name("storey_standins.cs").read_text(encoding="utf-8")
    probes = []
    for name in sorted(STOREY):
        body = check_helpers.request(name, None)["code"]
        probes.append(f"""
        dynamic Probe{name}(Document document) {{ {body} }}
        if (Probe{name}(d).value != true) throw new Exception("{name} check failed");
        if (!Probe{name}(new Document {{ a, b }}).value.skip.Contains("lower level"))
            throw new Exception("{name} did not skip an empty lower level");""")
    code = template.replace("// PROBES", "\n".join(probes))
    compile_standins(tmp_path, code.replace("// HELPERS", "\n".join(ITEMS[n].body for n in sorted(STOREY))))


def test_throwing_standin_reports_exception(tmp_path):
    with pytest.raises(AssertionError, match="stand-in check failed"):
        compile_standins(tmp_path, 'throw new System.Exception("stand-in check failed");')


def compile_standins(tmp_path, code):
    import os
    import shutil
    import subprocess

    dotnet = shutil.which("dotnet")
    if not dotnet:
        pytest.skip("No local .NET SDK")
    # A fresh DOTNET_CLI_HOME makes the SDK treat every run as its first and, on Windows,
    # append <home>\.dotnet\tools to the user's PATH in the registry. Switch that off.
    env = dict(os.environ, DOTNET_CLI_TELEMETRY_OPTOUT="1", DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE="1",
               DOTNET_NOLOGO="1", DOTNET_CLI_HOME=str(tmp_path), DOTNET_ADD_GLOBAL_TOOLS_TO_PATH="0",
               DOTNET_SKIP_FIRST_TIME_EXPERIENCE="1", DOTNET_GENERATE_ASPNET_CERTIFICATE="false")
    before = user_path()
    version = subprocess.run([dotnet, "--version"], cwd=tmp_path, capture_output=True, text=True, env=env)
    if version.returncode or int(version.stdout.strip().split(".")[0]) < 6:
        pytest.skip("Requires a local .NET 6 or newer SDK")
    major = int(version.stdout.strip().split(".")[0])
    (tmp_path / "NuGet.Config").write_text("<configuration><packageSources><clear/></packageSources></configuration>")
    (tmp_path / "Test.csproj").write_text(f"""<Project Sdk="Microsoft.NET.Sdk">
        <PropertyGroup><OutputType>Exe</OutputType><TargetFramework>net{major}.0</TargetFramework>
        <UseSharedCompilation>false</UseSharedCompilation></PropertyGroup></Project>""")
    # Runs before both explicit Main methods and compiler-generated top-level entry points.
    (tmp_path / "Guard.cs").write_text("""
internal static class StandinGuard {
    [System.Runtime.CompilerServices.ModuleInitializer]
    internal static void Install() {
        System.AppDomain.CurrentDomain.UnhandledException += (_, error) => {
            System.Console.Error.WriteLine(error.ExceptionObject);
            System.Environment.Exit(1);
        };
    }
}
""")
    (tmp_path / "Program.cs").write_text(code, encoding="utf-8")
    run = subprocess.run([dotnet, "run"], cwd=tmp_path, capture_output=True, encoding="utf-8", errors="replace",
                         env=env, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    assert user_path() == before, "the .NET SDK changed the user's PATH"
    assert run.returncode == 0, run.stdout + run.stderr


def user_path():
    """The user's stored PATH on Windows, read only; None elsewhere."""
    import sys
    if sys.platform != "win32":
        return None
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
        try:
            return winreg.QueryValueEx(key, "Path")[0]
        except FileNotFoundError:
            return None


@pytest.mark.anyio
async def test_slab_checks_fit_as_rollback_probes(server, compiling, revit):
    from scripts import check_helpers as checks

    async with connect(server()) as client:
        for name in ("SlabRegions", "non_overlapping_slabs"):
            req = checks.request(name, "-2147483648")
            result = await call(client, "code", **req)
            assert result.get("rolled_back") is True, result
            assert dry_runs(revit)[-1]["code"] == helpers.Source(req["code"], helpers.catalogue.resolve(req["uses"])).code


def test_column_geometry_and_box_fallback_in_fixture_and_helper():
    from scripts import check_helpers as checks

    assert "instance.GetInstanceGeometry()" in ITEMS["ElementSolids"].body
    assert "PlanFootprint(column, Transform.Identity, elevation)" in checks.COLUMN
    assert 'plan.footprint == "box"' in checks.COLUMN
    body = ITEMS["PlanFootprint"].body
    assert "ElementSolids(e,t)" in body and "FaceLoops(f)" in body
    assert "Math.Abs(f.Origin.Z-hi)" in body and "Math.Abs(f.Origin.Z-lo)" in body
    assert "CurveLoop.CreateViaTransform" in body and "Transform.CreateTranslation(up*(z-f.Origin.Z))" in body
    assert body.index("CutWithHalfSpace") < body.index("bool partial =") < body.index("e.get_BoundingBox")
    assert "area > best" in body and "bottom + eps < areaTop" in body
    assert "h == mid" in body and "extent > areaTop + eps" in body and 'partial ? "partialTop" : "top"' in body
    assert 'Check(3,"section",4)' in checks.SECTIONS and 'Check(1,"partialTop",2)' in checks.SECTIONS
    req = checks.request("footprint_sections", "fixture")
    source = helpers.Source(req["code"], helpers.catalogue.resolve(req["uses"]))
    assert req["probe"] and not written_code.probe_careful(source) and not written_code._probe_effect(source.code)
    assert sandbox.review(source.code) == (True, []) and len(source.code) <= cards.COMBINED_CHARS
    probe = ITEMS["UnionStatus"].body
    assert "PlanFootprint(e,t,z)" in probe and "foreach (var s in slabs)" in probe
    assert "mm > gapMm.Value || row.a == row.b" in probe
    assert 'footprints.Count(p=>p.cutAtBottom)' in probe
    assert 'footprint == "box"' in probe and "probe.used.Select(i=>probe.parts[i])" in ITEMS["OuterBoundary"].body
    assert "p.byBox, p.footprint, p.cutAtBottom, p.partialTop" in ITEMS["OuterBoundary"].body


def write(directory, item, *, file=None, **changes):
    data = ITEMS[item].model_dump() | changes
    path = directory / (file or item + ".yaml")
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_duplicate_cycle_and_files(tmp_path):
    write(tmp_path, "Ft")
    duplicate = write(tmp_path, "Ft", file="other.yaml")
    with pytest.raises(ValueError, match="Duplicate"):
        helpers.Catalogue(tmp_path)
    duplicate.unlink()
    write(tmp_path, "Pt")
    write(tmp_path, "Ft", needs=["Pt"])
    with pytest.raises(ValueError, match="Cyclic"):
        helpers.Catalogue(tmp_path)
    write(tmp_path, "Ft", version=2)
    archive = write(tmp_path, "Ft", file="Ft@3.yaml")
    with pytest.raises(ValueError, match="Filename"):
        helpers.Catalogue(tmp_path)
    archive.rename(tmp_path / "Ft@1.yaml")
    cat = helpers.Catalogue(tmp_path)
    assert [h.version for h in cat.resolve(["Pt", "Ft"])] == [2, 1]
    assert [h.version for h in cat.resolve(PINS)] == [1, 1]
    with pytest.raises(ValueError, match="pinned dependency"):
        cat.resolve({"Pt": 1})
    write(tmp_path, "Pt", needs=[])
    with pytest.raises(ValueError, match="without declaring"):
        helpers.Catalogue(tmp_path)
    write(tmp_path, "Pt", body=ITEMS["Pt"].body + "\nreturn 1; {}")
    with pytest.raises(ValueError, match="complete local function"):
        helpers.Catalogue(tmp_path)


@pytest.mark.parametrize("name,version", helpers.catalogue.versions)
def test_each_body_passes_sandbox_and_probe_review(name, version):
    item = helpers.catalogue.versions[name, version]
    assert sandbox.review(item.body) == (True, [])
    assert bool(cards.careful_code(item.body)) == (name == "CircuitLoops" and version in (1, 2))
    assert not written_code.probe_careful(helpers.Source("", (item,))) and not written_code._probe_effect(item.body)
    assert item.revit == 2024 and item.version == version
    assert ITEMS[name].version == VERSIONS.get(name, 1)
    from tests.test_geometry_helpers import NAMES, check_geometry_helper
    if name in NAMES and version == ITEMS[name].version:
        check_geometry_helper(name)


@pytest.mark.anyio
async def test_brief_helper_groups_and_chinese_keywords(server, model, revit):
    from revit_harness import lean

    words = {"偏移": {"OffsetCurve", "OffsetLoop", "OffsetLoopEach", "OffsetLoopOn", "BoundaryOffsetsMm"},
             "布尔": {"RegionBoolean"}, "包围盒": {"FrameBox", "MinAreaRect"}, "凸包": {"ConvexHull"},
             "投影": {"ProjectToPlane"}, "射线": {"RayHits"}, "剖面": {"SectionBox", "ViewFrame"},
             "对齐": {"AlignCurves"}, "容差": {"AlignCurves", "CleanLoop"}, "面积": {"AreaM2", "LoopAreaM2"},
             "重叠": {"RegionBoolean", "TilingCheck"}}
    async with connect(server()) as client:
        rows = (await call(client, "tools", kind="helpers", detail="brief"))["tools"]
        assert all(set(row) == {"kind", "group", "name", "summary"} for row in rows)
        assert lean._helper_search({"detail": "brief"}).result["tools"] == rows
        assert lean._helper_search({}).result["tools"] == [
            dict(row, signature=ITEMS[row["name"]].signature) for row in rows]
        groups = {r["group"] for r in rows}
        assert groups == {"basic", "loops", "regions", "3d", "view"}
        for query in [*groups, *words]:
            result = await call(client, "tools", kind="helpers", query=query.upper())
            assert result["picked_by"] == "lexical"
            assert result["tools"] == lean._helper_search({"query": query}).result["tools"]
            if query in groups:
                assert result["tools"] == [r for r in rows if r["group"] == query]
            else:
                assert words[query] <= {r["name"] for r in result["tools"]}
        assert not model.requests and not revit.requests
    async with connect(server(no_chat_approval=True)) as client:
        assert (await call(client, "tools", kind="helpers"))["tools"] == [h.row() for h in ITEMS.values()][:20]
        assert len((await call(client, "tools", kind="helpers", limit=51))["tools"]) == 50


TYPE_HELPERS = ["LevelByName", "TypeByName", "DuplicateType", "SetSingleLayer", "MaterialByName", "Mm"]
SLAB_HELPERS = ["CircuitLoops", "BoundaryOffsetsMm", "OffsetLoopEach", "SlabRegions"]


def guide_combinations():
    for guide in guides.catalogue.values():
        for rule in guide.rules:
            names = sorted(set(re.findall(r"\b\w+\b", rule)) & ITEMS.keys())
            if names:
                yield pytest.param(names, id=guide.name + "-" + "-".join(names))


def guide_workflows():
    yield guides.catalogue["outer-boundary"].helpers
    yield SLAB_HELPERS
    yield [*SLAB_HELPERS, "TilingCheck", "OuterBoundary"]
    # Largest dependency union of six guide names alongside TYPE_HELPERS.
    yield ["OuterBoundary", "SplitRegion", "CircuitLoops", "AlignCurves", "OffsetLoopEach", "SharedEdges"]


def full_body(code, size=8000):
    line = "//" + "x" * 397 + "\n"
    return (code + "\n" + line * (size // 400 + 1))[:size]


@pytest.mark.anyio
@pytest.mark.parametrize("names", list(guide_combinations()))
async def test_guide_combinations_fit_a_full_card(server, compiling, revit, names):
    await check_full_card(server, revit, names)


@pytest.mark.anyio
@pytest.mark.parametrize("names", list(guide_workflows()))
async def test_cross_guide_workflows_fit_a_full_card(server, compiling, revit, names):
    await check_full_card(server, revit, names)


async def check_full_card(server, revit, names):
    code = full_body("return document.Title;")
    uses = list(dict.fromkeys(names + TYPE_HELPERS))
    source = helpers.Source(code, helpers.catalogue.resolve(uses))
    assert len(code) == cards.CODE_CARD_CHARS == 8000
    assert len(source.code) <= cards.COMBINED_CHARS * 0.75
    async with connect(server()) as client:
        result = await call(client, "code", **dict(REQUEST, code=code, uses=uses))
    assert result["card"]["spec"]["save"]["uses"] == source.pins
    assert checked(revit)[0]["params"]["code"] == source.code


@pytest.mark.anyio
async def test_full_slab_monitor_brief(monitored, model, compiling, revit):
    host = monitored()
    host.grants.add("*")
    model.turns.append(reply(**REJECT))
    code = full_body("""var level = LevelByName(document, "Level 1");
var c = CircuitLoops(document, level, SpatialElementBoundaryLocation.Center, true);
if (!c.complete || !c.wallsOnly) throw new InvalidOperationException();
var r = SlabRegions(c.loops.Select((loop,i) => {
    var ids = c.sources[i].Select(s => s.id).ToList();
    var mm = BoundaryOffsetsMm(document, ids, "exterior", c.loops, i).mm;
    var widths = ids.Select(id => Mm(((Wall)document.GetElement(id)).Width) / 2).ToList();
    if (OffsetLoopEach(loop, mm).IsOpen()) throw new InvalidOperationException();
    return (loop, widths, mm);
}));
var type = DuplicateType(TypeByName<FloorType>(document, "Standard"), "Concrete 200");
SetSingleLayer(type, 200, MaterialByName(document, "Concrete").Id);
return r.parts.Select(p => Floor.Create(document, p, type.Id, level.Id).Id).ToList();""")
    uses = SLAB_HELPERS + TYPE_HELPERS
    args = dict(REQUEST, task="Create seven non-overlapping slabs", name="slab_by_circuit",
                description="Create one concrete floor per wall circuit.", code=code, uses=uses,
                expect=[{"category": "OST_Floors", "added": 7}])
    async with connect(host, accepting([])) as client:
        result = await call(client, "code", **args)
    assert result["code"] == "monitor_rejected", result["text"]
    request, = model.requests
    data = brief(request)
    assert monitor._brief_chars(request["messages"]) < 25_000 < monitor.MONITOR_BRIEF_CHARS
    assert data["code"] == cards.numbered_code(code) and len(code) == 8000
    combined = checked(revit)[0]["params"]["code"]
    assert data["rendered_sha256"] == hashlib.sha256(combined.encode()).hexdigest()
    rows = {h["name"]: h for h in data[LIBRARY]}
    assert rows.keys() == helpers.Source(code, helpers.catalogue.resolve(uses)).pins.keys()
    assert all("body" not in row for row in rows.values())
    assert set(rows["CircuitLoops"]["effects"]) == {"write", "delete"}
    assert "Temporary rooms" in rows["CircuitLoops"]["returns"]
    assert rows["SetSingleLayer"]["effects"] == rows["DuplicateType"]["effects"] == ["write"]


@pytest.mark.anyio
async def test_probe_dependency_order_limits_and_errors(server, compiling, revit, monkeypatch):
    host = server()
    async with connect(host) as client:
        assert helpers.identifiers('return x > Ft(5) ? "Pt(10,0)" : "";') == ({"Ft"}, set())
        for uses in (["Mmm"], ["Pt"] * 13, {"Pt": 1}):
            bad = await call(client, "code", **TITLE, uses=uses)
            assert bad["code"] == "invalid_arguments"
            if uses == ["Mmm"]:
                assert "Mm" in bad["text"]
        for body in ("double Ft(double mm) => mm;\nreturn 0;", "var @Pt = 0; return Pt;",
                     "T TypeByName<T>() { return default; }\nreturn 1;"):
            assert (await call(client, "code", **dict(TITLE, code=body)))["code"] == "helper_name_taken"
        assert not checked(revit)
        body = "// var Pt = 0;\n" * 299 + "return LoopOf(0,0,500,0,0,500).IsOpen();"
        args = dict(TITLE, code=body, uses=["LoopOf", "Pt"])
        result = await call(client, "code", **args)
        expected = "".join(ITEMS[n].body + "\n" for n in ("Ft", "Pt", "LoopFrom", "LoopOf")) + body
        assert result["rolled_back"] and result["text"].endswith(body + "\nUses helpers: Ft v1, Pt v1, LoopFrom v1, LoopOf v1")
        assert ITEMS["Ft"].body not in str(result)
        assert dry_runs(revit) == [checked(revit)[0]["params"]] == [{"code": expected, "parameters": []}]
        assert (await call(client, "code", **dict(args, code=body.ljust(24_001))))["code"] == "code_too_long"
        huge = ITEMS["Pt"].model_copy(update={"body": ITEMS["Pt"].body + " " * cards.COMBINED_CHARS})
        monkeypatch.setitem(helpers.catalogue.versions, ("Pt", 1), huge)
        over = await call(client, "code", **args)
        assert over["code"] == "code_too_long" and str(cards.COMBINED_CHARS) in over["text"]
        assert f"Pt {len(huge.body)}" in over["text"] and f"Ft {len(ITEMS['Ft'].body)}" in over["text"]
        assert over["text"].index("Pt ") < over["text"].index("Ft ")
        assert len(checked(revit)) == 1


@pytest.mark.anyio
async def test_card_hash_saved_pins_upgrade_and_missing(server, level_counts, revit, tmp_path, monkeypatch):
    host = server(no_chat_approval=True)
    store = host.h.ports.revit.store
    prompts = []
    async with connect(host, accepting(prompts)) as client:
        done = await call(client, "code", **REQUEST)
        assert (await publication(client, done))["saved"], done
        card = done["card"]
        spec = cards.CodeSpec.model_validate(card["spec"])
        assert spec.action.code == BODY and spec.save.uses == PINS
        assert spec.spec_hash() == card["card_id"]
        assert "Uses helpers: Ft v1, Pt v1" in card["card"] and "Uses helpers: Ft v1, Pt v1" in prompts[0].message
        assert ITEMS["Ft"].body not in str(card)
        combined = spec.execution_projection()["code"]
        assert checked(revit)[0]["params"]["code"] == combined and combined in ran(revit)[0]["params"]["code"]
        name = spec.save.name
        yaml_data = yaml.safe_load(store.path_of(name).read_text(encoding="utf-8"))
        assert yaml_data["uses"] == PINS and yaml_data["code_template"] == BODY
        directory = tmp_path / "library"
        directory.mkdir()
        write(directory, "Pt")
        write(directory, "Ft", version=2, body=ITEMS["Ft"].body.replace("304.8", "304.800"))
        old = write(directory, "Ft", file="Ft@1.yaml")
        monkeypatch.setattr(helpers, "catalogue", helpers.Catalogue(directory))
        duplicate = await call(client, "code", **dict(REQUEST, name="same_caller"))
        assert duplicate["code"] == "duplicate_code"
        assert "different helper versions" in duplicate["text"] and "replaces" in duplicate["text"]
        spec.save.uses["Ft"] = 2
        assert spec.spec_hash() != card["card_id"]
        assert store.render(name, {}) == (combined, [])
        assert (await call(client, "call", tool=name, params={}))["execution"]["success"]
        assert (await call(client, "status"))["helpers_used"] == {"Pt": 2, "Ft": 2}
        assert combined in ran(revit)[-1]["params"]["code"]
        old.unlink()
        monkeypatch.setattr(helpers, "catalogue", helpers.Catalogue(directory))
        assert store.health_check(name)["status"] == "invalid"
        assert "Ft v1" in (await call(client, "tools", names=[name]))["tools"][0]["unhealthy"]
        refused = await call(client, "call", tool=name, params={})
        assert "Ft v1" in str(refused) and len(ran(revit)) == 2


@pytest.mark.anyio
@pytest.mark.usefixtures("saving_cards")
async def test_parameterization_review_and_replacement(monitored, model, level_counts, revit):
    host = monitored()
    host.grants.add("*")
    model.turns.extend([reply(**APPROVE), reply(parameters=[param("x", "int", 1)], leave=[])])
    store = host.h.ports.revit.store
    async with connect(host, accepting([])) as client:
        saved = await call(client, "code", **REQUEST)
        assert saved.get("execution"), saved
        assert (await publication(client, saved))["parameterized"]["added"] == ["x"]
        first, second = map(brief, model.requests)
        for data in (first, second):
            assert data["code"] == cards.numbered_code(BODY)
            assert data[LIBRARY] == [dict(ITEMS[n].row(), sha256=SHIPPED_BODIES[n, v], effects=[])
                                     for n, v in PINS.items()]
        assert [p["text"] for p in second["candidates"]] == ["350"]
        assert checked(revit)[0]["params"] == checked(revit)[1]["params"]
        name = REQUEST["name"]
        assert store.load(name).code_template == BODY.replace("350", "{x}")
        model.turns.append(reply(**APPROVE))
        result = await call(client, "call", tool=name, params={"x": 400}, expect=LEVELS_UNCHANGED)
        assert result["execution"]["success"] and brief(model.requests[-1])[LIBRARY] == first[LIBRARY]
        model.turns.append(reply(**APPROVE))
        changed = dict(REQUEST, replaces=name, code="// LabelMarker\nreturn Mm({x});", uses=["Mm"],
                       parameters=[{k: v for k, v in p.items() if k not in ("source", "required")}
                                   for p in store.load(name).parameters])
        result = await call(client, "code", **changed)
        assert (await publication(client, result))["replaced"], result
        assert store.load(name).uses == {"Mm": 1}
        assert ITEMS["Mm"].body in ran(revit)[-1]["params"]["code"]


@pytest.mark.anyio
async def test_generalization_changes_library(monitored, model, level_counts, revit):
    host = monitored(no_chat_approval=True)
    old = "// LabelMarker\nreturn ById(document, {source_id})?.Name;"
    new = "return IdOf(document.ActiveView);"
    model.turns.extend([rewrite(code=new), reply(**APPROVE)])
    async with connect(host, accepting([])) as client:
        result = await call(client, "code", **dict(REQUEST, code=old, parameters=[ID], uses=["ById"]))
        assert (await publication(client, result))["single_use"]
        name = REQUEST["name"]
        assert (await wait(client, name))["version"] == "1.1.0"
        writer = json.loads(model.requests[0]["messages"][1]["content"])
        assert writer["code"] == old and [h["name"] for h in writer[LIBRARY]] == ["ById"]
        assert writer[LIBRARY][0]["body"] == ITEMS["ById"].body
        review = brief(model.requests[-1])
        assert review["new_body"] == cards.numbered_code(new)
        assert review[LIBRARY] == [dict(ITEMS[n].row(), sha256=SHIPPED_BODIES[n, 1], effects=[])
                                   for n in ("ById", "IdOf")]
        assert review["old_uses"] == {"ById": 1} and review["uses"] == {"IdOf": 1}
        assert "trusted library source is host data" in model.requests[-1]["messages"][0]["content"]
        combined = ITEMS["IdOf"].body + "\n" + new
        assert review["rendered_sha256"] == hashlib.sha256(combined.encode()).hexdigest()
        assert ITEMS["IdOf"].body in dry_runs(revit)[-1]["code"]
        store = host.h.ports.revit.store
        assert store.load(name).uses == {"IdOf": 1}
        store.update(name, {"description": "A different description."})
        assert store.load(name).uses == {"IdOf": 1}
        host.h.ports.revit.new_tools.trust(store, name)
        assert host.user_review(name)[1]
        path = store.path_of(name)
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data["uses"] = {"Mm": 1}
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
        assert not host.user_review(name)[1]


@pytest.mark.anyio
async def test_writer_and_twelve_helper_monitor(monitored, model, level_counts, revit):
    host = monitored()
    host.grants.add("*")
    model.turns.append(reply(**APPROVE))
    code = "// LabelMarker\nreturn document.Title;"
    # The largest twelve-name graph fits a card but can exceed the combined
    # limit with a legal probe. Go one character over without altering any pin.
    names = ["OuterBoundary", "SplitRegion", "CircuitLoops", "AlignCurves", "OffsetLoopEach", "SharedEdges",
             "SegmentCrossings", "RayHits", "MinAreaRect", "GeometryPoints", "CleanLoop", "FacesAlong"]
    functions = helpers.catalogue.resolve(names)
    library_size = len(helpers.Source("", functions).code)
    assert library_size == 100_283 == sum(len(h.body) + 1 for h in functions)
    assert library_size <= helpers.EXTRA_CHARS
    room = cards.COMBINED_CHARS - library_size
    assert cards.CODE_CARD_CHARS <= room < cards.CODE_PROBE_CHARS
    async with connect(host, accepting([])) as client:
        at_limit = await call(client, "code", **dict(TITLE, uses=names, code=full_body(code, room)))
        assert at_limit["rolled_back"] and len(dry_runs(revit)[0]["code"]) == cards.COMBINED_CHARS
        too_large = await call(client, "code", **dict(TITLE, uses=names, code=full_body(code, room + 1)))
        assert too_large["code"] == "code_too_long" and not model.requests
        assert f"{cards.COMBINED_CHARS + 1} characters, limit {cards.COMBINED_CHARS}" in too_large["text"]
        for item in functions:
            assert f"{item.name} {len(item.body)}" in too_large["text"]
        done = await call(client, "code", **dict(REQUEST, uses=names, code=code))
        spec = cards.CodeSpec.model_validate(done["card"]["spec"])
        request = model.requests[0]
        assert sum(len(m["content"]) for m in request["messages"]) <= monitor.MONITOR_BRIEF_CHARS
        data = brief(request)
        assert list(data).index("code") < list(data).index(LIBRARY)
        assert {r["name"] for r in data[LIBRARY]} == set(spec.save.uses)
        assert all("body" not in r for r in data[LIBRARY])
        writer = json.loads(messages(spec, {}, [])[1]["content"])
        assert {h.name for h in functions} <= {h["name"] for h in writer["helpers"]}
        assert len(writer["helpers"]) <= len(functions) + 6
        assert writer[LIBRARY] == [dict(h.row(), body=h.body) for h in functions]
        assert not writer["flagged_lines"]


CIRCUITS = """var lv=LevelByName(document,"{levelName}");
if(lv==null || document.Title!="{modelName}") throw new InvalidOperationException("Document or level changed.");
var topology=document.get_PlanTopology(lv).Circuits.Cast<PlanCircuit>().ToList();
if(topology.Count!={number} || topology.Any(c=>!c.IsRoomLocated)) throw new InvalidOperationException("Enclosures changed.");
var cs=CircuitLoops(document,lv,SpatialElementBoundaryLocation.Center,true);
if(!cs.complete || !cs.wallsOnly || cs.loops.Count!={number} || cs.loops.Any(l=>l.IsOpen()) || cs.merges.Count>0) throw new InvalidOperationException("Check circuits: "+string.Join(",",cs.reasons));
var figures=cs.loops.Select((loop,i)=>{
var ids=cs.sources[i].Select(s=>s.id).ToList();
var outer=ids.Select(id=>{
var w=document.GetElement(id) as Wall;
if(w==null || w.LevelId!=lv.Id || Math.Abs(w.get_Parameter(BuiltInParameter.WALL_BASE_OFFSET).AsDouble())>1e-7) throw new InvalidOperationException("Check wall bases.");
return Mm(w.Width)/2;}).ToList();
var ext=BoundaryOffsetsMm(document,ids,"exterior",cs.loops,i).mm;
return (loop,outer,ext);}).ToList();
var reg=SlabRegions(figures);
var chk=TilingCheck(reg.parts,reg.outline);
if(!chk.tiles || chk.overlaps.Count!=0 || chk.areasM2.Any(a=>a<=0) || Math.Abs(chk.partsM2-chk.outlineM2)>1e-6 || reg.parts.Any(p=>p.Count!=1 || !BoundaryValidation.IsValidHorizontalBoundary(p))) throw new InvalidOperationException("Check slab profiles.");
if(new FilteredElementCollector(document).OfClass(typeof(Floor)).OfCategory(BuiltInCategory.OST_Floors).Any(f=>f.LevelId==lv.Id)) throw new InvalidOperationException("Floor already present.");
var types=new FilteredElementCollector(document).OfClass(typeof(FloorType)).Cast<FloorType>().ToList();
var basis=types.Single(t=>t.Name=="{basisName}" && !t.IsFoundationSlab);
if(types.Any(t=>string.Equals(t.Name,"{newName}",StringComparison.OrdinalIgnoreCase))) throw new InvalidOperationException("Type already exists.");
var mat=MaterialByName(document,"{concrete}");
if(mat==null || basis.GetCompoundStructure().GetLayers().Single().MaterialId!=mat.Id) throw new InvalidOperationException("Check cast-in-place concrete.");
var ft=(FloorType)basis.Duplicate("{newName}");
SetSingleLayer(ft,{depthMm},mat.Id);
var layer=ft.GetCompoundStructure().GetLayers().Single();
if(Math.Abs(Mm(layer.Width)-{depthMm})>0.001 || layer.MaterialId!=mat.Id) throw new InvalidOperationException("Floor layer mismatch.");
var made=new List<object>();
for(int i=0;i<reg.parts.Count;i++){
var f=Floor.Create(document,reg.parts[i],ft.Id,lv.Id);
var off=f.get_Parameter(BuiltInParameter.FLOOR_HEIGHTABOVELEVEL_PARAM);
if(Math.Abs(off.AsDouble())>1e-8) off.Set(0.0);
if(f.LevelId!=lv.Id || f.GetTypeId()!=ft.Id || Math.Abs(off.AsDouble())>1e-8) throw new InvalidOperationException("Floor placement mismatch.");
var rim=reg.parts[i][0];
made.Add(new {id=f.Id.Value,areaM2=chk.areasM2[i],lengthMm=Mm(rim.GetExactLength()),wallIds=cs.sources[i].Select(s=>s.id.Value).Distinct().ToArray(),edges=rim.Count(),arcs=rim.OfType<Arc>().Count()});
}
return new {floorType=ft.Name,typeId=ft.Id.Value,material=mat.Name,materialId=mat.Id.Value,thicknessMm=Mm(layer.Width),level=lv.Name,topOffsetMm=0,edge="outside wall face, shared center",made,chk.tiles,chk.partsM2,chk.outlineM2,chk.uncoveredM2,chk.outsideM2,overlaps=chk.overlaps.Count};"""


CIRCUIT_PARAMS = [
    dict(name="levelName", default="L1"), dict(name="modelName", default="wallkit-small-fixture"),
    dict(name="number", default=7), dict(name="basisName", default="floor-150mm"),
    dict(name="newName", default="floor-180mm"), dict(name="concrete", default="Concrete, Cast-in-Place gray"),
    dict(name="depthMm", type="double", unit="mm", default=180),
]


@pytest.mark.anyio
@pytest.mark.usefixtures("saving_cards")
async def test_circuit_options_are_not_scene_inputs(monitored, model, level_counts, revit):
    host = monitored()
    args = dict(ARGS, code=CIRCUITS, parameters=CIRCUIT_PARAMS, expect=LEVELS_UNCHANGED)
    mapping = reply(parameters=[param("mergeAcrossSeparation", "bool", 1),
                                param("halfWidthDivisor", "int", 3),
                                param("offsetFace", "string", 4)], leave=[2, 5])
    flags = [{"name": "modelName", "line": 2}, {"name": "number", "line": 4}]
    async with connect(host) as client:
        await unattended(client)
        from tests.test_unattended_code import save
        result = await save(client, model, args, following=[mapping])
        saved = await publication(client, result)
        assert "parameterized" not in saved and saved["scene_default"] == flags
        assert len(checked(revit)) == 1
        review, proposal = map(brief, model.requests)
        assert review["trusted library source"] == proposal["trusted library source"]
        assert review["rendered_sha256"] == hashlib.sha256(checked(revit)[0]["params"]["code"].encode()).hexdigest()
        assert [c["text"] for c in proposal["candidates"]] == [
            "true", '","', "2", '"exterior"', '"outside wall face, shared center"']
        tool = host.h.ports.revit.store.load(args["name"])
        assert tool.code_template == CIRCUITS
        assert [(p["name"], p["default"]) for p in tool.parameters] == [
            (p["name"], p["default"]) for p in CIRCUIT_PARAMS]
        status = await call(client, "status", report="full")
        change, = status["tool_changes"]
        assert change["parameterization"] == "nothing_to_add"
        assert change["parameterization_dropped"] == [
            {"name": "mergeAcrossSeparation", "ground": "bool"},
            {"name": "halfWidthDivisor", "ground": "arithmetic"},
            {"name": "offsetFace", "ground": "helper_option"}]
        report = status["unattended_report"]
        assert report["runs"][0]["scene_default"] == report["tools_to_review"][0]["scene_default"] == flags
        assert (await call(client, "review_tools"))["tools_to_review"][0]["scene_default"] == flags


@pytest.mark.anyio
@pytest.mark.usefixtures("saving_cards")
async def test_dsh_card_completes_and_binds_nine_helpers(server, compiling, revit):
    host = server()
    names = ["LevelByName", "TypeOfCategory", "DuplicateType", "Ft", "CircuitLoops",
             "Mm", "BoundaryOffsetsMm", "SlabRegions", "TilingCheck"]
    code = """// LabelMarker
var level = LevelByName(document, "{levelName}");
var types = TypeOfCategory<FloorType>(document, BuiltInCategory.OST_Floors);
var ft = DuplicateType(types.First(), "{newName}");
var thickness = Ft({depthMm});
var c = CircuitLoops(document, level, SpatialElementBoundaryLocation.Center);
var figures = c.loops.Select((loop, i) => {
    var ids = c.sources[i].Select(s => s.id).ToList();
    var outer = ids.Select(id => Mm(((Wall)document.GetElement(id)).Width)/2).ToList();
    return (loop, outer, BoundaryOffsetsMm(document, ids, "exterior", c.loops, i).mm);
}).ToList();
var regions = SlabRegions(figures);
return TilingCheck(regions.parts, regions.outline);"""
    args = dict(ARGS, code=code, parameters=[CIRCUIT_PARAMS[i] for i in (0, 4, 6)])
    async with connect(host) as client:
        pending = await call(client, "code", **args)
        assert pending["code"] == "ask_in_chat" and pending["uses_added"] == names
        ids = card_ids(pending)
        spec = cards.CodeSpec.model_validate(pending["card"]["spec"])
        expected = helpers.Source(spec.action.code, helpers.catalogue.resolve(names))
        assert len(expected.pins) > helpers.MAX_USES
        assert spec.save.uses == expected.pins and spec.spec_hash() == ids["card_id"]
        assert helpers.label(expected.pins, names) in pending["text"]
        assert len(checked(revit)) == 1 and checked(revit)[0]["params"]["code"] == expected.code
        spec.save.uses.pop("LevelByName")
        assert spec.spec_hash() != ids["card_id"]
        stale = await call(client, "confirm", session_id=ids["session_id"], card_id=spec.spec_hash(), designer_reply="yes")
        assert "execution" not in stale and not ran(revit)
        done = await call(client, "confirm", **ids, designer_reply="yes")
        assert (await publication(client, done))["saved"] and "uses_added" not in done
        assert expected.code in ran(revit)[0]["params"]["code"]
        assert host.h.ports.revit.store.load(ARGS["name"]).uses == expected.pins
        assert (await call(client, "status"))["helpers_used"] == dict.fromkeys(expected.pins, 1)


@pytest.mark.anyio
@pytest.mark.parametrize("probe,fail_twice", [(True, False), (False, False), (True, True)])
async def test_cs0103_rechecks_combined_source_once(server, compiling, revit, probe, fail_twice):
    original = revit.handler

    def missing(request):
        if request["method"] == "check_code_in_revit" and (len(checked(revit)) == 1 or fail_twice):
            symbol = "Ft" if len(checked(revit)) == 1 else "Mm"
            error = dict(COMPILE_ERROR, symbol=symbol, line=len(request["params"]["code"].splitlines()))
            return FakeRevit.ok(request["id"], {"compiled": False, "diagnostics": [error]})
        return original(request)

    revit.handler = missing
    async with connect(server()) as client:
        source = "// LabelMarker\nFunc<double, double> convert = Ft; return convert(100);"
        args = dict(TITLE, code=source) if probe else dict(ARGS, code=source, parameters=[])
        result = await call(client, "code", **args)
        first, second = checked(revit)
        assert first["params"]["code"] == source
        assert second["params"]["code"] == helpers.catalogue.latest["Ft"].body + "\n" + source
        if fail_twice:
            assert result["code"] == "compile_failed" and not dry_runs(revit)
            assert result["uses_added"] == ["Ft"]
        else:
            assert result["uses_added"] == ["Ft"]
            if probe:
                assert dry_runs(revit) == [second["params"]]
            else:
                assert result["card"]["spec"]["save"]["uses"] == {"Ft": 1}


@pytest.mark.anyio
async def test_temporary_room_cleanup_requires_the_exact_package_pin(server, compiling, revit):
    helper = ITEMS["CircuitLoops"]
    # Wrap the tuple signature as a caller would so the line limit cannot mask the deletion check.
    statements = helper.body.replace(helper.signature, helper.signature.replace(", ", ",\n"), 1)
    assert not written_code._too_long(statements, probe=True)
    assert cards.careful_code(helper.body)
    assert written_code.probe_careful(helpers.Source(helper.body, ()))
    old = helpers.pinned(dict(LoopFrom=1, RoomLoops=1, CircuitLoops=1))[-1]
    assert hashlib.sha256(old.body.encode()).hexdigest() == (
        "95e361818ea3cd4383f033e84805e5c30dfa5242e4db06f637ea8045acea3c4f")
    assert written_code.probe_careful(helpers.Source("", (helper.model_copy(update={"version": 1}),)))
    assert written_code.probe_careful(helpers.Source("", (old.model_copy(update={"version": 2}),)))
    assert written_code.probe_careful(helpers.Source("", (helper.model_copy(update={"body": helper.body + " "}),)))
    async with connect(server()) as client:
        args = dict(TITLE, uses=["CircuitLoops"])
        assert (await call(client, "code", **args))["rolled_back"]
        assert helper.body in dry_runs(revit)[0]["code"]
        pasted = await call(client, "code", **dict(args, code=statements + "\nreturn 1;"))
        assert pasted["code"] == "helper_name_taken"
        for body in (statements.replace("CircuitLoops(", "LocalLoops("), "d.Delete(room.Id);", "d.Save();"):
            result = await call(client, "code", **dict(args, code=body + "\nreturn 1;"))
            assert result["code"] == "probe_refused"
        assert len(checked(revit)) == len(dry_runs(revit)) == 1
