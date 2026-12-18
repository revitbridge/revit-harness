"""Generalization through an MCP connection, a scripted HTTP model and the private TCP bridge."""
import asyncio
import hashlib
import json
import time
from types import SimpleNamespace

import pytest
from revit_bridge import dry_run
from revit_bridge.evidence.ledger import Ledger

from revit_harness import (
    generalize, generalize_checks as checks, generalize_store as disk, helpers, mcp_server, written_code,
)
from revit_harness.cards import compact, numbered_code
from revit_harness.generalize_progress import History, Progress
from revit_harness.llm import LLMSettings, ModelTarget
from tests.fake_model import FAKE_KEY, tool_turn
from tests.test_grants_and_review import accepting, relay
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, REJECT, brief, monitored, reply
from tests.test_probe import dry_runs
from tests.test_write_batch import card_ids
from tests.test_write_code import LEVELS_UNCHANGED, call, checked, compiling, level_counts, ran, publication

pytestmark = pytest.mark.anyio
NAME = "survey_boundary"
ID = dict(name="source_id", type="int", default=7001, description="Source id")
BODY = "// LabelMarker\nreturn document.GetElement(new ElementId({source_id}));"
EXECUTED = BODY.replace("{source_id}", "7001")
ARGS = dict(task="Survey the courtyard boundary", name=NAME, code=BODY, parameters=[ID],
            description="Surveys the courtyard boundary.", expect=LEVELS_UNCHANGED,
            considered=["elsewhere: PRIVATE_REASON could never fit this task"])
NEW = "return new FilteredElementCollector(document).OfClass(typeof(Wall)).FirstElement();"
LIMITS = "Only the first wall is returned."
ANSWER = dict(planned_lines=2, code=NEW, parameters=[ID], description="Surveys a wall.", limits=LIMITS)


def rewrite(**changes):
    return tool_turn(("generalize", ANSWER | changes), usage={"prompt_tokens": 15, "completion_tokens": 20})


async def wait(client, name=NAME, seconds=4):
    result = await call(client, "tools", names=[name], wait_s=seconds)
    assert result["tools"][0]["state"] == "stored", result
    return result["tools"][0]


