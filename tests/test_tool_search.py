"""Pack-only catalogue and exact inspection via a real MCP client."""
import hashlib
import json
from copy import deepcopy
from pathlib import Path

import pytest
from revit_bridge.capabilities.store import SolidifiedTool
from revit_bridge.evidence.ledger import Ledger

from revit_harness.cards import EXPECT_HELP, line_json
from revit_harness.packs import ranked_tools, tool_words
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_write_code import call


SIZE_ADVICE = ("Those card limits apply only in ask mode. Probes allow 24000 characters "
               "and unattended writes 64000, without line limits.")


def fixture(name):
    return json.loads(Path(__file__).with_name(name).read_text(encoding="utf-8"))


def before_t62(tools):
    """Check the chat-only additions without changing the earlier tool and opt-out fixtures."""
    prior = deepcopy(tools)
    chat = "designer_reply" in next(t for t in prior if t.name == "harness_confirm").input_schema["properties"]
    modes = [t for t in prior if t.name == "harness_mode"]
    assert len(modes) == int(chat)
    if not chat:
        return prior
    mode, = modes
    assert mode.input_schema["required"] == ["mode", "mode_ticket"]
    assert set(mode.input_schema["properties"]) == {"mode", "mode_ticket", "designer_reply", "policy", "shown"}
    assert mode.input_schema["properties"]["mode"]["enum"] == ["ask", "unattended"]
    assert "first call" in mode.description and "Answer once" in mode.description
    prior.remove(mode)
    for tool in prior:
        if tool.name == "harness_code":
            field = tool.input_schema["properties"]["code"]
            assert field["description"].endswith(" " + SIZE_ADVICE)
            field["description"] = field["description"].removesuffix(" " + SIZE_ADVICE)
        if tool.name == "harness_tools":
            normal, question = tool.output_schema.pop("oneOf")
            assert question == {"required": ["text", "mode_notice", "mode_ticket", "mode_pending"]}
            tool.output_schema.update(normal)
            state = tool.output_schema["properties"]["state"]
            assert state.pop("enum") == ["choice", "answered"]
            state["const"] = "choice"
            assert SIZE_ADVICE in tool.description
            tool.description = tool.description.replace(SIZE_ADVICE + " ", "")
        if tool.name != "harness_dialog":
            rule = "Only the designer approves a write outside unattended mode."
            assert rule in tool.description
            tool.description = tool.description.replace(rule, "Only the designer approves a write.")
        props = tool.output_schema["properties"]
        if tool.name in ("harness_call", "harness_code", "harness_confirm"):
            assert props.pop("mode_by")["enum"] == [None, "client", "owner:policy"]
        assert props.pop("mode_notice") == {"type": "string", "maxLength": 600}
        assert props.pop("mode_ticket") == {"type": "string"}
        assert props.pop("mode_pending") == {"type": "boolean"}
        if tool.name == "harness_status":
            assert props.pop("mode")["enum"] == ["unsettled", "ask", "unattended"]
            assert props.pop("mode_by")["enum"] == [None, "client", "owner:policy"]
            assert props.pop("mode_at")["type"] == ["string", "null"]
            assert props.pop("mode_shown") == {"type": "boolean"}
            assert props.pop("tool_reviews")["type"] == "array"
            report = props["unattended_report"]["properties"]
            assert report.pop("mode_notice")["maxLength"] == 600
            assert report.pop("earlier_actions")["type"] == "array"
            assert report.pop("tools_to_review") == props["tools_to_review"]
        if tool.name in ("harness_status", "harness_review_tools"):
            fields = props["tools_to_review"]["items"]["properties"]
            assert fields.pop("task") == {"type": "string"}
            assert fields.pop("oversize") == {"const": True}
            assert fields.pop("size")["required"] == ["characters", "lines", "longest_line"]
            if tool.name == "harness_review_tools":
                assert fields.pop("rewrite") == {"type": "object"}
        if tool.name == "harness_review_tools":
            assert props.pop("review_ticket") == {"type": "string"}
            inputs = tool.input_schema["properties"]
            assert inputs.pop("designer_reply")["maxLength"] == 400
            assert inputs.pop("review_ticket")["maxLength"] == 128
            assert "review_ticket and designer_reply" in tool.description and "leave all tools pending" in tool.description
            tool.description = fixture("mcp_direct_protocol_020.json")["descriptions"][tool.name]
            tool.input_schema["title"] = "ReviewTools"
    return prior


