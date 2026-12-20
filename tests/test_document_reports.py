"""MCP report scopes and the size of the default status response."""
import json

import pytest

from revit_harness import mcp_server
from revit_harness.document_changes import DocumentHeader, report_identity
from tests.fake_model import FAKE_KEY
from tests.test_autonomy import AUTO, IDENTITY, unattended, unattended_card
from tests.test_chat_approval import asked
from tests.test_document_changes import FLOOR, floors
from tests.test_late_forms import conversations
from tests.test_mcp_server import anyio_backend, connect, server, status_entries, status_histories
from tests.test_monitor import APPROVE, monitored, reply
from tests.test_placement_offsets import placements
from tests.test_write_batch import REVIEW, card_ids
from tests.test_write_code import ARGS, LEVELS_UNCHANGED, call, compiling, level_counts, publication, ran


pytestmark = pytest.mark.anyio
NEXT = "Call harness_status with report: 'full' for totals and recent entries. Use section and next_offset for complete entries."
SECTIONS = ["tools", "pending_reviews", "repairs", "journal", "history", "built"]


async def test_full_status_and_complete_section_pages(server, revit, conversations):
    revit.document_changes = True
    host = server()
    async with connect(host) as client:
        state = conversations[-1]
        port = host.h.ports.revit
        await call(client, "status")
        for i in range(40):
            name = f"stage_{i:02}"
            description = "Build\n" + str(i)
            port.store.solidify(name=name, code="return 1;", description=description)
            port.new_tools.add(name=name, description=description, task=f"Stage {i}", code="return 1;")
        for i in range(300):
            host.monitor_reviewed.append(dict(session_id=str(i), tool=f"work_{i}", reason="verified " * 16))
        for i in range(6):
            revit.outside_edit(added=[i + 1])
            state.board.repairs.record(str(i), f"Fix {i}", {"failed": [dict(index=i, error="bad input")]}, dict)
        reply = await client.call_tool("harness_status", {"report": "full"})
        text, full = reply.content[0].text, reply.structured_content
        assert not reply.is_error and len(text) <= 12000 and json.loads(text) == full
        assert full["build"] and full["monitor"] and full["mode"] == "ask" and full["revit_reachable"]
        assert full["totals"]["monitor_reviewed"] == 300 and full["repairs_open"] == 6
        assert set(full["sections"]) == set(SECTIONS)
        for name, total in zip(SECTIONS, [40, 40, 6, 6, 300]):
            section = full["sections"][name]
            assert section["count"] == total and len(section["newest"]) == 5, name
            assert all(len(line.splitlines()) == 1 for line in section["newest"])
        assert all(f"work_{299-i}" in line for i, line in enumerate(full["sections"]["history"]["newest"]))
        first = await call(client, "status", section="history")
        assert len(first["entries"]) == first["next_offset"] == 20 and first["total"] == 300
        history = await status_entries(client, "history", limit=37)
        assert [r["session_id"] for r in history] == list(map(str, reversed(range(300))))
        assert all(r["reason"] == "verified " * 16 for r in history)
        for name in ("tools", "pending_reviews"):
            rows = await status_entries(client, name, report="full")
            assert [r["name"] for r in rows] == [f"stage_{i:02}" for i in reversed(range(40))]
            assert "stage_39" in full["sections"][name]["newest"][0]
        assert [r["index"] for r in await status_entries(client, "repairs")] == list(reversed(range(6)))
        assert [r["seq"] for r in await status_entries(client, "journal")] == list(range(6, 0, -1))


async def test_status_page_cap_uses_actual_wire_text(server):
    host = server()
    reason = 'a"\\\n' * 600
    host.agent_reviewed.extend(dict(tool=f"item_{i}", reason=reason, task=FAKE_KEY) for i in range(11))
    async with connect(host) as client:
        page = await call(client, "status", section="history", limit=100)
        assert 0 < len(page["entries"]) == page["next_offset"] < page["total"] == 11
        rows = await status_entries(client, "history", limit=100)
        assert [r["tool"] for r in rows] == [f"item_{i}" for i in reversed(range(11))]
        assert all(r["reason"] == reason and r["task"] == "[redacted]" for r in rows)
        host.agent_reviewed.append(dict(reason="x" * 20000))
        large = await call(client, "status", section="history")
        assert large["code"] == "entry_too_large" and large["next_offset"] == 0 and large["total"] == 12
        assert (await call(client, "status", section="history", offset=1))["entries"][0] == rows[0]


