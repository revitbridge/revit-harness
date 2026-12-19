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
from tests.fake_model import tool_turn
from tests.fake_revit import COMPILE_ERROR, FakeRevit
from tests.test_coder import handoff, models_file
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, REJECT, brief, monitored, reply
from tests.test_parameterize import param
from tests.test_probe import TITLE, dry_runs
from tests.test_generalize import ID, rewrite, wait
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


def test_monitor_effects_cover_every_shipped_model_edit():
    # Independent inventory of the model mutations in all versions, including
    # the LocationCurve setter and both temporary-room implementations.
    edits = {
        ("CircuitLoops", 1): {"write", "delete"},
        ("CircuitLoops", 2): {"write", "delete"},
        ("CopyBy", 1): {"write"},
        ("CopyToLevel", 1): {"write"},
        ("TryEach", 2): {"write"},
        ("DuplicateType", 1): {"write"},
        ("MoveBy", 1): {"write"},
        ("SetLocationCurve", 1): {"write"},
        ("SetSingleLayer", 1): {"write"},
        ("SetSingleLayer", 2): {"write"},
    }
    for key, item in helpers.catalogue.versions.items():
        source = helpers.Source("", helpers.catalogue.resolve([item.name], root=item))
        row = helpers.library(source.pins)[LIBRARY][-1]
        assert (row["name"], row["version"]) == key
        assert "body" not in row and row["sha256"] == SHIPPED_BODIES[key]
        assert tuple(row["effects"]) == helpers.catalogue.effects[key]
        assert set(row["effects"]) == edits.get(key, set()), key
        if re.search(r"\.(?:New\w+|CopyElements?|MoveElements?|Duplicate|Set\w*)\s*\(|\.Curve\s*=(?!=)", item.body):
            assert "write" in row["effects"], key
        if re.search(r"\.Delete\s*\(", item.body):
            assert "delete" in row["effects"], key
        if key in edits:
            assert row["returns"] == item.returns


def test_by_id_finds_literal_after_document_expression():
    for document in ("wall.Document", "Find(docs[i, j], other)", "Get(new[] { a, b })"):
        assert written_code.scene_literals(f"ById({document}, 316542)") == {1: ["316542"]}
        assert not written_code.scene_literals(f"ById({document}, id)")


def test_tuple_declaration_and_do_statement():
    assert helpers.identifiers("(double, double) Pt(int x) => (x, x); do Mm(1); while (again);") == ({"Mm"}, {"Pt"})


def test_published_v1_bodies_have_not_changed():
    bodies = "".join(helpers.catalogue.versions[name, 1].body for name in sorted(ORIGINAL))
    assert hashlib.sha256(bodies.encode()).hexdigest() == (
        "e02b91d3b7f8799f83dca0c6fbb099f6a1935aa905f889b282e58fbd4a1d3f9b")


def test_is_created_is_the_fixed_creation_check():
    from scripts import check_helpers

    item = ITEMS["IsCreated"]
    assert item.signature == "bool IsCreated(Element e)"
    assert item.summary == "True when Revit returned a valid element. The fixed check for a created element."
    assert item.body == item.signature + "\n{\n  return e != null && e.IsValidObject;\n}"
    assert hashlib.sha256(item.body.encode()).hexdigest() == SHIPPED_BODIES["IsCreated", 1]
    probe = check_helpers.request("IsCreated", "doc-1")
    assert "IsCreated(" in probe["code"] and "!IsCreated(null)" in probe["code"]
    assert helpers.catalogue.resolve(["TryEach"]) == (item, ITEMS["TryEach"])


def test_try_each_isolates_rows_and_records_hosts_without_mapping_warnings():
    from scripts import check_helpers

    item = ITEMS["TryEach"]
    assert item.signature == "Dictionary<string, object> TryEach<T>(Document d, IList<T> rows, Func<T, Element> make)"
    assert item.needs == ["IsCreated"]
    for phrase in ("sub-transaction per row", "valid element", "roll back", "list failed rows", "make", "throw"):
        assert phrase in item.summary
    body = item.body
    assert hashlib.sha256(body.encode()).hexdigest() == SHIPPED_BODIES["TryEach", 2]
    assert body.count("catch") == 1 and "Regenerate" not in body and "BoundingBox" not in body
    assert "BuiltInCategory" not in body
    assert body.index("d.GetWarnings()") < body.index("new SubTransaction(d)") < body.index("make(row)")
    assert "IsValidObject" not in body and "element == null" not in body
    assert body.index("make(row)") < body.index("!IsCreated(element)") < body.index(".Commit()") < body.index("created.Add(")
    assert body.index("catch") < body.index(".RollBack()") < body.rindex("d.GetWarnings()")
    assert "// Off by the owner's decision (2026-12-18): warnings are not mapped to rows." in body
    active = re.sub(r"//.*", "", body)
    assert all(token not in active for token in ("GetWarnings", "WarningKey", "indices", "warned"))
    for token in ("TransactionStatus.Started", "TransactionStatus.Committed", "FamilyInstance", ".Host",
                  "FAMILY_HOSTING_BEHAVIOR", '"wall", "floor", "ceiling", "roof", "face"', "GetFailingElements",
                  "GetFailureDefinitionId", "GetDescriptionText", "not_created", "exception", "row.ToString()"):
        assert token in body
    probe = check_helpers.request("TryEach", "doc-1")
    assert all(word in probe["code"] for word in ("return null", "throw", "GetElement", "TryEach"))
    assert '!result.ContainsKey("warned")' in probe["code"]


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


@pytest.mark.parametrize("version,digest", [
    (1, "99f02b90a44c53e8886456493171f9b50d2819d48e292c4d06573b627ebbc4eb"),
    (2, "deb55229c3c7625dcbfb8123d4d713a3cdf0d113a112d23ba7ae15504e5fb239"),
])
def test_saved_outer_boundary_keeps_its_original_union_probe(version, digest):
    pins = dict.fromkeys(["ElementSolids", "LinkedElements", "FaceLoops", "Ft", "Mm", "UnionStatus"], 1)
    source = helpers.Source("", helpers.pinned(dict(pins, OuterBoundary=version)))
    probe, outer = source.functions[-2:]
    assert hashlib.sha256(outer.body.encode()).hexdigest() == digest
    assert hashlib.sha256(probe.body.encode()).hexdigest() == (
        "f646e42eca948067b37f6c0f7b2e36ab1850c72fd34ad82e758a41878ca5e811")
    assert not written_code.probe_careful(source) and not written_code._probe_effect(source.code)


def test_previous_topology_helpers_remain_pinned():
    pins = dict.fromkeys(["ElementSolids", "LinkedElements", "FaceLoops", "Ft", "Mm", "LoopFrom", "JoinLoop"], 1)
    source = helpers.Source("", helpers.pinned(dict(pins, UnionStatus=2, OuterBoundary=3)))
    probe, outer = source.functions[-2:]
    assert hashlib.sha256(probe.body.encode()).hexdigest() == (
        "5cb90630f2336bc17279a5498539f44fed6a7c99129eb0d00442ce10a4148ada")
    assert hashlib.sha256(outer.body.encode()).hexdigest() == (
        "8df59729572c02bcaf3eb2a276508f362246cdde82b91484cb3acd9b433c4b27")


def test_previous_defaults_keep_their_whole_dependency_graph():
    pins = dict.fromkeys(["ElementSolids", "LinkedElements", "FaceLoops", "Ft", "Mm", "LoopFrom", "PlanFootprint"], 1)
    for saved in (dict(pins, UnionStatus=4, OuterBoundary=5), dict(LoopFrom=1, RoomLoops=1, CircuitLoops=2, JoinLoop=1, Ft=1),
                  dict(OffsetLoopEach=2, OffsetLoop=1, Ft=1), dict(OffsetLoopEachOn=1, OffsetLoopOn=1, Ft=1),
                  dict(BoundaryOffsetsMm=1, Mm=1), dict(BoundaryOffsetsMm=2, Mm=1, LoopRoles=1),
                  dict(OffsetLoopEach=4, OffsetLoopEachOn=3, OffsetLoopOn=1, Ft=1)):
        assert helpers.Source("", helpers.pinned(saved)).pins == saved


