"""View discovery through the real bridge package, a scripted planner and the TCP fake."""
import json
from pathlib import Path

import pytest
from revit_bridge import dry_run

from revit_harness.embed import RevitPort
from revit_harness.lean import READ_CHARS
from revit_harness.views import LIST_VIEWS_CODE
from tests.fake_model import text_turn, tool_turn
from tests.fake_revit import model_handler
from tests.test_engine import data, harness


def query(**filters):
    return "query", {"kind": "views", "args": filters}


def native_reads(revit):
    return [r["params"] for r in revit.requests if r["method"] == "dry_run_code_in_revit"]


def last_tool_result(request):
    return json.loads(request["messages"][-1]["content"])


def test_snippet_passes_package_review():
    """Mutation: use sandbox-refused code in the constant sent to Revit."""
    assert dry_run.prepare(LIST_VIEWS_CODE) == (None, [])


def test_snippet_openable_views_and_portable_ids():
    """Mutations: include templates/browser views, drop per-view isolation, use year-specific IDs,
    lose level/type/active identity, or take 300 before sorting and counting."""
    code = " ".join(LIST_VIEWS_CODE.split())
    for term in ("OfClass(typeof(View))", "try { var type = view.ViewType;",
                 "if (view.IsTemplate || type == ViewType.Internal || type == ViewType.ProjectBrowser || "
                 "type == ViewType.SystemBrowser || type == ViewType.Undefined) return null;",
                 "Id = idOf(view.Id), Name = view.Name, Type = type.ToString(), Level = view.GenLevel?.Name",
                 "catch (Exception) { return null; }", ".Where(view => view != null)",
                 "long.Parse(id.ToString(), System.Globalization.CultureInfo.InvariantCulture)",
                 "Total = views.Count, Truncated = views.Count > 300", "ActiveViewId = idOf(document.ActiveView.Id)"):
        assert term in code
    assert code.index(".OrderBy(view => view.Type") < code.index(".ThenBy(view => view.Name") < code.index(".Take(300)")


def test_filtered_queries_share_only_the_turns_read(harness, runner, model, revit):
    """Mutations: interpolate filters, refetch for every filter, filter before counting duplicate names,
    omit a field, or keep a stale active ID across turns."""
    h = harness()
    session = h.session()
    model.script("planner", tool_turn(query()), tool_turn(query(type="fLoOrPlAn", name_contains="Oo")),
                 tool_turn(("open_view", {"name": "Level 2"})), tool_turn(query(name_contains='"; return null; //')),
                 text_turn("No match."))
    runner.run(h.collect(h.message, session, "Look up views and switch to Level 2"))
    kinds = next(t["function"] for t in model.requests[0]["tools"] if t["function"]["name"] == "query")
    assert "views" in kinds["parameters"]["properties"]["kind"]["enum"]
    for term in ("type", "name_contains", "FloorPlan", "do not use list_elements or get_element_parameters"):
        assert term in kinds["description"]
    all_views = last_tool_result(model.requests[1])
    assert all_views["total"] == 5 and all_views["active_view_id"] == 1 and not all_views["truncated"]
    assert all_views["items"][-1] == {"id": 5, "name": "Overview", "type": "ThreeD", "level": None}
    filtered = last_tool_result(model.requests[2])
    assert filtered["items"] == [{"name": "Roof", "type": "FloorPlan", "level": "Roof", "id": 3}]
    assert filtered["shared_names"] == ["Roof"] and not filtered["truncated"]
    expected = {"code": LIST_VIEWS_CODE, "parameters": []}
    assert native_reads(revit) == [expected]
    runner.run(h.collect(h.confirm, session))
    runner.run(h.collect(h.message, session, "Look up another view"))
    empty = last_tool_result(model.requests[-1])
    assert empty["items"] == [] and empty["active_view_id"] == 2
    assert native_reads(revit) == [expected, expected]


def test_ambiguous_request_asks_and_answer_proposes_card(harness, runner, model, revit):
    """Mutations: lose query-first/ask guidance, bypass choice grounding, or re-query after an exact form answer."""
    h = harness()
    session = h.session()
    options = [{"value": name, "label": name} for name in ("Level 1", "Level 2")]
    ask = "ask", {"questions": [{"id": "name", "text": "Which floor plan?", "options": options}]}
    model.script("planner", tool_turn(query(type="FloorPlan", name_contains="level")), tool_turn(ask),
                 tool_turn(("open_view", {"name": "Level 2"})))
    events = runner.run(h.collect(h.message, session, "Switch to a level plan"))
    prompt = model.requests[0]["messages"][0]["content"]
    for term in ("first query kind='views'", "unless the designer gave an exact name", "use ask",
                 "exact names as choices", "Pass the chosen exact name to open_view"):
        assert term in prompt
    form, = data(events, "questions")
    assert form["questions"][0]["options"] == options and not data(events, "spec")
    assert len(model.requests) == 2
    answers = {"ask_id": form["ask_id"], "items": [{"id": "name", **options[1]}]}
    card, = data(runner.run(h.collect(h.message, session, "Level 2", answers=answers)), "spec")
    assert card["spec"]["action"] == {"kind": "open_view", "name": "Level 2"}
    assert len(model.requests) == 3 and len(native_reads(revit)) == 1 and not data(events, "execution")