def before_t53(tools):
    prior = before_t62(tools)
    chat = "designer_reply" in next(t for t in prior if t.name == "harness_confirm").input_schema["properties"]
    dialogs = [t for t in prior if t.name == "harness_dialog"]
    assert len(dialogs) == int(chat)
    if chat:
        prior.remove(dialogs[0])
        for tool in prior:
            if tool.name != "harness_tools":
                assert tool.output_schema["properties"].pop("revit_dialog") == {"type": ["object", "null"]}
            if tool.name in ("harness_call", "harness_code", "harness_confirm"):
                assert tool.output_schema["properties"].pop("previous_failure") == {"type": ["object", "array"]}
            if tool.name == "harness_status":
                history = tool.output_schema["properties"].pop("unverified_writes")
                assert history["required"] == ["count", "recent"] and history["properties"]["recent"]["maxItems"] == 5
    enabled = "guides_read" in next(t for t in prior if t.name == "harness_status").output_schema["properties"]
    for tool in prior:
        props = tool.output_schema["properties"]
        if tool.name in ("harness_call", "harness_code", "harness_confirm"):
            assert props.pop("hint", None) == ({"type": "string"} if enabled else None)
        if tool.name == "harness_code":
            sentence = "Before geometry edits or creation, read reference-geometry with harness_tools (kind guides)."
            assert (sentence in tool.description) == ("ask_options" in props)
            tool.description = tool.description.replace(sentence + " ", "")
        if enabled and tool.name == "harness_status":
            assert props.pop("guides_read") == {"type": "array", "items": {"type": "string"}}
            assert props.pop("helpers_used") == {"type": "object", "additionalProperties": {"type": "integer"}}
            monitor = props["monitor"]
            assert monitor["required"].pop() == "trimmed"
            assert monitor["properties"].pop("trimmed") == {"type": "integer"}
        if enabled and tool.name == "harness_tools":
            kind = tool.input_schema["properties"]["kind"]
            assert kind["enum"] == ["tools", "helpers", "guides", "all"]
            kind["enum"].remove("guides")
            assert "guide rules and helper signatures" in kind["description"]
            assert "Query a group to filter" in kind["description"]
            inputs = tool.input_schema["properties"]
            limit = inputs["limit"]
            assert "default" not in limit and "default" not in inputs["detail"]
            assert limit["maximum"] >= 68 and "Brief helper lists default to all" in limit["description"]
            limit.update(default=20, maximum=50, description=limit["description"].split(" Brief helper")[0])
            inputs["detail"]["default"] = "full"
            kind["description"] = ("Search installed tools, base helpers for written code, or both. "
                                   "Use detail full or names for helper source and examples.")
            for key in ("tools", "nearest"):
                guide = props[key]["items"]["oneOf"].pop()
                helper = props[key]["items"]["oneOf"][1]
                assert helper["required"] == ["kind", "name", "summary"]
                assert helper.pop("oneOf") == [{"required": ["group"]}, {"required": ["signature", "units", "version"]}]
                assert helper["properties"].pop("group") == {"type": "string"}
                assert helper["properties"].pop("status") == {"const": "experimental"}
                helper["required"] = ["kind", "name", "signature", "summary", "units", "version"]
                assert guide["required"] == ["kind", "name", "summary"]
                assert guide["properties"]["kind"] == {"const": "guide"}
                assert {"version", "rules", "when", "helpers", "signatures"} <= guide["properties"].keys()
    return prior