async def test_status_pending_page_preserves_text_and_omits_unrelated_details(server):
    host = server()
    task = "Choose the walls\n" * 60
    host.h.ports.revit.new_tools.add(name="long_task", description="Wall\ntool", task=task, code="return 1;")
    async with connect(host) as client:
        row, = await status_entries(client, "pending_reviews")
        assert row["task"] == task and row["description"] == "Wall\ntool" and row["state"] == "stored"
        host.monitor_reviewed.append(dict(reason="r" * 15700))
        entry, = await status_entries(client, "history")
        assert entry["reason"] == "r" * 15700


async def test_full_status_keeps_counters_when_configuration_is_large(server):
    host = server()
    host.model_error = "Configuration failed. " * 2000
    host.agent_reviewed.extend(dict(session_id=str(i), reason="x" * 20000) for i in range(10))
    async with connect(host) as client:
        reply = await client.call_tool("harness_status", {"report": "full"})
        full = reply.structured_content
        assert len(reply.content[0].text) <= 12000 and full["cut"] and full["mode"] == "ask"
        assert full["totals"]["agent_reviewed"] == full["agent_reviewed_older"] == 10
        assert len(full["sections"]["history"]["newest"]) == 5
        assert "monitor" in full and "build" in full and "grant_left" in full


async def test_status_section_arguments_and_legacy(server):
    async with connect(server()) as client:
        bad = await call(client, "status", section="other")
        assert bad["state"] == "error" and all(name in bad["text"] for name in SECTIONS)
        for args in (dict(limit=0), dict(limit=101), dict(offset=-1), dict(limit=True)):
            assert (await call(client, "status", section="journal", **args))["state"] == "error"
        empty = await call(client, "status", section="history", offset=10)
        assert empty["total"] == 0 and empty["entries"] == [] and empty["next_offset"] is None
    async with connect(server(no_chat_approval=True)) as client:
        assert (await call(client, "status", section="history"))["state"] == "error"
        assert "sections" not in await call(client, "status", report="full")
        assert "every row" in (await call(client, "status"))["unattended_report"]["report_next"]


@pytest.mark.parametrize("options,cap", [({"report": "full"}, 12000), ({"section": "history"}, 16000)])
async def test_status_caps_include_unknown_session_errors(server, options, cap):
    async with connect(server()) as client:
        reply = await client.call_tool("harness_status", dict(options, session_id="x" * 20000))
        assert reply.is_error and reply.structured_content["code"] == "unknown_session"
        assert len(reply.content[0].text) <= cap
        assert json.loads(reply.content[0].text) == reply.structured_content


async def test_brief_and_full_chat_and_agent_histories(server, revit):
    host = server()
    revit.document_changes = True
    floors(revit)
    async with connect(host) as client:
        for path, count in (("A", 30), ("B", 5)):
            revit.switch_document(path_hash=path)
            host.granted_runs = mcp_server.MAX_GRANTED_RUNS
            while count:
                chunk = min(count, mcp_server.MAX_GRANTED_RUNS)
                for i in range(chunk):
                    ids = asked(await call(client, "call", tool="create_floor", params=FLOOR))
                    decision = "conversation" if i == chunk - 1 else "once"
                    done = await call(client, "confirm", **ids, designer_reply=f"Yes {i}", designer_decision=decision)
                    assert done["chat_approved"] and done["execution"]["success"], done["execution"]
                for _ in range(chunk):
                    ids = card_ids(await call(client, "call", tool="create_floor", params=FLOOR, derived=["x"]))
                    done = await call(client, "confirm", **ids, **REVIEW)
                    assert done["agent_reviewed"] and done["execution"]["success"], done["execution"]
                count -= chunk
        for path, count, other in (("B", 5, 60), ("A", 30, 10)):
            revit.switch_document(path_hash=path)
            brief = await call(client, "status")
            full = await call(client, "status", report="full")
            histories = await status_histories(client)
            for key in ("agent_reviewed", "chat_approved"):
                assert len(histories[key]) == full["totals"][key] == count and brief[key] == histories[key][-10:]
                assert {r["document_id"] for r in histories[key]} == {path}
                assert brief.get(key + "_older") == (20 if count > 10 else None)
                assert full.get(key + "_older", 0) == count - len(full[key])
            assert brief["unattended_report"]["report_next"] == NEXT
            for status in (brief, full):
                assert status["unattended_report"]["other_documents"] == {"documents": 1, "actions": other}
    async with connect(host) as same:
        status = await call(same, "status", report="full")
        retained = await status_histories(same)
        for key in ("chat_approved", "agent_reviewed"):
            assert retained[key] == histories[key]
        assert not status["unattended_report"]["runs"]
        assert status["unattended_report"]["other_documents"] == {"documents": 1, "actions": 10}
    revit.switch_document()
    async with connect(host) as other:
        status = await call(other, "status")
        assert not status.get("chat_approved") and not status.get("agent_reviewed")
        assert status["unattended_report"]["other_documents"] == {"documents": 2, "actions": 70}


