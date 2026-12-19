"""Rollback-only written reads through the MCP client and the bridge's private TCP fake."""
import json
from dataclasses import replace

import pytest
from mcp import types
from revit_bridge.capabilities import ToolStore
from revit_bridge.evidence.ledger import Ledger

from revit_harness import mcp_server
from revit_harness.cards import line_json
from revit_harness.lean_context import EXECUTIONS_KEPT
from tests.fake_model import FAKE_KEY, text_turn
from tests.fake_revit import COMPILE_ERROR, FakeRevit, model_handler, with_check_code
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, brief, monitored, reply
from tests.test_project_grants import choose, designer
from tests.test_session_results import planner_data, run_turn
from tests.test_write_code import ARGS, LEVELS_UNCHANGED, accepting, call, checked, compiling


pytestmark = pytest.mark.anyio
TITLE = {"probe": True, "task": "Read the document title", "code": "return document.Title;"}
DRY = "dry_run_code_in_revit"


def dry_runs(revit):
    return [r["params"] for r in revit.requests if r["method"] == DRY]


async def test_caller_body_limits_for_probes_and_cards(server, compiling, revit):
    def body(chars):
        return ("//" + "x" * 397 + "\n") * (chars // 400 - 1) + "return 1; //".ljust(400, "x")

    async with connect(server()) as client:
        for code in ("//\u2028" * 301 + "return 1;", body(24_000), "return 1; //".ljust(24_000, "x")):
            result = await call(client, "code", **dict(TITLE, code=code))
            assert result["rolled_back"] and "card" not in result
        failed = await call(client, "code", **dict(TITLE, code=" " + body(24_000)))
        assert failed["code"] == "code_too_long" and "limit is 24000" in failed["text"]
        assert "probe mode" in failed["text"] and "card" not in failed["text"]
        assert "may be longer" not in failed.get("next", "")
        for code, limit in (("//\r\n" * 120 + "return 1;", 120), (" " + body(8000), 8000),
                            ("return 1; //".ljust(401, "x"), 400)):
            failed = await call(client, "code", **dict(ARGS, code=code))
            assert failed["code"] == "code_too_long" and f"limit is {limit}" in failed["text"]
            assert "Ask mode" in failed["text"]
            assert "harness_tools with kind helpers" in failed["next"] and "probe may be longer" in failed["next"]
        assert len(checked(revit)) == len(dry_runs(revit)) == 3


@pytest.mark.parametrize("mode,grant", [("ask", False), ("ask", True), ("never", False),
                                        ("client", False), ("auto", False)])
@pytest.mark.parametrize("route", ["direct", "delegate"])
async def test_probe_is_only_a_read(server, compiling, model, revit, monkeypatch, mode, grant, route):
    host, forms = server(mode, route=route), []
    if grant:
        host.grants.add("*")
    port = host.h.ports.revit

    def forbidden(*args, **kwargs):
        pytest.fail("A probe reached the card, save or approved execution path")

    monkeypatch.setattr(port, "run_code", forbidden)
    monkeypatch.setattr(ToolStore, "solidify", forbidden)
    monkeypatch.setattr(host.h, "prepare_code", forbidden)
    monkeypatch.setattr(host.service, "_approve", forbidden)
    version = host.h.ports.writes.read_version()
    async with designer(host, choose(forms, 1)) as client:
        result = await call(client, "code", **TITLE)
        assert result["state"] == "answered" and result["probe"] and result["rolled_back"]
        assert result["execution"]["result"] == "Project1" and result["execution"]["success"]
        assert not {"card", "confirm", "form", "new_tools", "granted", "monitor", "ignored"} & result.keys()
        assert not forms and not host.granted_runs and not model.requests
        assert not host.service.has_pending_card(result["session_id"])
        assert version == host.h.ports.writes.read_version()
        assert not port.new_tools.pending() and not port.new_tools.changes
        assert not list(port.store.user_dir.glob("*.yaml"))
        assert dry_runs(revit) == [checked(revit)[0]["params"]] == [{"code": TITLE["code"], "parameters": []}]
        assert not [r for r in revit.requests if r["method"] == "send_code_to_revit"]
        row, = Ledger().recent()
        assert row["action"] == "dry_run" and row["id"] == result["execution"]["evidence_id"]
        assert row["host"] == port.host and row["scope"] == port.scope and not row["confirmed_by"]
        assert row["result_summary"]["rolled_back"]
        status = await call(client, "status")
        assert not status["tool_changes"] and "tools_to_review" not in status


async def test_only_probe_ignores_card_fields_and_preserves_argument_binding(monitored, model, revit, compiling):
    host = monitored()
    host.grants.add("*")
    value = "quoted text " * 100
    args = dict(TITLE, code='return "{prefix}";', parameters=[dict(ARGS["parameters"][0], default=value)])
    async with connect(host) as client:
        result = await call(client, "code", **args, name="create_wall", description=0, considered="no",
                            expect=[], replaces="missing", context="Not needed on a probe.")
        assert result["state"] == "answered"
        assert result["ignored"] == ["name", "description", "considered", "expect", "replaces", "context"]
        body, = dry_runs(revit)
        assert body == checked(revit)[0]["params"]
        assert "parameters[0]" in body["code"] and body["parameters"] == [value]
        assert not model.requests and not host.granted_runs
        # With optional description and considered, false is a valid write and requires approval.
        assert (await call(client, "code", **(TITLE | {"probe": False})))["code"] == "ask_in_chat"
        for bad in ({"probe": 1}, {"probe": "true"}, {"review": "approve"}):
            assert (await call(client, "code", **(TITLE | bad)))["code"] == "invalid_arguments"
        missing = await call(client, "code", **{k: v for k, v in TITLE.items() if k != "code"})
        assert missing["code"] == "invalid_arguments" and "code" in missing["text"]
        assert len(dry_runs(revit)) == 1
        # Task book 30 L2: with chat approval a probe without task takes "probe" as its task.
        untitled = await call(client, "code", **{k: v for k, v in TITLE.items() if k != "task"})
        assert untitled["state"] == "answered" and untitled["normalized"] == ['task <- "probe"'], untitled
        assert len(dry_runs(revit)) == 2


async def test_probe_cannot_consume_or_replace_an_approval(server, compiling, revit):
    host, forms = server(), []
    async with designer(host, choose(forms, 0), protocol="2026-07-28") as client:
        async def invoke(args, **kwargs):
            return await client.session.call_tool("harness_code", args, allow_input_required=True, **kwargs)

        assert (await invoke(TITLE)).structured_content["rolled_back"]
        ticket = await invoke(ARGS)
        sid = host.issued[ticket.request_state].binding["sid"]
        before = host.service.proposal_instance(sid)
        assert (await invoke(dict(TITLE, session_id=sid))).structured_content["rolled_back"]
        assert host.service.proposal_instance(sid) is before and host.service.has_pending_card(sid)
        stolen = await invoke(dict(ARGS, probe=True), request_state=ticket.request_state, input_responses={
            "approve": types.ElicitResult(action="accept", content={"decision": "once"})})
        assert stolen.structured_content["code"] == "invalid_approval_reply"
        assert len(dry_runs(revit)) == 2 and all(r["action"] == "dry_run" for r in Ledger().recent())


@pytest.mark.parametrize("extra,code", [
    ({"code": "return document.Delete(new ElementId(42L));"}, "probe_refused"),
    ({"code": "doc.Delete(id);"}, "probe_refused"),
    ({"code": "app.DocumentChanged += Tick; return 0;"}, "probe_refused"),
    ({"code": "Process.Start(\"x\"); return 0;"}, "blocked_code"),
    ({"code": "dynamic x = document; return x.Title;"}, "blocked_code"),
    ({"code": "return 1; //" + FAKE_KEY}, "secret_in_code"),
    ({"code": "return 1; //".ljust(24_001, "x")}, "code_too_long"),
    ({"parameters": [{"name": "p", "type": "string", "default": "x" * 4000}]}, "invalid_args"),
    ({"parameters": [{"name": "n", "type": "int"}]}, "invalid_args"),
])
async def test_probe_refused_before_contact(server, revit, compiling, extra, code):
    host = server("auto", auto_budget=1)
    async with connect(host) as client:
        failed = await call(client, "code", **(TITLE | extra))
        assert failed["state"] == "error" and failed["code"] == code and "card" not in failed
        if code == "probe_refused":
            assert failed["errors"][0]["reason"] in failed["text"]
        assert not revit.requests and not Ledger().recent() and not host.budget.used


async def test_probe_compile_diagnostics_and_auto_budget(server, compiling, revit):
    host = server("auto", auto_budget=1)
    async with connect(host) as client:
        failed = await call(client, "code", **dict(TITLE, code="return undefined_name;"))
        assert failed["code"] == "compile_failed" and "CS0103" in failed["errors"][0]["diagnostics"][0]
        assert not host.budget.used and not dry_runs(revit) and not Ledger().recent()
        assert (await call(client, "code", **TITLE))["rolled_back"]
        assert host.budget.used == 1 and not host.budget.reserved
        refused = await call(client, "code", **TITLE)
        assert refused["code"] == "auto_budget" and "card" not in refused
        assert len(checked(revit)) == 2 and len(dry_runs(revit)) == 1


async def test_direct_run_limit_and_owner_code_switch(server, revit, compiling):
    host = server()
    host.h.options = replace(host.h.options, direct_run_limit=0)
    async with connect(host) as client:
        assert (await call(client, "code", **TITLE))["code"] == "read_limit"
        host.h.options = replace(host.h.options, direct_run_limit=1)
        host.h.profile = replace(host.h.profile, write_code=False)
        assert (await call(client, "code", **TITLE))["code"] == "write_code_off"
    assert not revit.requests and not Ledger().recent()


@pytest.mark.parametrize("failure", ["missing", "false", "unsupported", "runtime"])
async def test_probe_requires_both_success_and_rollback(server, compiling, revit, failure):
    host = server("auto", auto_budget=1)
    original = revit.handler

    def handler(request):
        if request["method"] != DRY:
            return original(request)
        if failure == "unsupported":
            return FakeRevit.error(request["id"], -32601, "No dry run")
        answer = {"success": True, "result": "123"}
        if failure == "false":
            answer["rolled_back"] = False
        if failure == "runtime":
            answer.update(success=False, rolled_back=True, error="Probe failed", diagnostics=[COMPILE_ERROR])
        return FakeRevit.ok(request["id"], answer)

    revit.handler = handler
    async with connect(host) as client:
        failed = await call(client, "code", **TITLE)
        assert failed["state"] == "error" and "card" not in failed
        assert not host.h.find_session(failed["session_id"]).executions
        assert not any(r["method"] == "send_code_to_revit" for r in revit.requests)
        if failure == "unsupported":
            assert failed["code"] == "probe_unavailable" and not host.budget.used and not Ledger().recent()
            assert all(s in failed["next"] for s in ("add-in cannot probe", "built-in tools", "normal code card"))
            return
        assert host.budget.used == 1 and not failed["execution"]["success"]
        assert failed["execution"]["evidence_id"] == Ledger().recent()[0]["id"]
        if failure == "runtime":
            assert failed["code"] == "execution_failed" and failed["rolled_back"]
            assert failed["execution"]["diagnostics"] == [COMPILE_ERROR]
        else:
            assert failed["code"] == "dry_run_not_rolled_back" and not failed["rolled_back"]
            assert "stop" in failed["next"].lower() and "report to the designer at once" in failed["next"]


async def test_modifying_probe_reports_counts_and_leaves_model_alone(server, revit):
    revit.document_changes = True
    revit.handler = with_check_code(revit.handler)
    code = "return Wall.Create(document, line, levelId, false).Id;"
    count = 'return Enum.Parse(typeof(BuiltInCategory), "OST_Walls").GetElementCount();'

    def walls():
        result = revit.handler({"method": "send_code_to_revit", "params": {"code": count}, "id": 0})
        return json.loads(result["result"]["result"])

    before = walls()
    async with connect(server()) as client:
        result = await call(client, "code", **dict(TITLE, code=code))
    assert result["state"] == "answered" and result["rolled_back"]
    assert result["changes"] == {"added": 1, "modified": 0, "deleted": 0}
    assert "The code changed 1 elements; all changes were rolled back." in result["text"]
    assert walls() == before and not revit.change_seq and not revit.events
    assert result["changes"] == Ledger().recent()[0]["result_summary"]["changes"]


async def test_probe_bound_includes_escaping_and_marker(server, revit):
    value = {"radius": -0.0, "note": FAKE_KEY + 'x"\\' * 15_000}
    revit.handler = with_check_code(model_handler(result=value))
    host = server()
    async with connect(host) as client:
        result = await call(client, "code", **dict(TITLE, code="return radius;"))
        text = result["execution"]["result"]
        assert result["cut"] and 19990 < len(line_json(text)) <= 20_000
        assert "[cut by the host:" in text and "characters in total" in text
        assert "-0.0" not in text and "[redacted]" in text
        memory, = host.h.find_session(result["session_id"]).executions
        assert "[cut by the host:" in memory["result"] and len(memory["result"]) < 6100
        assert FAKE_KEY not in str(memory)


async def test_probe_reaches_planner_and_monitor_without_invalidating_reads(monitored, model, revit):
    host = monitored()
    host.grants.add("*")
    value = {"kind": "Arc", "radius": 10.25, "center": [-0.0, 1, 2], "note": FAKE_KEY}
    revit.handler = with_check_code(model_handler(result=value))
    async with connect(host, accepting([])) as client:
        first = await call(client, "call", tool="query_levels", params={})
        sid = first["session_id"]
        for n in range(EXECUTIONS_KEPT + 1):
            result = await call(client, "code", probe=True, session_id=sid, task="Read wall curve",
                                code="return document.GetElement(new ElementId({id}));",
                                parameters=[{"name": "id", "type": "int", "default": n}])
            assert result["execution"]["result"]["kind"] == "Arc" and "-0.0" not in line_json(result)
        assert not model.requests and not host.granted_runs
        model.script("planner", run_turn("query_levels"), text_turn("Reported."))
        repeat = await call(client, "request", session_id=sid, message="Which levels?")
        assert repeat["repeated_run"] and repeat["earlier_result"]["tool"] == "query_levels"
        history = planner_data(model)["earlier_executions"]
        assert "Data from the host" in history["note"]
        probes = [r for r in history["items"] if r.get("probe")]
        assert [p["params"]["id"] for p in probes] == list(range(1, EXECUTIONS_KEPT + 1))
        assert "Arc" in probes[-1]["result"] and "[redacted]" in probes[-1]["result"]
        assert all(p["rolled_back"] and p["task"] == "Read wall curve" for p in probes)
        revit.handler = with_check_code(model_handler())
        model.turns.append(reply(**APPROVE))
        done = await call(client, "code", **ARGS, session_id=sid, expect=LEVELS_UNCHANGED)
        assert done.get("monitor_reviewed") and host.granted_runs == 1, done
        assert brief(model.requests[-1])["probes"] == probes[::-1] and "_write_count" not in str(probes)


async def test_probe_advice_on_tool_misses_and_count_mismatch(monitored, model, compiling):
    model.turns.append(reply(picks=[], none_fit=True))
    async with connect(monitored(), accepting([])) as client:
        for args in ({"query": "zzqqzz"}, {"task": "Read a radius"}):
            miss = await call(client, "tools", **args)
            assert miss["none_fit"] and "probe: true" in miss["next"]
        failed = await call(client, "code", **dict(ARGS, code="return undefined_name;"))
        assert failed["code"] == "compile_failed" and "probe: true" not in failed.get("next", "")
        changed = await call(client, "code", **ARGS, expect=[{"category": "OST_Walls", "added": 4}])
        assert changed["code"] == "expect_mismatch" and "probe: true" in changed["next"]


@pytest.mark.parametrize("prefix", ["REFUSED: ", "InvalidOperationException: REFUSED: ", "Other failure: "])
async def test_only_refused_built_in_reads_suggest_probing(server, revit, prefix):
    original = revit.handler

    def failed(request):
        if "return levels;" in request.get("params", {}).get("code", ""):
            return FakeRevit.code_result(request["id"], None, False, prefix + "No readable linear geometry")
        return original(request)

    revit.handler = failed
    async with connect(server("never")) as client:
        read = {"tool": "query_levels", "params": {}}
        for args in (read, {"calls": [read]}):
            result = await call(client, "call", **args)
            assert ("probe: true" in result.get("next", "")) == ("REFUSED:" in prefix)


@pytest.mark.parametrize("body", [
    "document.ExportImage(opts);", "document.Export(dir, file, opts);", "document.SaveAs(path);",
    "document /* comment */ . @Save /* comment */ ();", r"document.S\u0061ve();",
    "document.Application.OpenDocumentFile(path);", "document.Close(false);", "document.Print();",
    "uiapp.PostCommand(id);", "document.Application.SharedParametersFilename = path;",
    "var one = document.Application; var two = one; two.Username = name;",
    "var ui = new UIApplication(document.Application); ui.ActiveUIDocument = other;",
    "new UIApplication(document.Application).ActiveUIDocument = other;",
    "var ui = new UIApplication(document.Application) { ActiveUIDocument = other };",
    "var filename = Path.GetTempFileName();", "document.Application.SetColorSettings(options);",
    'var msg = $"{document.Close(false)}";', "File /* comment */ . WriteAllText(path, text);",
    "new FileInfo(path).CopyTo(dst);", "Process /* comment */ . Start(cmd);",
    "System . IO . Path.GetTempFileName();", "document.PrintManager.SubmitPrint();",
    '(app.SharedParametersFilename, _) = ("x", 0);', '(app.SharedParametersFilename) = "x";',
    'var a = document.Application; (_, ((a.SharedParametersFilename), _)) = (0, ("x", 1));',
    "document.Application.CopyModel(src, dst, true);", "TransmissionData.WriteTransmissionData(path, data);",
    "WorksharingUtils.CheckoutElements(document, ids);", "WorksharingUtils.CheckoutWorksets(document, ids);",
    "document.SynchronizeWithCentral(opts, sync);", "document.ReloadLatest(opts);",
    "document.SaveAsCloudModel(account, project, folder, name);", 'document.LoadFamily("family.rfa");',
    "document.Application.NewProjectDocument(template);", "document.Application.NewFamilyDocument(template);",
    "ModelPathUtils.WriteModelPath(path);", "ModelPathUtils.CopyModel(src, dst);",
    "link.Reload();", "link.ReloadFrom(path);", "link.LoadFrom(path, opts);",
])
async def test_no_external_effects_even_when_a_transaction_rolls_back(server, compiling, revit, body):
    async with connect(server()) as client:
        result = await call(client, "code", **dict(TITLE, code=body + " return 1;"))
    assert result["code"] == "probe_refused", result
    assert not revit.requests and not Ledger().recent()


@pytest.mark.parametrize("body", [
    "list.RemoveAt(0);", "// remove duplicates", 'var text = "Deleted: none";', "int expression = 1;",
    "int dynamic = 1; return dynamic;", 'Enum.TryParse("Wall", out Kind value);', "stats.Count += n;", "await work;",
    "var progress = new Progress<int>();", 'var text = "Timer";', 'var kind = Enum.Parse(typeof(Kind), "Wall");',
    'var s = "document.Delete(id)"; // doc.Delete(id)', "cache.Delete(id);",

])
async def test_probe_gate_accepts_inert_words_and_local_operations(server, compiling, revit, body):
    async with connect(server()) as client:
        result = await call(client, "code", **dict(TITLE, code=body + "\nreturn 1;"))
    assert result.get("rolled_back"), result
    assert len(checked(revit)) == len(dry_runs(revit)) == 1


@pytest.mark.parametrize("body,token", [
    ("document.Delete(id);", "Delete"), (r"doc /* gap */ . D\u0065lete(id);", "Delete"),
    ('var x = $"{document.Delete(id)}";', "Delete"), ("document.Save();", "Save"),
    ("var other = document; other.Delete(id);", "Delete"), ("var owner = element.Document; owner.Delete(id);", "Delete"),
    ("document.ExportImage(opts);", "ExportImage"),
    ("File /* gap */ .WriteAllText(path, s);", "File"), ("Process /* gap */ .Start(cmd);", "Process"),
])
async def test_probe_points_to_the_callers_token_and_line(server, compiling, revit, body, token):
    async with connect(server()) as client:
        result = await call(client, "code", **dict(TITLE, uses=["Pt"], code="// OK\r\n" + body + " return 1;"))
    assert result["code"] == "probe_refused" and token in result["text"] and "line 2" in result["text"]
    assert not revit.requests


async def test_external_effect_check_ignores_text_and_allows_application_reads(server, compiling, revit):
    code = ('// document.SaveAs(path); document.ExportImage(x);\n'
            'var a = document.Application; var s = "a.Username = other; document.Print();";\n'
            'return a.Username == s;')
    async with connect(server()) as client:
        assert (await call(client, "code", **dict(TITLE, code=code)))["rolled_back"]
    assert dry_runs(revit)[0]["code"] == code


async def test_three_large_escaped_probes_cannot_bypass_monitor(monitored, model, revit):
    from revit_harness.monitor import MONITOR_BRIEF_CHARS

    host = monitored()
    host.grants.add("*")
    revit.handler = with_check_code(model_handler(result="\\" * 6000))
    args = {"parameters": [{"name": f"p{i}", "type": "string", "default": "\\" * 1990} for i in range(4)],
            "code": 'return "{p0}{p1}{p2}{p3}";', "probe": True}
    async with connect(host, accepting([])) as client:
        for i in range(3):
            result = await call(client, "code", **args, task=f"Probe {i}")
            assert result.get("rolled_back"), result
            args["session_id"] = result["session_id"]
        revit.handler = with_check_code(model_handler())
        model.turns.append(reply(**APPROVE))
        done = await call(client, "code", **ARGS, session_id=args["session_id"], expect=LEVELS_UNCHANGED)
        assert done.get("monitor_reviewed") and not host.agent_reviewed, done
        request, = model.requests
        data = brief(request)
        assert data["code"][-1].startswith("  3: return") and data["expect"] == LEVELS_UNCHANGED
        assert [p["task"] for p in data["probes"]] == ["Probe 2", "Probe 1", "Probe 0"]
        keys = list(data)
        assert keys.index("task") < keys.index("code") < keys.index("expect") < keys.index("probes")
        assert 60_000 < sum(len(m["content"]) for m in request["messages"]) <= MONITOR_BRIEF_CHARS
