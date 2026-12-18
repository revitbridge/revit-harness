"""The monitor groups literal sites. Only the harness may edit and compile the saved template."""
import hashlib

import pytest

from revit_harness import cards, code_literals, written_code
from tests.fake_model import FAKE_KEY, text_turn, tool_turn
from tests.fake_revit import FakeRevit
from tests.test_autonomy import AUTO, unattended
from tests.test_evolution import EXTEND, NAME, WHY, install
from tests.test_grants_and_review import accepting, identities
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, brief, monitored, reply
from tests.test_probe import TITLE, dry_runs
from tests.test_write_batch import card_ids
from tests.test_write_code import ARGS, LEVELS_UNCHANGED, MARK, call, checked, compiling, level_counts, ran, publication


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


def test_only_literal_sites_in_bridge_code_and_ordinary_strings():
    code = ('string s = "{prefix}"; int count = {factor}; // 5678 "unused"\r\n'
            'var x = -1 + 0 + 1 + 1.0 + 0.0 + 123 / 304.8 + 0.3048 * 42;\u2028'
            'string.Format("value {0:N2}", x); x.ToString("F2"); var y = $"text {x}";\n'
            'Enum.Parse(typeof(Level), "Level"); nameof("name"); typeof("type"); "abc".Length;\n'
            'return new[] { false, -2.5, 8-3, "L2", 304.8, 5e-2 };')
    sites = code_literals.candidates(code, ARGS["parameters"])
    assert [s.value for s in sites] == [123, 42, False, -2.5, 8, 3, "L2", 304.8, 0.05]
    assert [s.brief["line"] for s in sites] == [2, 2] + [5] * 7
    assert all(s.brief["context"] and code[s.start:s.end] == s.brief["text"] for s in sites)
    assert [s.brief["index"] for s in sites] == list(range(1, 10))


def test_token_equality_ignores_only_between_token_whitespace():
    same = code_literals.same_tokens
    assert same('return "a b" + x;', 'return  "a b"+\nx ;')
    for before, after in [('a + +b', 'a++b'), ('a b', 'ab'), ('1 2', '12'), ('2.0', '2'),
                          ('"a b"', '"ab"'), ('"text"', '"Text"'), ('/* A */', '/* B */')]:
        assert not same(before, after)


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["personal", "grant", "autonomy"])
@pytest.mark.usefixtures("saving_cards")
async def test_rendered_defaults_are_the_only_executed_body(monitored, model, revit, level_counts, route):
    host = monitored()
    if route == "grant":
        host.grants.add("*")
    if route != "personal":
        model.turns.append(reply(**APPROVE))
    model.turns.append(reply(parameters=PARAMS, leave=[]))
    async with connect(host, accepting([]) if route != "autonomy" else None) as client:
        done = await call(client, "code", **REQUEST, expect=LEVELS_UNCHANGED)
        if route == "autonomy":
            await unattended(client)
            assert not model.requests
            ids = card_ids(done)
            assert (await call(client, "confirm", **ids, **AUTO))["code"] == "invalid_args"
            assert (await call(client, "confirm", **ids))["code"] == "autonomy_ready"
            done = await call(client, "confirm", **ids, **AUTO)
        assert "execution" in done, done
        saved = await publication(client, done)
        names = [p["name"] for p in PARAMS if p["type"] != "bool"]
        assert saved["parameterized"] == {"added": names, "left": 1} and "single_use" not in saved
        assert len(model.requests) == 1 + (route != "personal")
        data = brief(model.requests[-1])
        assert data["operation"] == "parameterize" and data["task"] == REQUEST["task"]
        assert data["description"] == REQUEST["description"] and data["code"][1].startswith("  2: var typeName")
        assert data["remaining"] == written_code.MAX_PARAMETERS and not data["declared"]
        assert [c["text"] for c in data["candidates"]] == ['"Concrete"', '"Level 1"', "150.0", "true",
                                                          "-200", "300", "300"]
        assert len(checked(revit)) == 2 and len(ran(revit)) == len(identities()) == 1
        store = host.h.ports.revit.store
        tool = store.load(NAME)
        assert [p["name"] for p in tool.parameters] == names
        assert [p["default"] for p in tool.parameters] == ["Concrete", "Level 1", 150.0, -200, 300]
        assert all("unit" not in p for p in tool.parameters)
        assert '"{floorType}"' in tool.code_template and "XYZ({x}, {yz}, {yz})" in tool.code_template
        rendered, errors = store.render(NAME, {})
        assert BODY in ran(revit)[0]["params"]["code"]
        assert not errors and code_literals.same_tokens(BODY, rendered)
        assert checked(revit)[1]["params"] == {"code": rendered, "parameters": []}
        edited, errors = store.render(NAME, {"x": 22, "levelName": "Roof"})
        assert not errors and 'l.Name == "Roof"' in edited and "XYZ(22," in edited and "structural = true" in edited
        status = await call(client, "status")
        assert not status["tools_to_review"][0].get("single_use")
        assert status["tool_changes"][0]["parameterization_dropped"] == [{"name": "structural", "ground": "bool"}]
        assert status["tool_changes"][-1] == {"event": "parameterized", "name": NAME, "added": names, "left": 1,
                                              "state": "stored"}


