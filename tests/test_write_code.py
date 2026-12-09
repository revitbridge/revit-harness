"""Code the model writes when no tool fits: the planner's write_code and the MCP tool harness_code."""
import json

import pytest
from mcp import types
from revit_bridge.evidence.ledger import Ledger

from revit_harness import cards, mcp_server, written_code
from revit_harness.cards import CodeSpec, code_deletes
from revit_harness.errors import ApiError
from revit_harness.profiles import Budget, HarnessProfile, parse_harness
from revit_harness.trace import Redactor
from tests.fake_model import FAKE_KEY, text_turn, tool_turn
from tests.fake_revit import FakeRevit, with_check_code
from tests.test_engine import data, harness
from tests.test_mcp_server import anyio_backend, connect, server

MARK = "LabelMarker"
CODE = ("// " + MARK + "\n"
        "var n = new FilteredElementCollector(document).OfClass(typeof(Level)).GetElementCount();\n"
        'return new { prefix = "{prefix}", count = n * {factor} };')
ARGS = {"task": "Count the levels and label the count", "code": CODE, "name": "label_level_count",
        "description": "Counts levels. Inputs: prefix, factor. Returns prefix and count.",
        "parameters": [{"name": "prefix", "type": "string", "description": "label", "default": "L"},
                       {"name": "factor", "type": "int", "description": "multiplier", "default": 2}],
        "considered": ["count_by_level: counts one category per level and cannot label"]}
DELETING = {**ARGS, "name": "drop_marked", "task": "Drop the marked levels",
            "description": "Drops marked levels. No inputs. Returns the count.", "parameters": [], "considered": [],
            "code": "// " + MARK + "\nvar gone = document.Delete(new ElementId(7L));\nreturn gone.Count;"}


@pytest.fixture(autouse=True)
def compiling(revit):
    revit.handler = with_check_code(revit.handler)


async def call(client, tool, /, **arguments):
    """Like the helper in test_mcp_server, with the tool positional so that ``name`` is an argument."""
    response = await client.call_tool("harness_" + tool, arguments)
    assert FAKE_KEY not in response.model_dump_json()
    result = response.structured_content
    assert isinstance(result, dict) and json.loads(response.content[0].text) == result
    assert response.is_error == (result.get("state") == "error")
    return result


def ran(revit, marker=MARK):
    return [r for r in revit.requests if r.get("method") == "send_code_to_revit" and marker in r["params"]["code"]]


def checked(revit):
    return [r for r in revit.requests if r.get("method") == "check_code_in_revit"]


def tool_result(model):
    return json.loads(model.requests[-1]["messages"][-1]["content"])


def tool_names(request):
    return [tool["function"]["name"] for tool in request["tools"]]


def propose(h, runner, model, args=ARGS, text="Count the levels and label them."):
    session = h.session()
    model.turns.clear()  # a card ends the turn, so the closing reply of an earlier proposal may be unused
    model.script("planner", tool_turn(("write_code", args)), text_turn("Told the designer."))
    return session, runner.run(h.collect(h.message, session, text))


# -- the planner route ------------------------------------------------------------------------------