async def save_first_tool(client, model):
    model.turns.append(reply(**APPROVE))
    await unattended(client)
    ids = unattended_card(await call(client, "code", **ARGS, expect=LEVELS_UNCHANGED))
    assert (await publication(client, await call(client, "confirm", **ids, **AUTO)))["saved"]


def watch_created_ids(revit, outcome):
    original = revit.handler
    reads = []

    def handle(request):
        code = request.get("params", {}).get("code", "")
        if request["method"] == "send_code_to_revit" and "harnessCreatedIds" in code:
            reads.append(code)
            if outcome == "failed":
                return revit.error(request["id"], -32000, "No document read")
            return revit.code_result(request["id"], outcome == "present" and "529" in code)
        return original(request)

    revit.handler = handle
    return reads


@pytest.mark.usefixtures("saving_cards")
@pytest.mark.parametrize("first", ["status", "write"])
@pytest.mark.parametrize("outcome", ["present", "absent", "failed"])
async def test_path_reuse_checks_newest_created_ids_once(monitored, revit, model, level_counts, first, outcome):
    placements(revit)
    revit.path_hash = "P"
    reads = watch_created_ids(revit, outcome)
    host = monitored()
    async with connect(host) as client:
        await save_first_tool(client, model)
        before = await call(client, "status")
        assert not reads and before["tools_to_review"][0]["saved_in_this_document"]
        revit.switch_document(path_hash="P")
        if first == "status":
            status = await call(client, "status")
            assert bool(status["unattended_report"]["runs"]) == (outcome != "absent")
        done = await call(client, "call", tool=ARGS["name"], params={"factor": 3}, expect=LEVELS_UNCHANGED)
        assert done["execution"]["success"]
        status = await call(client, "status", report="full")
        report = status["unattended_report"]
        assert len(reads) == 1
        assert ",".join(map(str, range(548, 528, -1))) in reads[0] and "528" not in reads[0]
        guarded, = [r["params"]["code"] for r in revit.requests if "harnessCreatedIds" in r["params"].get("code", "")]
        assert f'if (harnessDoc != "{revit.document_id}")' in guarded
        assert status["tools_to_review"][0]["saved_in_this_document"] == (outcome != "absent")
        for rows in (report["runs"], status["monitor_reviewed"], status["autonomy_runs"]):
            assert [r["document_id"] for r in rows] == ["P"] * (1 if outcome == "absent" else 2)
        if outcome == "absent":
            assert report["other_documents"] == {"documents": 1, "actions": 1}
            assert status["autonomy_runs"][0]["session_id"] == done["session_id"]
        else:
            assert "other_documents" not in report
        async with connect(host) as reader:
            same = await call(reader, "status")
            assert same["monitor_reviewed"] == status["monitor_reviewed"] and len(reads) == 1
            assert same["tools_to_review"][0]["saved_in_this_document"] == (outcome != "absent")