def pause(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    real = checks.write

    async def hold(job, repair):
        entered.set()
        await release.wait()
        return await real(job, repair)

    monkeypatch.setattr(checks, "write", hold)
    return entered, release


@pytest.mark.parametrize("watch", [False, True])
@pytest.mark.usefixtures("saving_cards")
async def test_success_after_response_with_host_probes_and_repair(monitored, model, level_counts, revit, tmp_path, watch):
    revit.document_changes = watch
    revit.path_hash = "courtyard"
    host = monitored(trace=tmp_path / "usage.jsonl")
    port = host.h.ports.revit
    order = []

    def writer(request):
        order.append("writer")
        return rewrite(code="return undefined_name;")

    model.turns.extend([writer, rewrite(), reply(**APPROVE)])
    async with connect(host, accepting([])) as client:
        probe = await call(client, "code", task="Read the title", code="return document.Title;", probe=True)
        sid = probe["session_id"]
        session = host.h.find_session(sid)
        session.add_message("user", "PRIVATE_TURN")
        session.add_message("assistant", "PRIVATE_FAILED_BODY PRIVATE_DIAGNOSTIC")
        session.executions.append({"tool": "secret", "result": "PRIVATE_OTHER", "_direct_read": False, "_key": None})
        port.store.solidify(name="unrelated", code='return "PRIVATE_TOOL";', description="Unrelated")
        result = await call(client, "code", **ARGS, session_id=sid)
        order.append("result")
        assert (await publication(client, result))["message"] == generalize.SAVED, result
        assert "Saving tool" in result["text"]
        original = (await wait(client))
        assert original["version"] == "1.1.0" and not original.get("single_use"), port.new_tools.changes
        assert order == ["result", "writer"]
        assert len(model.requests) == 3
        assert len(ran(revit)) == 1 and len(checked(revit)) == 4
        assert len(dry_runs(revit)) == 2 and "HarnessCount0" in dry_runs(revit)[-1]["code"]
        assert not revit.events
        execution = result["execution"]
        data = {"task": ARGS["task"], "description": ARGS["description"], "code": BODY,
                "parameters": [dict(ID, source="default", required=False)],
                "flagged_lines": [{"line": 2, "text": BODY.splitlines()[1]}],
                "scene_default": [], "probes": {"source": "Host data read from Revit", "results": [json.dumps("Project1")]},
                "result": execution["result"], "expect": LEVELS_UNCHANGED,
                "helpers": json.loads(model.requests[0]["messages"][1]["content"])["helpers"], "executed_body": EXECUTED}
        assert len(data["helpers"]) <= checks.EXTRA_HELPERS
        for i in (0, 1):
            if i == 1:
                candidate = "return undefined_name;"
                diagnostics = json.loads(model.requests[i]["messages"][1]["content"])["diagnostics"]
                assert len(diagnostics) == 1 and "CS0103" in diagnostics[0]
                data.update(candidate=candidate, diagnostics=diagnostics)
            request = model.requests[i]
            assert request["messages"] == [{"role": "system", "content": checks.SYSTEM},
                                           {"role": "user", "content": compact(data)}]
            assert "PRIVATE_" not in json.dumps(request) and request["model"] == "planner"
        review = brief(model.requests[2])
        assert review["operation"] == "review" and review["old_body"] == numbered_code(BODY)
        assert review["new_body"] == numbered_code(NEW) and review["saving_as_tool"]
        assert review["old_flagged"] == [{"line": 2, "literals": ["{source_id}"]}] and not review["flagged"]
        assert review["old_result"] == execution["result"] and review["new_result"]["rolled_back"]
        status = await call(client, "status", report="full")
        changes = status["tool_changes"]
        assert [r["event"] for r in changes] == ["single_use", "generalize_queued", "generalized"]
        assert changes[-1]["limits"] == LIMITS and changes[-1]["via"] == "planner"
        assert changes[-1]["comparison"] == "changes and in-group expect"
        row, = status["tools_to_review"]
        assert row["generalized"] and row["limits"] == LIMITS and not port.new_tools.single_use()
        if watch:
            assert row["saved_in_this_document"] and port.new_tools.pending()[0]["document_id"] == "courtyard"
        else:
            assert "document_id" not in port.new_tools.pending()[0]
        assert port.store.load(NAME).code_template == NEW
        archive = port.new_tools.file.path.parent / "tool_versions" / f"{NAME}@1.0.0.yaml"
        assert "7001" in archive.read_text(encoding="utf-8") and not disk.marker(port.store, NAME).path.exists()
        assert [r["role"] for r in host.trace.rows if r.get("kind") == "generalize"] == ["coder", "coder", "monitor"]
        rows = [json.loads(line) for line in host.trace.path.read_text(encoding="utf-8").splitlines()]
        assert [r["role"] for r in rows if r.get("kind") == "generalize" and r.get("event") == "timing"] == [
            "coder", "coder", "monitor"]


@pytest.mark.parametrize("failure", ["structural", "scene_literal", "sandbox", "probe_refused", "compile",
                                     "dry_run_not_rolled_back", "changes", "expect", "document_changed", "monitor"])
async def test_failed_checks_never_replace(failure, monitored, model, level_counts, revit, monkeypatch):
    monkeypatch.setattr(generalize, "QUEUE", generalize.Queue())
    host = monitored(no_chat_approval=True)
    port = host.h.ports.revit
    old = []
    bodies = {"scene_literal": EXECUTED, "sandbox": 'return System.IO.File.ReadAllText("x");',
              "probe_refused": "return document.Delete(document.ActiveView.Id);", "compile": "return undefined_name;"}

    def writer(request):
        old.append(port.store.path_of(NAME).read_bytes())
        if failure == "structural":
            return rewrite(parameters=[{"name": "face", "type": "string", "description": "Wall face"}])
        return rewrite(code=bodies.get(failure, NEW))

    model.turns.extend([writer, writer if failure == "compile" else reply(**REJECT)])
    run = port.dry_run_code

    async def dry(code, params):
        data = await run(code, params)
        if failure == "dry_run_not_rolled_back":
            data.update(rolled_back=False)
        if failure == "document_changed":
            data["result"]["HarnessDocument"] = "different"
        if failure == "expect":
            data["result"]["After"] = [300]
        return data

    monkeypatch.setattr(port, "dry_run_code", dry)
    if failure == "changes":
        monkeypatch.setattr(checks, "ledger_counts", lambda *a: {"added": 2, "modified": 0, "deleted": None})
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **ARGS)
        assert (await publication(client, done))["single_use"]
        assert (await wait(client))["single_use"]
        last = (await call(client, "status"))["tool_changes"][-1]
        assert last["event"] == "generalize_failed" and last["check"] == failure, last
        assert OLD_PRIVATE not in str(last) and "code" not in last
        assert old[0] == port.store.path_of(NAME).read_bytes() and not disk.marker(port.store, NAME).path.exists()
        assert len(model.requests) == (2 if failure in ("monitor", "compile") else 1)
        assert len(ran(revit)) == 1


OLD_PRIVATE = "7001"


@pytest.mark.parametrize("form", [False, True])
@pytest.mark.usefixtures("saving_cards")
async def test_proposal_needs_explicit_acceptance(server, model, level_counts, form):
    host = server()
    port = host.h.ports.revit
    model.turns.append(rewrite())
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        assert (await wait(client))["single_use"]
        assert (await call(client, "status"))["tool_changes"][-1]["event"] == "needs_designer"
    prompts = []
    async with connect(host, accepting(prompts, {"keep": [], "generalize": ["t1"]}) if form else None) as client:
        if form:
            result = await call(client, "review_tools")
            assert LIMITS in str(prompts[-1].requested_schema)
        else:
            proposal = (await call(client, "review_tools"))["tools_to_review"][0]["proposal"]
            assert proposal["limits"] == LIMITS and proposal["generalized"]
            refused = await relay(client, accept_generalized=[NAME], keep=[NAME])
            assert refused["code"] == "invalid_arguments"
            assert refused["text"] == ("Call harness_review_tools with accept_generalized for pending proposals first, "
                                       "then after the designer reviews the new versions call harness_review_tools "
                                       "again with keep or discard.")
            assert port.store.load(NAME).version == "1.0.0" and not port.new_tools.kept()
            result = await relay(client, accept_generalized=[NAME])
        assert result["generalized"] == result["still_pending"] == [NAME]
        assert port.store.load(NAME).version == "1.1.0" and port.new_tools.pending()[0]["generalized"]
        assert not port.new_tools.kept()


