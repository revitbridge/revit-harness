"""View discovery through the real bridge package, a scripted planner and the TCP fake."""
import json
from pathlib import Path

import pytest
from pydantic import ValidationError
from revit_bridge import dry_run

from revit_harness import embed, views
from revit_harness.cards import csharp_lines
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


def assert_unchecked_card(events, name):
    card, = data(events, "spec")
    assert card["spec"]["action"] == {"kind": "open_view", "name": name}
    tool = data(events, "tool")[-1]
    assert (tool["name"], tool["status"]) == ("open_view", "ok")
    result = json.loads(tool["preview"])
    assert result["accepted"] is True
    assert result["note"] == "The name could not be checked against the view list."


def test_snippet_passes_package_review():
    """Mutation: use sandbox-refused code in the constant sent to Revit."""
    assert dry_run.prepare(LIST_VIEWS_CODE) == (None, [])


def test_snippet_openable_views_and_portable_ids():
    """Mutations: include templates/browser views, drop per-view isolation, use year-specific IDs,
    restore the local function or 300-row cap, or dereference a missing active view."""
    code = " ".join(LIST_VIEWS_CODE.split())
    for term in ("OfClass(typeof(View))", "try { var type = view.ViewType;",
                 "if (view.IsTemplate || type == ViewType.Internal || type == ViewType.ProjectBrowser || "
                 "type == ViewType.SystemBrowser || type == ViewType.Undefined) return null;",
                 "Id = idOf(view.Id), Name = view.Name, Type = type.ToString(), Level = view.GenLevel?.Name",
                 "catch (Exception) { return null; }", ".Where(view => view != null)",
                 "Func<ElementId, long> idOf = id => long.Parse(id.ToString(), System.Globalization.CultureInfo.InvariantCulture)",
                 "Total = views.Count, Truncated = views.Count > 10000", "var activeId = document.ActiveView?.Id;",
                 "ActiveViewId = activeId == null ? (long?)null : idOf(activeId)",
                 "DocumentId = document.GetHashCode().ToString()"):
        assert term in code
    assert code.index(".OrderBy(view => view.Type") < code.index(".ThenBy(view => view.Name") < code.index(".Take(10000)")


def test_embed_list_views_and_ledger(local, runner, revit):
    """Mutations: expose only the port method, return the bridge envelope, or lose ledger identity/code head."""
    result = runner.run(embed.list_views(runner.run(local.client()), ledger=local.ledger, host="host-a", scope="scope-b"))
    assert result["Total"] == len(result["Views"]) == 5 and result["ActiveViewId"] == 1
    assert result["DocumentId"] == "doc-1"
    assert native_reads(revit) == [{"code": LIST_VIEWS_CODE, "parameters": []}]
    row, = local.ledger.recent()
    assert (row["action"], row["host"], row["scope"]) == ("dry_run", "host-a", "scope-b")
    assert csharp_lines(row["code_head"])[0] == "// revit-harness: list views (read only)"


def test_local_delegates_list_views(local, runner, monkeypatch):
    """Mutation: keep a private copy of the dry run in LocalRevit or drop a host argument."""
    client = runner.run(local.client())
    result = {"Views": []}

    async def host_read(actual_client, *, ledger, host, scope):
        assert (actual_client, ledger, host, scope) == (client, local.ledger, local.host, local.scope)
        return result

    assert embed.list_views is views.list_views
    monkeypatch.setattr(views, "list_views", host_read)
    assert runner.run(local.list_views()) is result


def test_embed_unreachable_view_read(local, runner, monkeypatch):
    """Mutation: map the bridge's unreachable reply to a generic view read failure."""
    client = runner.run(local.client())

    async def disconnected():
        raise ConnectionRefusedError("connection lost")

    monkeypatch.setattr(client, "ensure_connected", disconnected)
    with pytest.raises(embed.ApiError) as exc:
        runner.run(embed.list_views(client, ledger=local.ledger, host="host-a", scope="scope-b"))
    assert (exc.value.status, exc.value.payload["error"]) == (503, "revit_unreachable")