async def test_closed_path_does_not_remove_discovery_examples(monitored, revit, model, level_counts, monkeypatch):
    from tests.test_extraction import history, idle
    from revit_harness import discovery
    monkeypatch.setattr(discovery, "DISCOVER_REPEATS", True)

    placements(revit)
    revit.path_hash = "P"
    reads = watch_created_ids(revit, "absent")
    host = monitored(review_first=True)
    async with connect(host) as client:
        model.turns.append(reply(**APPROVE))
        await unattended(client)
        ids = unattended_card(await call(client, "code", **ARGS, expect=LEVELS_UNCHANGED))
        assert (await call(client, "confirm", **ids, **AUTO))["execution"]["success"]
        await idle(host)
        previous = history(host).read_bytes()
        revit.switch_document(path_hash="P")
        for _ in range(2):
            status = await call(client, "status")
            assert status["unattended_report"]["other_documents"] == {"documents": 1, "actions": 1}
            assert not status["unattended_report"]["runs"] and "monitor_reviewed" not in status
        assert len(reads) == 1 and history(host).read_bytes() == previous
        model.turns.extend([reply(**APPROVE), reply(match=None, why="Different task.")])
        done = await call(client, "code", **ARGS, expect=LEVELS_UNCHANGED)
        assert done["execution"]["success"]
        await idle(host)
        comparison = json.loads(model.requests[-1]["messages"][-1]["content"])
        assert comparison["operation"] == "compare" and comparison["candidates"][0]["id"] == json.loads(previous)["id"]
        assert len((await call(client, "status"))["unattended_report"]["runs"]) == 1


@pytest.mark.usefixtures("saving_cards")
async def test_report_identity_survives_reopen(monitored, revit, model, level_counts):
    revit.document_changes = True
    revit.path_hash = "file-hash"
    host = monitored()
    async with connect(host) as client:
        await save_first_tool(client, model)
        revit.switch_document(path_hash="file-hash")
        revit.restart_bridge()
        status = await call(client, "status")
        assert status["tools_to_review"][0]["saved_in_this_document"] is True
        report = status["unattended_report"]
        assert "other_documents" not in report
        for rows in (report["runs"], status["monitor_reviewed"], status["autonomy_runs"]):
            assert [r["document_id"] for r in rows] == ["file-hash"]
        revit.switch_document(path_hash="another-file")
        other = await call(client, "status")
        assert other["unattended_report"]["other_documents"] == {"actions": 1, "documents": 1}
        assert not other.get("autonomy_runs") and not other.get("monitor_reviewed")
    async with connect(host) as second:
        assert "monitor_reviewed" not in await call(second, "status")
        revit.switch_document(path_hash="file-hash")
        same = await call(second, "status")
        assert same["monitor_reviewed"] == status["monitor_reviewed"]
        assert "autonomy_runs" not in same and not same["unattended_report"]["runs"]


@pytest.mark.parametrize("switch", ["document", "bridge"])
@pytest.mark.usefixtures("saving_cards")
async def test_unsaved_documents_need_both_ids(monitored, revit, model, level_counts, switch):
    revit.document_changes = True
    revit.path_hash = ""
    async with connect(monitored()) as client:
        await save_first_tool(client, model)
        first = await call(client, "status")
        assert first["tools_to_review"][0]["saved_in_this_document"] is True
        if switch == "document":
            revit.switch_document()
        else:
            revit.restart_bridge()
        assert revit.path_hash == ""
        other = await call(client, "status")
        report = other["unattended_report"]
        assert not report["runs"] and not other.get("autonomy_runs") and not other.get("monitor_reviewed")
        assert report["other_documents"] == {"actions": 1, "documents": 1}
        assert other["tools_to_review"][0]["saved_in_this_document"] is False


@pytest.mark.parametrize("first_seen", ["status", "write"])
@pytest.mark.usefixtures("saving_cards")
async def test_first_save_unites_rows_and_pending_tool(monitored, revit, model, level_counts, first_seen):
    revit.document_changes = True
    revit.path_hash = ""
    host = monitored()
    async with connect(host) as client:
        await save_first_tool(client, model)
        for i in range(2):
            done = await call(client, "call", tool=ARGS["name"], params={"factor": i + 3}, expect=LEVELS_UNCHANGED)
            assert done["execution"]["success"]
        before = await call(client, "status")
        assert len(before["unattended_report"]["runs"]) == 3
        revit.path_hash = "first-save"
        if first_seen == "write":
            done = await call(client, "call", tool=ARGS["name"], params={}, expect=LEVELS_UNCHANGED)
            assert done["execution"]["success"]
            revit.path_hash = ""
        paths = ("first-save", "") if first_seen == "status" else ("", "first-save")
        for path in paths:
            revit.path_hash = path
            status = await call(client, "status", report="full")
            report = status["unattended_report"]
            assert "other_documents" not in report
            # Task book 32 P1: a full report section over 2,000 characters is paged; the pages keep every row.
            histories = await status_histories(client)
            for rows in (histories["runs"], histories["autonomy_runs"], histories["monitor_reviewed"]):
                assert [r["document_id"] for r in rows] == ["first-save"] * (3 + (first_seen == "write"))
            assert report["older"] + len(report["runs"]) == 3 + (first_seen == "write")
            assert status["tools_to_review"][0]["saved_in_this_document"] is True
        revit.switch_document(path_hash="first-save")
        again = await call(client, "status")
        assert again["tools_to_review"][0]["saved_in_this_document"] is True
        assert again["unattended_report"]["runs"] == histories["runs"]
    async with connect(host) as second:
        assert (await call(second, "status"))["monitor_reviewed"] == histories["monitor_reviewed"]


