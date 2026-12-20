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
               "and unattended writes 64000, without line limits. Above 120 lines or 8000 characters "
               "after wrapping, saved tools are callable only unattended until condensed.")


def fixture(name):
    return json.loads(Path(__file__).with_name(name).read_text(encoding="utf-8"))


def before_t72(tools):
    """Verify the new contract separately. Opt-out must pass the historical checks unmodified."""
    prior = deepcopy(tools)
    by_name = {t.name: t for t in prior}
    if "derived" not in by_name["harness_code"].input_schema["properties"]:
        return prior
    old = fixture("mcp_direct_protocol.json")["inputs"]
    call = by_name["harness_call"].output_schema["properties"]
    assert "template" not in call
    if "harness_mode" in by_name:
        status = by_name["harness_status"]
        fields = status.input_schema["properties"]
        from revit_harness import model_summary
        names = ["tools", "pending_reviews", "repairs", "journal", "history", "built", *model_summary.SECTIONS]
        assert fields.pop("section")["enum"] == names
        assert fields.pop("offset")["minimum"] == 0
        limit = fields.pop("limit")
        assert limit["default"] == 20 and limit["maximum"] == 100
        assert "section" in fields["report"]["description"]
        fields["report"] = old["harness_status"]["properties"]["report"]
        props = status.output_schema["properties"]
        assert props.pop("built")["type"] == "object"
        assert props.pop("summary")["type"] == "object"
        assert props.pop("sections")["additionalProperties"]["properties"]["newest"]["maxItems"] == 5
        assert props.pop("totals")["type"] == "object"
        page = status.output_schema["oneOf"].pop()
        assert page["required"] == ["section", "offset", "entries", "total", "next_offset"]
        assert page["properties"]["section"]["enum"] == names
        assert page["properties"]["entries"]["maxItems"] == 100
        hint = props["unattended_report"]["properties"]["report_next"]
        assert "next_offset" in hint["const"]
        hint["const"] = "Call harness_status with report: 'full' for every row of unattended_report and of the review histories."
        catalogue = by_name["harness_tools"]
        assert catalogue.input_schema["properties"]["kind"]["enum"].pop() == "sources"
        source = catalogue.output_schema["properties"]["tools"]["items"]["oneOf"].pop()
        assert source["required"] == ["kind", "name", "arguments", "fields"]
        # Task book 32 P1: unattended, after the start pack, a plain list gives names only.
        assert catalogue.output_schema["properties"].pop("names")["items"] == {"type": "string"}
        for name in ("harness_call", "harness_code", "harness_confirm"):
            item = by_name[name]
            output = item.output_schema["properties"]
            for key in ("by", "skipped", "first_two", "last_two", "rows_changed", "rows_ticket", "rows_typed"):
                assert output.pop(key)
            for key in ("first", "last"):
                assert output[key]["type"] == ["object", "array"]
            if name != "harness_confirm":
                fields = item.input_schema["properties"]
                assert fields.pop("typed_rows_reason")["minLength"] == 20
                assert output.pop("rows_from")["type"] == "object"
                # Task book 30 L2 and L4: rewritten spellings, the authors' parameter texts and the row sample.
                assert output.pop("normalized") == {"type": "array", "items": {"type": "string"}}
                assert output.pop("source_description")["additionalProperties"] == {"type": "string"}
                assert output.pop("rows_sample")["maxItems"] == 2
                if name == "harness_code":
                    assert fields.pop("verify_anyway")["type"] == "boolean"
                    assert output.pop("built")["type"] == "object"
                assert "Not needed to learn the count" in fields.pop("preview")["description"]
                assert fields.pop("rows_ticket")["type"] == "string"
                assert fields.pop("count_by")["maxItems"] == 3
            if name != "harness_call":
                assert output["tool"] == {"type": ["string", "object"]}
                output["tool"] = {"type": "string"}
                assert output.pop("auto_fixed")["items"] == {"type": "string"}
                assert output.pop("call")["type"] == "object"
                assert output.pop("or_write")["type"] == "string"
            if name != "harness_confirm":
                fields = item.input_schema["properties"]
                assert fields.pop("rows")["maxItems"] == 500
                assert "5000" in fields.pop("rows_from")["description"]
                if name == "harness_code":
                    assert fields.pop("single_body")["type"] == "boolean"
                    from revit_harness import element_rows, mcp_server
                    advice = mcp_server.TABLE_ADVICE + " "
                    assert advice in item.description
                    assert fields.pop("own_function_reason")["minLength"] == 30
                    item.description = item.description.replace(advice, "")
                    assert "bool" in fields.pop("verify")["description"]
                    item.description = item.description.replace("Only run-once parameters need defaults.", "Every parameter needs a default.")
                    output.pop("counts")
                else:
                    from revit_harness import mcp_server
                    assert mcp_server.CALL_TABLES in item.description
                    item.description = item.description.replace(mcp_server.CALL_TABLES, "")
            else:
                output.pop("tool")
            for key in ("rows", "ok", "ids", "seconds", "element_level", "first", "last", "save_error"):
                assert output.pop(key)
            for key in ("rows_ok", "count_ok", "nothing_removed", "nothing_moved", "verified", "verifier", "looped"):
                assert output.pop(key) == {"type": "boolean"}
            assert output["state"]["enum"][-2:] == ["done", "check"]
            del output["state"]["enum"][-2:]
    for name in ("harness_call", "harness_confirm"):
        output = by_name[name].output_schema["properties"]
        assert "loop_declined" not in output
        assert output.pop("counts")["additionalProperties"] == {"type": "integer"}
        results = output["results"]
        results["items"], success = results["items"]["anyOf"]
        assert success["required"] == ["index", "ids"] and success["additionalProperties"] is False
        assert success["properties"]["ids"]["items"] == {"type": "integer"}
        assert success["properties"]["notices"]["type"] == "array"
    assert "loop_instead" not in by_name["harness_status"].output_schema["properties"]
    chat = "harness_mode" in by_name
    suggestions = by_name["harness_code"].output_schema["properties"].pop("next_tools")
    assert suggestions["items"]["required"] == ["name", "description", "parameters"]
    if "marks_baseline" in by_name["harness_status"].output_schema["properties"]:
        for name in ("harness_call", "harness_code", "harness_confirm"):
            props = by_name[name].output_schema["properties"]
            assert props.pop("classes")["required"] == ["added", "touched", "moved", "removed"]
            for key in ("moved", "removed"):
                assert props.pop(key)["maxItems"] == 20
            if name != "harness_call":
                assert props.pop("expect_missing") == {"const": True}
                assert "object" in props.pop("counts_measured")["type"]
                if chat:
                    assert props["checks"]["maxItems"] == 12
                    props["checks"]["maxItems"] = 5
        status = by_name["harness_status"].output_schema["properties"]
        for flag in ("marks_baseline", "marks_full"):
            assert status.pop(flag) == {"type": "boolean"}
        reasons = status["run_first"]["properties"]["disabled_because"]["enum"]
        assert "review_not_approved" not in reasons
        reasons.insert(1, "review_not_approved")
        run = status["unattended_report"]["properties"]["runs"]["items"]["properties"]
        for field in ("classes", "removed", "moved", "expect_missing", "counts_measured"):
            assert run.pop(field)
    if chat:
        code = by_name["harness_code"]
        assert code.output_schema["properties"].pop("description") == {"type": "string"}
        assert code.output_schema["properties"].pop("considered")["type"] == "array"
        assert code.input_schema["properties"]["expect"]["maxItems"] == 12
        code.input_schema["properties"]["expect"]["maxItems"] = 5
        state = by_name["harness_state"]
        props = state.output_schema["properties"]
        # Task book 33 Q1. Check the additions only on the chat contract.
        for tool in (state, by_name["harness_mode"]):
            plan = tool.input_schema["properties"].pop("plan")
            assert plan["anyOf"][0]["type"] == "array" and "plan" not in tool.input_schema.get("required", [])
        assert props.pop("stages") == {"type": "object"}
        for name in ("harness_call", "harness_code", "harness_confirm"):
            for key in ("stage_next", "stage_note"):
                assert by_name[name].output_schema["properties"].pop(key) == {"type": "string"}
        assert props["repairs"]["maxItems"] == 50 and props["repairs_more"]["minimum"] == 1
        assert props.pop("summary")["type"] == "object"
        start = by_name["harness_mode"].output_schema["properties"].pop("start")
        assert start["required"] == ["creating", "sources", "tools", "guides", "examples"]  # task book 30 L1
        status = by_name["harness_status"].output_schema["properties"]
        build = status.pop("build")
        assert build["required"] == ["package", "commit", "tag", "label"]
        assert build["properties"] == {"package": {"type": "string"}, "label": {"type": "string"},
                                       "commit": {"type": ["string", "null"]}, "tag": {"type": ["string", "null"]}}
        report = status["unattended_report"]
        for rows in (report["properties"]["runs"], report["then"]["properties"]["tools_to_review"],
                     *(status[key] for key in ("autonomy_runs", "chat_approved", "agent_reviewed", "monitor_reviewed"))):
            assert rows["items"]["properties"].pop("build") == {"type": "string"}
        assert status.pop("repairs_open")["minimum"] == 0
        assert status["unattended_report"]["properties"].pop("repairs")["type"] == "array"
        assert props["tool_changes"]["maxItems"] == 20
        assert props["next_tools"] == suggestions
        assert set(state.input_schema["properties"]) == {"since", "wait_s"}
        assert state.input_schema["properties"]["wait_s"]["maximum"] == 60
        assert state.output_schema["properties"]["calls"]["maxItems"] == 20
        for key in ("grant_left", "builtin_left"):
            assert state.output_schema["properties"]["gates"]["properties"][key] == {"type": "integer", "minimum": 0}
            assert by_name["harness_status"].output_schema["properties"].pop(key) == {"type": "integer", "minimum": 0}
        prior.remove(state)
        for tool in prior:
            assert tool.output_schema["properties"].pop("state_seq") == {"type": "integer"}
        result = by_name["harness_result"]
        assert result.input_schema["required"] == ["id"]
        assert result.input_schema["properties"]["wait_s"]["maximum"] == 120
        prior.remove(result)
        search = by_name["harness_tools"]
        needs = search.input_schema["properties"].pop("needs")
        assert (needs["minItems"], needs["maxItems"]) == (1, 12)
        assert search.output_schema["properties"].pop("needs")["maxItems"] == 12
        assert search.output_schema["oneOf"].pop() == {"required": ["needs", "picked_by"]}
        assert "Only task or needs may ask a configured monitor" in search.description
        search.description = search.description.replace("Only task or needs may ask", "Only task may ask")
        for name in ("harness_call", "harness_code", "harness_confirm"):
            tool = by_name[name]
            fields = tool.input_schema["properties"]
            if name in ("harness_call", "harness_code"):
                assert fields.pop("repairs")["items"] == {"type": "string"}
                assert fields.pop("abandon")["items"]["properties"]["reason"]["minLength"] == 20
                reason = fields.pop("reason")
                assert reason["minLength"] == 20 and "read as context" in reason["description"]
                assert fields.pop("read_anyway")["type"] == "boolean"
                if name == "harness_call":
                    # Task book 32 P3: a creating call that already ran on this document runs again only on request.
                    assert fields.pop("run_again")["type"] == "boolean"
                assert tool.output_schema["properties"].pop("summary")["type"] == "object"
                if name == "harness_code":
                    assert tool.input_schema.pop("if") == {"required": ["abandon"]}
                    nested = tool.input_schema.pop("else")
                    # Task book 30 L2: a probe needs only code.
                    assert nested["if"]["properties"]["probe"] == {"const": True}
                    assert nested["then"]["required"] == [k for k in nested["else"]["required"] if k != "task"]
                    tool.input_schema.update(nested["else"])
            else:
                assert "repairs" not in fields and "abandon" not in fields
            props = tool.output_schema["properties"]
            assert props.pop("partial") == {"const": True}
            assert props.pop("failed")["type"] == "array"
            assert not {"warned", "host_changed", "created_unverified"}.intersection(props)
            assert props.pop("hosted")["additionalProperties"]["type"] == "integer"
            if name == "harness_code":
                assert fields.pop("prepare")["default"] is False
            assert fields.pop("wait")["default"] is True
            assert fields.pop("after")["items"] == {"type": "string"}
            ordinary, accepted = tool.output_schema.pop("oneOf")
            assert accepted["required"] == ["accepted", "id", "state_seq"]
            tool.output_schema.update(ordinary)
            output = tool.output_schema["properties"]
            assert output.pop("accepted") == {"const": True}
            assert output.pop("card_id") == output.pop("id") == {"type": "string"}
    for name, keys in (("code", ["derived"]), ("call", ["session_id"]), ("answer", ["designer_reply"]),
                       ("confirm", ["on_generalizing"]), ("tools", ["session_id", "on_generalizing"])):
        tool = by_name["harness_" + name]
        for key in keys:
            assert "Ignored" in tool.input_schema["properties"].pop(key)["description"]
        if name != "code":
            assert tool.output_schema["properties"].pop("ignored") == {"type": "array", "items": {"type": "string"}}
    for tool in prior:
        fields = tool.input_schema["properties"]
        props = tool.output_schema["properties"]
        previous = old.get(tool.name, {}).get("properties", {})
        if tool.name == "harness_review_tools":
            assert "designer" in fields.pop("retry")["description"]
            assert props.pop("retried")["type"] == "array"
        if tool.name == "harness_code":
            assert "literal element ids" in fields["code"]["description"]
            assert "Return measured counts" in fields["parameters"]["description"]
            assert props.pop("oversize") == {"const": True}
            assert props.pop("size")["type"] == "object"
        if tool.name == "harness_decline":
            for key in ("reason", "designer_reply", "card_id"):
                assert fields.pop(key)["description"]
            assert props.pop("reason") == props.pop("designer_reply") == {"type": "string"}
        if tool.name == "harness_status":
            assert props.pop("declines")["maxItems"] == 50
        if tool.name == "harness_request":
            raw, text = fields["context"]["anyOf"]
            assert text == {"type": "string", "maxLength": 4000}
            fields["context"] = raw
        if tool.name == "harness_answer":
            assert fields["answers"]["items"]["anyOf"] == [{"type": "string"}, {"type": "integer"}]
            fields["answers"]["items"] = {"type": "string"}
        if tool.name == "harness_confirm":
            reason = fields["review_reason"]
            assert fields.pop("reason")["anyOf"] == reason["anyOf"]
            assert reason["anyOf"][0] == {"type": "string", "minLength": 20, "maxLength": 500}
            fields["review_reason"] = previous["review_reason"]
        if tool.name in ("harness_call", "harness_code", "harness_confirm") and "context" in fields:
            context = fields["context"]
            assert "maxLength" not in context and "1,500" in context["description"]
            assert ("Changing it on confirm" in context["description"]) != chat
            context["maxLength"] = 1500
            context["description"] = (context["description"].split(" Changing it")[0].split(" Text beyond")[0]
                                      + " Changing it on confirm issues a new card ID.")
            if tool.name != "harness_code":
                assert props.pop("cut") == {"const": True}
        if tool.name in ("harness_code", "harness_call"):
            wording = fields["expect"]["description"]
            assert all(s in wording for s in ("conversation", "project", "autonomy", "replaces", "background rewrite"))
            if tool.name == "harness_call":
                entry = tool.input_schema["$defs"]["BatchCall"]["properties"]["expect"]
                assert ("For written code and writing" not in wording) == chat
                assert entry["description"] == wording
                fields["expect"]["description"] = ("For a single writing user tool. Required under "
                                                   "conversation or project grants and autonomy. " + EXPECT_HELP)
                entry["description"] = fields["expect"]["description"].replace("a single", "this")
                assert "20,000" in fields["calls"]["description"] and "200,000" in fields["calls"]["description"]
                fields["calls"]["description"] = previous["calls"]["description"]
            else:
                fields["expect"]["description"] = previous["expect"]["description"]
        if tool.name in ("harness_tools", "harness_code"):
            guide = 'Before geometry edits or creation, call harness_tools with names: ["reference-geometry"].'
            assert guide in tool.description and SIZE_ADVICE in tool.description
            tool.description = tool.description.replace(guide + " ", "")
            if not chat:
                tool.description = tool.description.replace(SIZE_ADVICE + " ", "")
        if tool.name == "harness_code":
            for sentence in ("Names such as Mm, Ft, Pt and ById are reserved base helpers. List them in uses "
                             "instead of declaring your own functions with these names.",
                             "Every default in written code counts as the agent's."):
                assert sentence in tool.description
                tool.description = tool.description.replace(sentence + " ", "")
            if not chat:
                helper = "List base helpers with harness_tools (kind helpers) and call one by putting only its name in uses."
                assert helper in tool.description
                tool.description = tool.description.replace(helper + " ", "")
            assert "20,000" in fields["probe"]["description"]
            assert "90%" in fields["description"]["description"]
            assert fields["parameters"]["maxItems"] == fields["considered"]["maxItems"] == 20
            assert fields["considered"]["items"]["maxLength"] == 400
            assert "Optional snake_case label" in fields["name"]["description"]
            assert fields["single_use"]["description"].startswith("No effect: new code runs once")
            fields["single_use"] = previous["single_use"]
            if chat:
                assert "same-name overload" in tool.description
            if chat:
                assert "prepare" in fields["description"]["description"] and "replaces" in fields["description"]["description"]
                assert "Optional" in fields["considered"]["description"]
            else:
                for key in ("description", "considered"):
                    assert "(required unless probe: true)" in fields[key]["description"]
            for key in ("description", "name", "considered", "parameters", "probe", "code"):
                fields[key] = previous[key]
            if chat:
                fields["code"]["description"] += " " + SIZE_ADVICE
        if tool.name == "harness_tools":
            assert props.pop("cut") == {"const": True}
            assert "Only task may ask a configured monitor" in tool.description
            tool.description = tool.description.replace("Only task may ask a configured monitor", "No model is asked")
            for key in ("tools", "nearest"):
                installed = props[key]["items"]["oneOf"][0]["properties"]
                assert installed.pop("oversize") == {"const": True}
                assert installed.pop("size")["type"] == "object"
                assert installed.pop("origin")["enum"] == ["builtin", "user"]
            assert fields["kind"]["enum"][-3:] == ["tool", "helper", "guide"]
            del fields["kind"]["enum"][-3:]
            fields["kind"]["default"] = "tools"
            assert "100" in fields["limit"]["description"] and "clamped" in fields["limit"]["description"]
            fields["limit"]["description"] = previous["limit"]["description"] + " Brief helper lists default to all."
            for key in ("query", "task", "names"):
                fields[key] = previous[key]
    return prior