def test_exact_name_with_distinct_ordinal_spelling(harness, runner, model, revit):
    """Mutation: fold one character into several and falsely refuse an exact, unique view name."""
    names = ["Ma\u00dfe", "MASSE", "MASSE"]
    revit.handler = model_handler(views=names)
    model.script("planner", tool_turn(query()), tool_turn(("open_view", {"name": names[0]})))
    h = harness()
    events = runner.run(h.collect(h.message, h.session(), "Look up and open " + names[0]))
    assert last_tool_result(model.requests[1])["shared_names"] == ["MASSE"]
    assert data(events, "spec")[0]["spec"]["action"]["name"] == names[0]


@pytest.mark.parametrize("name,label,choices", [
    ("rOoF", "Matching views:", ["Roof (FloorPlan, id 3)", "ROOF (CeilingPlan, id 4)"]),
    ("Missing", "Available views:", ["Level 1 (FloorPlan, id 1)", "Level 2 (FloorPlan, id 2)"]),
])
def test_known_name_error_recovers_in_same_turn(name, label, choices, harness, runner, model, revit):
    """Mutations: propose a known impossible name, drop a cross-type match or end the turn on refusal."""
    h = harness()
    model.script("planner", tool_turn(query(type="FloorPlan")), tool_turn(("open_view", {"name": name})),
                 tool_turn(("open_view", {"name": "Level 2"})))
    events = runner.run(h.collect(h.message, h.session(), "Look up and open the second level plan"))
    error = last_tool_result(model.requests[2])
    assert error["error"] == "invalid_choice" and label in error["message"]
    assert all(s in error["message"] for s in choices)
    assert data(events, "spec")[0]["spec"]["action"]["name"] == "Level 2"
    assert len(model.requests) == 3 and not any(r["method"] == "activate_view_in_revit" for r in revit.requests)


@pytest.mark.parametrize("legacy", ["absent", "noncallable", "protocol-stub"])
def test_optional_list_port(legacy, harness, runner, model, revit, monkeypatch):
    """Mutations: advertise or dispatch a missing/non-callable method or the inherited Protocol stub."""
    h = harness()
    port = h.ports.revit
    if legacy == "absent":
        monkeypatch.delattr(type(port), "list_views")
    elif legacy == "noncallable":
        monkeypatch.setattr(port, "list_views", None)
    else:
        monkeypatch.setattr(type(port), "list_views", RevitPort.list_views)
    model.script("planner", tool_turn(query()), tool_turn(("open_view", {"name": "Level 2"})))
    events = runner.run(h.collect(h.message, h.session(), "Open Level 2"))
    req = model.requests[0]
    tools = {t["function"]["name"]: t["function"] for t in req["tools"]}
    assert "views" not in tools["query"]["parameters"]["properties"]["kind"]["enum"]
    assert "kind='views'" not in str(req)
    assert "cannot list views" in last_tool_result(model.requests[1])["message"]
    assert data(events, "spec") and not native_reads(revit)


@pytest.mark.parametrize("size", [75, 320])
def test_large_list_keeps_whole_names_and_metadata(size, harness, runner, model, revit):
    """Mutations: lose source or output truncation, cut a JSON row, or reject an unseen name beyond row 300."""
    names = tuple(f"Plan {i:03d} " + "x" * 80 for i in range(size))
    revit.handler = model_handler(views=names)
    h = harness()
    model.script("planner", tool_turn(query()), tool_turn(query(name_contains="Plan 000")),
                 tool_turn(("open_view", {"name": names[-1]})))
    events = runner.run(h.collect(h.message, h.session(), "List plans and open the final one"))
    raw = model.requests[1]["messages"][-1]["content"]
    full, subset = json.loads(raw), last_tool_result(model.requests[2])
    assert len(raw) <= READ_CHARS and full["truncated"] and 0 < len(full["items"]) < size
    assert all(r["name"] == names[r["id"] - 1] for r in full["items"])
    assert full["active_view_id"] == 1 and full["total"] == size and full["shared_names"] == []
    assert subset["truncated"] is (size > 300) and [r["name"] for r in subset["items"]] == [names[0]]
    assert data(events, "spec")[0]["spec"]["action"]["name"] == names[-1]


