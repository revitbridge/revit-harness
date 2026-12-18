"""T73 regression checks through the fake bridge and scripted model."""
import asyncio
import hashlib
import json

import httpx
import pytest

from revit_harness import code_literals, generalize_checks, generalize_store as disk, helpers, written_code
from revit_harness.cards import code_too_long
from tests.test_autonomy import unattended
from tests.test_generalize import ARGS, BODY, EXECUTED, NAME, NEW, pause, rewrite, wait
from tests.test_grants_and_review import accepting, relay
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, brief, monitored, reply
from tests.test_parameterize import param
from tests.test_unattended_code import save
from tests.test_write_code import call, checked, compiling, level_counts, ran, publication


@pytest.mark.parametrize("opaque", ['"a || b"', "'|'", '/* || */', '$"{x || y}"', '@"hello || world"'])
def test_wrap_opaque_tokens(opaque):
    body = "if (" + "active || " * 44 + "ready) return " + opaque + "; // a || b"
    folded = written_code.wrapped(body)
    assert not code_too_long(folded) and opaque in folded and "// a || b" in folded
    assert code_literals.same_tokens(body, folded)
    unsplittable = 'return "' + " || " * 102 + '";'
    assert written_code.wrapped(unsplittable) == unsplittable
    assert not written_code.card_size(unsplittable)


@pytest.mark.anyio
@pytest.mark.usefixtures("saving_cards")
async def test_wrapped_pinned_body_is_checked_run_and_saved(monitored, model, revit, level_counts):
    host = monitored()
    body = "// LabelMarker\nif (" + "document.IsFamilyDocument || " * 15 + "false) return 0;\nreturn Mm(1);"
    folded = written_code.wrapped(body)
    assert body != folded
    async with connect(host) as client:
        await unattended(client)
        await save(client, model, dict(ARGS, code=body, uses=["Mm"], parameters=[]))
        (request,) = model.requests
        tool = host.h.ports.revit.store.load(NAME)
        assert tool.code_template == folded and tool.uses == {"Mm": 1}
        full = helpers.Source(folded, helpers.pinned(tool.uses)).code
        assert brief(request)["rendered_sha256"] == hashlib.sha256(full.encode()).hexdigest()
        assert checked(revit)[0]["params"]["code"] == full and full in ran(revit)[0]["params"]["code"]
        assert "oversize" not in host.h.ports.revit.new_tools.pending()[0]


@pytest.mark.anyio
@pytest.mark.usefixtures("saving_cards")
async def test_refuse_scene_before_relation_or_compile(monitored, model, compiling, revit):
    host = monitored()
    host.h.ports.revit.store.solidify(name=NAME, code=NEW, description=ARGS["description"])
    body = ("var a = 1669451;\nvar b = (long) a;\nvar x = new ElementId(b);\n"
            "var y = new ElementId((int)18939);\nreturn document.GetElement(new ElementId(30));")
    async with connect(host) as client:
        result = await call(client, "code", **dict(ARGS, code=body))
        assert result["code"] == "scene_literal" and not model.requests and not checked(revit)
        assert all(s in result["text"] for s in ("line 1", "1669451", "line 4", "18939", "line 5", "30",
                                               "TypeByName", "MaterialByName", "LevelByName", "parameter"))
        assert (await call(client, "code", task="Inspect", code=body, probe=True))["rolled_back"]


@pytest.mark.anyio
@pytest.mark.usefixtures("saving_cards")
async def test_required_budget_counts_flagged_before_compile(monitored, model, revit, compiling):
    body = "new ElementId(123456);\n" * 2700
    assert len(body) < 64000
    async with connect(monitored()) as client:
        await unattended(client)
        result = await call(client, "code", **dict(ARGS, code=body))
        assert result["code"] == "code_too_long" and "120000" in result["text"]
        assert not checked(revit) and not model.requests