@pytest.mark.parametrize("suffix", ["", "var a = new[]{level}; var b = new[]{ level }; "])
async def test_partial_parameterization_precedes_coder_and_default_dry_run(monitored, model, level_counts,
                                                                         tmp_path, revit, suffix):
    from tests.test_parameterize import BODY as original, PARAMS

    original = original.replace("return new", suffix + "var source = new ElementId({source_id}); return new")
    roles = tmp_path / "roles.yml"
    roles.write_text(roles.read_text(encoding="utf-8").replace(
        "roles: {", "  writer: {base_url: https://fake.example/v1, model: writer, api_key_env: LLM_API_KEY}\n"
                   "roles: {coder: writer, "), encoding="utf-8")
    host = monitored(no_chat_approval=True)
    port = host.h.ports.revit
    code = ('var walls = new FilteredElementCollector(document).OfClass(typeof(Wall));\n'
            'var typeName = "{floorType}"; var face = "{face}"; return walls.FirstElement().Location;')

    def writer(request):
        first = port.store.load(NAME)
        assert first.version == "1.0.0" and '"{floorType}"' in first.code_template
        assert request["model"] == "writer"
        data = json.loads(request["messages"][1]["content"])
        assert data["code"] == written_code.review_template(first) and data["parameters"] == first.parameters
        assert written_code.review_template(first) == original.replace('"Concrete"', '"{floorType}"')
        assert first.parameters[1]["default"] == "Concrete" and data["flagged_lines"][0]["line"] == 4
        face = dict(name="face", type="string", description="Wall face", default="Interior")
        return rewrite(code=code, parameters=[*first.parameters, face])

    model.turns.extend([reply(parameters=PARAMS[:1], leave=[2, 3, 4, 5, 6, 7]), writer, reply(**APPROVE)])
    async with connect(host, accepting([])) as client:
        result = await call(client, "code", **dict(ARGS, code=original))
        assert (await publication(client, result))["parameterized"]["added"] == ["floorType"]
        assert (await wait(client))["version"] == "1.1.0", port.new_tools.changes
        assert port.new_tools.changes[-1]["via"] == "coder"
        assert [p["default"] for p in port.store.load(NAME).parameters] == [7001, "Concrete", "Interior"]
        dry, = dry_runs(revit)
        assert '"Concrete"' in dry["code"] and '"Interior"' in dry["code"]
        assert len(model.requests) == 3
        review = brief(model.requests[-1])
        assert review["old_body"] == numbered_code(original.replace('"Concrete"', '"{floorType}"'))
        assert review["new_body"] == numbered_code(code)
        assert review["old_parameters"] == review["parameters"][:2]
        assert [(p["default"], p["value"], p["source"]) for p in review["parameters"]] == [
            (7001, 7001, "default"), ("Concrete", "Concrete", "default"), ("Interior", "Interior", "default")]
        assert review["old_rendered_sha256"] == hashlib.sha256(original.replace("{source_id}", "7001").encode()).hexdigest()
        rendered = code.replace("{floorType}", "Concrete").replace("{face}", "Interior")
        assert rendered in dry["code"] and review["rendered_sha256"] == hashlib.sha256(rendered.encode()).hexdigest()


async def test_rewrite_review_keeps_braces_in_old_and_new_bodies(monitored, model, level_counts):
    host = monitored(no_chat_approval=True)
    prefix = 'var s = "{literal}"; var values = new[]{s}; var spaced = new[]{ s }; // {values}\n'
    original, updated = prefix + BODY, prefix + NEW
    model.turns.extend([rewrite(code=updated), reply(**APPROVE)])
    async with connect(host, accepting([])) as client:
        result = await call(client, "code", **dict(ARGS, code=original))
        assert (await publication(client, result))["state"] == "generalizing"
        assert (await wait(client))["version"] == "1.1.0"
        review = brief(model.requests[-1])
        assert review["old_body"] == numbered_code(original)
        assert review["old_rendered_sha256"] == hashlib.sha256(original.replace("{source_id}", "7001").encode()).hexdigest()
        assert review["new_body"] == numbered_code(updated)
        rendered, errors = host.h.ports.revit.store.render(NAME, {})
        assert not errors and rendered != updated
        assert review["rendered_sha256"] == hashlib.sha256(rendered.encode()).hexdigest()
        assert written_code.review_template(host.h.ports.revit.store.load(NAME)) == updated