@pytest.mark.parametrize("active", [{}, {"ActiveViewId": None}])
def test_query_without_active_view(active, harness, runner, model, monkeypatch):
    """Mutation: require ActiveViewId or refuse a null ID."""
    h = harness()

    async def no_active():
        return {"Views": [], "Total": 0, "Truncated": False, **active}

    monkeypatch.setattr(h.ports.revit, "list_views", no_active)
    model.script("planner", tool_turn(query()), text_turn("No openable views."))
    runner.run(h.collect(h.message, h.session(), "List views"))
    assert last_tool_result(model.requests[1])["active_view_id"] is None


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


@pytest.mark.parametrize("changed", [False, True], ids=["still-unique", "now-shared"])
def test_answer_rechecks_the_chosen_view(changed, harness, runner, model, revit):
    """Mutations: lose query-first/ask guidance, bypass grounding, or validate a form answer against the stale list."""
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
    if changed:
        revit.handler = model_handler(views=("Level 1", "Level 2", "LEVEL 2"))
        model.script("planner", text_turn("Level 2 is now shared."))
    answer = runner.run(h.collect(h.message, session, "Level 2", answers=answers))
    if changed:
        assert not data(answer, "spec") and last_tool_result(model.requests[-1])["error"] == "invalid_choice"
        message = last_tool_result(model.requests[-1])["message"]
        assert "Level 2 (FloorPlan, id 2)" in message and "LEVEL 2 (FloorPlan, id 3)" in message
    else:
        card, = data(answer, "spec")
        assert card["spec"]["action"] == {"kind": "open_view", "name": "Level 2"}
    assert len(native_reads(revit)) == 2 and not data(answer, "execution")
    assert [r["action"] for r in h.ports.revit.ledger.recent()] == ["dry_run", "dry_run"]


def test_filter_after_320_sheets_and_explain_shared_name(harness, runner, model, revit, monkeypatch):
    """Mutations: cap the read at 300, filter after projection, count only filtered rows,
    omit cross-type candidates, or offer shared names as view choices in either model instruction."""
    rows = [{"Id": i, "Type": "DrawingSheet", "Name": f"Sheet {i}", "Level": None} for i in range(1, 321)]
    rows.extend([
        {"Id": 321, "Type": "FloorPlan", "Name": "Level 1", "Level": "L1"},
        {"Id": 322, "Type": "FloorPlan", "Name": "Level 2", "Level": "L2"},
        {"Id": 323, "Type": "CeilingPlan", "Name": "Level 1", "Level": "L1"},
    ])
    revit.handler = model_handler(view_rows=rows)
    h = harness()
    open_native = h.ports.revit.open_view

    async def legacy_open(name):
        return await open_native(name)

    monkeypatch.setattr(h.ports.revit, "open_view", legacy_open)
    model.script("planner", tool_turn(query(type="FloorPlan")), text_turn("Level 2 is available."))
    runner.run(h.collect(h.message, h.session(), "Which floor plans can I open?"))
    result = last_tool_result(model.requests[1])
    assert result["total"] == 323 and result["matched"] == 2 and not result["truncated"]
    assert [v["name"] for v in result["items"]] == ["Level 1", "Level 2"]
    assert result["shared_names"] == ["Level 1"]
    assert result["shared_views"] == {"Level 1": [
        {"type": "CeilingPlan", "level": "L1", "id": 323}, {"type": "FloorPlan", "level": "L1", "id": 321}]}
    request = model.requests[0]
    description = next(t["function"]["description"] for t in request["tools"] if t["function"]["name"] == "query")
    for instruction in (description, request["messages"][0]["content"]):
        for phrase in ("shared_names", "open_view cannot open it", "Never offer it as a view choice",
                       "shared_views", "type and id", "switch in Revit or rename one"):
            assert phrase in instruction
    assert "If truncated, narrow" in description