def test_written_code_runs_after_approval_is_saved_and_a_later_run_uses_the_tool(harness, runner, model, revit, local):
    """Mutations: execute before approval, skip the save, save the rendered code instead of the
    template, or leave saved tools out of what the planner is shown."""
    h = harness()
    session, events = propose(h, runner, model)
    assert "write_code" in tool_names(model.requests[0])
    assert "Only when no listed tool can do the request, use write_code" in model.requests[0]["messages"][0]["content"]
    card, = data(events, "spec")
    assert card["spec"]["action"] == {"kind": "execute_code", "tool": None, "code_parameters": [],
                                      "code": CODE.replace("{prefix}", "L").replace("{factor}", "2")}
    assert card["run"] == "confirm" and card["run_reason"] == "lean_needs_person"
    lines = card["card"].splitlines()
    assert lines[:4] == ["Task: Count the levels and label the count", "Written by the model",
                         "Save as tool: label_level_count",
                         "Description: Counts levels. Inputs: prefix, factor. Returns prefix and count."]
    assert '  return new { prefix = "L", count = n * 2 };' in lines
    assert not ran(revit) and not Ledger().recent() and local.store.load("label_level_count") is None
    out = runner.run(h.collect(h.confirm, session))
    receipt, = data(out, "execution")
    assert receipt["success"] and receipt["saved_tool"] == {
        "name": "label_level_count", "description": ARGS["description"], "saved": True, "review": "pending"}
    assert "saved as tool label_level_count, pending your review" in "".join(data(out, "token"))
    row, = Ledger().recent()
    assert row["action"] == "execute_code" and len(ran(revit)) == 1
    saved = local.store.load("label_level_count")
    assert saved.code_template == CODE and [p["name"] for p in saved.parameters] == ["prefix", "factor"]
    # A later session sees the tool with its description and runs it with other values.
    later = h.session()
    model.turns.clear()
    model.script("planner", tool_turn(("run", {"tool": "label_level_count", "params": {"prefix": "Z", "factor": 3},
                                               "task": "Label with Z"})))
    events = runner.run(h.collect(h.message, later, "Label the level count with Z, factor 3."))
    shown = model.requests[-1]["messages"][-1]["content"]
    assert "User-installed tools" in shown and "label_level_count(prefix:string" in shown and "Counts levels." in shown
    card, = data(events, "spec")
    assert card["spec"]["action"]["tool"] == "label_level_count"
    assert data(runner.run(h.collect(h.confirm, later)), "execution")[0]["success"]
    assert 'prefix = "Z", count = n * 3' in ran(revit)[-1]["params"]["code"]


def test_the_harness_refuses_a_duplicate_tool(harness, runner, model, revit, local):
    """Mutations: accept a name that exists when it is listed in considered, skip the search for
    similar tools, leave the candidates' descriptions out, or still refuse once they are listed."""
    h = harness()
    _, events = propose(h, runner, model, {**ARGS, "name": "create_wall", "considered": ["create_wall: not mine"]})
    assert tool_result(model)["error"] == "name_taken" and not data(events, "spec")
    _, events = propose(h, runner, model, {**ARGS, "considered": []})
    refusal = tool_result(model)
    assert refusal["error"] == "similar_tools" and "considered" in refusal["message"] and "run" in refusal["message"]
    assert [c["name"] for c in refusal["candidates"]] == ["count_by_level"]
    assert "Count the elements of one category" in refusal["candidates"][0]["description"]
    assert not data(events, "spec") and not checked(revit) and not ran(revit)
    _, events = propose(h, runner, model)
    assert len(data(events, "spec")) == 1 and len(checked(revit)) == 1


def test_similar_tools_come_from_the_bridge_match_and_the_word_overlap(local):
    """Mutations: drop the bridge's match_tool, drop the overlap that covers its ambiguous cases,
    or flag an unrelated task."""
    def names(task, name="thing_maker", description="Makes a thing."):
        request = {"task": task, "name": name, "description": description}
        return [tool.name for tool in written_code.similar_tools(local.store, local.store.list_tools(), request)]

    assert local.store.match_tool("Create a wall between two points") is None  # ambiguous for the bridge
    assert "create_wall" in names("Create a wall between two points")
    assert "delete_elements_by_category" in names("Delete all walls on level 1")
    assert names("Rename every sheet with a prefix") == []
    assert "create_pipes_by_points" in names("Lay out sprinkler heads", name="create_pipes")


