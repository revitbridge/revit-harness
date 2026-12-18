"""Round-three caller templates checked against the private bridge fake."""
import hashlib

import pytest

from revit_harness import cards, code_literals, helpers, scene_inputs, written_code
from tests.fake_revit import COMPILE_ERROR, FakeRevit
from tests.test_autonomy import unattended
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import brief, monitored, reply
from tests.test_parameterize import param
from tests.test_probe import TITLE, dry_runs
from tests.test_unattended_code import save
from tests.test_write_batch import card_ids
from tests.test_write_code import ARGS, LEVELS_UNCHANGED, call, checked, compiling, level_counts, ran, publication


# The saved caller with the three monitor substitutions undone.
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
async def test_material_survives_rejected_factor(monitored, model, compiling, revit):
    host = monitored(no_chat_approval=True)
    code = '// LabelMarker\nvar mat = MaterialByName(document, "Concrete"); return mat.Id.Value / 2;'
    model.turns.append(reply(parameters=[param("divisor", "int", 2), param("material", "string", 1)], leave=[]))
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **dict(ARGS, code=code, parameters=[]))
        assert (await publication(client, done))["parameterized"] == {"added": ["material"], "left": 1}
        change, applied = (await call(client, "status"))["tool_changes"]
        assert change["parameterization"] == "applied"
        assert change["parameterization_dropped"] == [{"name": "divisor", "ground": "arithmetic"}]
        assert applied["added"] == ["material"]
        tool = host.h.ports.revit.store.load(ARGS["name"])
        assert tool.code_template == code.replace("Concrete", "{material}")
        assert tool.parameters[0]["default"] == "Concrete"
        first, second = checked(revit)
        assert first["params"] == second["params"] and len(ran(revit)) == 1


@pytest.mark.parametrize("member", ["Title", "PathName", "ProjectInformation.Name", "ProjectInformation.Number",
                                    "ActiveView.Name"])
@pytest.mark.parametrize("guard", ['if (document.MEMBER != "{name}") throw new Exception();',
                                   'if ("{name}" != document.MEMBER) { return null; }',
                                   'if (!string.Equals(document.MEMBER, "{name}", StringComparison.Ordinal)) return null;',
                                   'if (!document.MEMBER.Equals("{name}")) throw new Exception();'])
def test_identity_guards_only(member, guard):
    params = [dict(name="name", default="L1")]
    code = "// identity\r\n" + guard.replace("MEMBER", member)
    assert written_code.scene_defaults(code, params) == [{"name": "name", "line": 2}]
    lookup = 'return LevelByName(document, "{name}");'
    assert not written_code.scene_defaults(lookup, params)
    assert not written_code.scene_defaults(code + "\n" + lookup, params)
    assert not written_code.scene_defaults('if (document.Title != "{name}") changed = true;', params)


@pytest.mark.anyio
async def test_dsh_probe_adds_level_once(server, compiling, revit):
    code = ('var level = LevelByName(document, "L1");\n'
            'var c = CircuitLoops(document, level, SpatialElementBoundaryLocation.Center);\n'
            'return c.loops.Select(l => LoopAreaM2(l)).ToList();')
    uses = ["CircuitLoops", "LoopAreaM2"]
    async with connect(server()) as client:
        result = await call(client, "code", **dict(TITLE, code=code, uses=uses))
        assert result["rolled_back"] and result["uses_added"] == ["LevelByName"]
        source = helpers.Source(code, helpers.catalogue.resolve([*uses, "LevelByName"]))
        assert result["execution"]["uses"] == source.pins
        assert dry_runs(revit) == [checked(revit)[0]["params"]] == [{"code": source.code, "parameters": []}]
        assert len(checked(revit)) == 1
        assert (await call(client, "status"))["helpers_used"] == dict.fromkeys(source.pins, 1)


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


@pytest.mark.parametrize("code", ["double Ft(double x) => x; return Ft(2);",
                                  "Func<double,double> Ft = v => v; return Ft(3);",
                                  "object F(Func<int,int> Ft) => Ft(2);", "var f = (Ft, x) => Ft(x);",
                                  "var f = Ft => Ft(3);", "var Ft = f; return Ft(3);"])
def test_declared_names_are_never_added(code):
    calls, taken = helpers.identifiers(code)
    assert not calls and taken == {"Ft"}
    assert not written_code.arguments(dict(ARGS, code=code), client=True)["uses"]