def test_pre_advice_boundary_and_offset_pins_keep_the_old_contracts():
    pins = dict.fromkeys(["ElementSolids", "LinkedElements", "FaceLoops", "Ft", "Mm"], 1)
    previous = helpers.pinned(dict(pins, PlanFootprint=2, UnionStatus=5, OuterBoundary=6))
    assert all("confidence" not in h.signature for h in previous)
    offsets = helpers.pinned(dict(OffsetLoopEach=3, OffsetLoopEachOn=2, OffsetLoopOn=1, Ft=1))
    assert "require equal offsets" in offsets[-2].body
    assert offsets[-1].body == ITEMS["OffsetLoopEach"].body


def test_previously_saved_footprint_helpers_remain_pinned_but_are_never_the_default():
    pins = dict.fromkeys(["ElementSolids", "LinkedElements", "FaceLoops", "Ft", "Mm", "LoopFrom", "JoinLoop", "PlanFootprint"], 1)
    probe, outer = helpers.pinned(dict(pins, UnionStatus=3, OuterBoundary=4))[-2:]
    assert hashlib.sha256(probe.body.encode()).hexdigest() == (
        "759b55f238feaeab4a14c24756a3790b453aef7a4ecdf7f51f51d86aa3bb54c7")
    assert hashlib.sha256(outer.body.encode()).hexdigest() == (
        "6566813e0fb59aa66158804b4486923eee0441fc3e5b0e5a67c8f30d6af250d9")
    for name in ITEMS:
        for item in helpers.catalogue.resolve([name]):
            assert "gapMm = 600" not in item.body
    for name in ("UnionStatus", "OuterBoundary"):
        h = ITEMS[name]
        assert "double? gapMm = null" in h.signature
        assert "List<object> skippedComponents, bool failed, string failure" in h.signature
        assert "600" not in h.summary + h.example + h.body


def test_circuit_sources_survive_reordering_and_describe_original_separators():
    from scripts import check_helpers as checks

    body = ITEMS["CircuitLoops"].body
    assert "bool mergeAcrossSeparation = false" in body
    for word in ("OST_RoomSeparationLines", "RevitLinkInstance", "linkElementId", "linkInstanceId", "category",
                 "CoreBoundary", "CoreCenter", "Finish", "Center", "locationText", "sourceCounts"):
        assert word in body
    assert body.index("bool complete =") < body.index("bool wallsOnly =") < body.index("if (mergeAcrossSeparation)")
    assert "Same(a.curve,edges[j].curve)" in body and "Evaluate(0.5,true)" in body
    assert body.index("!shared.Contains(k)") < body.index("JoinLoop(rim.") < body.index("joined.Select(")
    assert "sources[first] = ordered" in body and "merges.Add(" in body
    probe = checks.request("BoundaryOffsetsMm", "fixture")["code"]
    assert "mergeAcrossSeparation: true" in probe and "SpatialElementBoundaryLocation.Center" in probe
    assert "OffsetLoopEach(loop, mm)" in probe and "slab.Volume" in probe


@pytest.mark.parametrize("name", ["CircuitLoops", "BoundaryOffsetsMm"])
def test_circuit_probe_reads_committed_separators_and_checks_sources(name):
    from scripts import check_helpers as checks

    code = checks.request(name, "fixture")["code"]
    assert "NewRoomBoundaryLines" not in code and "OST_RoomSeparationLines" in code
    assert "lineIds.Length == 0 ? split" in code and "mergeAcrossSeparation: true" in code
    assert "split.reasons.Contains" in code and "SetEquals(after)" in code
    assert "m.loops.Length != m.lineIds.Length + 1" in code and "split.loops.Select(Area)" in code


def figure_sample(to, split=False):
    areas = [32.86, 14.26, 16.64, 42.16, 16.64, 17.82, 68.9137516] if to == "outer" else [30, 12, 15, 40, 15, 16, 65]
    return dict(complete=True, wallsOnly=not split, separationSegments=4 if split else 0, count=7, location="Center",
                locationText="loops are at the wall centre line", to=to, warnings=[], lineIds=[12, 34] if split else [],
                merged=[[1, 8, 9]] if split else [], reasons=[f"2 loops share a room separation line {i}." for i in (12, 34)] if split else [],
                beforeAreasM2=[10, 12, 15, 40, 15, 16, 65, 8, 12] if split else [30, 12, 15, 40, 15, 16, 65],
                centreAreasM2=[12, 30, 15, 40, 15, 16, 65], areasM2=areas)


@pytest.mark.parametrize("case,to", [("circuits", "centre"), ("wall_figures", "outer")])
@pytest.mark.parametrize("split", [True, False])
def test_circuit_areas_and_each_merge(case, to, split):
    from scripts import check_helpers as checks

    value = figure_sample(to, split)
    assert checks.matches(value, case)
    assert checks.matches(dict(value, areasM2=value["areasM2"][::-1]), case)
    for key, bad in [("complete", False), ("wallsOnly", split), ("separationSegments", 2), ("location", "Finish"),
                     ("count", 8), ("merged", [[1, 1, 2]]), ("merged", [[1, 8]]), ("lineIds", [1, 1]),
                     ("reasons", ["2 loops share a room separation line 1234."]), ("warnings", ["unresolved"]),
                     ("beforeAreasM2", []), ("centreAreasM2", [14, 28, 15, 40, 15, 16, 65]),
                     ("areasM2", value["areasM2"][:-1]), ("areasM2", value["areasM2"][:-1] + [68.92 * 1.0051])]:
        assert checks.difference(dict(value, **{key: bad}), case).startswith("value." + key)
    if split:
        assert not checks.matches(dict(value, merged=[[1, 8], [2, 9]]), case)
        assert not checks.matches(dict(value, lineIds=[12, 345]), case)


def test_no_separators_reports_each_merge_as_not_run(monkeypatch, runner, capsys):
    from scripts import check_helpers as checks

    class Service:
        async def code(self, req):
            to = "centre" if req["task"].endswith("CircuitLoops") else "outer"
            execution = dict(success=True, rolled_back=True,
                             result=dict(checkDoc="doc", year="2026", value=figure_sample(to)))
            yield dict(event="turn_completed", data=dict(state="answered", execution=execution))

    names = ("CircuitLoops", "BoundaryOffsetsMm")
    monkeypatch.setattr(checks, "CHECKS", {n: checks.CHECKS[n] for n in (*names, "OuterBoundary")})
    monkeypatch.setattr(helpers.catalogue, "latest", checks.CHECKS)
    for key in ("EXTRA", "SETUP", "CASES"):
        monkeypatch.setattr(checks, key, {})
    assert runner.run(checks.run(Service())) == 0
    lines = capsys.readouterr().out.splitlines()
    for name in names:
        assert any(line.startswith(f"PASS {name} ") for line in lines)
        assert f"NOT RUN {name}:merge no room separation line in the project" in lines
        assert not any(line.startswith(f"PASS {name}:merge") for line in lines)


def test_any_plane_offsets_follow_winding_and_widths_come_from_the_right_document():
    from scripts import check_helpers as checks

    for name in ("OffsetLoopOn", "OffsetLoopEachOn"):
        body = ITEMS[name].body
        for fragment in ("loop.IsOpen()", "loop.HasPlane()", "normal ?? axis", "normal.IsZeroLength()",
                         "normal.CrossProduct(axis)", "loop.IsCounterclockwise(normal)", "CurveLoop.CreateViaOffset"):
            assert fragment in body
        assert name in ITEMS[name[:-2]].summary
        assert "parallel" in checks.CHECKS[name][0] and ".Flip()" in checks.CHECKS[name][0]
    body = ITEMS["BoundaryOffsetsMm"].body
    assert "GetLinkDocument()?.GetElement(linked)" in body and "warnings?.Add" in body
    assert '"outer" => 1, "centre" => 0, "inner" => -1' in body and "sign * Mm(wall.Width) / 2 : 0" in body
    assert "face.FaceNormal" in checks.CHECKS["OffsetLoopOn"][0]
    assert "OfType<Arc>()" in checks.CHECKS["OffsetLoopEachOn"][0]