@pytest.mark.parametrize("change,error,sent", [
    ({"code": "System.IO.File.Delete(\"x\"); return 1;"}, "blocked_code", 0),
    ({"code": "return undefined_name;"}, "compile_failed", 1),
    ({"code": "return \"{missing}\";"}, "invalid_tool", 0),
    ({"parameters": [{"name": "prefix", "type": "string", "description": "no default"}]}, "invalid_tool", 0),
    ({"name": "Bad-Name"}, "invalid_args", 0),
    ({"considered": ["count_by_level"]}, "invalid_args", 0),
    ({"description": "x" * 501}, "invalid_args", 0),
])
def test_refused_code_goes_back_to_the_model_and_never_reaches_revit(change, error, sent, harness, runner, model, revit):
    """Mutations: skip the sandbox review or the compile check, compile before the review, or
    propose a card for code that failed a check."""
    h = harness()
    session, events = propose(h, runner, model, {**ARGS, **change})
    refusal = tool_result(model)
    assert refusal["error"] == error and not data(events, "spec") and h.pending(session) is None
    assert len(checked(revit)) == sent and not ran(revit) and not Ledger().recent()
    assert not [r for r in revit.requests if "undefined_name" in str(r) and r["method"] != "check_code_in_revit"]
    if error == "blocked_code":
        assert "System.IO" in refusal["message"]
    if error == "compile_failed":
        assert refusal["diagnostics"] == ["line 1, column 8: CS0103 The name 'undefined_name' does not exist "
                                          "in the current context"]
        assert len(json.dumps(refusal)) < 4000


def test_an_addin_that_cannot_compile_gets_no_write_code(harness, runner, model, revit, local):
    """Mutations: offer write_code without the capability, or skip the check when the add-in
    cannot run it and propose the card anyway."""
    fallback = FakeRevit.default_handler
    inner = revit.handler

    def no_check(request):
        if request.get("method") == "check_code_in_revit":
            return FakeRevit.error(request["id"], -32601, "Method not found")
        return inner(request)

    revit.handler = no_check  # the capability reply promises a check the add-in then lacks
    h = harness()
    session, events = propose(h, runner, model)
    assert tool_result(model)["error"] == "not_compiled" and not data(events, "spec") and not ran(revit)
    runner.run(local._client.disconnect())  # a new connection asks for the capabilities again

    def old_addin(request):
        if request.get("method") == "get_bridge_capabilities":
            return fallback(request)
        return inner(request)

    revit.handler = old_addin
    session, events = propose(h, runner, model)
    assert "write_code" not in tool_names(model.requests[-2])
    assert "unknown function write_code" in tool_result(model)["message"] and not data(events, "spec")


def test_a_profile_can_turn_writing_code_off(harness, runner, model, revit, local, tmp_path):
    """Mutations: ignore the profile flag in the planner or in the client route, or default it to off."""
    registry = parse_harness({"profiles": {"plain": {"base": "lean", "write_code": False},
                                           "full": {"base": "lean"}}}, tmp_path / "harness.yml")
    assert registry.profile("plain").write_code is False and registry.profile("full").write_code is True
    assert registry.profile("lean").write_code is True
    with pytest.raises(Exception, match="profiles.x.write_code: must be true or false"):
        parse_harness({"profiles": {"x": {"base": "lean", "write_code": "no"}}}, tmp_path / "harness.yml")
    h = harness()
    off = HarnessProfile("plain", "lean", budget=Budget(), write_code=False)
    session = h.session()
    model.script("planner", tool_turn(("write_code", ARGS)), text_turn("No."))
    events = runner.run(h.collect(h.message, session, "Label the levels.", profile=off))
    assert "write_code" not in tool_names(model.requests[0]) and not data(events, "spec")
    assert "write_code" not in model.requests[0]["messages"][0]["content"]
    with pytest.raises(ApiError) as refused:
        runner.run(h.collect(h.prepare_code, h.session(), ARGS, profile=off))
    assert refused.value.payload["error"] == "write_code_off" and not checked(revit)


def test_a_declined_or_failed_run_saves_nothing(harness, runner, model, revit, local):
    """Mutations: save on decline, save a tool whose first run failed, or list it for review."""
    h = harness()
    session, _ = propose(h, runner, model)
    runner.run(h.decline(session))
    assert h.pending(session) is None and not ran(revit)
    inner = revit.handler

    def failing(request):
        if request.get("method") == "send_code_to_revit" and MARK in request["params"]["code"]:
            return FakeRevit.code_result(request["id"], None, success=False, error="Revit refused")
        return inner(request)

    revit.handler = failing
    session, _ = propose(h, runner, model)
    out = runner.run(h.collect(h.confirm, session))
    receipt, = data(out, "execution")
    assert receipt["success"] is False and "saved_tool" not in receipt and len(ran(revit)) == 1
    assert "saved as tool" not in "".join(data(out, "token"))
    assert local.store.load("label_level_count") is None and local.new_tools.pending() == []


