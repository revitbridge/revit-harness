"""MCP report scopes and the size of the default status response."""
import pytest

from revit_harness import mcp_server
from revit_harness.document_changes import DocumentHeader, report_identity
from tests.test_autonomy import IDENTITY
from tests.test_chat_approval import asked
from tests.test_document_changes import FLOOR, floors
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_write_code import call, compiling


pytestmark = pytest.mark.anyio


async def test_eviction_forgets_the_open_pair(server, revit):
    revit.document_changes = True
    floors(revit)
    first = revit.document_id
    async with connect(server()) as client:
        for path in "ABCDEFGHI":
            if path != "A":
                revit.switch_document()
            revit.path_hash = path
            ids = asked(await call(client, "call", tool="create_floor", params=FLOOR))
            assert (await call(client, "confirm", **ids, designer_reply="Yes"))["chat_approved"]
            if path == "A":
                revit.path_hash = ""
                assert (await call(client, "status"))["chat_approved"][0]["document_id"] == "A"
        revit.document_id, revit.path_hash = first, ""
        ids = asked(await call(client, "call", tool="create_floor", params=FLOOR))
        assert (await call(client, "confirm", **ids, designer_reply="Yes"))["chat_approved"]
        status = await call(client, "status")
        assert status["chat_approved"][0]["document_id"] != "A"
        assert status["unattended_report"]["other_documents"] == {"documents": 9, "actions": 9}


def test_first_save_merges_existing_path_in_sequence_and_keeps_counts():
    state = mcp_server.ApprovalConversation()
    header = DocumentHeader(watch_id="watch", document_id="one", title="Project", path_hash="",
                            change_seq=0, selection_seq=0, active_view_id=1, oldest_seq=1, is_modifiable=False)
    pair = report_identity(header, state)
    for i in range(80):
        doc = "saved" if i < 55 else pair
        state.record_action(dict(confirmed_by=IDENTITY, tool="place", document_id=doc, task=str(i),
                                 monitor="builtin" if i < 55 else "template_approved", derived_unreviewed=["x"]))
    state.after.problems.append(dict(tool="place", document_id=pair))
    saved = report_identity(header.model_copy(update={"path_hash": "saved"}), state)
    report = state.report(None, saved)
    assert report["older"] == 30 and "other_documents" not in report
    rows = report["earlier_actions"] + report["runs"]
    assert [r["task"] for r in rows] == list(map(str, range(80)))
    assert {r["document_id"] for r in rows + report["ran_before_review"]} == {"saved"}
    assert report["builtin_derived_unreviewed"].startswith("55 built-in writes")
    assert report["derived_unreviewed"].startswith("25 calls")
    assert list(state.unattended) == ["saved"]
    assert state.unattended["saved"].earlier_chars == len(mcp_server.line_json(report["earlier_actions"]))


@pytest.mark.parametrize("enabled", [True, False])
async def test_status_contracts_and_report_instruction(server, enabled):
    async with connect(server(no_chat_approval=not enabled)) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        status = tools["harness_status"]
        report = status.input_schema["properties"]["report"]
        assert report["default"] == "brief" and report["enum"] == ["brief", "full"]
        fields = status.output_schema["properties"]
        for key in ("autonomy_runs", "monitor_reviewed", "agent_reviewed", "chat_approved"):
            if key in fields:
                assert fields[key + "_older"] == {"type": "integer", "minimum": 1}
                assert fields[key]["items"]["properties"]["document_id"] == {"type": "string"}
        assert "report_next" in fields["unattended_report"]["properties"]
        assert "other_documents" in fields["unattended_report"]["properties"]
        assert "saved_in_this_document" in fields["tools_to_review"]["items"]["properties"]
        shape = fields["unattended_report"]["then"]["properties"]
        assert shape["runs"]["maxItems"] == 10
        pending = shape["tools_to_review"]["items"]
        assert pending["additionalProperties"] is False
        expected = {"name", "description", "state", "saved_in_this_document"}
        assert set(pending["properties"]) == (expected | {"build"} if enabled else expected)
        assert ("build" in fields) == enabled
        run = fields["unattended_report"]["properties"]["runs"]["items"]["properties"]
        assert run["notices"]["maxItems"] == 5 and run["document_id"]["type"] == "string"
        assert run["label"] == {"type": "string"}
        session_fields = status.output_schema["oneOf"][1]["properties"]
        assert "tools_to_review" not in session_fields or session_fields["tools_to_review"]["items"] == fields["tools_to_review"]["items"]
        assert tools["harness_code"].input_schema["properties"]["single_use"]["default"] is False
        code = tools["harness_code"]
        assert ("code runs once and is not saved as a tool" in code.description) == enabled
        assert ("A successful run is saved" in code.description) != enabled
        if enabled:
            assert code.input_schema["properties"]["single_use"]["description"] == (
                "No effect: new code runs once and the harness decides what becomes a tool.")
        assert "report: 'full'" in mcp_server.REPORT_NEXT