def test_ask_can_offer_a_level_with_a_shared_view_name(harness, runner, model, revit):
    """Mutation: reject shared view names globally inside ask, including level choices."""
    h = harness()
    original = model_handler(views=("Level 1", "Level 1", "Level 2"))

    def with_level(request):
        response = original(request)
        if "CategoryNames" in request.get("params", {}).get("code", ""):
            snapshot = json.loads(response["result"]["result"])
            snapshot["Levels"][0]["Name"] = "Level 1"
            return revit.code_result(request["id"], snapshot)
        return response

    revit.handler = with_level
    options = [{"value": n, "label": n} for n in ("Level 1", "L2")]
    ask = "ask", {"questions": [{"id": "level_name", "text": "Which level?", "options": options}]}
    model.script("planner", tool_turn(query()), tool_turn(ask))
    events = runner.run(h.collect(h.message, h.session(), "Which level should host the wall?"))
    assert last_tool_result(model.requests[1])["shared_names"] == ["Level 1"]
    assert data(events, "questions")[0]["questions"][0]["options"] == options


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
@pytest.mark.parametrize("query_first", [True, False])
def test_known_name_error_recovers_in_same_turn(name, label, choices, query_first, harness, runner, model, revit):
    """Mutations: validate only after explicit query, propose an impossible name, omit candidates or re-read on repair."""
    h = harness()
    first = [tool_turn(query(type="FloorPlan"))] if query_first else []
    model.script("planner", *first, tool_turn(("open_view", {"name": name})),
                 tool_turn(("open_view", {"name": "Level 2"})))
    events = runner.run(h.collect(h.message, h.session(), "Look up and open the second level plan"))
    error = last_tool_result(model.requests[-1])
    assert error["error"] == "invalid_choice" and label in error["message"]
    assert all(s in error["message"] for s in choices)
    card, = data(events, "spec")
    assert card["spec"]["action"]["name"] == "Level 2"
    assert len(native_reads(revit)) == 1 and [r["action"] for r in h.ports.revit.ledger.recent()] == ["dry_run"]
    assert not any(r["method"] == "activate_view_in_revit" for r in revit.requests)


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
    """Mutations: trim before counting matches, mark filtered results cut at 300, or split a JSON row."""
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
    assert full["matched"] == size and not full["source_truncated"]
    assert subset["matched"] == 1 and not subset["truncated"] and [r["name"] for r in subset["items"]] == [names[0]]
    assert data(events, "spec")[0]["spec"]["action"]["name"] == names[-1]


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


def test_oversized_shared_group_has_linear_row_cost(monkeypatch):
    """Mutation: remove the oversized-group skip and serialize all candidates for each match."""
    size = 10000
    rows = [{"Id": i, "Name": "A", "Type": "FloorPlan", "Level": None} for i in range(size)]
    source = views.ViewList.model_validate({"Views": rows, "Total": size, "Truncated": False})
    dump_row = views.ViewRow.model_dump
    processed = 0

    def count_row(row, **kwargs):
        nonlocal processed
        processed += 1
        assert processed <= 2 * size, "Oversized candidate group was serialized repeatedly"
        return dump_row(row, **kwargs)

    monkeypatch.setattr(views.ViewRow, "model_dump", count_row)
    result = source.query("", "", "read", limit=READ_CHARS)
    assert result["matched"] == size and result["truncated"] and result["items"] == []


def test_host_view_reply_cannot_exceed_the_native_cap():
    """Mutation: remove the 10000-row bound on embedding-port replies."""
    row = {"Id": 1, "Name": "A", "Type": "FloorPlan", "Level": None}
    with pytest.raises(ValidationError) as exc:
        views.ViewList.model_validate({"Views": [row] * 10001, "Total": 10001, "Truncated": False})
    assert exc.value.errors(include_input=False)[0]["type"] == "too_long"