@pytest.mark.parametrize("failure", ["unsupported", "command", "observe"])
@pytest.mark.usefixtures("saving_cards")
async def test_unreadable_prewrite_header_leaves_no_identity(monitored, revit, model, level_counts, failure, monkeypatch):
    revit.document_changes = failure != "unsupported"
    revit.path_hash = "file-A"
    host = monitored()
    original = revit.handler

    def unavailable(request):
        if request["method"] == "get_document_state" and not ran(revit):
            return revit.error(request["id"], -32000, "Cannot read this document")
        return original(request)

    async with connect(host) as client:
        model.turns.append(reply(**APPROVE))
        await unattended(client)
        ids = unattended_card(await call(client, "code", **ARGS, expect=LEVELS_UNCHANGED))
        with monkeypatch.context() as patch:
            if failure == "command":
                patch.setattr(revit, "handler", unavailable)
            if failure == "observe":
                patch.setattr(host.h.ports.writes.history, "observe", lambda state: False)
            done = await call(client, "confirm", **ids, **AUTO)
        assert (await publication(client, done))["saved"]
        revit.document_changes = True
        if failure == "unsupported":
            await host.h.ports.revit.disconnect()  # Discover the new fake capability on reconnect.
        for path in ("file-A", "file-B"):
            revit.switch_document(path_hash=path)
            status = await call(client, "status")
            assert "document" in status
            report = status["unattended_report"]
            assert "other_documents" not in report
            for rows in (report["runs"], status["monitor_reviewed"], status["autonomy_runs"]):
                assert len(rows) == 1 and "document_id" not in rows[0]
            assert "saved_in_this_document" not in status["tools_to_review"][0]
        assert "document_id" not in host.h.ports.revit.new_tools.pending()[0]


async def test_legacy_pending_tools_stay_outside_report(server):
    host = server(no_chat_approval=True)
    port = host.h.ports.revit
    port.store.solidify(name="new_tool", code="return 1;", description="Pending tool.")
    port.new_tools.add(name="new_tool", code="return 1;", task="Test", description="Pending tool.")
    async with connect(host) as client:
        for mode in ("brief", "full"):
            status = await call(client, "status", report=mode)
            assert status["tools_to_review"][0]["name"] == "new_tool"
            assert "tools_to_review" not in status["unattended_report"]


def test_report_evicts_least_recent_document_and_counts_its_rows():
    state = mcp_server.ApprovalConversation()
    for doc in "ABBBCDEFGHAI":
        state.record_action(dict(confirmed_by=IDENTITY, tool="place", document_id=doc))
    assert set(state.unattended) == set("ACDEFGHI")
    for doc, actions, documents in (("A", 10, 8), ("B", 12, 9), (None, 3, 1)):
        report = state.report(None, document_id=doc)
        assert report["other_documents"] == {"actions": actions, "documents": documents}
        assert len(report["runs"]) == 12 - actions


async def test_reading_a_report_refreshes_its_document_in_the_eight_file_window(server, revit):
    revit.document_changes = True
    floors(revit)
    async with connect(server()) as client:
        for path in "ABCDEFGHI":
            if path == "I":
                revit.switch_document(path_hash="A")
                assert (await call(client, "status"))["chat_approved"][0]["document_id"] == "A"
            revit.switch_document(path_hash=path)
            ids = asked(await call(client, "call", tool="create_floor", params=FLOOR))
            assert (await call(client, "confirm", **ids, designer_reply="Yes"))["chat_approved"]
        revit.switch_document(path_hash="B")
        assert "chat_approved" not in await call(client, "status", report="full")
        revit.document_changes = False
        retained = await call(client, "status", report="full")
        assert retained["totals"]["chat_approved"] == 8
        assert [r["document_id"] for r in (await status_histories(client))["chat_approved"]] == list("ACDEFGHI")
        assert retained["unattended_report"]["other_documents"] == {"documents": 1, "actions": 1}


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