async def test_progress_rate_window_lines_and_history():
    t = [0]
    history = History()
    p = Progress("x" * 1000, "model", clock=lambda: t[0], history=history)
    assert p.snapshot() == {"stage": "queued", "elapsed_s": 0, "remaining_s": {"low": 21.47, "high": 49.07},
                            "basis": "default", "success_rate": None}
    p.enter("writing")
    p.delta("x" * 100)
    for now in range(1, 13):
        t[0] = now
        p.delta("x" * (100 if now <= 2 else 50))
    assert p.snapshot()["basis"] == "stream"
    assert p.snapshot()["remaining_s"] == {"low": 13.3, "high": 30.4}
    p.enter("checking")
    assert p.snapshot()["remaining_s"]["low"] == 4.2
    t[0] += 5
    p.enter("repairing")
    assert p.snapshot()["basis"] == "history"
    p.delta('{"planned_lines":'.ljust(20))
    t[0] += 4
    p.delta("2,".ljust(200))
    assert p.snapshot()["remaining_s"] == {"low": 32.62, "high": 74.56}
    p.enter("reviewing")
    assert p.snapshot()["remaining_s"]["high"] == 0
    p.enter("finished")
    assert p.snapshot()["remaining_s"] == {"low": 0, "high": 0}
    history.finish(True)
    history.finish(False)
    assert p.snapshot()["success_rate"] is None
    history.finish(False)
    assert p.snapshot()["success_rate"] == 1 / 3
    silent = Progress("x", "model", history=history, streaming=False)
    assert silent.snapshot()["basis"] == "history" and not silent.snapshot()["streaming"]


async def test_writer_order_and_deprecation():
    class Models:
        coder_configured = True
        async def resolve(self, role):
            assert role != "monitor"
            return ModelTarget(LLMSettings("https://fake.example", role, FAKE_KEY))

    async def create_message(**kwargs):
        assert kwargs["include_context"] == "none" and "tools" not in kwargs
        return SimpleNamespace(content=SimpleNamespace(text="ok"))
    caps = SimpleNamespace(sampling=True)
    ctx = SimpleNamespace(session=SimpleNamespace(client_capabilities=caps, create_message=create_message))
    models = Models()
    first = await checks.choose_writer(models, mcp_server.sampling_writer(ctx))
    assert first.via == "sampling" and await first.sample([{"content": "s"}, {"content": "u"}]) == "ok"
    caps.sampling = None
    assert mcp_server.sampling_writer(ctx) is None
    caps.sampling = True
    create_message.__deprecated__ = "2026-07-28"
    assert (await checks.choose_writer(models, mcp_server.sampling_writer(ctx))).via == "coder"
    models.coder_configured = False
    assert (await checks.choose_writer(models)).via == "planner"


@pytest.mark.parametrize("explicit", [True, False])
async def test_choice_then_published_call_and_shutdown(server, model, level_counts, revit, monkeypatch, explicit):
    host = server(no_chat_approval=True)
    port = host.h.ports.revit
    entered, release = pause(monkeypatch)
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **ARGS)
        await asyncio.wait_for(entered.wait(), 3)
        old = port.store.path_of(NAME).read_bytes()
        assert port.new_tools.pending()[0]["state"] == "generalizing"
        count = len(revit.requests)
        args = {"tool": NAME, "params": {}}
        choice = await call(client, "call", **args)
        assert choice["state"] == "choice" and choice["code"] == "tool_generalizing"
        assert choice["usable_now"] and choice["next"] == generalize.NEXT and choice["options"] == generalize.OPTIONS
        assert len(revit.requests) == count and choice["progress"]["stage"] == "writing"
        result = await call(client, "call", **args, **({"on_generalizing": "proceed"} if explicit else {}))
        assert result["execution"]["success"] and len(ran(revit)) == 2, result
        assert "code" not in (await call(client, "tools", names=[NAME]))
        other = await call(client, "code", **ARGS, session_id=done["session_id"])
        assert other["state"] == "choice"
        again = await call(client, "code", **ARGS, session_id=done["session_id"])
        assert again["generalizing"] == NAME and generalize.RAN in again["text"] and len(ran(revit)) == 3
        assert not release.is_set()
    assert port.store.path_of(NAME).read_bytes() == old
    assert port.new_tools.pending()[0]["state"] == "stored"
    assert not disk.marker(port.store, NAME).path.exists() and not generalize.QUEUE.jobs


async def test_wait_times_out_without_locking_and_returns_early(server, model, level_counts, monkeypatch):
    host = server(no_chat_approval=True)
    entered, release = pause(monkeypatch)
    model.turns.append(rewrite())
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        await asyncio.wait_for(entered.wait(), 3)
        listed = await call(client, "tools", query=NAME)
        assert listed["state"] == "choice" and listed["tools"][0]["state"] == "generalizing"
        assert "on_generalizing" not in str(listed) and "point 5" not in str(listed)
        assert "harness_call" in listed["next"] and "wait_s" in listed["next"]
        for args in ({"wait_s": 1}, {"wait_s": 31, "names": [NAME]}, {"wait_s": 0, "names": [NAME]}):
            assert (await call(client, "tools", **args))["state"] == "error"
        start = time.monotonic()
        waiting = asyncio.create_task(call(client, "tools", names=[NAME], wait_s=1))
        await asyncio.sleep(.03)
        write = await call(client, "call", tool=NAME, params={})
        assert write["execution"]["success"] and not waiting.done()
        assert (await waiting)["tools"][0]["state"] == "generalizing"
        assert time.monotonic() - start >= .98
        start = time.monotonic()
        waiting = asyncio.create_task(wait(client, seconds=10))
        release.set()
        assert (await waiting)["version"] == "1.0.0" and time.monotonic() - start < 5