@pytest.mark.anyio
async def test_only_executable_calls_and_completed_limit(server, compiling, revit):
    code = ('// Ft(2)\n/* LevelByName(document, "L1") */ var text = @"Pt(1,2)";\n'
            'return $"ById(document, 3) {obj.Mm(2)}";')
    async with connect(server()) as client:
        result = await call(client, "code", **dict(TITLE, code=code))
        assert result["rolled_back"] and "uses_added" not in result and "uses" not in result["execution"]
        assert not helpers.identifiers("return Pt2(5) + (Ft < limit ? 1 : 0);")[0]
        assert list(helpers.identifiers('return $"{Mm(Ft(3))}" + TypeByName<A<B>>(d, n);')[0]) == [
            "Mm", "Ft", "TypeByName"]
        supplied = list(helpers.catalogue.latest)[:12]
        result = await call(client, "code", **dict(TITLE, code="return Pt(3,4);", uses=supplied))
        assert result["code"] == "invalid_arguments" and ", ".join([*supplied, "Pt"]) in result["text"]
        assert len(checked(revit)) == 1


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


@pytest.mark.parametrize("code,expected", [
    ('var m = "Bronze"; return MaterialByName(document, m);', None),
    ('return TypeByName<FloorType>(document, "Raised");', None),
    ('return wall.LookupParameter("Finish");', None),
    ('return types.Where(t => t.Name == "Floor 12");', None),
    ('return t.Name.Equals("Floor 12");', None),
    ('return document.Title == "Site";', None),
    ('return "Concrete";', "text"),
    ('return new { levelName = "Floor 12" };', "text"),
    ('return RegionBoolean(a, b, "union");', "helper_option"),
    ('return FacesAlong(items, dir, relation: "opposite");', "helper_option"),
    ('var widthMm = 300;', None),
    ('var height = 180;', None),
    ('return SetSingleLayer(ft, 150, mat.Id);', None),
    ('return MoveBy(document, id, 0, 0, 350);', None),
    ('for(int i=0; i<7; i++) Floor.Create(document, items[i], type, level);', None),
    ('int count = 7; for(int i=0; i<count; i++) CopyBy(document,id,x,y,z);', None),
    ('var id = 1234; return new ElementId(id);', None),
    ('var widthMm = 5 * width;', "arithmetic"),
    ('return Ft(width / (2));', "arithmetic"),
    ('return BoundaryOffsetsMm(d, ids, face, loops, 2);', "arithmetic"),
    ('return array[5];', "arithmetic"),
    ('for(int i=0; i<7; i++) Check(items[i]);', "arithmetic"),
    ('var toleranceMm = Ft(5);', "tolerance"),
    ('return CleanLoop(loop, 5);', "tolerance"),
    ('if (Math.Abs(delta) > 0.1) return null;', "tolerance"),
    ('var precision = 3;', "constant"),
    ('return (BuiltInCategory)123;', "constant"),
    ('return true;', "bool"),
])
def test_gate_uses_caller_tokens_and_pinned_signatures(code, expected):
    sites = code_literals.candidates(code, [])
    calls, _ = helpers.identifiers(code)
    pins = helpers.catalogue.resolve(list(calls))
    targets = written_code._target_sites(code)
    assert scene_inputs.grounds(code, sites, "Create 180 mm slabs", pins, targets) == {1: expected}


@pytest.mark.anyio
async def test_drops_whole_mixed_group_and_reports_first_five(monitored, model, compiling):
    host = monitored(no_chat_approval=True)
    code = ('// LabelMarker\nvar mat = MaterialByName(document, "Steel"); '
            'return new {label = "Steel", a = true, b = true, c = true, d = true, e = true};')
    params = [param("material", "string", 1, 2), *(param("flag" + str(i), "bool", i) for i in range(3, 8))]
    model.turns.append(reply(parameters=params, leave=[]))
    async with connect(host, accepting([])) as client:
        await publication(client, await call(client, "code", **dict(ARGS, code=code, parameters=[])))
        change, = (await call(client, "status"))["tool_changes"]
        assert change["parameterization"] == "nothing_to_add"
        assert change["parameterization_dropped"] == [
            {"name": "material", "ground": "text"},
            *({"name": "flag" + str(i), "ground": "bool"} for i in range(3, 7))]
