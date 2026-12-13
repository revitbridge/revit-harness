"""One library across MCP, model calls, approved execution, probes and saved packs."""
import hashlib
import json

import pytest
import yaml
from revit_bridge.revit import sandbox

from revit_harness import cards, guides, helpers, monitor, written_code
from revit_harness.generalize_checks import messages
from tests.fake_model import tool_turn
from tests.fake_revit import COMPILE_ERROR, FakeRevit
from tests.test_coder import handoff, models_file
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, brief, monitored, reply
from tests.test_parameterize import param
from tests.test_probe import TITLE, dry_runs
from tests.test_generalize import mapping, rewrite, wait
from tests.test_write_code import ARGS, LEVELS_UNCHANGED, call, checked, compiling, level_counts, ran


ITEMS = helpers.catalogue.latest
BODY = "// LabelMarker\nreturn Pt(350, 0).X;"
REQUEST = dict(ARGS, code=BODY, parameters=[], uses=["Pt"], expect=LEVELS_UNCHANGED)
PINS = {"Ft": 1, "Pt": 1}
LIBRARY = "trusted library source"
ORIGINAL = set("ArcOf AreaM2 ById CurveInfo DuplicateType Ft IdOf LevelByName LocationCurve LoopFrom LoopOf "
               "MaterialByName Mm OffsetLoop Pt SetSingleLayer TypeByName WallLines".split())


def test_published_v1_bodies_have_not_changed():
    bodies = "".join(helpers.catalogue.versions[name, 1].body for name in sorted(ORIGINAL))
    assert hashlib.sha256(bodies.encode()).hexdigest() == (
        "e02b91d3b7f8799f83dca0c6fbb099f6a1935aa905f889b282e58fbd4a1d3f9b")


def test_geometry_helpers_have_pinned_v1_bodies_and_rollback_checks():
    from scripts import check_helpers

    names = {"CopyBy", "JoinLoop", "MoveBy", "OffsetCurve", "OffsetLoopEach", "SetLocationCurve",
             "SplitCurve", "TypeOfCategory"}
    loops = {"RoomLoops", "FaceLoops", "CircuitLoops"}
    experimental = {"ElementSolids", "LinkedElements", "UnionStatus", "OuterBoundary"}
    assert set(ITEMS) == ORIGINAL | names | loops | experimental == set(check_helpers.CHECKS)
    bodies = "".join(helpers.catalogue.versions[name, 1].body for name in sorted(names))
    assert hashlib.sha256(bodies.encode()).hexdigest() == (
        "7df8b8c491ffaf6143fac5528914479a7fb13eafa460f519689ef3a0c0110d5e")
    for name in names | loops | experimental:
        request = check_helpers.request(name, "doc-1")
        source = helpers.Source(request["code"], helpers.catalogue.resolve(request["uses"]))
        assert request["probe"] and source.pins[name] == (2 if name == "OffsetLoopEach" else 1)
        assert helpers.pinned(source.pins) == source.functions
        assert sandbox.review(source.code) == (True, [])
        assert not written_code.probe_careful(source) and not written_code._probe_effect(source.code)
        assert not written_code.scene_literals(ITEMS[name].body)


def test_boundary_checks_fit_and_keep_deletion_out_of_caller_probes():
    from scripts import check_helpers

    assert set(check_helpers.CASES) == {"shortened_corner", "deleted_wall", "column_corner"}
    for name in check_helpers.CASES:
        req = check_helpers.request(name, "fixture")
        source = helpers.Source(req["code"], helpers.catalogue.resolve(req["uses"]))
        assert not written_code._too_long(source.body, probe=True)
        assert len(source.code) <= cards.COMBINED_CHARS
        assert req["probe"] and source.pins == dict.fromkeys(
            ["ElementSolids", "LinkedElements", "FaceLoops", "Ft", "Mm", "UnionStatus", "OuterBoundary", "LocationCurve"], 1)
        assert helpers.pinned(source.pins) == source.functions
        assert sandbox.review(source.code) == (True, [])
        assert not written_code._probe_effect(source.code)
        assert bool(written_code.probe_careful(source)) == (name == "deleted_wall")
    assert "BooleanOperationsType.Union" not in ITEMS["UnionStatus"].body
    assert "BooleanOperationsType.Union" in ITEMS["OuterBoundary"].body
    old = helpers.catalogue.versions["OffsetLoopEach", 1]
    assert "straight edges" in old.body and "CreateViaOffset" in ITEMS["OffsetLoopEach"].body
    assert helpers.pinned({h.name: h.version for h in helpers.catalogue.resolve([old.name], root=old)})[-1] is old


@pytest.mark.anyio
async def test_experimental_rows_and_process_usage(server, compiling, revit):
    host = server()
    query = "outer boundary whole slab gaps linked columns solid union"
    async with connect(host) as client:
        rows = (await call(client, "tools", kind="helpers", query=query, detail="brief"))["tools"]
        assert {"OuterBoundary", "UnionStatus"} <= {r["name"] for r in rows}
        for name, h in ITEMS.items():
            if name in {"OuterBoundary", "UnionStatus", "ElementSolids", "LinkedElements"}:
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