@pytest.mark.usefixtures("saving_cards")
async def test_card_against_previous_version_does_not_run(monitored, model, level_counts, revit, monkeypatch):
    host = monitored()
    entered, release = pause(monkeypatch)
    model.turns.extend([rewrite(), reply(**APPROVE)])
    async with connect(host, accepting([])) as main, connect(host) as other:
        await call(main, "code", **ARGS)
        await asyncio.wait_for(entered.wait(), 3)
        card = await call(other, "call", tool=NAME, params={}, on_generalizing="proceed")
        assert card["card"]["spec"]["published"]["version"] == "1.0.0"
        release.set()
        assert (await wait(main))["version"] == "1.1.0"
        stale = await call(other, "confirm", **card_ids(card), designer_reply="Once")
        assert stale["code"] == "tool_changed" and "call the tool again" in stale["next"].lower(), stale
        assert len(ran(revit)) == 1


@pytest.mark.parametrize("action", ["discard", "replace", "edit"])
@pytest.mark.usefixtures("saving_cards")
async def test_foreground_wins(monitored, server, model, level_counts, monkeypatch, action):
    host, other = monitored(), server()
    port = host.h.ports.revit
    entered, release = pause(monkeypatch)
    model.turns.extend([rewrite(), reply(**APPROVE)])
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        await asyncio.wait_for(entered.wait(), 3)
        job = generalize.QUEUE.running
        path = port.store.path_of(NAME)
        if action == "edit":
            path.write_bytes(path.read_bytes() + b"\n# external edit\n")
        elif action == "discard":
            async with connect(other) as second:
                assert (await relay(second, discard=[NAME]))["discarded"] == [NAME]
        else:
            async with connect(other, accepting([])) as second:
                args = dict(ARGS, replaces=NAME, code="return document.Title;")
                assert (await call(second, "code", **args))["state"] == "choice"
                done = await call(second, "code", **args)
                assert (await publication(second, done))["version"] == "1.1.0", done
        before = path.read_bytes() if path.exists() else None
        release.set()
        await asyncio.wait_for(job.task, 4)
        assert (await call(client, "status"))["tool_changes"][-1]["event"] == "generalize_superseded"
        assert (path.read_bytes() if path.exists() else None) == before


async def test_other_scene_only_one_followup(server, model, level_counts, monkeypatch, revit):
    host = server(no_chat_approval=True)
    entered, release = pause(monkeypatch)
    model.turns.extend([rewrite(), rewrite()])
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        await asyncio.wait_for(entered.wait(), 3)
        different = dict(ARGS, name="second_boundary", code=EXECUTED.replace("7001", "9001"))
        assert (await call(client, "code", **different))["state"] == "choice"
        assert len(ran(revit)) == 1
        for n in ("9001", "9002"):
            result = await call(client, "code", **dict(different, code=EXECUTED.replace("7001", n)))
            assert result["generalizing"] == NAME and "new_tools" not in result
        assert not host.h.ports.revit.store.path_of(different["name"])
        release.set()
        await wait(client)
        requests = [json.loads(item["messages"][1]["content"]) for item in model.requests]
        assert len(requests) == 2 and "second_example" not in requests[0]
        assert requests[1]["second_example"]["code"] == different["code"]
        assert "No probe" in requests[1]["probes"]["results"]


async def test_foreground_card_starts_during_bridge_preparation(server, model, level_counts, monkeypatch, revit):
    host = server(no_chat_approval=True)
    port = host.h.ports.revit
    entered, release = asyncio.Event(), asyncio.Event()
    original = port.dry_run_code

    async def prepare(code, parameters):
        entered.set()
        await release.wait()
        return await original(code, parameters)

    model.turns.append(rewrite())
    monkeypatch.setattr(port, "dry_run_code", prepare)
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        await asyncio.wait_for(entered.wait(), 3)
        with host.h.ports.writes.executing():
            release.set()
            await asyncio.sleep(.15)
            assert not dry_runs(revit)
        await wait(client)
        assert len(dry_runs(revit)) == 1 and port.new_tools.changes[-1]["event"] == "needs_designer"


async def test_busy_write_has_priority(server, model, level_counts, monkeypatch, revit):
    host = server(no_chat_approval=True)
    entered, release = pause(monkeypatch)
    model.turns.append(rewrite())
    monkeypatch.setattr(checks, "BUSY_SECONDS", .15)
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        await asyncio.wait_for(entered.wait(), 3)
        with host.h.ports.writes.attempt(False):
            release.set()
            await wait(client)
            assert not dry_runs(revit)
        assert (await call(client, "status"))["tool_changes"][-1]["check"] == "document_busy"


@pytest.mark.parametrize("reason", ["disabled", "no_writer", "no_expect", "reusable"])
async def test_no_job(server, model, level_counts, monkeypatch, reason):
    if reason == "no_writer":
        monkeypatch.delenv("LLM_API_KEY")
    host = server(no_chat_approval=True, no_generalize=reason == "disabled")
    args = ARGS.copy()
    if reason == "no_expect":
        args.pop("expect")
    if reason == "reusable":
        args["code"] = NEW
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **args)
        assert (await publication(client, done))["saved"]
        assert len((await call(client, "status"))["tool_changes"]) == 1
        assert not model.requests and not generalize.QUEUE.jobs


def distinct(n):
    return dict(ARGS, name=f"unique_{n}", task=f"Inspect special object {n}", description=f"Object {n}.",
                code=f"// LabelMarker\nvar obj{n} = new ElementId({{source_id}}); return obj{n};",
                parameters=[dict(ID, default=n + 500)])