def before_t45(tools):
    """Pin the new optional fields separately so older protocol snapshots remain byte-for-byte intact."""
    prior = before_t53(tools)
    for tool in prior:
        inputs = tool.input_schema["properties"]
        props = tool.output_schema["properties"]
        assert props.pop("notice") == {"type": "string"}
        if tool.name in ("harness_call", "harness_code", "harness_confirm"):
            if tool.name != "harness_confirm" or "designer_reply" not in inputs:
                assert inputs.pop("context")["maxLength"] == 1500
            assert props.pop("question") == {"type": "string", "maxLength": 300}
            assert props.pop("monitor_notes") == {"type": "array", "maxItems": 3,
                                                  "items": {"type": "string", "maxLength": 200}}
            assert props.pop("grounds")["enum"] == [
                "destructive", "out_of_scope", "irreversible", "mismatch", "unsafe_code"]
        if tool.name == "harness_confirm":
            assert inputs.pop("monitor_answer")["maxLength"] == 800
            if "designer_reply" in inputs:
                assert "context" not in inputs
                previous = fixture("mcp_direct_protocol.json")["inputs"][tool.name]["properties"]
                for key, wording in (("designer_reply", "Ignored for autonomy."),
                                     ("designer_decision", "use autonomy without designer_reply.")):
                    assert wording in inputs[key]["description"]
                    inputs[key]["description"] = previous[key]["description"]
        if tool.name == "harness_code":
            uses = inputs.pop("uses")
            assert uses["maxItems"] == 12 and uses["items"] == {"type": "string"}
            sentence = "List base helpers with harness_tools (kind helpers) and call one by putting only its name in uses."
            assert (sentence in tool.description) == ("ask_options" in props)
            tool.description = tool.description.replace(sentence + " ", "")
            assert (SIZE_ADVICE in tool.description) == ("ask_options" in props)
            tool.description = tool.description.replace(SIZE_ADVICE + " ", "")
        if tool.name == "harness_status":
            assert props.pop("helpers")["required"] == ["count", "set"]
            monitor = props.pop("monitor")
            report = props.pop("unattended_report")
            assert report["required"] == ["runs", "older"] and report["properties"]["runs"]["maxItems"] == 50
            keys = ["calls", "approvals", "rejections", "questions", "timeouts", "reasks", "median_ms", "max_ms"]
            assert monitor == {"type": "object", "required": keys, "properties": {
                key: {"type": "number" if key == "median_ms" else "integer"} for key in keys}}
        if tool.name == "harness_tools":
            kind = inputs.pop("kind")
            assert kind["default"] == "tools" and kind["enum"] == ["tools", "helpers", "all"]
            for key in ("tools", "nearest"):
                pack, helper = props[key]["items"]["oneOf"]
                assert helper["required"] == ["kind", "name", "signature", "summary", "units", "version"]
                assert helper["properties"]["kind"] == {"const": "helper"}
                props[key]["items"] = pack
        if tool.name == "harness_call":
            expect = inputs.pop("expect")
            original = fixture("mcp_direct_t41.json")["inputs"]["harness_code"]["properties"]["expect"]
            assert expect == {**original, "description": "For a single writing user tool. Required under "
                              "conversation or project grants and autonomy. " + EXPECT_HELP}
            entry = tool.input_schema["$defs"]["BatchCall"]["properties"].pop("expect")
            assert entry == {**expect, "description": expect["description"].replace("a single", "this")}
            assert props.pop("checks") == fixture("mcp_direct_t41.json")["checks"]
        if tool.name == "harness_status" and "autonomy_access" in props:
            assert "autonomy" not in props and props.pop("autonomy_runs")["type"] == "array"
            props["autonomy"] = props.pop("autonomy_access")
            decisions = props["chat_approved"]["items"]["properties"]["decision"]["enum"]
            assert decisions == ["once", "conversation"]
            decisions.append("autonomy")
        if "autonomous" in props:
            assert props.pop("autonomy_policy") == props.pop("monitor_reason") == {"type": "string"}
        if tool.name in ("harness_code", "harness_call"):
            assert inputs.pop("on_generalizing")["anyOf"][0]["const"] == "proceed"
            assert props["state"]["enum"].pop() == "choice"
        if tool.name in ("harness_code", "harness_confirm"):
            assert props.pop("generalizing") == {"type": "string"}
        if tool.name == "harness_review_tools":
            assert inputs.pop("accept_generalized")["anyOf"][0]["type"] == "array"
        if tool.name == "harness_tools":
            wait = inputs.pop("wait_s")["anyOf"][0]
            assert (wait["minimum"], wait["maximum"]) == (1, 30)
            assert props.pop("state") == {"const": "choice"}
            assert props.pop("code") == {"const": "tool_generalizing"}
            row = props["tools"]["items"]["properties"]
            assert row.pop("state") == {"enum": ["stored", "generalizing"]}
            assert row.pop("version") == {"type": "string"}
        if tool.name in ("harness_code", "harness_call", "harness_tools"):
            for key, kind in dict(progress="object", options="object", tool="string", usable_now="boolean",
                                  elapsed_s="number").items():
                assert props.pop(key) == {"type": kind}
        for branch in [tool.output_schema, *tool.output_schema.get("oneOf", [])]:
            for name in ("new_tools", "tools_to_review"):
                if name in branch["properties"]:
                    fields = branch["properties"][name]["items"]["properties"]
                    assert fields.pop("discard_action") == {"type": "string"}
                    assert fields.pop("generalized") == {"type": "boolean"}
                    assert fields.pop("limits") == {"type": "string"}
                    assert fields.pop("proposal") == {"type": "object"}
    return prior