@pytest.mark.parametrize("refresh", ["read", "write"])
def test_empty_hash_refreshes_the_mapping_with_the_actions(refresh):
    state = mcp_server.ApprovalConversation()
    header = DocumentHeader(watch_id="watch", document_id="one", title="Project", path_hash="A",
                            change_seq=0, selection_seq=0, active_view_id=1, oldest_seq=1, is_modifiable=False)
    blank = header.model_copy(update={"path_hash": ""})
    for path in "ABCDEFGHI":
        if path == "I":
            if refresh == "read":
                assert state.report(None, report_identity(blank, state))["runs"][0]["tool"] == "A"
            else:
                state.record_action(dict(confirmed_by=IDENTITY, tool="again", document_id=report_identity(blank, state)))
        current = header if path == "A" else header.model_copy(update={"document_id": path, "path_hash": path})
        state.record_action(dict(confirmed_by=IDENTITY, tool=path, document_id=report_identity(current, state)))
    assert report_identity(blank, state) == "A"
    assert len(state.report_paths) <= 8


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


async def test_first_save_seen_by_another_connection(server, revit):
    revit.document_changes = True
    floors(revit)
    host = server()
    async with connect(host) as writer, connect(host) as reader:
        ids = asked(await call(writer, "call", tool="create_floor", params=FLOOR))
        assert (await call(writer, "confirm", **ids, designer_reply="Yes"))["chat_approved"]
        revit.path_hash = "saved"
        assert (await call(reader, "status"))["chat_approved"][0]["document_id"] == "saved"
        revit.switch_document(path_hash="saved")
        status = await call(writer, "status")
        assert "other_documents" not in status["unattended_report"]
        revit.switch_document()
        for client in (reader, writer):
            status = await call(client, "status")
            assert "chat_approved" not in status
            assert status["unattended_report"]["other_documents"] == {"documents": 1, "actions": 1}


@pytest.mark.usefixtures("saving_cards")
async def test_switch_document_and_return(monitored, revit, model, level_counts, monkeypatch):
    revit.document_changes = True
    model.turns.append(reply(**APPROVE))
    host = monitored()
    async with connect(host) as client:
        await unattended(client)
        ids = unattended_card(await call(client, "code", **ARGS, expect=LEVELS_UNCHANGED))
        first = await call(client, "confirm", **ids, **AUTO)
        await publication(client, first)
        a = await call(client, "status")
        assert a["tools_to_review"][0]["saved_in_this_document"] is True
        revit.switch_document()
        b = await call(client, "status")
        report = b["unattended_report"]
        assert not report["runs"] and not b.get("autonomy_runs")
        assert report["other_documents"] == {"actions": 1, "documents": 1}
        assert report["tools_to_review"][0]["saved_in_this_document"] is False
        assert b["grant_left"] == a["grant_left"] and b["builtin_left"] == a["builtin_left"]
        second = await call(client, "call", tool=ARGS["name"], params={}, expect=LEVELS_UNCHANGED)
        assert second["execution"]["success"], second
        b = await call(client, "status", report="full")
        assert [r["session_id"] for r in b["autonomy_runs"]] == [second["session_id"]]
        assert len(b["unattended_report"]["runs"]) == 1
        revit.document_id = "doc-1"
        again = await call(client, "status")
        assert again["unattended_report"]["runs"] == a["unattended_report"]["runs"]
        assert again["autonomy_runs"] == a["autonomy_runs"]
        assert again["unattended_report"]["other_documents"] == {"documents": 1, "actions": 1}

        async def unreadable(*args):
            return None

        monkeypatch.setattr(mcp_server, "read_status", unreadable)
        both = await call(client, "status", report="full")
        assert len(both["autonomy_runs"]) == len(both["unattended_report"]["runs"]) == 2
        assert "other_documents" not in both["unattended_report"]
        assert "saved_in_this_document" not in both["tools_to_review"][0]