@pytest.mark.parametrize("name", ["floor-150mm", "Concrete, Cast-in-Place gray", "A.B", "A/B", "O'Brien", "10%"])
def test_decoded_string_equality(name):
    spelling = written_code.escape_param_value(name)
    assert code_literals.same_tokens(f'"{name}"', f'"{spelling}"')
    assert not code_literals.same_tokens(f'"{name}"', f'"{spelling}x"')


@pytest.mark.anyio
async def test_mapping_decodes_escaped_name_and_filters_noise(monitored, model, level_counts):
    host = monitored(no_chat_approval=True)
    code = ('// LabelMarker\nvar name = types.Single(t => t.Name == "floor-150mm"); '
            'double tolerance = 0.05; if (Math.Abs(diff) > 1e-6) '
            'throw new InvalidOperationException("Wrong type"); return name;')
    model.turns.append(reply(parameters=[param("typeName", "string", 1)], leave=[]))
    async with connect(host, accepting([])) as client:
        await publication(client, await call(client, "code", **dict(ARGS, code=code, parameters=[])))
        assert [r["text"] for r in brief(model.requests[0])["candidates"]] == ['"floor-150mm"']
        assert '"{typeName}"' in host.h.ports.revit.store.load(NAME).code_template
        assert (await call(client, "status"))["tool_changes"][0]["parameterization"] == "applied"


@pytest.mark.anyio
@pytest.mark.usefixtures("saving_cards")
async def test_guard_defaults_persist_and_writer_condenses_only(monitored, model, level_counts):
    host = monitored()
    code = ("// LabelMarker\nint count={expected_regions};\nif (count < 1 || count > 12 || regions.Count != count || "
            "Math.Abs(t.outlineM2-{expected_area})>1e-6) throw new Exception(\"Check regions\");\n"
            'if (document.Title != "{modelName}") return null;\n'
            "return regions.Count;\n" + "//\n" * 120)
    params = [dict(name="expected_regions", type="int", default=7),
              dict(name="expected_area", type="double", default=200.913462513),
              dict(name="modelName", type="string", default="wallkit-small-fixture")]
    flags = [{"name": p["name"], "line": line} for p, line in zip(params, (3, 3, 4))]
    async with connect(host) as client:
        await unattended(client)
        await save(client, model, dict(ARGS, code=code, parameters=params),
                   following=[rewrite(code=code[:code.index(";\n//") + 1], parameters=params), reply(**APPROVE)])
        await wait(client)
        writer = model.requests[1]["messages"]
        assert "Condense only" in writer[0]["content"] and "Compute every flagged" not in writer[0]["content"]
        assert json.loads(writer[1]["content"])["scene_default"] == flags
        report = (await call(client, "status", report="full"))["unattended_report"]
        assert report["runs"][0]["scene_default"] == report["tools_to_review"][0]["scene_default"] == flags
        assert (await call(client, "review_tools"))["tools_to_review"][0]["scene_default"] == flags
        assert (await call(client, "tools", names=[NAME]))["tools"][0]["oversize"]