async def test_one_running_three_waiting_and_shutdown(server, model, level_counts, monkeypatch):
    host = server(no_chat_approval=True)
    port = host.h.ports.revit
    entered, _ = pause(monkeypatch)
    async with connect(host, accepting([])) as client:
        for n in range(5):
            done = await call(client, "code", **distinct(n))
            assert "execution" in done and (await publication(client, done))["single_use"], done
            if n == 0:
                await asyncio.wait_for(entered.wait(), 3)
        assert generalize.QUEUE.running.name == "unique_0"
        assert [job.name for job in generalize.QUEUE.waiting] == ["unique_2", "unique_3", "unique_4"]
        await wait(client, "unique_1")
        changes = (await call(client, "status"))["tool_changes"]
        assert any(c.get("check") == "queue_limit" and c["name"] == "unique_1" for c in changes)
        assert len(list(port.store.user_dir.glob("*.generalizing"))) == 4
    assert not list(port.store.user_dir.glob("*.generalizing"))
    assert all(r["state"] == "stored" for r in port.new_tools.pending())
    assert len(port.new_tools.pending()) == 5 and not generalize.QUEUE.jobs


async def test_queued_other_scene_across_two_hosts_and_exclusive_takeover(server, model, level_counts, monkeypatch):
    host, other = server(no_chat_approval=True), server(no_chat_approval=True)
    entered, release = pause(monkeypatch)
    model.turns.extend([rewrite(), rewrite()])
    store = host.h.ports.revit.store
    async with connect(host, accepting([])) as client, connect(other, accepting([])) as second:
        await call(client, "code", **distinct(1))
        await asyncio.wait_for(entered.wait(), 3)
        store.user_dir.joinpath(f"{NAME}.generalizing").write_text(json.dumps({
            "pid": 100, "start": time.time() - 361, "token": "abandoned", "digest": "x"}))
        await publication(client, await call(client, "code", **ARGS))
        job, = generalize.QUEUE.waiting
        assert job.name == NAME and job.queued["progress"]["stage"] == "queued"
        from copy import copy
        competing = copy(job)
        competing.revit = other.h.ports.revit
        competing.token = "competing"
        assert not disk.claim(competing)
        assert not disk.live({"pid": 2147483647, "start": time.time()})
        code = EXECUTED.replace("7001", "7111")
        done = await call(second, "code", **dict(ARGS, code=code, name="new_boundary"), on_generalizing="proceed")
        assert done["generalizing"] == NAME and not store.path_of("new_boundary")
        release.set()
        await wait(client)
        assert len(model.requests) == 2
        assert json.loads(model.requests[-1]["messages"][-1]["content"])["second_example"]["code"] == code
        assert not disk.marker(store, NAME).path.exists()


@pytest.mark.parametrize("relation", ["extension", "same"])
async def test_monitor_includes_hidden_lineage_before_execution(monitored, model, level_counts, revit,
                                                                monkeypatch, relation):
    host = monitored(no_chat_approval=True)
    entered, _ = pause(monkeypatch)
    decision = reply(relation=relation, tool=NAME, why="Same wall survey in a different view.")
    model.turns.extend([decision])
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        await asyncio.wait_for(entered.wait(), 3)
        args = dict(ARGS, name="boundary", description="Survey walls.", code="return document.Title;")
        first = await call(client, "code", **args)
        assert first["state"] == "choice" and first["tool"] == NAME, first
        assert brief(model.requests[-1])["candidates"][0]["name"] == NAME
        assert len(ran(revit)) == 1 and len(checked(revit)) == 1
        now = await call(client, "code", **args)
        assert now["generalizing"] == NAME and not host.h.ports.revit.store.path_of("boundary")
        assert len(model.requests) == 1


async def test_changes_only_and_signed_in_group_comparisons(server):
    async with server().h.bound():
        compare_counts()


@pytest.mark.parametrize("repair", [False, True])
@pytest.mark.parametrize("effect", ["document.Save();", "document.Export(dir, name, opts);",
                                    'document.Application.SharedParametersFilename = "x";'])
async def test_external_effect_in_either_candidate_stops_before_compile(server, model, level_counts, revit, repair,
                                                                      effect):
    host = server(no_chat_approval=True)
    if repair:
        model.turns.append(rewrite(code="return undefined_name;"))
    model.turns.append(rewrite(code=effect + " " + NEW, uses=["Pt"]))
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        assert (await wait(client))["single_use"]
        assert (await call(client, "status"))["tool_changes"][-1]["check"] == "probe_refused"
        assert len(checked(revit)) == 1 + repair and not dry_runs(revit)
        assert not host.h.ports.revit.new_tools.pending()[0].get("proposal")


async def test_rewrite_question_becomes_a_note(monitored, model, level_counts):
    host = monitored(no_chat_approval=True)
    model.turns.extend([rewrite(), reply(verdict="ask", question="Which wall?",
                                                   reason="The wall could refer to either extent.")])
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        assert (await wait(client))["version"] == "1.1.0"
        request = model.requests[-1]
        schema = request["tools"][0]["function"]["parameters"]["properties"]
        assert schema["verdict"]["enum"] == ["approve", "reject"] and "question" not in schema
        assert "Approve with a note" in request["messages"][0]["content"]
        assert "ask the caller" not in request["messages"][0]["content"]