def test_only_offset_loop_each_can_extend_a_helper_name(tmp_path):
    write(tmp_path, "Ft")
    write(tmp_path, "Ft", name="FtExtra", file="FtExtra.yaml", signature="double FtExtra(double mm)",
          body="double FtExtra(double mm) => mm;", example="var x = FtExtra(0);\nreturn x;")
    with pytest.raises(ValueError, match="prefix"):
        helpers.Catalogue(tmp_path)


@pytest.mark.anyio
async def test_temporary_room_cleanup_requires_the_exact_package_pin(server, compiling, revit):
    helper = ITEMS["CircuitLoops"]
    statements = helper.body
    assert cards.careful_code(helper.body)
    assert written_code.probe_careful(helpers.Source(helper.body, ()))
    assert written_code.probe_careful(helpers.Source("", (helper.model_copy(update={"version": 2}),)))
    assert written_code.probe_careful(helpers.Source("", (helper.model_copy(update={"body": helper.body + " "}),)))
    async with connect(server()) as client:
        args = dict(TITLE, uses=["CircuitLoops"])
        assert (await call(client, "code", **args))["rolled_back"]
        assert helper.body in dry_runs(revit)[0]["code"]
        for body in (statements, "d.Delete(room.Id);", "d.Save();"):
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
    {"needs": ["Lost"]}, {"needs": ["Ft"]}, {"tags": "length"}, {"example": "Ft(4);"},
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
    assert bool(cards.careful_code(item.body)) == ((name, version) == ("CircuitLoops", 1))
    assert not written_code.probe_careful(helpers.Source("", (item,))) and not written_code._probe_effect(item.body)
    assert item.revit == 2024 and item.version == version
    assert ITEMS[name].version == (2 if name in ("SetSingleLayer", "OffsetLoopEach") else 1)


@pytest.mark.anyio
async def test_single_layer_saves_v2_and_renders_existing_v1(server, compiling, revit):
    host = server()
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
    assert done["execution"]["saved_tool"]["saved"]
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
    async with connect(host) as client:
        plain = await call(client, "tools", query="wall")
        assert cards.line_json(plain) == cards.line_json(await call(client, "tools", query="wall", kind="tools"))
        assert (await call(client, "tools", query="zzxq"))["next"].endswith(
            "Base helpers for written code: harness_tools with kind helpers.")
        listed = await call(client, "tools", kind="helpers", limit=50)
        assert listed["tools"] == [h.row() for h in ITEMS.values()] and listed["total"] == len(ITEMS)
        assert (await call(client, "tools", kind="helpers"))["tools"] == listed["tools"][:20]
        hits = await call(client, "tools", query="wall lines", kind="helpers", detail="full")
        assert hits["tools"][0] == ITEMS["WallLines"].row(True)
        both = await call(client, "tools", names=["create_wall", "Ft", "unknown"], kind="all", detail="brief")
        assert both["tools"][1] == ITEMS["Ft"].row(True) and both["unknown"] == ["unknown"]
        assert not model.requests and not revit.requests
        status = (await call(client, "status"))["helpers"]
        assert status == helpers.catalogue.status and len(status["set"]) == 64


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
                expected.extend(g.row() for g in guides.catalogue.values())
            assert result["tools"] == expected
            assert all("body" not in entry for entry in catalogue)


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
        assert (await call(client, "code", **dict(args, code="//\n" + body)))["code"] == "code_too_long"
        huge = ITEMS["Pt"].model_copy(update={"body": ITEMS["Pt"].body + " " * cards.COMBINED_CHARS})
        monkeypatch.setitem(helpers.catalogue.versions, ("Pt", 1), huge)
        assert (await call(client, "code", **args))["code"] == "code_too_long"
        assert len(checked(revit)) == 1


@pytest.mark.anyio
async def test_compile_locations_and_missing_hint(server, compiling, revit):
    original = revit.handler
    errors = []

    def fail(request):
        if request["method"] == "check_code_in_revit":
            return FakeRevit.ok(request["id"], {"compiled": False, "diagnostics": errors})
        return original(request)

    revit.handler = fail
    async with connect(server()) as client:
        count = len(ITEMS["Ft"].body.splitlines())
        errors.extend([dict(COMPILE_ERROR, line=count + 2), dict(COMPILE_ERROR, line=count + 3, in_wrapper=True)])
        result = await call(client, "code", **dict(TITLE, code="// Pt(0,0)\r\nreturn Pt(10,20);", uses=["Ft"]))
        data = result["errors"][0]
        assert result["code"] == "compile_failed" and "Pt" in data["hints"][0] and "uses" in data["hints"][0]
        assert data["diagnostics"][0].startswith("line 2,") and f"line {count + 3}," in data["diagnostics"][1]
        errors[:] = [dict(COMPILE_ERROR, line=count + 1)]
        result = await call(client, "code", **TITLE, uses=["Pt"])
        assert result["errors"][0]["in_helper"] == "Pt" and "harness defect" in result["text"]
        assert "in_helper: Pt, line 1" in result["errors"][0]["diagnostics"][0]
        assert not dry_runs(revit)