@pytest.mark.anyio
async def test_save_mapping_recovers_on_one_retry_without_replaying_write(monitored, model, compiling, revit):
    host = monitored(no_chat_approval=True, monitor_budget=.1)
    model.turns.extend([{"hang": True}, reply(parameters=PARAMS, leave=[])])
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **REQUEST)
        assert (await publication(client, done))["parameterized"]["left"] == 1
        assert len(ran(revit)) == 1 and len(model.requests) == 2
        assert model.requests[0] == model.requests[1]
        assert [r["outcome"] for r in host.trace.rows] == ["timeout", "ok"]


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["mixed", "keyword", "duplicate", "bad_name", "wrong_type", "duplicate_index",
                                  "bad_index", "missing", "non_english", "secret", "unavailable", "compile",
                                  "token_change", "sandbox", "over_limit", "timeout"])
async def test_invalid_mapping_is_discarded_whole(monitored, model, compiling, revit, monkeypatch, kind):
    host = monitored(no_chat_approval=True, monitor_budget=.08 if kind == "timeout" else 20)
    params = list(PARAMS)
    if kind == "mixed":
        params[4:] = [param("all", "int", 5, 6, 7)]
    elif kind in ("keyword", "duplicate", "bad_name"):
        params[0] = param({"keyword": "class", "duplicate": "x", "bad_name": "bad-name"}[kind], "string", 1)
    elif kind == "wrong_type":
        params[2] = param("size", "int", 3)
    elif kind in ("duplicate_index", "bad_index", "missing"):
        params[-1] = param("yz", "int", 6, *{"duplicate_index": [6, 7], "bad_index": [0], "missing": []}[kind])
    elif kind in ("non_english", "secret"):
        params[0] = dict(params[0], description=FAKE_KEY if kind == "secret" else "楼层名称")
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
    elif kind == "over_limit":
        monkeypatch.setattr(written_code, "MAX_PARAMETERS", len(params) - 1)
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
@pytest.mark.parametrize("left", [[5], [6, 7], [5, 6, 7]])
async def test_partial_mapping_preserves_single_use_id(monitored, model, compiling, left):
    host = monitored(no_chat_approval=True)
    params = [p for p in PARAMS if p["candidates"][0] not in left]
    model.turns.append(reply(parameters=params, leave=left))
    async with connect(host, accepting([])) as client:
        args = dict(REQUEST, code="var id = new ElementId({source});\n" + BODY,
                    parameters=[dict(name="source", type="int", default=42)])
        saved = await publication(client, await call(client, "code", **args))
        assert saved["single_use"] and saved["parameterized"]["left"] == len(left) + 1
        assert (await call(client, "tools", query=NAME))["tools"][0]["single_use"]