@pytest.mark.anyio
async def test_storey_helpers_compile_and_list(server, compiling, revit):
    async with connect(server()) as client:
        tools = await call(client, "tools", kind="helpers", names=sorted(STOREY))
        assert {r["name"] for r in tools["tools"]} == STOREY
        code = ("var a = LevelByName(document, \"A\"); var b = LevelByName(document, \"B\");\n"
                "var ids = CopyToLevel(document, LevelElements(document, a), a, b);\n"
                "return TopsNotAtALevel(document, ids);")
        result = await call(client, "code", probe=True, task="Check the copied storey", code=code)
        assert result.get("rolled_back"), result
        for name in STOREY:
            assert ITEMS[name].revit == 2024 and ITEMS[name].body in checked(revit)[0]["params"]["code"]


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


def test_storey_probes_skip_missing_fixture(monkeypatch, runner, capsys):
    from scripts import check_helpers as checks

    reason = "Need two distinct levels with elements on the lower level."
    seen = []

    class Service:
        async def code(self, req):
            name = req["uses"][0]
            assert req["probe"] and name in STOREY and reason in req["code"]
            seen.append(name)
            execution = dict(success=True, rolled_back=True, result=dict(checkDoc="doc", value=dict(skip=reason)))
            yield dict(event="turn_completed", data=dict(state="answered", execution=execution))

    monkeypatch.setattr(checks, "CHECKS", {n: checks.CHECKS[n] for n in (*STOREY, "OuterBoundary")})
    monkeypatch.setattr(helpers.catalogue, "latest", checks.CHECKS)
    monkeypatch.setattr(checks, "EXTRA", {})
    monkeypatch.setattr(checks, "SETUP", {})
    assert runner.run(checks.run(Service())) == 0
    assert sorted(seen) == sorted(STOREY)
    output = capsys.readouterr().out
    assert all(f"NOT RUN {name} {reason}" in output for name in STOREY)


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
    (tmp_path / "Program.cs").write_text(code, encoding="utf-8")
    run = subprocess.run([dotnet, "run"], cwd=tmp_path, capture_output=True, encoding="utf-8", errors="replace",
                         env=env, timeout=60)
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


def test_collinear_offsets_and_non_overlapping_fixture_checks():
    from scripts import check_helpers as checks

    assert "OffsetLoopEachOn(loop, mm, XYZ.BasisZ)" in ITEMS["OffsetLoopEach"].body
    assert "Collinear edges" in helpers.catalogue.versions["OffsetLoopEachOn", 3].body
    for name in ("OffsetLoopEach", "OffsetLoopEachOn"):
        code = checks.CHECKS[name][0]
        assert "100,0" in code and f"{name}(split,widths" in code and "stepped.Count() != 6" in code
    req = checks.request("non_overlapping_slabs", "-2147483648")
    source = helpers.Source(req["code"], helpers.catalogue.resolve(req["uses"]))
    assert req["probe"] and len(source.code) <= cards.COMBINED_CHARS
    assert sandbox.review(source.code) == (True, []) and not written_code.probe_careful(source)
    assert not written_code._too_long(source.body, probe=True) and not written_code._probe_effect(source.code)
    assert helpers.identifiers(source.body)[0] <= set(req["uses"])
    for part in ("SpatialElementBoundaryLocation.Center", '"exterior",c.loops', "SlabRegions(", "TilingCheck(",
                 "t.tiles", "t.outlineM2", "t.areasM2", 'RegionBoolean(a,b,"intersect")'):
        assert part in source.body
    value = dict(shared=18, tiles=True, areasM2=[10] * 7, outlineM2=70.01, overlapsM2=[0] * 21)
    assert checks.matches(value, "slabs")
    assert checks.matches(value | dict(overlapsM2=[0.000099] * 21), "slabs")
    for changes in (dict(shared=0), dict(tiles=False), dict(tiles=1), dict(areasM2=[10] * 6), dict(outlineM2=70.011),
                    dict(overlapsM2=[0] * 20), dict(overlapsM2=[0] * 20 + [0.0001]), dict(overlapsM2=[-0.001] * 21),
                    dict(overlapsM2=[0.01] * 3 + [0] * 18), dict(areasM2=[float("nan")] * 7)):
        assert not checks.matches(value | changes, "slabs")


@pytest.mark.anyio
async def test_slab_checks_fit_as_rollback_probes(server, compiling, revit):
    from scripts import check_helpers as checks

    async with connect(server()) as client:
        for name in ("SlabRegions", "non_overlapping_slabs"):
            req = checks.request(name, "-2147483648")
            result = await call(client, "code", **req)
            assert result.get("rolled_back") is True, result
            assert dry_runs(revit)[-1]["code"] == helpers.Source(req["code"], helpers.catalogue.resolve(req["uses"])).code


def test_room_sources_follow_tolerant_joins_and_offsets_explain_holes():
    room, offsets = ITEMS["RoomLoops"], ITEMS["BoundaryOffsetsMm"]
    assert "JoinLoop(input.Select(s => s.curve), 0.1)" in room.body and "LoopFrom(" not in room.body
    assert "loop.Select(c => input.Single" in room.body and "LoopRoles(loops)" in room.body
    assert "List<bool> outerLoop" in room.signature and "bool outerLoop" in offsets.signature
    assert "LoopRoles(loops)[loopIndex]" in offsets.body
    for text in (offsets.summary, offsets.returns):
        assert "own interior" in text and "toward the room for a hole" in text
    assert "nested links" in ITEMS["LinkedElements"].summary


def test_boundary_reads_all_bottom_faces_and_keeps_one_pre_bridge_status():
    body = ITEMS["UnionStatus"].body
    assert "No horizontal bottom face" in body and "Bottom face has no edge loops" in body
    assert ".First()" not in body
    assert "Math.Abs(f.Origin.Z-z) < 1e-6" in body and "FaceLoops(faces[k])" in body
    assert "e.face != face" in body and "e.a.DistanceTo(b)" in body and "e.b.DistanceTo(a)" in body
    assert "CurveLoop.Create(chain)" in body and "Tessellate()" in body and "Math.Abs(twice)" in body
    assert "Inside(main.points,i)" in body and "Contains(plan,samples[i])" in body
    assert "Contains(main.points,x.points[0])" in body
    assert "Scan(rings,y)" in body and "(xs[0]+xs[1])/2" in body
    assert "e.LevelId == level.Id" not in body and "t.OfPoint(b).Z <= z + tol" in body
    assert body.index("x.group.All(i=>Inside(y.points,i))") < body.index("main.loop.ToArray()")
    assert "Crossings(main.points,a-prev*eps,cap.Direction)" in body
    assert body.index("string status = Read()") < body.index("options.OrderBy(x=>x.mm)") < body.index("!Read()")
    for key in ("preliminary", "finalStatus", "ring ="):
        assert key not in body + ITEMS["OuterBoundary"].body
    assert 'simple && status == "enclosed" && skipped.Count == 0 && skippedComponents.Count == 0' in body
    assert "probe.complete" in ITEMS["OuterBoundary"].body