@pytest.mark.anyio
async def test_card_hash_saved_pins_upgrade_and_missing(server, level_counts, revit, tmp_path, monkeypatch):
    host = server()
    store = host.h.ports.revit.store
    prompts = []
    async with connect(host, accepting(prompts)) as client:
        done = await call(client, "code", **REQUEST)
        assert done["execution"]["saved_tool"]["saved"], done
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
async def test_parameterization_review_and_replacement(monitored, model, level_counts, revit):
    host = monitored()
    host.grants.add("*")
    model.turns.extend([reply(**APPROVE), reply(parameters=[param("x", "int", 1)], leave=[])])
    store = host.h.ports.revit.store
    async with connect(host, accepting([])) as client:
        saved = await call(client, "code", **REQUEST)
        assert saved.get("execution"), saved
        assert saved["execution"]["saved_tool"]["parameterized"]["added"] == ["x"]
        first, second = map(brief, model.requests)
        for data in (first, second):
            assert data["code"] == cards.numbered_code(BODY)
            assert [h["body"] for h in data[LIBRARY]] == [ITEMS[n].body for n in PINS]
        assert [p["text"] for p in second["candidates"]] == ["350"]
        assert checked(revit)[0]["params"] == checked(revit)[1]["params"]
        name = REQUEST["name"]
        assert store.load(name).code_template == BODY.replace("350", "{x}")
        model.turns.append(reply(**APPROVE))
        result = await call(client, "call", tool=name, params={"x": 400}, expect=LEVELS_UNCHANGED)
        assert result["execution"]["success"] and brief(model.requests[-1])[LIBRARY] == first[LIBRARY]
        model.turns.append(reply(**APPROVE))
        changed = dict(REQUEST, replaces=name, code="// LabelMarker\nreturn Mm({x});", uses=["Mm"],
                       parameters=store.load(name).parameters)
        result = await call(client, "code", **changed)
        assert result["execution"]["saved_tool"]["replaced"], result
        assert store.load(name).uses == {"Mm": 1}
        assert ITEMS["Mm"].body in ran(revit)[-1]["params"]["code"]


@pytest.mark.anyio
async def test_generalization_changes_library(monitored, model, level_counts, revit):
    host = monitored()
    old = "// LabelMarker\nreturn ById(document, 7001)?.Name;"
    new = "return IdOf(document.ActiveView);"
    model.turns.extend([mapping(), rewrite(code=new, uses=["IdOf"]), reply(**APPROVE)])
    async with connect(host, accepting([])) as client:
        result = await call(client, "code", **dict(REQUEST, code=old, uses=["ById"]))
        assert result["execution"]["saved_tool"]["single_use"]
        name = REQUEST["name"]
        assert (await wait(client, name))["version"] == "1.1.0"
        writer = json.loads(model.requests[1]["messages"][1]["content"])
        assert writer["code"] == old and [h["name"] for h in writer[LIBRARY]] == ["ById"]
        review = brief(model.requests[-1])
        assert review["new_body"] == cards.numbered_code(new)
        assert review[LIBRARY]["new"][0]["body"] == ITEMS["IdOf"].body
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
async def test_writer_and_twelve_helper_monitor(monitored, model, level_counts):
    host = monitored()
    host.grants.add("*")
    model.turns.append(reply(**APPROVE))
    code = "// LabelMarker\nreturn document.Title;"
    # The twelve largest now exceed the combined limit. Exercise both the refusal
    # and the largest functions that fit together with their dependencies.
    largest = sorted(ITEMS, key=lambda n: -len(ITEMS[n].body))
    names = []
    for name in largest:
        candidate = helpers.Source(code, helpers.catalogue.resolve([*names, name]))
        if len(candidate.code) <= cards.COMBINED_CHARS:
            names.append(name)
        if len(names) == 12:
            break
    assert len(names) == 12 and "OuterBoundary" in names
    async with connect(host, accepting([])) as client:
        too_large = await call(client, "code", **dict(REQUEST, uses=largest[:12], code=code))
        assert too_large["code"] == "code_too_long" and not model.requests
        done = await call(client, "code", **dict(REQUEST, uses=names, code=code))
        spec = cards.CodeSpec.model_validate(done["card"]["spec"])
        request = model.requests[0]
        assert sum(len(m["content"]) for m in request["messages"]) <= monitor.MONITOR_BRIEF_CHARS
        data = brief(request)
        assert list(data).index("code") < list(data).index(LIBRARY)
        assert {r["name"] for r in data[LIBRARY]} == set(spec.save.uses)
        writer = json.loads(messages(spec, {}, [])[1]["content"])
        assert writer["helpers"] == [h.row() for h in ITEMS.values()]
        assert writer[LIBRARY] == data[LIBRARY] and not writer["flagged_lines"]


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