@pytest.mark.anyio
@pytest.mark.parametrize("keep_id", [True, False])
async def test_fixed_id_and_unrelated_literal(monitored, model, compiling, keep_id):
    host = monitored(no_chat_approval=True)
    args = dict(REQUEST, code='var x = new ElementId({source}); return document.ActiveView.Name == "Roof";',
                parameters=[dict(name="source", type="int", default=1234)])
    params = [param("levelName", "string", 1)] if keep_id else []
    model.turns.append(reply(parameters=params, leave=[] if keep_id else [1]))
    async with connect(host, accepting([])) as client:
        saved = await publication(client, await call(client, "code", **args))
        assert ("parameterized" in saved) == keep_id
        assert saved["single_use"]


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["success", "existing", "limit"])
async def test_replacement_rechecks_enriched_declaration(monitored, model, level_counts, revit, monkeypatch, kind):
    host = monitored()
    port, path, folder = install(host)
    original = path.read_bytes()
    args = dict(EXTEND, code="var widthMm = 42; var depthMm = 55;\n" + EXTEND["code"])
    if kind == "limit":
        monkeypatch.setattr(written_code, "MAX_PARAMETERS", len(EXTEND["parameters"]) + 1)
    model.turns.append(reply(parameters=[param("prefix" if kind == "existing" else "extra", "int", 1),
                                         param("bonus", "int", 2)], leave=[]))
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **args)
        saved = await publication(client, done)
        assert saved["replaced"] and (folder / f"{NAME}@1.0.0.yaml").read_bytes() == original
        data = brief(model.requests[0])
        assert data["declared"] == ["prefix", "factor", "offset"] and len(data["candidates"]) == 2
        tool = port.store.load(NAME)
        assert len(ran(revit)) == 1
        if kind == "success":
            assert saved["parameterized"]["added"] == ["extra", "bonus"]
            assert tool.code_template.startswith("var widthMm = {extra}; var depthMm = {bonus};")
            assert [p["default"] for p in tool.parameters][-2:] == [42, 55]
        else:
            assert "parameterized" not in saved and tool.code_template == args["code"]


@pytest.mark.anyio
async def test_probe_never_requests_parameters(monitored, model, compiling, revit):
    host = monitored()
    async with connect(host) as client:
        done = await call(client, "code", **dict(TITLE, code='return "Roof";'))
        assert done["rolled_back"] and len(dry_runs(revit)) == 1 and not model.requests
        assert not host.h.ports.revit.new_tools.changes and not ran(revit)


@pytest.mark.anyio
async def test_planner_save_reuses_existing_argument_binding(monitored, model, compiling, revit):
    host = monitored(planner_code=True)
    outline = "1.25,2.75;" * 56
    args = dict(ARGS, code='// ' + MARK + '\nvar heightMm = 42; return "{prefix}";',
                parameters=[dict(ARGS["parameters"][0], default=outline)])
    model.turns.extend([tool_turn(("write_code", args)), reply(parameters=[param("count", "int", 1)], leave=[])])
    async with connect(host, accepting([])) as client:
        pending = await call(client, "request", message=ARGS["task"])
        done = await call(client, "confirm", **card_ids(pending))
        assert (await publication(client, done))["parameterized"] == {"added": ["count"], "left": 0}
        first, saved = (r["params"] for r in checked(revit))
        assert first["code"] == saved["code"] and "(string)parameters[0]" in saved["code"]
        assert saved["parameters"] == [outline, 42] and first["parameters"] == [outline]
        data = brief(model.requests[-1])
        assert len(ran(revit)) == 1 and data["declared"] == ["prefix"]
        assert data["code"] == cards.numbered_code(args["code"]) and data["candidates"][0]["text"] == "42"
        assert data["parameters"][0]["value"] == data["parameters"][0]["default"] == outline
        assert data["rendered_sha256"] == hashlib.sha256(first["code"].encode()).hexdigest()


@pytest.mark.anyio
async def test_relation_and_parameterization_record_run_label(monitored, model, level_counts):
    host = monitored(no_chat_approval=True, label="floor-study")
    install(host)
    args = dict(EXTEND, code=EXTEND["code"].replace(" + {offset}", " + {offset} + 12345"))
    del args["replaces"]
    model.turns.extend([reply(relation="extension", tool=NAME, why=WHY),
                        reply(parameters=[], leave=[1])])
    async with connect(host, accepting([])) as client:
        await call(client, "code", **args)
    assert [brief(r)["operation"] for r in model.requests] == ["relation", "parameterize"]
    assert [r["run_label"] for r in host.trace.rows if r["role"] == "monitor"] == ["floor-study"] * 2