def test_enclosure_needs_an_inner_ring_and_no_free_ends_on_each_read():
    from scripts import check_helpers as checks

    body = ITEMS["UnionStatus"].body
    decision = body[body.index("bool Read()"):body.index("string status = Read()")]
    assert "x.ccw != main.ccw" in decision and "main.holes.Count == 0" in decision
    assert "open.Add(main.u)" in decision and "open.Add(owner[end.index])" in decision
    band = boundary_sample("band")
    assert checks.matches(band, "band")
    assert band["confidence"] == "undetermined" and band["before"]["confidence"] == "simple"
    assert not checks.matches(dict(band, before=dict(band["before"], confidence="undetermined")), "band")
    assert band["numbers"]["freeEnds"] == 0 and not band["gaps"]
    for field, wrong in (("status", "enclosed"), ("complete", True), ("failed", False), ("outerCount", 1),
                         ("columns", ["42", "42"]), ("skippedComponents", [])):
        assert not checks.matches(dict(band, **{field: wrong}), "band")
    enclosed = boundary_sample("enclosed")
    enclosed["components"][0]["innerRings"] = 0
    assert checks.difference(enclosed, "enclosed").startswith("value.components.innerRings")
    assert "NewFamilyInstance" in checks.COLUMN_GAP and checks.COLUMN_GAP.index("NewFamilyInstance") < checks.COLUMN_GAP.index("DisallowWallJoinAtEnd")


def test_read_omissions_are_visible_even_when_an_outline_remains():
    from scripts import check_helpers as checks

    body = ITEMS["UnionStatus"].body
    for reason in ("256 pieces", "2048 vertices", "no bounding box", "invalid base", "footprint: ", "intersection: "):
        assert reason in body
        assert not checks.matches(dict(boundary_sample("enclosed"), unread=["42: " + reason]), "enclosed")
    assert "failed && unread.Count > 0" in body and 'string.Join("; ",unread)' in body
    assert "components.Count == 1 && innerRings == 1 && unread.Count == 0" in body
    assert "probe.failure,probe.unread" in ITEMS["OuterBoundary"].body


def test_link_omissions_are_reported_once_across_categories():
    body = ITEMS["LinkedElements"].body
    boundary = ITEMS["UnionStatus"].body
    assert boundary.index("includeLinks ? LinkedElements(d,c,c == cats[0] ? unread : null)") < boundary.index("yield return")
    assert "type.IsNestedLink" in body and 'id + ": nested link"' in body
    assert 'doc == null) { unread?.Add(id + ": unloaded link"); continue;' in body
    assert "child in Links(doc)" in body and 'id + ":" + child.Id.Value + ": nested link"' in body
    assert body.index("type.IsNestedLink") < body.index("doc == null") < body.index("link.GetTotalTransform()")
    assert "yield return" not in body and body.index("child in Links(doc)") < body.index("return direct.SelectMany")


def test_open_components_exclude_only_their_own_loops_and_voids_after_any_merges():
    body = ITEMS["UnionStatus"].body
    assert "outer.Count == 1" not in body
    assert "open.Add(owner[end.index])" in body
    assert body.index("owner[k] = u") < body.index("var skippedComponents =")
    assert "ids = Ids(u)" in body and "owner[p.i] == u || owner[p.j] == u" in body
    filtered = body.index("outer.Where(x=>!open.Contains(x.u)")
    for step in ("outer.SelectMany(x=>x.holes)", "bool failed = unite != null && outer.Count == 0", "outer.Sum(o=>o.areaM2)"):
        assert filtered < body.index(step)
    assert "pending.Select(p=>p.gap)" in body and "used.Where(i=>!open.Contains(owner[i]))" in body
    assert '["gaps"]=gaps.Select' in body and "p.mm" in body
    assert "probe.skippedComponents,probe.failed,probe.failure" in ITEMS["OuterBoundary"].body


def test_bridge_limit_is_optional_finite_and_inclusive_and_each_gap_is_reported():
    body = ITEMS["UnionStatus"].body
    assert "gapMm is double limit && (!(limit >= 0) || double.IsInfinity(limit))" in body
    guard = body.index("!gapMm.HasValue || mm > gapMm.Value || row.a == row.b")
    assert guard < body.index("LeaveOpen(); continue;") < body.index("var bridge =") < body.index("bridges.Add(row)")
    assert "gapMm: gapMm" in ITEMS["OuterBoundary"].body
    assert "details.Add(" in body and "shortest {details[0]}, longest {details[count-1]}" in body
    assert "model's perimeter is open" in body and "designer's instruction and a length" in body


def test_contact_tolerance_cannot_silently_join_nearby_perimeters():
    body = ITEMS["UnionStatus"].body
    assert "bool touch = dist <= coincident" in body
    assert "if (touch) { adjacency" in body
    assert "if (dist > coincident) options.Add" in body
    assert "JoinLoop(" not in body and "while (end.DistanceTo(first.a) > coincident)" in body
    assert "e.a.DistanceTo(end) <= coincident" in body and "CurveLoop.Create(chain)" in body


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


def test_clean_fixture_uses_unique_wall_level_and_independent_room_outline():
    from scripts import check_helpers as checks

    assert set(checks.SETUP) == {"room_reference"}
    for name in ("UnionStatus", "room_reference", *checks.BOUNDARIES):
        code = checks.request(name, "fixture", ROOM_REFERENCE)["code"]
        assert "WallKind.Basic" in code
        if name in checks.BOUNDARIES:
            assert "w.LevelId.Value != 23L" in code and "w == null" in code
        else:
            assert "GroupBy(w => w.LevelId).OrderByDescending(g => g.Count())" in code
            assert "groups[0].Count() == groups[1].Count()" in code and "Tie for most basic walls" in code
        assert "typeof(Floor)" not in code and ".Single(" not in code and ".First(" not in code
    req = checks.request("room_reference", "fixture")
    source = helpers.Source(req["code"], helpers.catalogue.resolve(req["uses"]))
    assert req["probe"] and source.pins == dict(dict.fromkeys(
        ["LoopFrom", "JoinLoop", "FaceLoops", "Ft", "OffsetLoop", "Mm", "LoopRoles"], 1), RoomLoops=2, CircuitLoops=2)
    assert not written_code._too_long(source.body, probe=True) and len(source.code) <= cards.COMBINED_CHARS
    assert sandbox.review(source.code) == (True, [])
    assert not written_code.probe_careful(source) and not written_code._probe_effect(source.code)
    assert "CircuitLoops(document, level, SpatialElementBoundaryLocation.Center)" in source.body
    assert "CreateExtrusionGeometry" in source.body and "BooleanOperationsType.Union" in source.body
    assert "FaceLoops(bottoms[0]).OrderByDescending(Area)" in source.body
    assert "rooms.sources" in source.body and "outline.Any(edge => edge.Distance(mid)" in source.body
    assert "walls.Where(w => exterior.Contains(w.Id)).Select(w => w.Width)" in source.body
    assert "widths.Length != 1" in source.body and "different widths" in source.body
    assert "OffsetLoop(outline, Mm(widths[0] / 2))" in source.body and "Area(outside) * 0.09290304" in source.body
    with pytest.raises(ValueError, match="exteriorIds"):
        checks.request("deleted_wall", "fixture", dict(ROOM_REFERENCE, exteriorIds=["1"]))


def test_curve_info_revit_2026_literals_and_original_tolerance():
    from scripts import check_helpers as checks

    actual = {"kind": "arc", "start": [304.8, 0.0, 0.0], "end": [-304.8, -3.0351961143138217e-14, 0.0],
              "mid": [-1.5175980571569108e-14, 304.79999999999995, 0.0],
              "centre": [0.0, -3.383959779057477e-14, 0.0], "radius": 304.8, "length": 957.557440814169}
    expected = checks.CHECKS["CurveInfo"][2]
    assert checks.matches(actual, expected) and checks.matches("arc", "arc")
    assert checks.matches(["wall", "probe", "enclosed"], ["wall", "probe", "enclosed"])
    assert checks.difference(dict(actual, kind="line"), expected) == 'value.kind expected "arc", actual "line"'
    actual["mid"][0] = 0.000002
    assert checks.difference(actual, expected) == "value.mid[0] expected 0, actual 2e-06"
    assert not checks.matches(True, 1)