def test_a_failed_save_is_reported_and_the_execution_stands(harness, runner, model, revit, local, monkeypatch):
    """Mutations: raise when the save fails, report the tool as saved, or list it for review."""
    h = harness()
    session, _ = propose(h, runner, model)

    def full_disk(**fields):
        raise OSError(28, "No space left on device", "C:/private/path.yaml")

    monkeypatch.setattr(local.store, "solidify", full_disk)
    out = runner.run(h.collect(h.confirm, session))
    receipt, = data(out, "execution")
    assert receipt["success"] and receipt["saved_tool"]["saved"] is False
    report = "".join(data(out, "token"))
    assert "Not saved as tool label_level_count: OSError: No space left on device" in report
    assert "private" not in report and local.new_tools.pending() == []


def test_a_name_taken_after_the_card_is_not_overwritten(harness, runner, model, revit, local):
    """Mutation: solidify over a tool another session saved under the same name meanwhile."""
    h = harness()
    session, _ = propose(h, runner, model)
    local.store.solidify(name="label_level_count", code="return 1;", description="Someone else's tool.")
    with pytest.raises(ApiError) as changed:
        runner.run(h.collect(h.confirm, session))
    assert changed.value.payload["error"] == "card_changed" and not ran(revit)
    assert local.store.load("label_level_count").code_template == "return 1;"


def test_an_unattended_run_refuses_a_code_card(harness, runner, model, revit):
    """Mutation: let --yes or auto mode execute code the model wrote."""
    h = harness()
    session, _ = propose(h, runner, model)
    with pytest.raises(ApiError) as refused:
        runner.run(h.collect(h.confirm, session, unattended=True))
    assert refused.value.payload["error"] == "lean_needs_person" and not ran(revit)


def test_a_code_card_is_bounded_and_keeps_its_lines_apart():
    """Mutations: show the whole code, drop the line count and digest, or let a control
    character or a line break inside a field make a card line."""
    long_code = "\n".join(f"var v{i} = {i};\t// \x1b[2J" for i in range(200)) + "\nreturn 0;"
    spec = CodeSpec(task="Many\nlines", parameters=[], language="en",
                    action={"kind": "execute_code", "code": long_code, "code_parameters": []},
                    save={"name": "many_lines", "description": "Does\nmuch.", "code_template": long_code})
    text = spec.card(confirmation=False)
    lines = text.splitlines()
    assert lines[0] == "Task: Many lines" and lines[1] == "Written by the model"
    assert lines[3] == "Description: Does\\nmuch." and lines[4] == "Code (201 lines):"
    assert len(lines) == 5 + cards.CODE_CARD_LINES + 1 and "\x1b" not in text and "\t" not in text
    assert lines[-1].startswith("... (201 lines, sha256 ") and len(lines[-1]) == len("... (201 lines, sha256 12345678)")
    wide = spec.model_copy(update={"action": spec.action.model_copy(update={"code": "x" * 9000 + "\nreturn 0;"})})
    assert len(wide.card(confirmation=False)) < cards.CODE_CARD_CHARS + 400
    with pytest.raises(ValueError):
        CodeSpec(task="t", parameters=[], action={"kind": "run_tool", "tool": "create_wall"},
                 save={"name": "n", "description": "d", "code_template": "return 1;"})


@pytest.mark.parametrize("code,deletes", [
    ("document.Delete(id);", True), ("doc.Delete(ids);", True), ("PurgeUnused(document);", True),
    ("group.RemoveMember(x);", True), ("document.\\u0044elete(id);", True), ("document.De\u00adlete(id);", True),
    ("// never deletes", True), ("return new FilteredElementCollector(document).GetElementCount();", False),
    (CODE, False),
])
def test_the_deletes_guard_errs_on_the_side_of_asking(code, deletes):
    """Mutations: look only for .Delete(, or miss a unicode escape or a format character the compiler drops."""
    assert code_deletes(code) is deletes