def check_t41_fields(tools):
    """Verify the extensions and return the remaining output schemas for the 0.2.0 comparison."""
    extra = fixture("mcp_direct_t41.json")
    inputs = {tool.name: tool.input_schema["properties"] for tool in tools}
    assert extra["inputs"] == {
        "harness_code": {"properties": {"expect": inputs["harness_code"]["expect"]}},
        "harness_tools": {"properties": {k: inputs["harness_tools"][k] for k in ("names", "detail")}},
    }
    prior_outputs = {}
    for tool in tools:
        schema = deepcopy(tool.output_schema)
        props = schema["properties"]
        if tool.name in ("harness_call", "harness_code", "harness_confirm"):
            assert props.pop("monitor_reviewed") == {"type": "boolean"}
            assert props.pop("monitor") == {"const": "unavailable"}
            assert props.pop("monitor_cause") == props.pop("reason") == {"type": "string"}
        if tool.name == "harness_status":
            assert props.pop("monitor_reviewed") == {"type": "array", "items": {"type": "object"}}
            assert props.pop("tool_changes") == {"type": "array", "maxItems": 20, "items": {"type": "object"}}
        if tool.name == "harness_tools":
            assert props.pop("picked_by") == {"enum": ["monitor", "lexical"]}
            assert props.pop("picks") == {"type": "array", "maxItems": 3, "items": {"type": "object"}}
            for name, field in extra["tools"].items():
                assert props.pop(name) == field
            row = props["tools"]["items"]
            assert row.pop("oneOf") == extra["row"]["oneOf"]
            assert row["required"] == extra["row"]["required"]
            row["required"].append("parameters")
            for name, field in extra["row"]["properties"].items():
                assert row["properties"].pop(name) == field
        if tool.name in ("harness_code", "harness_confirm"):
            assert schema["properties"].pop("checks") == extra["checks"]
        if tool.name == "harness_code":
            assert props.pop("probe") == props.pop("rolled_back") == {"type": "boolean"}
            assert props.pop("ignored") == {"type": "array", "items": {"type": "string"}}
            assert props.pop("cut") == {"const": True}
            assert props.pop("changes") == {"type": "object", "properties": {
                k: {"type": ["integer", "null"]} for k in ("added", "modified", "deleted")}}
        for branch in [schema, *schema.get("oneOf", [])]:
            for name in ("new_tools", "tools_to_review"):
                if name in branch["properties"]:
                    fields = branch["properties"][name]["items"]["properties"]
                    assert fields.pop("changed_from") == {"type": "string"}
                    assert fields.pop("single_use") == extra["review"]["single_use"]
        prior_outputs[tool.name] = schema
    return prior_outputs