def boundary_sample(case):
    if case == "deleted":
        gaps = [dict(a="42", b="43", lengthMm=800), dict(a="44", b="45", lengthMm=1800)]
        summary = "2 gaps, shortest 800 mm between elements 42 and 43, longest 1800 mm between elements 44 and 45"
    elif case in ("shortened", "bridged"):
        gaps = [dict(a="42", b="43", lengthMm=424.264)]
        summary = "1 gap, shortest 424.26 mm between elements 42 and 43, longest 424.26 mm between elements 42 and 43"
    elif case in ("straight", "core"):
        gaps = [dict(a="42", b="43", lengthMm=400)]
        summary = "1 gap, shortest 400 mm between elements 42 and 43, longest 400 mm between elements 42 and 43"
    else:
        gaps = []
        summary = "0 measured gaps"
    failed = case in ("shortened", "deleted", "band", "core")
    status = "open" if gaps or failed else "enclosed"
    failure = (f"The model's perimeter is open ({summary}) and closing gaps requires the designer's instruction and a length."
               if failed else "")
    ids = ["42", "43", "44", "45"]
    numbers = dict(attempted=13, done=13, skipped=0, bottomFaces=3, seamEdges=4, loopCount=1 if failed else 2,
                   footprints=[dict(id="42", footprint="top", partialTop=False, cutAtBottom=True, byBox=False)], elementsCutAtBottom=1,
                   outside=0, roomsM2=80, outerM2=0 if failed else 100, areasM2=[] if failed else [100], voidsM2=[],
                   hullM2=105, gridDifferencePct=None if failed else -0.3, elapsedMs=12.5, freeEnds=2 * len(gaps),
                   gaps=[dict(a=g["a"], b=g["b"], mm=g["lengthMm"]) for g in gaps])
    components = [dict(ids=ids, count=len(ids), innerRings=0 if failed else 1 if case == "straight" else 7)]
    skipped = [dict(ids=ids, gaps=gaps)] if failed else []
    extra = {}
    if case == "core":
        core = ["51", "52", "53", "54"]
        extra["coreIds"] = core
        components.append(dict(ids=core, count=4, innerRings=1))
        skipped.append(dict(ids=core, gaps=[], reason="inside an open perimeter"))
        numbers["loopCount"] = 3
    if case == "band":
        extra["before"] = dict(status="enclosed", confidence="simple", complete=True, failed=False, advice="")
    if case == "probe":
        status = "not united: use OuterBoundary for the outline"
        numbers.update(attempted=0, done=0)
        extra.update(remaining=[], gapCount=0)
    advice = ("The outline was computed but on a level with interior partitions or several parts this helper cannot tell a "
              "missing exterior span from a designed recess, so check the outline against the walls before using it, "
              "or use room or circuit loops. For unclear cases, see guide defaults.")
    return dict(status=status, components=components, confidence="simple" if case == "straight" else "undetermined",
                advice="" if case == "straight" else advice, complete=False, skipped=[], unread=[], columns=ids[:2],
                columnId="42", columnByBox=False, used=[] if failed else [{"id": "42", "byBox": False}],
                failed=failed, failure=failure, outerCount=0 if failed else 1,
                skippedComponents=skipped,
                gaps=gaps if failed else [], bridges=gaps if case in ("bridged", "straight") else [],
                verticesMm=ROOM_REFERENCE["verticesMm"], expectedVerticesMm=ROOM_REFERENCE["verticesMm"],
                referenceM2=100.0, numbers=numbers, **extra)


def test_partitioned_fixture_keeps_the_outline_but_needs_a_check():
    from scripts import check_helpers as checks

    body = ITEMS["UnionStatus"].body
    assert "innerRings += inner.Count" in body and "outside = innerRings = 0" in body
    assert 'simple ? "simple" : "undetermined"' in body
    assert "probe.confidence,probe.advice" in ITEMS["OuterBoundary"].body
    for name in ("UnionStatus", "OuterBoundary"):
        assert all(key in ITEMS[name].signature for key in ("string confidence", "string advice", "bool complete"))
    value = boundary_sample("enclosed")
    assert checks.matches(value, "enclosed") and value["advice"] in body
    for key, wrong in (("confidence", "simple"), ("complete", True), ("advice", ""), ("verticesMm", []), ("outerCount", 0)):
        assert not checks.matches(dict(value, **{key: wrong}), "enclosed")
    simple = boundary_sample("straight")
    assert checks.matches(simple, "straight")
    assert not checks.matches(dict(simple, confidence="undetermined"), "straight")
    assert not checks.matches(dict(simple, components=simple["components"] * 2), "straight")


def test_contact_probe_reports_no_gaps_or_failure_without_union():
    from scripts import check_helpers as checks

    body = ITEMS["UnionStatus"].body
    assert "var mid = (a+b)*0.5" in body
    assert body.index("rings.Count(r=>Contains(r,mid))%2 == 1") < body.index("ends.Add(")
    value = boundary_sample("probe")
    probe = body[body.index("if (unite == null)"):body.index("options.Add(")]
    assert probe.index(value["status"]) < probe.index("ends.Clear();")
    assert checks.matches(value, "probe")
    for key, wrong in (("failed", True), ("failure", "open"), ("status", "enclosed"), ("skippedComponents", [{}]),
                       ("gapCount", 1), ("remaining", [{}]), ("complete", True)):
        assert not checks.matches(dict(value, **{key: wrong}), "probe")
    assert not checks.matches(dict(value, numbers=dict(value["numbers"], gaps=[{}])), "probe")


def test_core_inside_an_open_perimeter_is_reported_and_excluded():
    from scripts import check_helpers as checks

    body = ITEMS["UnionStatus"].body
    assert body.index("Hull(Vertices(Members(u)))") < body.index("x.points.All(p=>Contains(hull,p))")
    assert body.index("open.Add(x.u)") < body.index('reason = "inside an open perimeter"') < body.index("bool failed =")
    value = boundary_sample("core")
    assert checks.matches(value, "core")
    band, core = value["skippedComponents"]
    for key, wrong in (("failed", False), ("outerCount", 1), ("used", [dict(id="51")]),
                       ("skippedComponents", [band]), ("skippedComponents", [band, dict(core, reason="open")]),
                       ("skippedComponents", [band, dict(core, ids=band["ids"])])):
        assert not checks.matches(dict(value, **{key: wrong}), "core")


@pytest.mark.parametrize("case", ["enclosed", "shortened", "bridged", "deleted", "column"])
def test_boundary_comparison_identifies_failed_measurement(case):
    from scripts import check_helpers as checks

    value = boundary_sample(case)
    assert checks.matches(value, case)
    value["numbers"]["done"] = 12
    assert checks.difference(value, case) == "value.numbers.attempted expected 12, actual 13"
    value["numbers"]["done"] = 13
    if case in ("shortened", "bridged"):
        value["numbers"]["gaps"][0]["mm"] = 200
        assert checks.difference(value, case) == 'value.numbers.gaps[0].mm expected "424 +/- 5", actual 200'
    elif case == "deleted":
        value["gaps"] = []
        assert checks.difference(value, case).startswith("value.gaps.length expected")
    elif case == "column":
        value["used"] = []
        assert checks.difference(value, case).startswith("value.used expected")
    else:
        value["numbers"]["outerM2"] = 100.6
        value["numbers"]["areasM2"] = [100.6]
        assert checks.difference(value, case) == 'value.numbers.outerM2 expected "100.0 +/- 0.5%", actual 100.6'


@pytest.mark.parametrize("key,wrong", [
    ("freeEnds", 7), ("gaps", [{"mm": 2392.3}]), ("outside", 1), ("bottomFaces", 0),
    ("elementsCutAtBottom", 2), ("footprints", []), ("seamEdges", -1), ("loopCount", None), ("areasM2", [80, 20]),
])
def test_enclosed_boundary_rejects_spurious_gaps_or_bad_outline_counts(key, wrong):
    from scripts import check_helpers as checks

    value = boundary_sample("enclosed")
    value["numbers"][key] = wrong
    assert checks.difference(value, "enclosed").startswith(f"value.numbers.{key} expected")