# -- the client route --------------------------------------------------------------------------------

def accepting(prompts, answer=None):
    async def accept(ctx, params):
        prompts.append(params)
        return types.ElicitResult(action="accept", content=answer or {"yes": True})
    return accept


@pytest.mark.anyio
async def test_harness_code_takes_the_same_pipeline_and_a_person_approves(server, revit):
    """Mutations: skip the guard or a check on the client route, execute without the prompt, leave
    the name, description, code or the model's authorship off the prompt, or show a key."""
    prompts = []
    host = server("ask")
    secret = {**ARGS, "code": CODE + "\n// " + FAKE_KEY}
    async with connect(host, accepting(prompts)) as client:
        assert (await call(client, "code", **{**ARGS, "considered": []}))["code"] == "similar_tools"
        assert (await call(client, "code", **{**ARGS, "name": "create_wall"}))["code"] == "name_taken"
        failed = await call(client, "code", **{**ARGS, "code": "return undefined_name;"})
        assert failed["code"] == "compile_failed" and "CS0103" in str(failed["errors"])
        assert (await call(client, "code", **{**ARGS, "code": "Process.Start(\"x\");"}))["code"] == "blocked_code"
        assert not prompts and not ran(revit)
        done = await call(client, "code", **secret)
        assert done["execution"]["success"] and done["new_tools"] == [
            {"name": "label_level_count", "description": ARGS["description"]}]
        assert "saved as tool label_level_count, pending your review" in done["text"]
        assert "granted" not in done and "agent_reviewed" not in done
        status = await call(client, "status")
        assert status["tools_to_review"] == done["new_tools"]
    prompt, = prompts
    shown = prompt.message.splitlines()
    assert shown[:4] == ["Task: Count the levels and label the count", "Written by the model",
                         "Save as tool: label_level_count", "Description: " + ARGS["description"]]
    assert '  return new { prefix = "L", count = n * 2 };' in shown and "  // [redacted]" in shown
    assert FAKE_KEY not in prompt.message and set(prompt.requested_schema["properties"]) == {"yes", "everything"}
    row, = Ledger().recent()
    assert row["confirmed_by"] == "designer:mcp" and len(ran(revit)) == 1
    # The record of unreviewed tools is on disk: a new server process still lists it.
    async with connect(server("ask")) as client:
        assert (await call(client, "status"))["tools_to_review"] == done["new_tools"]


@pytest.mark.anyio
@pytest.mark.parametrize("mode,reason", [("auto", "lean_needs_person"), ("client", "lean_needs_person"), ("never", "never")])
async def test_harness_code_never_runs_unattended(mode, reason, server, revit):
    """Mutation: treat harness_code like a structured call and execute it in auto or client mode."""
    async with connect(server(mode)) as client:
        result = await call(client, "code", **ARGS)
        assert result["state"] == "card" and result["confirm"] == result["card"]["confirm"]
        assert result["confirm"]["allowed"] is False and result["confirm"]["reason"] == reason
        assert "Written by the model" in result["card"]["card"] and "execution" not in result
        again = await call(client, "confirm", session_id=result["session_id"], card_id=result["card"]["card_id"],
                           review="approve", review_reason="The designer asked for exactly this change.")
        assert again["confirm"]["reason"] == reason
    assert not ran(revit) and not Ledger().recent()


@pytest.mark.anyio
async def test_a_declined_code_card_stays_pending_and_saves_nothing(server, revit):
    """Mutations: save on a declined prompt, or drop the card so it cannot be confirmed later."""
    answers = [{"yes": False}, {"yes": True}]

    async def answer(ctx, params):
        return types.ElicitResult(action="accept", content=answers.pop(0))

    host = server("ask")
    async with connect(host, answer) as client:
        declined = await call(client, "code", **ARGS)
        assert declined["confirm"]["reason"] == "declined" and not ran(revit)
        assert host.h.ports.revit.store.load("label_level_count") is None and "new_tools" not in declined
        done = await call(client, "confirm", session_id=declined["session_id"])
        assert done["execution"]["success"] and done["new_tools"][0]["name"] == "label_level_count"