@pytest.mark.parametrize("mode,expected", [
    ("unsupported", "no_dry_run"), ("unreachable", "unreachable"), ("compile", "CS1002"),
    ("rollback", "dry_run_not_rolled_back"), ("bad-result", "bad_reply"), ("bad-row", "bad_reply"),
    ("bad-count", "bad_reply"),
])
def test_failed_read_reaches_next_request(mode, expected, harness, runner, model, revit):
    """Mutations: dispatch an unsupported dry run, swallow compile/rollback/transport errors,
    accept invalid result rows/counts or crash the planner."""
    original = revit.handler

    def failure(request):
        method, rid = request["method"], request["id"]
        if method == "get_bridge_capabilities" and mode == "unsupported":
            return revit.ok(rid, {"methods": []})
        if method != "dry_run_code_in_revit":
            return original(request)
        if mode == "unreachable":
            return revit.error(rid, -32000, "unreachable: connection lost")
        payload = {"Views": [], "Truncated": False, "Total": 0, "ActiveViewId": 1}
        if mode == "bad-row":
            payload.update(Views=[{"Id": 3}], Total=1)
        if mode == "bad-count":
            payload["Total"] = 1
        return revit.ok(rid, {"success": mode != "compile", "rolled_back": mode != "rollback",
                              "result": "bad" if mode == "bad-result" else json.dumps(payload),
                              "error": "Compilation failed: CS1002" if mode == "compile" else None})

    revit.handler = failure
    h = harness()
    model.script("planner", tool_turn(query()), text_turn("Cannot read the views."))
    events = runner.run(h.collect(h.message, h.session(), "List views"))
    result = last_tool_result(model.requests[1])
    assert result["error"] and expected in str(result)
    assert data(events, "tool")[-1]["status"] == "error" and not data(events, "spec")
    assert len(native_reads(revit)) == (0 if mode == "unsupported" else 1)


@pytest.mark.parametrize("label", ["Available views:", "Matching views:"])
def test_native_candidate_error_escaped_and_bounded(label, harness, runner, model, revit):
    """Mutations: truncate before the native suggestions, expose controls, or pass an unbounded tool error."""
    original = revit.handler
    def reject(request):
        if request["method"] == "activate_view_in_revit":
            error = "X" * 5000 + label + " Plan\nEast\x1b " + "Y" * 5000
            return revit.error(request["id"], -32000, error)
        return original(request)
    revit.handler = reject
    h = harness()
    session = h.session()
    model.script("planner", tool_turn(("open_view", {"name": "Renamed"})), text_turn("Use Plan East."))
    runner.run(h.collect(h.message, session, "Open Renamed"))
    events = runner.run(h.collect(h.confirm, session))
    receipt = data(events, "execution")[0]
    shown = label + r" Plan\nEast\u001b"
    assert not receipt["success"] and shown in receipt["error"] and len(receipt["error"]) < 2000
    assert shown in data(events, "token")[0] and "\x1b" not in receipt["error"]
    runner.run(h.collect(h.message, session, "Which views matched?"))
    block = json.loads(model.requests[-1]["messages"][-1]["content"].split("\n\n", 1)[1])
    assert shown in block["last_execution"]


def test_request_limit_with_tool_errors(harness, runner, model, revit):
    """Mutations: raise the default budget, echo raw error JSON or execute a view read with unrecognized filters."""
    model.script("planner", *(tool_turn(query(code="unused")) for _ in range(4)))
    h = harness()
    events = runner.run(h.collect(h.message, h.session(), "Look up a floor plan"))
    assert len(model.requests) == 4 and not native_reads(revit)
    notice, = data(events, "token")
    assert "limit of 4 model requests" in notice and "views accepts optional string filters" in notice
    assert '{"error":' not in notice


@pytest.mark.parametrize("args", [[], {"type": 7}, {"name_contains": None}])
def test_invalid_filters_are_repairable(args, harness, runner, model, revit):
    """Mutation: send malformed filters to Revit or crash before the planner can correct them."""
    h = harness()
    model.script("planner", tool_turn(("query", {"kind": "views", "args": args})), tool_turn(query()),
                 text_turn("Found the views."))
    events = runner.run(h.collect(h.message, h.session(), "List views"))
    assert last_tool_result(model.requests[1])["error"] == "invalid_args"
    assert [e["status"] for e in data(events, "tool")] == ["running", "error", "running", "ok"]
    assert len(native_reads(revit)) == 1


def test_release_documents_view_read():
    """Mutations: omit the query contract, dry-run ledger side effect, or the release's Added/Fixed notes."""
    root = Path(__file__).resolve().parents[1]
    readme = " ".join((root / "README.md").read_text("utf-8").split())
    for term in ("`levels`", "`family_types`", "`counts`", "`elements`", '`query("views",',
                 "`name_contains`", "rolled-back dry run", "`dry_run` ledger"):
        assert term in readme
    notes = (root / "CHANGELOG.md").read_text("utf-8").split("## [0.1.3]", 1)[1].split("\n## ", 1)[0]
    added, fixed = notes.split("### Added", 1)[1].split("### Fixed")
    assert "list_views" in added and "view switch" in fixed