def test_bridged_outline_stays_open_and_incomplete_with_original_area_tolerance():
    from scripts import check_helpers as checks

    value = boundary_sample("bridged")
    assert checks.matches(value, "bridged")
    assert checks.difference(dict(value, complete=True), "bridged") == "value.complete expected false, actual true"
    assert checks.difference(dict(value, gaps=[{"lengthMm": 424}]), "bridged").startswith("value.gaps expected")
    for bridges in ([], value["bridges"] * 2, [dict(value["bridges"][0], lengthMm=425)]):
        assert checks.difference(dict(value, bridges=bridges), "bridged").startswith("value.bridges")
    value["numbers"].update(outerM2=101, areasM2=[101])
    assert checks.matches(value, "bridged")
    value["numbers"].update(outerM2=101.01, areasM2=[101.01])
    assert checks.difference(value, "bridged") == 'value.numbers.outerM2 expected "100.0 +/- 1.0%", actual 101.01'


@pytest.mark.parametrize("case", ["straight", "bridged"])
def test_bridged_outline_checks_turns_in_both_directions_even_if_area_matches(case):
    from scripts import check_helpers as checks

    body = ITEMS["UnionStatus"].body
    assert "p,q,t,s" in body and "Turn(q,t)" in body and "Turn(p,s)" in body and "Ft(10)" not in body
    value = boundary_sample(case)
    a, b, c, d = value["verticesMm"]
    for same in ([b, c, d, a], [a, d, c, b], [a, [25, 0], b, c, d]):
        assert checks.matches(dict(value, verticesMm=same), case)
    for wrong in (None, [], [a, c, b, d], [[0, 50], [50, 0], b, c, d], [a, [100, 20], [200, 20], b, c, d]):
        assert checks.difference(dict(value, verticesMm=wrong), case).startswith("value.verticesMm")


def test_straight_bridge_fills_unjoined_corners_and_rejects_a_notch_away_from_the_gap():
    from scripts import check_helpers as checks

    code = checks.request("straight_bridged", "fixture", ROOM_REFERENCE)["code"]
    assert "right = left + Ft(400), w = type.Width/2;" in code and "CloseRing(w);" in code
    assert "Side(P(40,-overhang),P(40,30+overhang))" in code and "Side(P(0,30+overhang),P(0,-overhang))" in code
    value = boundary_sample("straight")
    a, b, c, d = value["verticesMm"]
    value["verticesMm"] = [a, b, c, [100, d[1]], [100, d[1]-100], [0, d[1]-100]]
    assert checks.difference(value, "straight").startswith("value.verticesMm")


@pytest.mark.parametrize("case", ["shortened", "deleted"])
def test_unbridged_fixture_requires_failure_no_outline_and_every_measured_gap(case):
    from scripts import check_helpers as checks

    value = boundary_sample(case)
    failure, gaps = value["failure"], value["gaps"]
    for key, wrong in (("failed", False), ("complete", True), ("outerCount", 1), ("bridges", gaps),
                       ("gaps", gaps[:-1]), ("failure", ""), ("failure", failure.replace("length", "")),
                       ("failure", failure.replace("42", "99")), ("failure", failure.replace("longest", "")),
                       ("skippedComponents", []), ("skippedComponents", [dict(ids=["42"], gaps=gaps)]),
                       ("skippedComponents", [dict(ids=value["components"][0]["ids"], gaps=gaps[:-1])])):
        assert checks.difference(dict(value, **{key: wrong}), case).startswith("value." + key)
    for key, wrong in (("outerM2", 12), ("areasM2", [12]), ("voidsM2", [1])):
        numbers = dict(value["numbers"], **{key: wrong})
        assert checks.difference(dict(value, numbers=numbers), case).startswith("value.numbers." + key)


def test_deleted_wall_may_split_components_but_each_gap_must_name_both_ends():
    from scripts import check_helpers as checks

    value = boundary_sample("deleted")
    value["skippedComponents"] = [dict(ids=ids, gaps=value["gaps"]) for ids in (["42", "44"], ["43", "45"])]
    assert checks.matches(value, "deleted")
    assert not checks.matches(dict(value, failure=value["failure"].replace("1800", "1801")), "deleted")
    value["numbers"]["gaps"][1].pop("b")
    assert checks.difference(value, "deleted").startswith("value.numbers.gaps[1] expected")


def test_column_box_fallback_is_reported_for_the_matching_id():
    from scripts import check_helpers as checks

    value = dict(boundary_sample("column"), columnByBox=True)
    assert checks.difference(value, "column").startswith("value.used expected")
    value["used"] = [{"id": "42", "byBox": True}]
    assert checks.matches(value, "column")


def test_complete_fixture_cannot_hide_a_skipped_union_step():
    from scripts import check_helpers as checks

    value = boundary_sample("enclosed")
    value["numbers"].update(done=12, skipped=1)
    assert checks.difference(value, "enclosed") == "value.numbers.skipped expected 0, actual 1"


@pytest.mark.parametrize("mode", ["pass", "fail", "mixed_widths", "rollback_failed"])
def test_boundary_runner_prints_measurements_or_skip_reason(mode, monkeypatch, runner, capsys):
    from scripts import check_helpers as checks

    reason = "Exterior walls on the room outline have different widths."
    called = []

    def result(name):
        called.append(name)
        if name == "room_reference":
            value = {"skip": reason} if mode in ("mixed_widths", "rollback_failed") else ROOM_REFERENCE
        else:
            value = boundary_sample((checks.CHECKS | checks.CASES)[name][2])
            if mode == "fail":
                value["status"] = "empty"
        return {"state": "answered", "execution": {"success": True, "rolled_back": mode != "rollback_failed",
                "result": {"checkDoc": "fixture", "year": "2026", "value": value}}}

    class Service:
        harness = object()

        async def code(self, req):
            yield {"event": "turn_completed", "data": result(req["task"].split()[-1])}

    async def deleted(harness, document_id, reference):
        assert document_id == "fixture" and reference == ROOM_REFERENCE
        return result("deleted_wall")

    async def no_wait(seconds):
        pass

    monkeypatch.setattr(checks, "deleted_wall", deleted)
    monkeypatch.setattr(checks.asyncio, "sleep", no_wait)
    monkeypatch.setattr(checks, "EXTRA", {})
    monkeypatch.setattr(checks, "CHECKS", {"OuterBoundary": checks.CHECKS["OuterBoundary"]})
    monkeypatch.setattr(helpers.catalogue, "latest", {"OuterBoundary": ITEMS["OuterBoundary"]})
    assert runner.run(checks.run(Service())) == int(mode in ("fail", "rollback_failed"))
    lines = capsys.readouterr().out.splitlines()
    if mode == "rollback_failed":
        assert called == ["room_reference"]
        assert "  execution.rolled_back expected true, actual false" in lines
        assert not any(line.startswith("NOT RUN") for line in lines)
    elif mode == "mixed_widths":
        assert called == ["room_reference"]
        assert all(f"NOT RUN {name} {reason}" in lines for name in checks.BOUNDARIES)
    else:
        assert called == ["room_reference", "OuterBoundary", *checks.CASES]
        for name in checks.BOUNDARIES:
            line = next(line for line in lines if line.startswith(mode.upper() + " " + name + " "))
            row = json.loads(line.split(" ", 2)[2])
            assert {"status", "confidence", "complete", "advice", "components", "gaps", "bridges", "referenceM2",
                    "skippedComponents", "failed", "failure"} <= row.keys()
            assert {"attempted", "done", "skipped", "gaps", "outerM2", "gridDifferencePct", "elapsedMs"} <= row["numbers"].keys()
            assert {"bottomFaces", "seamEdges", "loopCount", "footprints", "elementsCutAtBottom"} <= row["numbers"].keys()
            failed = name in ("shortened_corner", "deleted_wall", "missing_span_between_columns", "core_inside_open_perimeter")
            assert row["failed"] is failed and row["referenceM2"] == 100
            assert row["numbers"]["outerM2"] == (0 if failed else 100)
            if name == "shortened_corner_bridged":
                assert row["bridges"][0]["lengthMm"] == 424.264
            elif failed:
                assert not row["bridges"] and row["skippedComponents"][0]["gaps"] == row["gaps"]
        assert sum(line.startswith("  value.status expected") for line in lines) == (len(checks.BOUNDARIES) if mode == "fail" else 0)