@pytest.mark.anyio
async def test_the_code_and_review_tools_have_flat_schemas_and_name_wrong_arguments(server):
    """Mutations: nest a field under allOf, echo a value in the error, or accept a bad shape."""
    async with connect(server()) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        code, review = tools["harness_code"], tools["harness_review_tools"]
        for tool in (code, review):
            schema = tool.input_schema
            assert not {"allOf", "anyOf", "oneOf", "unevaluatedProperties", "$defs"} & set(schema)
            assert schema["type"] == "object" and schema["additionalProperties"] is False
            assert tool.annotations.destructive_hint is True and tool.annotations.read_only_hint is False
        assert list(code.input_schema["properties"]) == ["task", "code", "name", "description", "considered",
                                                         "parameters", "session_id", "review", "review_reason"]
        assert code.input_schema["required"] == ["task", "code", "name", "description", "considered"]
        assert list(review.input_schema["properties"]) == ["keep", "discard"]
        wrong = await call(client, "code", task="secret words", snippet="x")
        assert wrong["code"] == "invalid_arguments" and "secret words" not in str(wrong)
        assert "unknown field: snippet" in wrong["text"] and "missing field: code, name" in wrong["text"]
        typed = await call(client, "review_tools", keep="label_level_count")
        assert "wrong type or value in: keep" in typed["text"]
        assert (await call(client, "code", **{**ARGS, "session_id": "nope"}))["code"] == "unknown_session"


# -- grants --------------------------------------------------------------------------------------------

@pytest.mark.anyio
async def test_only_the_grant_for_everything_covers_clean_written_code(server, revit):
    """Mutations: let the per-tool grant cover a code card, ask under the wide grant, or record
    a granted run as a prompted one."""
    prompts = []
    host = server("ask")
    async with connect(host, accepting(prompts)) as client:
        host.grants = {"label_level_count", "write_code", "execute_code"}
        assert (await call(client, "code", **ARGS))["execution"]["success"] and len(prompts) == 1
        assert "always" not in prompts[0].requested_schema["properties"]
        host.grants = {mcp_server.ALL_TOOLS}
        second = {**ARGS, "name": "label_level_count_two"}
        twice = await call(client, "code", **second)  # the tool saved a moment ago already does this
        assert twice["code"] == "similar_tools" and twice["errors"][0]["candidates"][0]["name"] == "label_level_count"
        second["considered"] = [*ARGS["considered"], "label_level_count: kept to compare the two"]
        done = await call(client, "code", **second)
        assert done["execution"]["success"] and len(prompts) == 1 and done["granted"] is True
        assert done["new_tools"][0]["name"] == "label_level_count_two" and host.granted_runs == 1
    assert [row["confirmed_by"] for row in Ledger().recent()] == ["designer:mcp-grant", "designer:mcp"]