def test_document_windows_counters_and_unknown_rows():
    state = mcp_server.ApprovalConversation()
    for doc in ("A", "B", "C"):
        for i in range(55):
            state.record_action(dict(confirmed_by=IDENTITY, tool=doc, document_id=doc, task=str(i), success=True,
                                     monitor="builtin" if i < 2 else "template_approved", derived_unreviewed=["x"]))
        state.after.problems.append(dict(document_id=doc, tool=doc))
    state.record_action(dict(confirmed_by=IDENTITY, tool="unknown", task="?", success=True))
    report = state.report(None, document_id="A")
    assert report["older"] == 6 and report["other_documents"] == {"documents": 2, "actions": 110}
    assert [r["tool"] for r in report["runs"]] == ["A"] * 49 + ["unknown"]
    assert [r["task"] for r in report["earlier_actions"]] == list(map(str, range(6)))
    assert report["derived_unreviewed"].startswith("53 calls")
    assert report["builtin_derived_unreviewed"].startswith("2 built-in writes")
    assert [r["tool"] for r in report["ran_before_review"]] == ["A"]
    assert state.report(None)["older"] == 116


@pytest.mark.usefixtures("saving_cards")
async def test_brief_report_size_and_full_history(monitored, conversations, level_counts, revit, model):
    host = monitored()
    revit.document_changes = True
    model.turns.append(reply(**APPROVE))
    async with connect(host) as client:
        async def brief():
            # Measure the exact one-line wire reply, including every build label.
            response = await client.call_tool("harness_status", {})
            text = response.content[0].text
            assert FAKE_KEY not in response.model_dump_json() and len(text.splitlines()) == 1
            assert not response.is_error and json.loads(text) == response.structured_content
            return response.structured_content, len(text)

        await unattended(client)
        ids = unattended_card(await call(client, "code", **ARGS, expect=LEVELS_UNCHANGED))
        await publication(client, await call(client, "confirm", **ids, **AUTO))
        port = host.h.ports.revit
        state = conversations[-1]
        log, = state.unattended.values()
        _, row, _ = log.recent[-1]
        params = [dict(name=f"width_{i}", type="double", default=i + 1) for i in range(20)]
        for i in range(17):
            name = ARGS["name"] if not i else f"build_stage_{i}"
            body = "return new[] { " + ", ".join("{" + p["name"] + "}" for p in params) + " };"
            port.store.solidify(name=name, code=body, description=ARGS["description"], parameters=params)
            port.new_tools.add(name=name, description=ARGS["description"], task=ARGS["task"], code=body,
                               document_id=row["document_id"])
        for i in range(1, 50):
            state.record_action(dict(row, task=f"Build stage {i}"))
        status, size = await brief()
        report = status["unattended_report"]
        assert len(report["runs"]) == 10 and report["older"] == 40 and "earlier_actions" not in report
        assert report["runs"][0]["task"] == "Build stage 40"
        assert report["report_next"] == NEXT
        assert status["tools_to_review"] == report["tools_to_review"] and len(status["tools_to_review"]) == 17
        assert all(set(t) == {"name", "state", "description", "saved_in_this_document", "build"}
                   for t in status["tools_to_review"])
        lengths = {k: len(json.dumps(v, ensure_ascii=False)) for k, v in status.items()}
        assert size < 15000, lengths
        # Simultaneous review histories can force a shorter window for every list.
        for i in range(1, 50):
            state.autonomy_runs.append(dict(state.autonomy_runs[0], session_id=str(i)))
            host.monitor_reviewed.append(dict(host.monitor_reviewed[0], session_id=str(i)))
        status, size = await brief()
        limit = len(status["unattended_report"]["runs"])
        assert limit in (2, 5, 10) and size <= 20000
        assert status["unattended_report"]["older"] == 50 - limit
        assert status["unattended_report"]["runs"] == report["runs"][-limit:]
        for key in ("autonomy_runs", "monitor_reviewed"):
            assert len(status[key]) == limit and status[key + "_older"] == 50 - limit
            assert [r["session_id"] for r in status[key]] == list(map(str, range(50 - limit, 50)))
        state.record_action(dict(row, task="Last"))
        full = await call(client, "status", report="full")
        report = full["unattended_report"]
        histories = await status_histories(client)
        assert len(histories["earlier_actions"]) == 1
        assert report["older"] + len(report["runs"]) == full["totals"]["runs"] == 51
        assert len(histories["runs"]) == len(histories["autonomy_runs"]) == 50 and "report_next" not in report
        for key in ("autonomy_runs", "monitor_reviewed"):
            assert len(histories[key]) == 50 and histories[key][-limit:] == status[key]
        assert (await status_entries(client, "pending_reviews"))[-1]["task"] == ARGS["task"]
        session = await call(client, "status", session_id=ids["session_id"])
        assert session["unattended_report"] == (await call(client, "status"))["unattended_report"]

        reason = "a" * 3000
        notes = ["b" * 161, "c" * 160, "third"]
        for entry in host.monitor_reviewed[-10:]:
            entry.update(reason=reason, monitor_notes=notes)
        for _ in range(40):
            revit.outside_edit(modified=[1234])
        for i in range(15):
            port.new_tools.changes.append(dict(event="test", name=f"tool_{i}"))
        status, size = await brief()
        assert size <= 20000 and "brief_overflow" not in status
        limit = len(status["monitor_reviewed"])
        assert limit in (2, 5)
        for entry in status["monitor_reviewed"]:
            assert entry["reason"] == "a" * 160 + "..." and entry["cut"]
            assert entry["monitor_notes"] == ["b" * 160 + "...", notes[1]] and entry["notes_more"] == 1
        histories = await status_histories(client)
        assert histories["monitor_reviewed"][-1]["reason"] == reason
        assert histories["monitor_reviewed"][-1]["monitor_notes"] == notes and "cut" not in histories["monitor_reviewed"][-1]
        journal = await status_entries(client, "journal")
        assert len(journal) == 40
        for key in ("monitor_reviewed", "autonomy_runs", "tool_changes"):
            assert len(status[key]) == limit and status[key + "_older"] == len(histories[key]) - limit
        assert status["tool_changes"] == histories["tool_changes"][-limit:]
        assert status["document"]["recent_changes"] == journal[:limit][::-1]
        assert status["document"]["recent_changes_older"] == 40 - limit
        assert status["unattended_report"]["older"] == 51 - limit