def test_copy_by_checks_perpendicular_horizontal_shift_and_unchanged_height():
    from scripts import check_helpers as checks

    code, _, expected = checks.CHECKS["CopyBy"]
    assert "LocationCurve(w) is Line" in code and "XYZ.BasisZ.CrossProduct(" in code
    assert "CopyBy(document, wall.Id, 500 * normal.X, 500 * normal.Y, 0)" in code
    assert "Mm(shift.DotProduct(normal)), Mm(shift.Z)" in code and expected == [500, 0]


@pytest.mark.parametrize("rolled_back", [True, False])
def test_absent_link_is_never_a_pass(rolled_back, monkeypatch, runner, capsys):
    from scripts import check_helpers as checks

    reason = "not verified: no link in the project"
    assert reason in checks.CHECKS["LinkedElements"][0]

    class Service:
        async def code(self, req):
            execution = dict(success=True, rolled_back=rolled_back,
                             result=dict(checkDoc="doc", year="2026", value=dict(skip=reason)))
            yield dict(event="turn_completed", data=dict(state="answered", execution=execution))

    monkeypatch.setattr(checks, "CHECKS", {n: checks.CHECKS[n] for n in ("LinkedElements", "OuterBoundary")})
    monkeypatch.setattr(helpers.catalogue, "latest", checks.CHECKS)
    monkeypatch.setattr(checks, "EXTRA", {})
    monkeypatch.setattr(checks, "SETUP", {})
    assert runner.run(checks.run(Service())) == int(not rolled_back)
    text = capsys.readouterr().out
    assert "PASS LinkedElements" not in text
    assert ("NOT RUN LinkedElements " + reason in text) == rolled_back
    assert ("FAIL LinkedElements" in text) != rolled_back


@pytest.mark.anyio
async def test_experimental_rows_and_process_usage(server, compiling, revit):
    host = server()
    query = "outer boundary whole slab gaps linked columns solid union"
    async with connect(host) as client:
        rows = (await call(client, "tools", kind="helpers", query=query, detail="brief"))["tools"]
        assert {"OuterBoundary", "UnionStatus"} <= {r["name"] for r in rows}
        for name, h in ITEMS.items():
            if name in {"OuterBoundary", "UnionStatus", "ElementSolids", "LinkedElements", "PlanFootprint", "LoopRoles",
                        "RoomLoops", "BoundaryOffsetsMm", "OffsetLoopEach", "OffsetLoopEachOn", "SlabRegions"}:
                assert h.row()["status"] == h.row(True)["status"] == "experimental"
                assert h.summary.startswith("Experimental: ")
            else:
                assert "status" not in h.row()
        assert not (await call(client, "status"))["helpers_used"]
        for _ in range(2):
            assert (await call(client, "code", **dict(TITLE, code="return Pt(1, 2).X;", uses=["Pt"])))["rolled_back"]
        assert (await call(client, "code", **dict(TITLE, code="document.Delete(id);", uses=["Pt"])))["code"] == "probe_refused"
    async with connect(host) as client:
        assert (await call(client, "status"))["helpers_used"] == {"Pt": 2, "Ft": 2}


def test_only_offset_family_can_extend_a_helper_name(tmp_path):
    names = {"OffsetLoop", "OffsetLoopEach", "OffsetLoopOn", "OffsetLoopEachOn"}
    assert helpers.identifiers(" ".join(f"{n}();" for n in names)) == (names, set())
    for name in names:
        assert helpers.identifiers(f"return {name}();") == ({name}, set())
    write(tmp_path, "Ft")
    write(tmp_path, "Ft", name="FtExtra", file="FtExtra.yaml", signature="double FtExtra(double mm)",
          body="double FtExtra(double mm) => mm;", example="var x = FtExtra(0);\nreturn x;")
    with pytest.raises(ValueError, match="prefix"):
        helpers.Catalogue(tmp_path)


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


def write(directory, item, *, file=None, **changes):
    data = ITEMS[item].model_dump() | changes
    path = directory / (file or item + ".yaml")
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


@pytest.mark.parametrize("bad", [
    {"unknown": 1}, {"name": "5mm"}, {"name": "for"}, {"version": True}, {"version": "1"},
    {"needs": ["Lost"]}, {"needs": ["Ft"]}, {"tags": "length"}, {"example": "Ft(4);"}, {"group": "unknown"},
    {"summary": "Two. Sentences."}, {"signature": "double\nFt(double mm)"},
    {"status": "beta"}, {"status": "experimental"}, {"summary": "Experimental: a test."},
    {"body": "double Ft(double mm) { System.IO.File.ReadAllText(path); return mm; }"},
])
def test_bad_library_is_fatal(tmp_path, bad):
    write(tmp_path, "Ft", **bad)
    with pytest.raises(ValueError):
        helpers.Catalogue(tmp_path)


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


@pytest.mark.anyio
async def test_single_layer_saves_v2_and_renders_existing_v1(server, compiling, revit):
    host = server(no_chat_approval=True)
    store = host.h.ports.revit.store
    old, current = (helpers.catalogue.versions["SetSingleLayer", n] for n in (1, 2))
    assert "CreateSingleLayerCompoundStructure" in old.body
    assert "type.GetCompoundStructure()" in current.body and "cs == null" in current.body
    assert "cs.SetLayers(" in current.body and "type.SetCompoundStructure(cs)" in current.body
    assert "EndCap" not in current.body and "CreateSingleLayer" not in current.body
    code = ("// LabelMarker\nvar t = new FilteredElementCollector(document).OfClass(typeof(FloorType))"
            ".Cast<FloorType>().First();\nSetSingleLayer(t, 150, ElementId.InvalidElementId);\nreturn t.Name;")
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **dict(ARGS, parameters=[], uses=["SetSingleLayer"], code=code))
    assert (await publication(client, done))["saved"]
    pins = {"Ft": 1, "SetSingleLayer": 2}
    assert store.load(ARGS["name"]).uses == pins
    expected = ITEMS["Ft"].body + "\n" + current.body + "\n" + code
    assert store.render(ARGS["name"], {}) == (expected, [])
    assert checked(revit)[0]["params"]["code"] == expected and expected in ran(revit)[0]["params"]["code"]
    store.solidify(name="old_layer_tool", code=code, description="Set a single layer.", parameters=[],
                   uses={"Ft": 1, "SetSingleLayer": 1})
    assert store.render("old_layer_tool", {}) == (expected.replace(current.body, old.body), [])