@pytest.mark.parametrize("version", [1, 2])
async def test_circuit_cleanup_is_exempt_for_rewrite_but_still_careful(server, model, level_counts, revit, version):
    host = server(no_chat_approval=True)
    port = host.h.ports.revit
    model.turns.append(rewrite(uses=["CircuitLoops"]))
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        await wait(client)
        row, = port.new_tools.pending()
        assert dry_runs(revit) and row["proposal"]["save"]["uses"]["CircuitLoops"] == 2
        root = helpers.catalogue.versions["CircuitLoops", version]
        pins = {h.name: h.version for h in helpers.catalogue.resolve(["CircuitLoops"], root=root)}
        row["proposal"]["save"]["uses"] = pins
        port.new_tools.file.write({"tools": [row]})
        disk.accept(port, row)
        assert port.store.load(NAME).version == "1.1.0"
        port.new_tools.trust(port.store, NAME, pending=port.new_tools.pending()[0])
        assert host.careful(None, NAME) == "code that deletes"


@pytest.mark.parametrize("stage", ["probe", "writer", "publish"])
async def test_refuse_effect_in_pinned_dependency(server, model, level_counts, revit, monkeypatch, stage):
    host = server(no_chat_approval=True)
    port = host.h.ports.revit
    async with connect(host, accepting([])) as client:
        if stage == "publish":
            model.turns.append(rewrite(uses=["Pt"]))
            await call(client, "code", **ARGS)
            await wait(client)
            assert port.new_tools.pending()[0]["proposal"]["save"]["uses"]["Ft"] == 1
        helper = helpers.catalogue.latest["Ft"]
        unsafe = helper.model_copy(update={"body": helper.signature + " { document.Save(); return 1; }"})
        monkeypatch.setitem(helpers.catalogue.latest, "Ft", unsafe)
        monkeypatch.setitem(helpers.catalogue.versions, ("Ft", 1), unsafe)
        if stage == "probe":
            result = await call(client, "code", task="Read", code=NEW, uses=["Pt"], probe=True)
            assert result["code"] == "probe_refused" and not revit.requests
        elif stage == "writer":
            model.turns.append(rewrite(uses=["Pt"]))
            await call(client, "code", **ARGS)
            await wait(client)
            assert (await call(client, "status"))["tool_changes"][-1]["check"] == "probe_refused"
            assert not dry_runs(revit)
        else:
            with pytest.raises(ValueError, match="probe_refused"):
                disk.accept(port, port.new_tools.pending()[0])
            assert port.store.load(NAME).version == "1.0.0"


@pytest.mark.parametrize("relayed", [True, False])
async def test_single_use_replacement_proposal_preserves_kept_restore(server, model, level_counts, monkeypatch, relayed):
    host = server()
    port = host.h.ports.revit
    port.store.solidify(name=NAME, code="return document.Title;", description="Report the title.")
    port.new_tools.trust(port.store, NAME)
    path = port.store.path_of(NAME)
    first = path.read_bytes()
    entered, release = pause(monkeypatch)
    model.turns.append(rewrite())
    async with connect(host, accepting([])) as client:
        result = await call(client, "code", **ARGS, replaces=NAME)
        assert (await publication(client, result))["single_use"]
        await asyncio.wait_for(entered.wait(), 3)
        claimed, = port.new_tools.pending()
        assert claimed["file_sha256"] == claimed["claimed_sha256"] and claimed["changed_from"] == "1.0.0"
        release.set()
        await wait(client)
        pending, = port.new_tools.pending()
        assert "claimed_sha256" not in pending and pending["file_sha256"] == claimed["file_sha256"]
        assert (await call(client, "status"))["tool_changes"][-1]["event"] == "needs_designer"
    async with connect(host) as client:
        assert (await relay(client, accept_generalized=[NAME]))["generalized"] == [NAME]
        assert port.store.load(NAME).version == "1.2.0"
        assert port.new_tools.pending()[0]["restore"]["version"] == "1.0.0"
    async with connect(host, None if relayed else accepting([], {"keep": []})) as client:
        result = await relay(client, discard=[NAME]) if relayed else await call(client, "review_tools")
        assert result["discarded"] == [NAME] and path.read_bytes() == first
        assert port.store.load(NAME).version == "1.0.0"
        assert host.user_review(NAME)[1] is not relayed
        if relayed:
            assert result["still_pending"] == [NAME] and not port.new_tools.kept()
            row, = port.new_tools.pending()
            assert row["code_sha256"] == claimed["restore"]["code_sha256"] and "restore" not in row
            assert row["description"] == "Report the title."
        else:
            assert not port.new_tools.pending()


async def test_heartbeat_keeps_waiting_and_writing_claims_live(server, model, level_counts, monkeypatch):
    assert 0 < generalize.HEARTBEAT_SECONDS <= 30
    host = server(no_chat_approval=True)
    store = host.h.ports.revit.store
    entered, release = pause(monkeypatch)
    monkeypatch.setattr(generalize, "HEARTBEAT_SECONDS", .03)
    now = [time.time()]
    monkeypatch.setattr(disk, "time", SimpleNamespace(time=lambda: now[0]))
    model.turns.extend([rewrite(), rewrite()])
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        await asyncio.wait_for(entered.wait(), 3)
        await publication(client, await call(client, "code", **distinct(2)))
        start = now[0]
        for _ in range(2):
            now[0] += 200
            for name in (NAME, "unique_2"):
                async with asyncio.timeout(3):
                    while disk.marker(store, name).read().get("beat") != now[0]:
                        await asyncio.sleep(.01)
                marker = disk.active(store, name)
                assert marker["start"] == start and marker["beat"] == now[0]
                assert not disk.live(dict(marker, beat=now[0] - 361, start=now[0]))
        release.set()
        await wait(client, "unique_2")
        assert len(model.requests) == 2


