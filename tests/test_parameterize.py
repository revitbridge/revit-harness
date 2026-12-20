"""The monitor groups literal sites. Only the harness may edit and compile the saved template."""
import pytest

from revit_harness import code_literals, helpers, scene_inputs, written_code
from tests.fake_model import FAKE_KEY, text_turn
from tests.fake_revit import FakeRevit
from tests.test_evolution import NAME
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import monitored, reply
from tests.test_write_code import ARGS, MARK, call, checked, compiling, ran, publication


BODY = ('// ' + MARK + ' 7777 "comment"\n'
        'var typeName = types.First(t => t.Name == "Concrete"); var level = levels.First(l => l.Name == "Level 1");\n'
        'var thickness = 150.0 / 304.8; var structural = true;\n'
        'return new XYZ(-200, 300, 300);')
REQUEST = dict(ARGS, code=BODY, parameters=[])


def param(name, kind, *indices, unit=""):
    return {"name": name, "type": kind, "unit": unit, "description": "Reusable input " + name, "candidates": list(indices)}


PARAMS = [param("floorType", "string", 1), param("levelName", "string", 2),
          param("thickness", "double", 3, unit="mm"), param("structural", "bool", 4),
          param("x", "int", 5), param("yz", "int", 6, 7)]


@pytest.mark.anyio
@pytest.mark.parametrize("kind", [
    "mixed",
    "keyword",
    "duplicate",
    "wrong_type",
    "duplicate_index",
    "missing",
    "secret",
    "unavailable",
    "compile",
    "token_change",
    "sandbox",
    "timeout",
])
async def test_invalid_mapping_is_discarded_whole(monitored, model, compiling, revit, monkeypatch, kind):
    host = monitored(no_chat_approval=True, monitor_budget=.08 if kind == "timeout" else 20)
    params = list(PARAMS)
    if kind == "mixed":
        params[4:] = [param("all", "int", 5, 6, 7)]
    elif kind in ("keyword", "duplicate"):
        params[0] = param({"keyword": "class", "duplicate": "x"}[kind], "string", 1)
    elif kind == "wrong_type":
        params[2] = param("size", "int", 3)
    elif kind in ("duplicate_index", "missing"):
        params[-1] = param("yz", "int", 6, *{"duplicate_index": [6, 7], "missing": []}[kind])
    elif kind == "secret":
        params[0] = dict(params[0], description=FAKE_KEY)
    elif kind == "compile":
        original = revit.handler

        def fail(request):
            if request["method"] == "check_code_in_revit" and len(checked(revit)) == 2:
                return FakeRevit.ok(request["id"], {"compiled": False})
            return original(request)

        revit.handler = fail
    elif kind == "sandbox":
        original = written_code.sandbox.review

        def review(code, *args, **kwargs):
            return (False, ["Refused"]) if ran(revit) else original(code, *args, **kwargs)

        monkeypatch.setattr(written_code.sandbox, "review", review)
    elif kind == "token_change":
        original = written_code._render

        def changed(request):
            code, *rest = original(request)
            return (code.replace("300", "400") if ran(revit) else code, *rest)

        monkeypatch.setattr(written_code, "_render", changed)
    turn = reply(parameters=params, leave=[])
    if kind == "timeout":
        turn["hang"] = True
    model.turns.extend([text_turn("No mapping") if kind == "unavailable" else turn] * (2 if kind == "timeout" else 1))
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **REQUEST)
        saved = await publication(client, done)
        assert saved["saved"] and "single_use" not in saved and "parameterized" not in saved
        assert len(checked(revit)) == (2 if kind == "compile" else 1)
        assert len(model.requests) == (2 if kind == "timeout" else 1)
        assert len(ran(revit)) == 1
        tool = host.h.ports.revit.store.load(NAME)
        assert tool.code_template == BODY and not tool.parameters
        change, = (await call(client, "status"))["tool_changes"]
        assert change["event"] == "saved" and change["parameterization"] == "not_proven_equal"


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


@pytest.mark.parametrize("member,guard", [
    ("Title", 'if (document.MEMBER != "{name}") throw new Exception();'),
    ("PathName", 'if ("{name}" != document.MEMBER) { return null; }'),
    ("ProjectInformation.Name", 'if (!string.Equals(document.MEMBER, "{name}", StringComparison.Ordinal)) return null;'),
    ("ProjectInformation.Number", 'if (!document.MEMBER.Equals("{name}")) throw new Exception();'),
    ("ActiveView.Name", 'if (!document.MEMBER.Equals("{name}")) throw new Exception();'),
])
def test_identity_guards_only(member, guard):
    params = [dict(name="name", default="L1")]
    code = "// identity\r\n" + guard.replace("MEMBER", member)
    assert written_code.scene_defaults(code, params) == [{"name": "name", "line": 2}]
    lookup = 'return LevelByName(document, "{name}");'
    assert not written_code.scene_defaults(lookup, params)
    assert not written_code.scene_defaults(code + "\n" + lookup, params)
    assert not written_code.scene_defaults('if (document.Title != "{name}") changed = true;', params)


@pytest.mark.parametrize("code,expected", [
    ('int count = 7; for(int i=0; i<count; i++) CopyBy(document,id,x,y,z);', None),
    ('return Ft(width / (2));', "arithmetic"),
])
def test_gate_uses_caller_tokens_and_pinned_signatures(code, expected):
    sites = code_literals.candidates(code, [])
    calls, _ = helpers.identifiers(code)
    pins = helpers.catalogue.resolve(list(calls))
    targets = written_code._target_sites(code)
    assert scene_inputs.grounds(code, sites, "Create 180 mm slabs", pins, targets) == {1: expected}