def test_failed_read_is_cached_across_six_queries_and_open(harness, runner, model, revit):
    """Mutations: retry the failed read, block the card on the cached error, or carry it to the next turn."""
    h = harness()
    session = h.session()
    original = revit.handler

    def fail_read(request):
        if request["method"] == "dry_run_code_in_revit":
            return revit.error(request["id"], -32000, "View read failed")
        return original(request)

    revit.handler = fail_read
    model.script("planner", tool_turn(query(), query(type="FloorPlan")), tool_turn(query()),
                 tool_turn(query(), query(name_contains="2")), tool_turn(query(), ("open_view", {"name": "Level 2"})))
    events = runner.run(h.collect(h.message, session, "List the views"))
    failures = [e for e in data(events, "tool") if e["status"] == "error"]
    assert len(model.requests) == 4 and [e["name"] for e in failures] == ["query"] * 6
    assert len({e["error"] for e in failures}) == 1 and "View read failed" in failures[0]["error"]
    assert_unchecked_card(events, "Level 2")
    assert len(native_reads(revit)) == 1
    assert [r["action"] for r in h.ports.revit.ledger.recent()] == ["dry_run"]
    revit.handler = original
    model.script("planner", tool_turn(("open_view", {"name": "Level 2"})))
    events = runner.run(h.collect(h.message, session, "Open Level 2"))
    assert data(events, "spec") and json.loads(data(events, "tool")[-1]["preview"]) == {"accepted": True}
    assert len(native_reads(revit)) == 2


@pytest.mark.parametrize("diagnostic,rollback", [
    ("Document is read-only.", True),
    ("Revit is in edit mode.", True),
    ("TransactionGroup.Start failed during an active transaction.", False),
])
def test_transaction_error_has_designer_fallback(diagnostic, rollback, harness, runner, model, revit):
    """Mutations: hide a read-only/edit-mode failure, ignore the wrapped diagnostic, or omit the exact-name fallback."""
    h = harness()
    original = revit.handler

    def locked(request):
        if request["method"] == "dry_run_code_in_revit":
            return revit.ok(request["id"], {"success": False, "rolled_back": rollback, "error": diagnostic})
        return original(request)

    revit.handler = locked
    model.script("planner", tool_turn(query()), text_turn("Which exact view name?"))
    runner.run(h.collect(h.message, h.session(), "List the views"))
    result = last_tool_result(model.requests[1])
    assert result["error"] == "views_read_failed"
    assert "read-only or in an edit mode" in result["message"]
    assert "Ask the designer for the exact view name" in result["message"]
    if not rollback:
        assert "dry_run_not_rolled_back" in result["message"]


@pytest.mark.parametrize("mode,code,detail", [
    ("unsupported", "no_dry_run", "dry run support"), ("read-only", "views_read_failed", "read-only"),
    ("compile", "views_read_failed", "CS1002"), ("busy", "views_read_failed", "Add-in busy"),
    ("unreachable", "revit_unreachable", "connection lost"),
    ("rollback", "views_read_failed", "dry_run_not_rolled_back"), ("bad-result", "bad_reply", "invalid result"),
    ("bad-row", "bad_reply", "invalid shape"), ("bad-count", "bad_reply", "invalid shape"),
])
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


@pytest.mark.parametrize("label", ["Available views:", "Matching views:"])
def test_native_candidate_error_escaped_and_bounded(label, harness, runner, model, revit):
    """Mutations: truncate before the native suggestions, expose controls, or pass an unbounded tool error."""
    original = model_handler(views=("Level 1", "Renamed"))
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
    """Mutations: omit the embed contract, limits, candidate guidance, turn cache, null ID or failure fallback."""
    root = Path(__file__).resolve().parents[1]
    readme = " ".join((root / "README.md").read_text("utf-8").split())
    for term in ("`levels`", "`family_types`", "`counts`", "`elements`", '`query("views",',
                 "`name_contains`", "rolled-back dry run", "`dry_run` ledger"):
        assert term in readme
    notes = (root / "CHANGELOG.md").read_text("utf-8").split("## [0.1.3]", 1)[1].split("\n## ", 1)[0]
    added, fixed = notes.split("### Added", 1)[1].split("### Fixed")
    assert "list_views" in added and "view switch" in fixed
    for doc in (readme, " ".join(notes.split())):
        for term in ("embed.list_views", "10,000", "4,000", "`matched`", "`source_truncated`", "`truncated`",
                     "`shared_names`", "`shared_views`", "switch in Revit or rename one", "form answer",
                     "first read or its error", "read-only", "edit mode", "exact view name",
                     "active_view_id", "null", "// revit-harness: list views (read only)",
                     "validates against this turn's read when the read succeeds"):
            assert term in doc