@pytest.mark.anyio
async def test_writer_retries_once_per_cause_and_uses_connection_probes(monitored, model, level_counts, tmp_path):
    path = tmp_path / "roles.yml"
    path.write_text(path.read_text().replace("model: planner", "model: planner, reasoning_effort: high"))
    host = monitored(no_chat_approval=True)

    def interrupted(request):
        raise httpx.ReadError("lost stream")

    model.turns.extend([dict(rewrite(), finish="length"), interrupted, rewrite(code=BODY), reply(**APPROVE)])
    async with connect(host, accepting([])) as client:
        probe = await call(client, "code", task="Read title", code="return document.Title;", probe=True)
        result = await call(client, "code", **ARGS)
        assert probe["session_id"] != result["session_id"]
        await wait(client)
        assert len(model.requests) == 4
        for request in model.requests[:3]:
            assert request["reasoning_effort"] == "low" and request["max_tokens"] == generalize_checks.WRITER_TOKENS
            data = json.loads(request["messages"][1]["content"])
            assert data["code"] == BODY and data["executed_body"] == EXECUTED
            assert data["probes"]["results"] == [json.dumps("Project1")]
        assert host.h.ports.revit.store.load(NAME).version == "1.1.0"
        assert brief(model.requests[-1])["single_use"]


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["output_cut", "provider_error", "cancelled", "dead", "missing"])
async def test_startup_retries_once(server, model, level_counts, monkeypatch, failure):
    host = server(no_chat_approval=True)
    port = host.h.ports.revit
    cut = dict(rewrite(), finish="length")

    def error(request):
        raise httpx.ReadError("transport failed")

    if failure in ("dead", "missing", "cancelled"):
        entered, release = pause(monkeypatch)
    else:
        model.turns.extend([cut if failure == "output_cut" else error] * 2)
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        if failure in ("dead", "missing", "cancelled"):
            await asyncio.wait_for(entered.wait(), 5)
            marker = disk.marker(port.store, NAME)
            data = marker.read()
            pending = port.new_tools.pending()
            assert data["inputs"]["body"] == EXECUTED
        else:
            await wait(client)
            info = port.new_tools.pending()[0]["rewrite"]
            assert info["cause"] == failure and info["via"] == "planner" and info["ms"] >= 0
    if failure in ("dead", "missing", "cancelled"):
        release.set()
        if failure in ("dead", "missing"):
            if failure == "dead":
                marker.write(dict(data, pid=0))
            port.new_tools.file.write({"tools": pending})
    model.turns.extend([cut, cut])
    count = len(model.requests)
    async with connect(server(no_chat_approval=True)) as client:
        await wait(client)
        assert len(model.requests) == count + 2
        assert port.new_tools.pending()[0]["rewrite"]["cause"] == "output_cut"
    async with connect(server()) as client:
        await wait(client)
        assert len(model.requests) == count + 2
        model.turns.append(rewrite())
        result = await relay(client, retry=[NAME])
        assert result["retried"] == [NAME]
        await wait(client)
        assert port.new_tools.pending()[0]["proposal"]["save"]["code_template"] == NEW


@pytest.mark.anyio
async def test_no_recovery_after_pack_changes(server, model, level_counts):
    host = server(no_chat_approval=True)
    model.turns.extend([dict(rewrite(), finish="length")] * 2)
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        await wait(client)
    path = host.h.ports.revit.store.path_of(NAME)
    path.write_bytes(path.read_bytes() + b"\n# changed\n")
    async with connect(server()) as client:
        await wait(client)
        assert not (await relay(client, retry=[NAME]))["retried"]
        assert len(model.requests) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("persistent", [False, True])
async def test_pending_row_write_retries_or_removes_pack(server, level_counts, monkeypatch, persistent):
    host = server(no_chat_approval=True, no_generalize=True)
    port = host.h.ports.revit
    original, attempts = port.new_tools.add, []

    def fail(**kwargs):
        attempts.append(kwargs["locked"])
        if persistent or len(attempts) == 1:
            raise OSError("review store unavailable")
        return original(**kwargs)

    monkeypatch.setattr(port.new_tools, "add", fail)
    async with connect(host, accepting([])) as client:
        saved = await publication(client, await call(client, "code", **ARGS))
        assert attempts == [True, True] and saved["saved"] != persistent
        assert bool(port.store.path_of(NAME)) == bool(port.new_tools.pending()) == (not persistent)


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["marker", "heartbeat"])
async def test_rewrite_io_errors_are_actionable(server, model, level_counts, monkeypatch, stage):
    from revit_harness import generalize

    host = server(no_chat_approval=True)
    if stage == "heartbeat":
        pause(monkeypatch)
        monkeypatch.setattr(generalize, "HEARTBEAT_SECONDS", .05)
    original = disk.update_stage

    def unavailable(job, stage=None):
        if stage is None:
            raise OSError("unavailable")
        return original(job, stage)

    monkeypatch.setattr(disk, "claim" if stage == "marker" else "update_stage", unavailable)
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        await wait(client)
    async with connect(server(no_chat_approval=True)) as client:
        review = await call(client, "review_tools")
        info = review["tools_to_review"][0]["rewrite"]
        assert info["cause"] == "io" and info["via"] == "planner" and info["model"] == "scripted"
        assert "storage" in review["text"] and "retry" in review["text"]
        assert "retry_inputs" not in str(review) and not model.requests