@pytest.mark.anyio
@pytest.mark.parametrize("opt_out", [False, True])
async def test_t41_extends_the_frozen_protocol(server, opt_out):
    baseline = fixture("mcp_direct_protocol.json")
    inputs = baseline["inputs"]
    if opt_out:
        inputs["harness_confirm"] = baseline["confirm_020"]
        baseline = fixture("mcp_direct_protocol_020.json")
    async with connect(server(no_chat_approval=opt_out)) as client:
        assert (await client.initialize()).instructions == baseline["instructions"]
        tools = before_t45((await client.list_tools()).tools)
    assert {t.name: t.description for t in tools} == baseline["descriptions"]
    assert {t.name: t.input_schema for t in tools} == inputs
    check_t41_fields(tools)
    output = fixture("mcp_direct_output_schemas.json")
    for tool in tools:
        if not opt_out or tool.name == "harness_tools":
            assert tool.output_schema == output["schemas"][output["tools"][tool.name]]


@pytest.mark.anyio
async def test_catalogue_inspection_and_original_listing(server, revit, model):
    host = server()
    async with connect(host, accepting([])) as client:
        listed = await call(client, "tools")
        assert listed.pop("picked_by") == "lexical"
        assert SIZE_ADVICE in listed["text"]
        listed["text"] = listed["text"].replace(SIZE_ADVICE + " ", "")
        # Complete wire text for the bridge 0.15 built-ins on feat/chat-approval before T41.
        assert hashlib.sha256(line_json(listed).encode()).hexdigest() == (
            "3aa777c151a6a10eeac6d638f81fd18ceb7c5dc88989f5492c8a7c3bcf222a42")
        assert (await call(client, "tools", limit=3))["tools"] == listed["tools"][:3]
        for query in ("create_floor_by_points", "  CREATE floor   BY_points "):
            exact = await call(client, "tools", query=query, detail="brief")
            assert exact["matched"] == 1 and len(exact["tools"]) == 1
            floor, = exact["tools"]
            assert floor["name"] == "create_floor_by_points" and floor["parameters"]
            assert "next" not in exact
        names = ["create_wall", "missing_name", floor["name"], "create_wall", "unknown_name"]
        inspect = await call(client, "tools", names=names, detail="brief", limit=1)
        wall = (await call(client, "tools", query=names[0]))["tools"][0]
        assert inspect["tools"] == [wall, floor, wall] and inspect["matched"] == 3
        assert inspect["unknown"] == ["missing_name", "unknown_name"]
        for bad in ({"names": names, "query": ""}, {"names": []}, {"names": ["t"] * 21}, {"names": [5]},
                    {"names": ["  "]}, {"names": "create_wall"}, {"detail": "low"}):
            assert (await call(client, "tools", **bad))["code"] == "invalid_arguments"
    assert not revit.requests and not model.requests and not Ledger().recent() and not host.service.threads


def pack(name, **kwargs):
    return SolidifiedTool(name=name, display_name="", description=kwargs.pop("description", ""),
                          code_template="return 0;", parameters=[], **kwargs)


def test_bm25_frequency_length_and_cjk():
    assert list(tool_words("create_floor 地板面 线")) == ["create", "floor", "地", "板", "面", "地板", "板面", "线"]
    tools = [pack("a", description="quartz"), pack("b", description="quartz " + "other " * 40),
             pack("c", applies_when=["quartz"]), pack("d", tags=["石材"]), pack("e", source_query="独特")]
    assert [t.name for t in ranked_tools(tools, "quartz").matches] == ["c", "a", "b"]
    assert ranked_tools(tools, "石材").matches == [tools[3]]
    assert ranked_tools(tools, "独特").matches == [tools[4]]
    # A rare term wins over a common one. The query counts each term once.
    assert ranked_tools(tools, "quartz quartz quartz d").matches[0].name == "d"


