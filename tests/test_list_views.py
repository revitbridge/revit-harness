"""View discovery through the real bridge package, a scripted planner and the TCP fake."""
import json
import pytest
from revit_harness.lean import READ_CHARS
from tests.fake_model import tool_turn
from tests.fake_revit import model_handler
from tests.test_engine import data, harness


def query(**filters):
    return "query", {"kind": "views", "args": filters}


def native_reads(revit):
    return [r["params"] for r in revit.requests if r["method"] == "dry_run_code_in_revit"]


def last_tool_result(request):
    return json.loads(request["messages"][-1]["content"])


def assert_unchecked_card(events, name):
    card, = data(events, "spec")
    assert card["spec"]["action"] == {"kind": "open_view", "name": name}
    tool = data(events, "tool")[-1]
    assert (tool["name"], tool["status"]) == ("open_view", "ok")
    result = json.loads(tool["preview"])
    assert result["accepted"] is True
    assert result["note"] == "The name could not be checked against the view list."


def test_exact_name_with_distinct_ordinal_spelling(harness, runner, model, revit):
    """Mutation: fold one character into several and falsely refuse an exact, unique view name."""
    names = ["Ma\u00dfe", "MASSE", "MASSE"]
    revit.handler = model_handler(views=names)
    model.script("planner", tool_turn(query()), tool_turn(("open_view", {"name": names[0]})))
    h = harness()
    events = runner.run(h.collect(h.message, h.session(), "Look up and open " + names[0]))
    assert last_tool_result(model.requests[1])["shared_names"] == ["MASSE"]
    assert data(events, "spec")[0]["spec"]["action"]["name"] == names[0]


def test_source_cap_and_oversized_shared_group(harness, runner, model, revit):
    """Mutations: lose Total/Truncated at 10000, exceed the budget for a shared group,
    allow a known shared name, or reject a name beyond the cap or omit its unchecked note."""
    revit.handler = model_handler(views=["A"] * 9999 + ["B", "C"])
    h = harness()
    session = h.session()
    model.script("planner", tool_turn(query()), tool_turn(query(name_contains="B")),
                 tool_turn(("open_view", {"name": "A"})), tool_turn(("open_view", {"name": "C"})))
    events = runner.run(h.collect(h.message, session, "Look up views and open C"))
    raw = model.requests[1]["messages"][-1]["content"]
    full, subset = json.loads(raw), last_tool_result(model.requests[2])
    assert len(raw) <= READ_CHARS and full["matched"] == 10000 and full["total"] == 10001
    assert [v["name"] for v in full["items"]] == ["B"] and full["shared_names"] == [] and full["shared_views"] == {}
    assert subset["matched"] == 1 and subset["truncated"] and subset["source_truncated"]
    assert last_tool_result(model.requests[3])["error"] == "invalid_choice"
    assert_unchecked_card(events, "C")
    assert len(native_reads(revit)) == 1
    assert not any(r["method"] == "activate_view_in_revit" for r in revit.requests)
    receipt, = data(runner.run(h.collect(h.confirm, session)), "execution")
    assert receipt["success"] and receipt["view_name"] == "C"


@pytest.mark.parametrize("mode,code,detail", [("read-only", "views_read_failed", "read-only")])
def test_failed_read_still_allows_exact_name(mode, code, detail, harness, runner, model, revit):
    """Mutations: swallow the query error, retry the read, or block or silently accept the unchecked name."""
    original = revit.handler

    def failure(request):
        method, rid = request["method"], request["id"]
        if method == "get_bridge_capabilities" and mode == "unsupported":
            return revit.ok(rid, {"methods": ["activate_view_in_revit"]})
        if method != "dry_run_code_in_revit":
            return original(request)
        if mode == "unreachable":
            return revit.error(rid, -32000, "unreachable: connection lost")
        if mode == "read-only":
            return revit.ok(rid, {"success": False, "rolled_back": True, "error": "Document is read-only."})
        if mode == "busy":
            return revit.error(rid, -32000, "Add-in busy")
        if mode == "compile":
            return revit.ok(rid, {"success": False, "rolled_back": True, "diagnostics": [{"code": "CS1002"}]})
        payload = {"Views": [], "Truncated": False, "Total": 0, "ActiveViewId": 1}
        if mode == "bad-row":
            payload.update(Views=[{"Id": 3}], Total=1)
        if mode == "bad-count":
            payload["Total"] = 1
        return revit.ok(rid, {"success": True, "rolled_back": mode != "rollback",
                              "result": "bad" if mode == "bad-result" else json.dumps(payload)})

    revit.handler = failure
    h = harness()
    session = h.session()
    model.script("planner", tool_turn(query()), tool_turn(("open_view", {"name": "Level 2"})))
    events = runner.run(h.collect(h.message, session, "Open Level 2"))
    result = last_tool_result(model.requests[1])
    assert result["error"] == code and detail in result["message"]
    assert_unchecked_card(events, "Level 2")
    assert len(native_reads(revit)) == (0 if mode == "unsupported" else 1)
    assert not any(r["method"] == "activate_view_in_revit" for r in revit.requests)
    receipt, = data(runner.run(h.collect(h.confirm, session)), "execution")
    assert receipt["success"] and receipt["view_name"] == "Level 2"