@pytest.mark.parametrize("error", ["no_dry_run", "blocked", "timeout: capabilities unavailable"])
async def test_predispatch_refusal_allows_second_scene(server, model, level_counts, monkeypatch, error):
    host = server(no_chat_approval=True)
    port = host.h.ports.revit
    entered, release = pause(monkeypatch)
    model.turns.extend([rewrite(), rewrite()])

    async def refused(*args):
        return dry_run.reply(error=error)

    monkeypatch.setattr(port, "dry_run_code", refused)
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        await asyncio.wait_for(entered.wait(), 3)
        job = generalize.QUEUE.running
        disk.contribute(port.store, NAME, job.token, EXECUTED.replace("7001", "9001"), "doc", None)
        release.set()
        await wait(client)
        status = await call(client, "status")
        assert len(model.requests) == 2 and "notice" not in status and not generalize.QUEUE.halted
        assert status["tool_changes"][-1]["check"] == "dry_run_unavailable"
        for row in status["tool_changes"][1:]:
            assert row["state"] == row["progress"]["stage"] == "finished"
            assert row["progress"]["remaining_s"] == {"low": 0, "high": 0}


async def test_unconfirmed_rollback_warns_once_and_stops_all_jobs(server, model, level_counts, revit, monkeypatch):
    monkeypatch.setattr(generalize, "QUEUE", generalize.Queue())
    host, other = server(no_chat_approval=True), server(no_chat_approval=True)
    port = host.h.ports.revit
    diagnostics = []
    monkeypatch.setattr(host.output, "diagnostic", diagnostics.append)
    entered, release = pause(monkeypatch)
    model.turns.append(rewrite())
    run = port.dry_run_code

    async def uncertain(*args):
        receipt = await run(*args)
        return dry_run.reply(error="timeout", evidence_id=receipt["evidence_id"], hint=dry_run.NO_REPLY_HINT)

    async with connect(host, accepting([])) as client, connect(other, accepting([])) as second:
        await call(client, "code", task="Title", code="return document.Title;", probe=True)
        monkeypatch.setattr(port, "dry_run_code", uncertain)
        await call(client, "code", **ARGS)
        await asyncio.wait_for(entered.wait(), 3)
        await publication(second, await call(second, "code", **distinct(1)))
        job = generalize.QUEUE.running
        disk.contribute(port.store, NAME, job.token, EXECUTED.replace("7001", "9001"), "doc", None)
        queued, = generalize.QUEUE.waiting
        release.set()
        await asyncio.wait_for(job.task, 4)
        await asyncio.wait_for(queued.task, 4)
        assert "notice" not in await call(second, "status")
        notice = f"A background check may have left changes in the model: {NAME}. Tell the designer."
        status = await call(client, "status")
        assert status["notice"] == notice and diagnostics.count(notice) == 1
        assert status["tool_changes"][-1]["check"] == "dry_run_not_rolled_back"
        assert "notice" not in await call(client, "tools", names=[NAME])
        assert (await publication(second, await call(second, "code", **distinct(2))))["single_use"]
        assert generalize.QUEUE.halted and not generalize.QUEUE.jobs and len(model.requests) == 1
        assert len(dry_runs(revit)) == 2
        assert [r["action"] for r in Ledger().recent() if "dry_run" in r["action"]] == [
            "generalize_dry_run", "dry_run"]


async def test_stop_between_ready_and_writing_sends_nothing(server, model, level_counts, revit, monkeypatch):
    host = server(no_chat_approval=True)
    enter = generalize.Job.enter

    async def stop_on_entry(job, stage):
        assert stage == "writing" and job.progress.stage == "queued"
        job.stop("cancelled")
        await enter(job, stage)

    monkeypatch.setattr(generalize.Job, "enter", stop_on_entry)
    model.turns.append(rewrite())
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        await wait(client)
        assert (await call(client, "status"))["tool_changes"][-1]["check"] == "cancelled"
        assert not model.requests and len(checked(revit)) == 1 and not dry_runs(revit)


def compare_counts():
    expected = [{"category": "floor", "expected": 2}, {"category": "door", "expected": -1}]
    original = {"added": 2, "modified": None, "deleted": 0}
    data = {"success": True, "rolled_back": True, "changes": {"added": {"count": 2}, "modified": 1},
            "result": {"HarnessDocument": "doc", "Value": 5}}
    details = {}
    assert checks.compare(data, "doc", original, expected, details)["result"] == 5
    assert details["comparison"] == "changes only: in-group counts unavailable"
    data["result"].update(Before=[109, 3], After=[111, 2])
    assert checks.compare(data, "doc", original, expected, details)["changes"]["added"] == 2
    data["result"]["After"][1] = 3
    with pytest.raises(checks.Failed, match="expect"):
        checks.compare(data, "doc", original, expected, details)