def before_t62(tools):
    """Check the chat-only additions without changing the earlier tool and opt-out fixtures."""
    prior = before_t72(tools)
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
            assert fields.pop("build") == {"type": "string"}
            origin = fields.pop("extracted_from")
            assert origin["minItems"] == origin["maxItems"] == 2
            assert fields.pop("verified") == {"type": "boolean"}
            if tool.name == "harness_review_tools":
                assert "stored" in fields["state"]["enum"]
                fields["state"] = {"const": "saving"}
            assert fields.pop("task") == {"type": "string"}
            assert fields.pop("scene_default")["items"]["required"] == ["name", "line"]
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
    pending_turn = next(t.output_schema["properties"]["tools_to_review"] for t in prior if t.name == "harness_call")
    session_pending = deepcopy(pending_turn)
    for tool in prior:
        inputs = tool.input_schema["properties"]
        props = tool.output_schema["properties"]
        if tool.name in ("harness_code", "harness_confirm"):
            assert props.pop("builtin_alternatives") == {"type": "array", "maxItems": 3, "items": {"type": "string"}}
        if tool.name == "harness_status":
            run_first = props.pop("run_first")
            assert props.pop("brief_overflow") == {"const": True}
            assert props.pop("tool_changes_older") == {"type": "integer", "minimum": 1}
            assert props["document"]["properties"].pop("recent_changes_older") == {"type": "integer", "minimum": 1}
            runs = props["unattended_report"]["properties"]["runs"]["items"]["properties"]
            assert runs.pop("cut") == {"const": True}
            assert runs.pop("notes_more") == {"type": "integer", "minimum": 1}
            for key in ("autonomy_runs", "monitor_reviewed", "agent_reviewed", "chat_approved"):
                if key in props:
                    assert props.pop(key + "_older") == {"type": "integer", "minimum": 1}
                    item = props[key]["items"]
                    assert item["properties"].pop("cut") == {"const": True}
                    assert item["properties"].pop("notes_more") == {"type": "integer", "minimum": 1}
                    assert item["properties"].pop("document_id") == {"type": "string"}
                    if not item["properties"]:
                        item.pop("properties")
            pending = props["tools_to_review"]["items"]["properties"]
            assert pending.pop("saved_in_this_document") == {"type": "boolean"}
            assert pending["state"] == {"enum": ["saving", "stored", "generalizing"]}
            pending["state"] = {"const": "saving"}
            session = tool.output_schema["oneOf"][1]["properties"]
            assert "tools_to_review" not in session
            session["tools_to_review"] = session_pending
            assert set(run_first["required"]) == {"enabled", "after", "review_first_because"}
            fields = run_first["properties"]
            assert fields["enabled"] == {"type": "boolean"}
            assert fields["after"] == {"type": "integer", "minimum": 0}
            assert set(fields["disabled_because"]["enum"]) == {
                "owner_flag", "review_not_approved", "run_differs_from_dry_run",
                "dry_run_not_rolled_back", "no_change_journal"}
            assert fields["review_first_because"]["additionalProperties"] == {"type": "integer", "minimum": 0}
            activity = props.pop("in_flight")
            assert activity["maxItems"] == 20
            assert activity["items"]["properties"]["stage"]["enum"] == ["queued", "review", "write", "verify", "save"]
        assert props.pop("notice") == {"type": "string"}
        if tool.name in ("harness_status", "harness_review_tools"):
            assert props.pop("ran_before_review") == {"type": "array", "items": {"type": "object"}}
        if tool.name in ("harness_call", "harness_code", "harness_confirm"):
            assert props.pop("notices") == {"type": "array", "maxItems": 5, "items": {"type": "string"}}
            assert props.pop("monitor") == {"enum": ["unavailable", "template_approved", "after", "builtin",
                                                     "tool_approved"]}
            assert props.pop("review_state") == props.pop("review_first_because") == {"type": "string"}
            assert props.pop("monitor_evidence_id") == {
                "oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]}
            assert props.pop("derived_unreviewed") == {"type": "array", "items": {"type": "string"}}
            assert props.pop("review_waited_s") == {"type": "number", "minimum": 0}
            props["monitor"] = {"const": "unavailable"}
            if tool.name != "harness_confirm" or "designer_reply" not in inputs:
                assert inputs.pop("context")["maxLength"] == 1500
            assert props.pop("question") == props.pop("monitor_question") == {"type": "string"}
            assert props.pop("monitor_ask") == {"type": "object"}
            assert props.pop("monitor_notes") == {"type": "array", "items": {"type": "string"}}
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
            assert props.pop("uses_added") == {"type": "array", "items": {"type": "string"}}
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
            assert report["properties"]["ran_before_review"]["type"] == "array"
            assert report["properties"]["derived_unreviewed"] == {"type": "string"}
            assert report["properties"]["builtin_derived_unreviewed"] == {"type": "string"}
            assert report["properties"]["tool_approved"] == {"type": "string"}
            keys = ["calls", "approvals", "rejections", "questions", "timeouts", "reasks", "median_ms", "max_ms",
                    "skipped", "after", "after_rejected", "builtin", "tool_approved"]
            assert monitor == {"type": "object", "required": keys, "properties": {
                key: {"type": "number" if key == "median_ms" else "integer"} for key in keys}}
        if tool.name == "harness_tools":
            kind = inputs.pop("kind")
            assert kind["default"] == "tools" and kind["enum"] == ["tools", "helpers", "all"]
            for key in ("tools", "nearest"):
                pack, helper = props[key]["items"]["oneOf"]
                assert pack["properties"].pop("fixed_units") == {"type": "string"}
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
            assert row.pop("state") == {"enum": ["stored", "generalizing", "saving"]}
            assert row.pop("version") == {"type": "string"}
        if tool.name in ("harness_code", "harness_call", "harness_tools"):
            for key, kind in dict(progress="object", options="object", tool="string", usable_now="boolean",
                                  elapsed_s="number").items():
                assert props.pop(key) == {"type": kind}
        for branch in [tool.output_schema, *tool.output_schema.get("oneOf", [])]:
            for name in ("new_tools", "tools_to_review"):
                if name in branch["properties"]:
                    fields = branch["properties"][name]["items"]["properties"]
                    assert fields.pop("state") == {"const": "saving"}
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
        assert listed.pop("state_seq") == (await call(client, "state"))["seq"]
        assert listed.pop("picked_by") == "lexical"
        assert SIZE_ADVICE in listed["text"]
        listed["text"] = listed["text"].replace(SIZE_ADVICE + " ", "")
        first_three = deepcopy(listed["tools"][:3])
        from revit_harness import builtin_rows
        from revit_harness.element_rows import CREATING_BUILTINS
        # Task book 29: creating tools come first, one line each, and carry a rows marker. Without those
        # additions and the harness row tools, the wire text is unchanged.
        assert next(iter(listed)) == "creating"
        creating = listed.pop("creating")
        assert len(creating) == len(CREATING_BUILTINS) + len(builtin_rows.HARNESS)
        assert all(builtin_rows.TAKES in line for line in creating)
        listed["tools"] = [row for row in listed["tools"] if row["name"] not in builtin_rows.HARNESS]
        extra = len(builtin_rows.HARNESS)
        listed["text"] = listed["text"].replace(f"of {listed['total']} ", f"of {listed['total'] - extra} ")
        listed["total"] -= extra
        listed["matched"] -= extra
        for row in listed["tools"]:
            assert row.pop("origin") == "builtin"
            if row["name"] in CREATING_BUILTINS:
                assert row.pop("rows") is True and row.pop("creates") and row.pop("row_fields")[-1] == "set?"
                if row["name"] in builtin_rows.COMMON_SET:
                    common = builtin_rows.COMMON_LEAD + builtin_rows.COMMON_SET[row["name"]]
                    assert row["description"].endswith(common)
                    row["description"] = row["description"][:-len(common)]
                assert row["parameters"].pop() == dict(name="set", type="object", required=False,
                                                        description="Any instance parameter of the created element.")

        # Complete wire text for the bridge 0.15 built-ins on feat/chat-approval before T41.
        assert hashlib.sha256(line_json(listed).encode()).hexdigest() == (
            "3aa777c151a6a10eeac6d638f81fd18ceb7c5dc88989f5492c8a7c3bcf222a42")
        assert (await call(client, "tools", limit=3))["tools"] == first_three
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
        brief = {"name": "joint", "origin": "user", "description": "Seam weld", "params": ["width", "height", "level?", "label?"],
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
        plain = {"name", "origin", "description", "params", "writes", "careful"}
        # Task book 29: a creating built-in's brief row carries rows: true, what it creates and its row fields.
        assert all(set(row) == plain | ({"rows", "creates"} if row.get("rows") else set()) for row in brief["tools"])
        marked = [row for row in brief["tools"] if row.get("rows")]
        assert marked and all(row["params"][-1] == "set?" and row["creates"] for row in marked)
        assert [r["name"] for r in brief["tools"]] == [r["name"] for r in full["tools"]]


def test_blank_not_for_cannot_hide_a_tool():
    tool = pack("quartz", not_for=["", "   ", "\t", "door"])
    assert ranked_tools([tool], "quartz").matches == [tool]
    assert not ranked_tools([tool], "quartz door").matches


@pytest.mark.anyio
async def test_limit_clamps_and_expect_error_names_proposal_tools(server):
    from revit_harness.mcp_server import TOOLS_MAX

    async with connect(server()) as client:
        bad = await call(client, "tools", limit=TOOLS_MAX + 1)
        assert len(bad["tools"]) == TOOLS_MAX and f"{TOOLS_MAX} of {bad['matched']} shown" in bad["text"]
        bad = await call(client, "confirm", session_id="unused", expect=[])
        assert "expect belongs on harness_call or harness_code" in bad["text"]