@pytest.mark.anyio
async def test_mcp_catalogue_and_status(server, model, revit):
    host = server()
    async with connect(host, settle=False) as client:
        first = await call(client, "tools", query="wall")
        assert first["mode_notice"] and first["mode_pending"] is True
        plain = await call(client, "tools", query="wall")
        assert "mode_notice" not in plain and plain["mode_ticket"] == first["mode_ticket"]
        assert plain["tools"] and "tools" not in first
        assert cards.line_json(plain) == cards.line_json(await call(client, "tools", query="wall", kind="tools"))
        assert (await call(client, "tools", query="zzxq"))["next"].endswith(
            "Base helpers for written code: harness_tools with kind helpers.")
        listed = await call(client, "tools", kind="helpers")
        assert listed["tools"] == [h.brief() for h in ITEMS.values()]
        assert listed["total"] == listed["matched"] == len(ITEMS) > 50
        assert len(cards.line_json(listed)) < 16_000
        assert (await call(client, "tools", kind="helpers", detail="brief"))["tools"] == listed["tools"]
        assert (await call(client, "tools", kind="helpers", limit=len(ITEMS)))["tools"] == listed["tools"]
        assert "shown (limit clamped to 100)" in (await call(client, "tools", kind="helpers", limit=101))["text"]
        assert len((await call(client, "tools", kind="helpers", detail="full", limit=51))["tools"]) == 50
        assert (await call(client, "tools", kind="helpers", limit=50))["tools"] == listed["tools"][:50]
        hits = await call(client, "tools", query="wall lines", kind="helpers", detail="full")
        assert hits["tools"][0] == ITEMS["WallLines"].row(True)
        for query, name in [("offset loop clockwise normal any plane", "OffsetLoopOn"),
                            ("outer face wall width offsets", "BoundaryOffsetsMm")]:
            hits = await call(client, "tools", query=query, kind="helpers", detail="full")
            assert hits["tools"][0] == ITEMS[name].row(True)
        both = await call(client, "tools", names=["create_wall", "Ft", "unknown"], kind="all", detail="brief")
        assert both["tools"][0]["kind"] == "tool" and both["unknown"] == ["unknown"]
        assert both["tools"][1] == dict(ITEMS["Ft"].row(True), usage="list in uses of harness_code")
        assert not model.requests and not revit.requests
        status = (await call(client, "status"))["helpers"]
        assert status == helpers.catalogue.status and len(status["set"]) == 64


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


@pytest.mark.anyio
@pytest.mark.parametrize("args", [
    dict(tool="WallLines"), dict(tool="WallLines", params={}), dict(calls=[dict(tool="WallLines")]),
    dict(calls=[dict(tool="get_levels", params={}), dict(tool="WallLines", params={})]),
])
async def test_helpers_are_refused_before_parameter_checks_or_batch_dispatch(server, model, revit, args):
    async with connect(server()) as client:
        result = await call(client, "call", **args)
        assert result["code"] == "invalid_args"
        assert all(word in result["text"] for word in ("WallLines", "base helper, not a tool", "harness_code", "uses", "probe: true"))
        assert not model.requests and not revit.requests


@pytest.mark.anyio
@pytest.mark.parametrize("opt_out", [False, True])
async def test_mixed_catalogue_labels_only_when_enabled(server, opt_out):
    async with connect(server(no_chat_approval=opt_out)) as client:
        rows = (await call(client, "tools", kind="all", detail="brief", limit=50))["tools"]
        assert len(rows) == 50
        for row in rows:
            if row.get("kind") == "helper":
                assert row.get("usage") == (None if opt_out else "list in uses of harness_code")
                assert row.get("group") == (None if opt_out else ITEMS[row["name"]].group)
            elif row.get("kind") != "guide":
                assert row.get("kind") == (None if opt_out else "tool")
        miss = await call(client, "call", calls=[dict(tool="WallLines")])
        assert ("base helper" in miss["text"]) != opt_out
        assert ("params" in miss["text"]) == opt_out
        unknown = await call(client, "call", tool="unknown_something", params={})
        assert "base helper" not in unknown["text"]


@pytest.mark.anyio
async def test_monitor_search_scope(monitored, model):
    host = monitored()
    async with connect(host) as client:
        for kind in ("tools", "helpers", "all"):
            model.turns.append(reply(picks=[{"name": "WallLines", "why": "Find wall curves."}], none_fit=False))
            result = await call(client, "tools", kind=kind, task="wall lines")
            catalogue = brief(model.requests[-1])["catalogue"]
            assert result["picked_by"] == "monitor"
            assert (ITEMS["WallLines"].row() in catalogue) == (kind != "tools")
            expected = [] if kind == "tools" else [ITEMS["WallLines"].row(True)]
            if kind == "all":
                expected[0]["usage"] = "list in uses of harness_code"
                expected.extend(guides.catalogue[name].row() for name in ("outer-boundary", "reference-geometry"))
            assert result["tools"] == expected
            assert all("body" not in entry for entry in catalogue)


TYPE_HELPERS = ["LevelByName", "TypeByName", "DuplicateType", "SetSingleLayer", "MaterialByName", "Mm"]
SLAB_HELPERS = ["CircuitLoops", "BoundaryOffsetsMm", "OffsetLoopEach", "SlabRegions"]


def guide_combinations():
    # Cover each rule, plus workflows that span rules or use both guides.
    for guide in guides.catalogue.values():
        for rule in guide.rules:
            names = sorted(set(re.findall(r"\b\w+\b", rule)) & ITEMS.keys())
            if names:
                yield pytest.param(names, id=guide.name + "-" + "-".join(names))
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
@pytest.mark.parametrize("version", [1, 2], ids=["changed-body", "unshipped-version"])
async def test_monitor_shows_unverified_dependency_in_full(monitored, model, compiling, tmp_path, monkeypatch, version):
    directory = tmp_path / "helpers"
    directory.mkdir()
    body = ITEMS["Ft"].body
    if version == 1:
        body = body.replace("304.8", "305.0")
        assert body != ITEMS["Ft"].body
    write(directory, "Ft", version=version, body=body)
    write(directory, "Pt")
    monkeypatch.setattr(helpers, "catalogue", helpers.Catalogue(directory))
    host = monitored()
    host.grants.add("*")
    model.turns.append(reply(**REJECT))
    async with connect(host, accepting([])) as client:
        result = await call(client, "code", **REQUEST)
    assert result["code"] == "monitor_rejected"
    ft, pt = brief(model.requests[0])[LIBRARY]
    assert ft["version"] == version and ft["body"] == body
    assert "effects" not in ft
    assert "body" not in pt and pt["sha256"] == SHIPPED_BODIES["Pt", 1]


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
async def test_compile_locations_after_helper_completion(server, compiling, revit):
    original = revit.handler
    errors = []

    def fail(request):
        if request["method"] == "check_code_in_revit":
            return FakeRevit.ok(request["id"], {"compiled": False, "diagnostics": errors})
        return original(request)

    revit.handler = fail
    async with connect(server()) as client:
        count = len(ITEMS["Ft"].body.splitlines())
        combined = count + len(ITEMS["Pt"].body.splitlines())
        errors.extend([dict(COMPILE_ERROR, line=combined + 2), dict(COMPILE_ERROR, line=combined + 3, in_wrapper=True)])
        result = await call(client, "code", **dict(TITLE, code="// Pt(0,0)\r\nreturn Pt(10,20);", uses=["Ft"]))
        data = result["errors"][0]
        assert result["code"] == "compile_failed" and "missing_helpers" not in data
        assert data["diagnostics"][0].startswith("line 2,") and f"line {combined + 3}," in data["diagnostics"][1]
        assert ITEMS["Pt"].body in checked(revit)[0]["params"]["code"]
        errors[:] = [dict(COMPILE_ERROR, line=count + 1)]
        result = await call(client, "code", **TITLE, uses=["Pt"])
        assert result["errors"][0]["in_helper"] == "Pt" and "harness defect" in result["text"]
        assert "in_helper: Pt, line 1" in result["errors"][0]["diagnostics"][0]
        assert not dry_runs(revit)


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


@pytest.mark.anyio
@pytest.mark.parametrize("coder", [False, True])
async def test_planner_and_coder_search_on_request(server, models_file, model, compiling, revit, coder):
    host = server(models=models_file(coder=coder), route="delegate")
    if coder:
        model.turns.append(handoff())
    model.turns.extend([tool_turn(("harness_tools", {"kind": "helpers", "query": "Pt"})),
                        tool_turn(("write_code", REQUEST))])
    async with connect(host) as client:
        result = await call(client, "request", message=REQUEST["task"])
        assert result["card"]["spec"]["save"]["uses"] == PINS
        assert ITEMS["Pt"].signature not in json.dumps(model.requests[-2])
        search = json.loads(model.requests[-1]["messages"][-1]["content"])
        assert ITEMS["Pt"].row() in search["tools"] and ITEMS["Ft"].body in checked(revit)[0]["params"]["code"]