async def test_brief_text_limits_and_overflow(server, conversations, revit):
    host = server()
    revit.document_changes = True
    async with connect(host) as client:
        state = conversations[-1]
        text = "x" * 161
        await call(client, "status")
        for i in range(12):
            revit.outside_edit(added=[i])
            host.h.ports.revit.new_tools.changes.append(dict(event="example", n=i))
        initial = await call(client, "status")
        assert initial["document"]["recent_changes_older"] == 7 and initial["tool_changes_older"] == 2
        assert len(initial["tool_changes"]) == 10 and len(initial["document"]["recent_changes"]) == 5
        for i in range(12):
            host.agent_reviewed.append(dict(review_reason=text, reason=text))
            host.chat_approved.append(dict(decision="once", designer_reply=text, reply=text))
            state.autonomy_runs.append(dict(mode_by="client", autonomy_policy="test", monitor_reason=text,
                                            monitor_notes=["A", "B", "C"]))
            state.record_action(dict(confirmed_by=IDENTITY, time="now", tool="build", task=text, text=text,
                                     monitor_reason=None, monitor_notes=[], checks=[], changes={}))
        status = await call(client, "status")
        for row, keys in ((status["agent_reviewed"][0], ("reason", "review_reason")),
                          (status["chat_approved"][0], ("reply", "designer_reply")),
                          (status["autonomy_runs"][0], ("monitor_reason",)),
                          (status["unattended_report"]["runs"][0], ("task", "text"))):
            assert row["cut"] and all(row[key] == text[:160] + "..." for key in keys)
        assert status["autonomy_runs"][0]["notes_more"] == 1
        host.h.ports.revit.new_tools.changes.append(dict(event="large", details="y" * 20000))
        brief = await call(client, "status", report="brief")
        assert brief["brief_overflow"] and len(brief["tool_changes"]) == 2
        assert brief["tool_changes_older"] == 11 and brief["unattended_report"]["older"] == 10
        assert brief["agent_reviewed_older"] == brief["chat_approved_older"] == brief["autonomy_runs_older"] == 10
        response = await client.call_tool("harness_status", {"report": "full"})
        full = response.structured_content
        assert "brief_overflow" not in full and len(response.content[0].text) <= 12000
        assert (await call(client, "status", section="history", limit=1))["entries"][0]["text"] == text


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
        assert ("Without rows run once" in code.description) == enabled
        assert ("A successful run is saved" in code.description) != enabled
        if enabled:
            assert code.input_schema["properties"]["single_use"]["description"] == (
                "No effect: new code runs once and the harness decides what becomes a tool.")
        assert "report: 'full'" in mcp_server.REPORT_NEXT