@pytest.mark.anyio
async def test_restart_checks_original_document_before_probe(server, model, level_counts, monkeypatch, revit):
    host = server(no_chat_approval=True)
    model.turns.extend([dict(rewrite(), finish="length")] * 2)
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        await wait(client)

    async def changed(client):
        return "different"

    monkeypatch.setattr(generalize_checks, "active_document_id", changed)
    model.turns.append(rewrite())
    async with connect(server(no_chat_approval=True)) as client:
        await wait(client)
        review = await call(client, "review_tools")
        info = review["tools_to_review"][0]["rewrite"]
        assert info["reason"] == "document_changed" and info["cause"] == "refused_check"
        assert "original document" in review["text"]
        assert len(ran(revit)) == 1 and host.h.ports.revit.store.load(NAME).version == "1.0.0"


@pytest.mark.anyio
async def test_duplicate_ranking_compares_like_fields_in_both_directions(server):
    store = server().h.ports.revit.store
    descriptions = ["Create floors for shared wall circuits with curved sides and materials.",
                    "Model adjoining slabs within wall loops and preserve curved boundaries."]
    queries = ["\u5171\u4eab\u5899\u4f53\u751f\u6210\u697c\u677f", "\u6cbf\u7740\u5899\u4f53\u521b\u5efa\u697c\u677f"]
    for field in ("description", "task"):
        for i in (0, 1):
            name = f"wall_slabs_{field}_{i}"
            store.solidify(name=name, code=NEW, description=descriptions[i], source_query=queries[i])
            request = dict(name="unrelated", description=descriptions[1-i] if field == "description" else "",
                           task=queries[1-i] if field == "task" else "unrelated")
            assert [t.name for t in written_code.similar_tools(store, [store.load(name)], request)] == [name]


@pytest.mark.anyio
@pytest.mark.usefixtures("saving_cards")
async def test_unattended_invalid_writer_reply_has_cause_and_next_step(monitored, model, level_counts):
    host = monitored()
    async with connect(host) as client:
        await unattended(client)
        await save(client, model, following=[reply(**APPROVE)])  # wrong function for the writer
        await wait(client)
        review = await call(client, "review_tools")
        info = review["tools_to_review"][0]["rewrite"]
        assert info["cause"] == "invalid_reply" and info["via"] == "planner" and info["ms"] >= 0
        assert "invalid reply" in review["text"] and "designer review" in review["text"]
        assert len(model.requests) == 2
        assert "retry_inputs" not in str(review)


@pytest.mark.anyio
async def test_rewrite_budget_includes_both_bodies_before_dry_run(monitored, model, level_counts, monkeypatch, revit):
    from revit_harness import monitor
    from tests.test_probe import dry_runs

    host = monitored(no_chat_approval=True)
    measured = []
    original = monitor.required_size

    def measure(data, *, rewrite=False):
        size = original(data, rewrite=rewrite)
        if rewrite:
            measured.append(data.copy())
            monkeypatch.setattr(monitor, "MONITOR_BRIEF_CHARS", size - 1)
        return size

    monkeypatch.setattr(monitor, "required_size", measure)
    model.turns.append(rewrite())
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        await wait(client)
        assert not dry_runs(revit) and len(model.requests) == 1
        assert "{source_id}" in str(measured[0]["old_body"]) and NEW in str(measured[0]["new_body"])
        assert host.h.ports.revit.new_tools.pending()[0]["rewrite"]["cause"] == "brief_too_large"