@pytest.mark.anyio
async def test_deleting_code_under_the_wide_grant_needs_the_agents_review(server, revit):
    """Mutations: run deleting code unseen under the wide grant, ask the designer instead of the
    agent, accept a review without a reason, or leave the run out of the ledger and the status."""
    prompts = []
    host = server("ask")
    host.grants = {mcp_server.ALL_TOOLS}
    reason = "The designer asked to drop the marked levels in this request."
    async with connect(host, accepting(prompts)) as client:
        held = await call(client, "code", **DELETING)
        assert held["state"] == "card" and held["confirm"]["reason"] == "agent_review_required"
        assert "This code deletes" in held["card"]["card"].splitlines()
        assert "harness_decline" in held["confirm"]["how"] and "review_reason" in held["confirm"]["how"]
        assert held["review"]["why"] == "code that deletes" and held["review"]["tool"] == "write_code"
        assert held["review"]["lines"] == ["2: var gone = document.Delete(new ElementId(7L));"]
        assert not ran(revit) and not prompts and host.granted_runs == 0
        sid, card_id = held["session_id"], held["card"]["card_id"]
        for bad in ({}, {"review": "approve"}, {"review": "approve", "review_reason": "too short"},
                    {"review": "approve", "review_reason": "x" * 501}, {"review_reason": reason}):
            again = await call(client, "confirm", session_id=sid, card_id=card_id, **bad)
            assert again["confirm"]["reason"] == "agent_review_required" and "review" in again
        missing = await call(client, "confirm", session_id=sid, review="approve", review_reason=reason)
        assert missing["confirm"]["reason"] == "agent_review_required"
        stale = await call(client, "confirm", session_id=sid, card_id="other", review="approve", review_reason=reason)
        assert stale["confirm"]["reason"] == "card_changed" and not ran(revit) and not Ledger().recent()
        done = await call(client, "confirm", session_id=sid, card_id=card_id, review="approve", review_reason=reason)
        assert done["execution"]["success"] and done["agent_reviewed"] is True and "granted" not in done
        assert done["new_tools"][0]["name"] == "drop_marked" and not prompts and host.granted_runs == 1
        listed, = (await call(client, "status"))["agent_reviewed"]
        assert listed["reason"] == reason and listed["session_id"] == sid and listed["success"] is True
        assert listed["why"] == "code that deletes" and listed["time"] and host.grants == {mcp_server.ALL_TOOLS}
        # The same in one call: harness_code carries the review itself.
        direct = await call(client, "code", **{**DELETING, "name": "drop_marked_two",
                                               "considered": ["drop_marked: kept to compare the two"]},
                            review="approve", review_reason=reason)
        assert direct["execution"]["success"] and direct["agent_reviewed"] is True and not prompts
    assert [row["confirmed_by"] for row in Ledger().recent()] == ["agent:mcp-review"] * 2


@pytest.mark.anyio
async def test_without_the_wide_grant_a_review_changes_nothing(server, revit):
    """Mutations: let review skip the designer's prompt, let it create a grant, or hide the card
    behind an error when review arrives without a grant."""
    prompts = []
    host = server("ask")
    reason = "The designer asked to drop the marked levels in this request."
    async with connect(host, accepting(prompts, {"yes": False, "everything": True})) as client:
        held = await call(client, "code", **DELETING, review="approve", review_reason=reason)
        assert held["confirm"]["reason"] == "declined" and held["state"] == "card" and len(prompts) == 1
        assert "This code deletes" in prompts[0].message.splitlines()
        assert set(prompts[0].requested_schema["properties"]) == {"yes"}  # no grant is offered on a deletion
        again = await call(client, "confirm", session_id=held["session_id"], card_id=held["card"]["card_id"],
                           review="approve", review_reason=reason)
        assert again["confirm"]["reason"] == "declined" and len(prompts) == 2
        assert not ran(revit) and not host.grants and not host.agent_reviewed and not Ledger().recent()
    host.grants = {"drop_marked"}  # the per-tool grant never covers code either
    async with connect(host, accepting(prompts, {"yes": True, "everything": True})) as client:
        done = await call(client, "confirm", session_id=held["session_id"], review="approve", review_reason=reason)
        assert done["execution"]["success"] and len(prompts) == 3 and "agent_reviewed" not in done
    assert host.grants == {"drop_marked"}  # "everything" was not offered, so taking it grants nothing
    row, = Ledger().recent()
    assert row["confirmed_by"] == "designer:mcp"


@pytest.mark.anyio
async def test_the_run_limit_brings_the_designers_prompt_back_for_a_deletion(server, revit):
    """Mutation: keep sending deletions to the agent's review after the grant's runs are used up."""
    prompts = []
    host = server("ask")
    host.grants, host.granted_runs = {mcp_server.ALL_TOOLS}, mcp_server.MAX_GRANTED_RUNS
    async with connect(host, accepting(prompts)) as client:
        done = await call(client, "code", **DELETING, review="approve",
                          review_reason="The designer asked to drop the marked levels.")
        assert done["execution"]["success"] and len(prompts) == 1 and "agent_reviewed" not in done
    row, = Ledger().recent()
    assert row["confirmed_by"] == "designer:mcp" and not host.agent_reviewed