@pytest.mark.anyio
async def test_catalogue_floor_nearest_health_and_brief(server, monkeypatch):
    host = server()
    store = host.h.ports.revit.store
    first = pack("joint", description="  Seam\n   weld  ", applies_when=["填充区域"], execution_count=9, failure_count=1)
    first.parameters = [{"name": "level", "default": "L1"}, {"name": "width", "type": "int"},
                        {"name": "label", "required": False}, {"name": "height", "type": "int"}]
    broken = [pack("broken", description="seam weld", failure_count=2),
              pack("invalid", tags=["seam"], validation_errors=["bad slot"]),
              pack("excluded", source_query="seam weld", not_for=["SEAM weld"])]
    monkeypatch.setattr(store, "list_tools", lambda: [first, *broken, pack("copper"), pack("iron"), pack("gold")])
    async with connect(host, accepting([])) as client:
        brief = {"name": "joint", "description": "Seam weld", "params": ["width", "height", "level?", "label?"],
                 "writes": True, "careful": True, "runs": 9, "failures": 1, "state": "stored", "version": "0.0.0"}
        for query in ("seam weld copper iron", "seam weld copper iron copper copper"):
            result = await call(client, "tools", query=query, detail="brief")
            assert result["tools"] == [brief] and result["hidden_unhealthy"] == 3
            assert "none_fit" not in result and "next" not in result
        assert (await call(client, "tools", query="填充区域", detail="brief"))["tools"] == [brief]
        miss = await call(client, "tools", query="seam weld copper iron gold")
        assert miss["tools"] == [] and miss["matched"] == 0 and miss["none_fit"]
        assert len(miss["nearest"]) == 3 and miss["hidden_unhealthy"] == 3
        assert all(row["name"] in {"joint", "copper", "iron", "gold"} and "params" in row
                   and "parameters" not in row for row in miss["nearest"])
        assert all(word in miss["next"] for word in ("No installed tool", "nearest", "harness_code", "considered"))
        nothing = await call(client, "tools", query="zxyzzzz")
        assert nothing["none_fit"] and not nothing["tools"] and nothing["nearest"] == []
        assert len((await call(client, "tools", names=[t.name for t in broken]))["tools"]) == 3


@pytest.mark.anyio
async def test_size_hint_only_for_large_catalogue(server):
    async with connect(server(), accepting([])) as client:
        full = await call(client, "tools", query="create", limit=50)
        assert len(line_json(full)) > 20_000
        assert full["next"] == "Use detail brief to scan and names to read full parameters."
        assert "next" not in await call(client, "tools", query="create", limit=1)
        assert "next" not in await call(client, "tools", limit=50)
        brief = await call(client, "tools", query="create", limit=50, detail="brief")
        assert "next" not in brief and len(line_json(brief)) < 20_000
        assert all(set(row) == {"name", "description", "params", "writes", "careful"} for row in brief["tools"])
        assert [r["name"] for r in brief["tools"]] == [r["name"] for r in full["tools"]]


def test_blank_not_for_cannot_hide_a_tool():
    tool = pack("quartz", not_for=["", "   ", "\t", "door"])
    assert ranked_tools([tool], "quartz").matches == [tool]
    assert not ranked_tools([tool], "quartz door").matches


@pytest.mark.anyio
async def test_limit_error_names_maximum_and_expect_error_names_proposal_tools(server):
    from revit_harness.mcp_server import TOOLS_MAX

    async with connect(server()) as client:
        bad = await call(client, "tools", limit=TOOLS_MAX + 1)
        assert str(TOOLS_MAX) in bad["text"] and "maximum" in bad["text"]
        bad = await call(client, "confirm", session_id="unused", expect=[])
        assert "expect belongs on harness_call or harness_code" in bad["text"]
