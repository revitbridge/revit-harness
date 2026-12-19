"""Code the model writes when no tool fits: the planner's write_code and the MCP tool harness_code."""
import hashlib
import json
import time

import pytest
from mcp import types
from revit_bridge.capabilities import escape_param_value
from revit_bridge.evidence.ledger import Ledger

from revit_harness import cards, mcp_server, written_code
from revit_harness.cards import CodeSpec, code_deletes
from revit_harness.errors import ApiError
from revit_harness.profiles import Budget, HarnessProfile, parse_harness
from revit_harness.read_client import callback
from revit_harness.trace import Redactor
from tests.fake_model import FAKE_KEY, text_turn, tool_turn
from tests.fake_revit import LEVELS_RESULT, FakeRevit, with_check_code
from tests.test_engine import data, harness
from tests.test_mcp_server import start_ask, YES, _confirm, approval_options, anyio_backend, ask_each_then, connect, server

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
            "description": "Drops marked levels. Takes an ID. Returns the count.", "parameters": [{"name": "id", "type": "int", "default": 7}], "considered": [],
            "code": "// " + MARK + "\nvar gone = document.Delete(new ElementId({id}));\nreturn gone.Count;"}
LEVELS_UNCHANGED = [{"category": "OST_Levels", "unchanged": True}]
LEVEL_DELETED = [{"category": "OST_Levels", "deleted": 1}]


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


async def publication(client, result):
    """Inspect the finished save separately from the immutable execution receipt."""
    saving = result["execution"]["saved_tool"]
    assert saving["state"] == "saving" and saving["saved"] is False
    return await client.test_host.saves.result(saving["name"])


async def reviewed_code(client, **args):
    held = await call(client, "code", **args)
    assert held["code"] == "agent_review_required" and held["monitor"] == "unavailable"
    return await call(client, "confirm", session_id=held["session_id"], card_id=held["card"]["card_id"],
                      review="approve", review_reason="The submitted code counts and labels levels as requested.")


def ran(revit, marker=MARK):
    return [r for r in revit.requests if r.get("method") == "send_code_to_revit" and marker in r["params"]["code"]]


@pytest.fixture
def level_counts(revit, compiling):
    """Of these code samples, only drop_marked removes a level from the two-level model."""
    original = revit.handler

    def handler(request):
        code = request.get("params", {}).get("code", "")
        if (request["method"] == "send_code_to_revit" and
                'Enum.Parse(typeof(BuiltInCategory), "OST_Levels")' in code and "GetElementCount" in code):
            return revit.code_result(request["id"], len(LEVELS_RESULT) - len(ran(revit, DELETING["code"].replace("{id}", "7"))))
        return original(request)

    revit.handler = handler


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


@pytest.mark.anyio
@pytest.mark.parametrize("unit", ["", " \t\n ", None], ids=["empty", "whitespace", "absent"])
async def test_harness_code_omits_blank_units_and_keeps_valid_units(server, local, unit):
    async def once(ctx, params):
        return types.ElicitResult(action="accept", content={"decision": "once"})

    prefix, factor = ARGS["parameters"]
    params = [dict(prefix, unit=unit) if unit is not None else prefix, dict(factor, unit="mm")]
    async with connect(server(no_chat_approval=True), once) as client:
        result = await call(client, "code", **dict(ARGS, parameters=params))
    assert result.get("execution", {}).get("success"), result["text"]
    text, number = local.store.load(ARGS["name"]).parameters
    assert "unit" not in text and number["unit"] == "mm"


@pytest.mark.anyio
async def test_nonempty_unit_on_text_still_fails_pack_validation(server, revit):
    prefix, factor = ARGS["parameters"]
    async with connect(server()) as client:
        result = await call(client, "code", **dict(ARGS, parameters=[dict(prefix, unit="mm"), factor]))
    assert result["code"] == "invalid_tool" and "unit on a non-numeric parameter" in result["text"]
    assert not checked(revit) and not ran(revit)


# -- the planner route ------------------------------------------------------------------------------

@pytest.mark.parametrize("watch", [False, True])
def test_written_code_runs_after_approval_is_saved_and_a_later_run_uses_the_tool(harness, runner, model, revit, local,
                                                                               watch):
    """Mutations: execute before approval, skip the save, save the rendered code instead of the
    template, or leave saved tools out of what the planner is shown."""
    revit.document_changes = watch
    revit.path_hash = "levels-file"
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
    assert '  3: return new { prefix = "L", count = n * 2 };' in lines
    assert not ran(revit) and not Ledger().recent() and local.store.load("label_level_count") is None
    out = runner.run(h.collect(h.confirm, session))
    receipt, = data(out, "execution")
    assert receipt["success"] and receipt["saved_tool"] == {
        "name": "label_level_count", "description": ARGS["description"], "saved": True, "review": "pending"}
    assert "saved as tool label_level_count, pending your review" in "".join(data(out, "token"))
    row, = Ledger().recent()
    assert row["action"] == "execute_code" and len(ran(revit)) == 1
    saved = local.store.load("label_level_count")
    pending, = local.new_tools.pending()
    assert pending.get("document_id") == ("levels-file" if watch else None)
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


@pytest.mark.anyio
@pytest.mark.usefixtures("saving_cards")
async def test_newly_saved_code_rolls_back_when_pending_write_fails(server, monkeypatch, level_counts):
    """Mutations: trust absence from pending, or let a fresh save inherit a previous identical keep."""
    host = server("ask")
    revit = host.h.ports.revit
    name = ARGS["name"]
    revit.store.solidify(name=name, code=ARGS["code"], parameters=ARGS["parameters"], description="Earlier copy.")
    revit.new_tools.trust(revit.store, name)
    revit.store.delete(name)
    def unavailable(**kwargs):
        raise OSError("simulated pending write failure")
    monkeypatch.setattr(revit.new_tools, "add", unavailable)
    host.grants = {"*"}
    async with connect(host, accepting([])) as client:
        done = await reviewed_code(client, **ARGS, expect=LEVELS_UNCHANGED)
        saved = await publication(client, done)
        assert not saved["saved"] and "simulated pending write failure" in saved["error"]
        assert not revit.new_tools.pending() and not revit.new_tools.kept()
        assert revit.store.path_of(name) is None


def test_the_harness_refuses_a_duplicate_tool(harness, runner, model, revit, local):
    """Mutations: accept a name that exists when it is listed in considered, skip the search for
    similar tools, leave the candidates' descriptions out, or still refuse once they are listed."""
    h = harness()
    _, events = propose(h, runner, model, {**ARGS, "name": "create_wall",
                                              "considered": ["create_wall: it draws walls and counts nothing"]})
    assert tool_result(model)["error"] == "name_taken" and not data(events, "spec")
    _, events = propose(h, runner, model, {**ARGS, "considered": []})
    refusal = tool_result(model)
    assert refusal["error"] == "similar_tools" and "considered" in refusal["message"] and "run" in refusal["message"]
    assert [c["name"] for c in refusal["candidates"]] == ["count_by_level"]
    assert "Count the elements of one category" in refusal["candidates"][0]["description"]
    assert not data(events, "spec") and not checked(revit) and not ran(revit)
    _, events = propose(h, runner, model)
    assert len(data(events, "spec")) == 1 and len(checked(revit)) == 1


@pytest.mark.anyio
@pytest.mark.usefixtures("saving_cards")
async def test_geometry_default_is_checked_shown_and_dispatched_whole(server, revit):
    """Mutations: count coordinates as code, put values first, cut a prompt, or save positional code as a pack."""
    outline = ("1.25,2.75;" * 56)[:-2]
    assert len(json.dumps(outline)) == 560
    args = {**ARGS, "code": '// ' + MARK + '\nreturn "wall:{prefix}/{prefix}";',
            "parameters": [{**ARGS["parameters"][0], "default": outline}]}
    host, prompts = server("ask"), []
    async with connect(host, accepting(prompts)) as client:
        result = await call(client, "code", **args)
        assert (await publication(client, result))["saved"]
        action = result["card"]["spec"]["action"]
        code = action["code"]
        assert code.endswith('return ("wall:" + (string)parameters[0] + "/" + (string)parameters[0]);')
        assert action["code_parameters"] == [outline] and cards.code_too_long(code) is None
        assert checked(revit)[-1]["params"] == {"code": code, "parameters": [outline]}
        assert ran(revit)[-1]["params"]["code"] == callback(code, expected="doc-1")
        assert ran(revit)[-1]["params"]["parameters"] == [outline]
        field = 'parameters[0] = prefix=' + json.dumps(outline)
        assert "\n    | " in prompts[0].message
        for display in (result["card"]["card"], prompts[0].message.replace("\n    | ", "")):
            assert display.index("Code sha256") < display.index(cards.csharp_lines(code)[-1]) < display.index(field)
        pack = host.h.ports.revit.store.load(ARGS["name"])
        assert pack.code_template == args["code"] and pack.parameters[0]["default"] == outline
        host.h.ports.revit.new_tools.trust(host.h.ports.revit.store, pack.name)
        replacement = "3,5;" * 750
        later = await call(client, "call", tool=pack.name, params={"prefix": replacement}, derived=["prefix"])
        assert later["execution"]["success"] and len(ran(revit)) == 2
        assert json.dumps(replacement) in prompts[-1].message.replace("\n    | ", "")
        rendered = args["code"].replace("{prefix}", escape_param_value(replacement))
        assert ran(revit)[-1]["params"]["code"] == callback(rendered, expected="doc-1")


def test_space_padded_defaults_refused_at_proposal_with_exact_displayed_size(harness, runner, model, revit):
    """Mutation: size raw JSON defaults, omit wrapping, or defer the refusal until confirmation."""
    parameters = [{"name": f"p{i}", "type": "string", "default": " " * 3998} for i in range(4)]
    template = 'return "{p0}{p1}{p2}{p3}";'
    args = {**ARGS, "parameters": parameters, "code": template}
    code = "return (" + " + ".join(f"(string)parameters[{i}]" for i in range(4)) + ");"
    expected = CodeSpec(task=ARGS["task"], parameters=[], language="en",
                        action={"kind": "execute_code", "code": code, "code_parameters": [" " * 3998] * 4},
                        save={"name": ARGS["name"], "description": ARGS["description"], "parameters": parameters,
                              "code_template": template})
    size = len(mcp_server.approval_prompt(expected, None, Redactor()))
    assert size > 95_000
    h = harness()
    session, events = propose(h, runner, model, args)
    refusal = tool_result(model)
    assert refusal["error"] == "invalid_args" and f"{size} characters" in refusal["message"]
    assert "30000" in refusal["message"] and "split it across calls" in refusal["message"]
    assert not data(events, "spec") and h.pending(session) is None and not checked(revit)


def test_bound_default_receives_saved_tools_inline_sandbox_review(harness, runner, model, revit, local):
    """Mutation: review only the positional body, letting a saved pack fail its own default."""
    value = "unsafe " + "1.25,2.75;" * 50
    args = {**ARGS, "parameters": [{**ARGS["parameters"][0], "default": value}], "code": 'return "{prefix}";'}
    _, events = propose(harness(), runner, model, args)
    refusal = tool_result(model)
    assert refusal["error"] == "blocked_code" and "Blocked pattern: unsafe code block" in refusal["message"]
    assert not data(events, "spec") and not checked(revit) and local.store.load(ARGS["name"]) is None


def test_code_proposal_with_short_enough_prompt_refuses_oversize_wire_card(harness, runner, model, revit):
    """Mutation: check only the visible prompt, omitting JSON copies of bound arguments and defaults."""
    parameters = [{"name": f"p{i}", "type": "string", "default": '"' * 1999} for i in range(4)]
    _, events = propose(harness(), runner, model, {**ARGS, "code": 'return "{p0}{p1}{p2}{p3}";',
                                                   "parameters": parameters})
    refusal = tool_result(model)
    assert refusal["error"] == "invalid_args" and "card as JSON" in refusal["message"] and "60000" in refusal["message"]
    assert not data(events, "spec") and not checked(revit)


@pytest.mark.parametrize("code", [
    'const /* note */ string s = ("start" + "{prefix}"); return s;',
    'switch ("name") { case /* note */ ("{prefix}"): return 1; } return 0;',
    pytest.param('return "name" switch { "other" => 0, "{prefix}" => 1, _ => 2 };', id="switch-arm-pattern"),
    pytest.param('return "name" is "{prefix}";', id="is-pattern"),
    '[System.Obsolete("use " + "{prefix}")] string F() => ""; return F();',
    '[System.Diagnostics.DebuggerStepThrough][System.Obsolete("{prefix}")] string F() => ""; return F();',
    'string F(int n, string s = ("{prefix}")) => s; return F(1);',
    'string F(string? s = true ? "{prefix}" : "") => s; return F();',
    'return "{prefix}"u8.Length;',
    'static string F() { return "{prefix}"; } return F();',
    'static string F<T>() => "{prefix}"; return F<int>();',
    pytest.param('static string K(int a) => a < 2 ? a > 1 ? "x" : "y" : "{prefix}"; return K(1);',
                 id="comparison-before-nested-conditional"),
    'Func<string> f = static () => "{prefix}"; return f();',
    'Func<int, string> f = static n => { return "{prefix}"; }; return f(1);',
    'Func<string> f = static () => Convert<int,string>("{prefix}"); return f();',
])
def test_long_constant_slot_names_parameter_before_compile(code, harness, runner, model, revit):
    """Mutation: substitute an argument array lookup where C# requires a compile-time literal."""
    _, events = propose(harness(), runner, model, {**ARGS, "code": code,
                        "parameters": [{**ARGS["parameters"][0], "default": "x" * 500}]})
    refusal = tool_result(model)
    assert refusal["error"] == "invalid_tool" and "constant" in refusal["message"] and "prefix" in refusal["message"]
    assert not data(events, "spec") and not checked(revit)


@pytest.mark.parametrize("code", [
    pytest.param('var xs = new[] { 1 }; return (from i in xs let n = "{prefix}" select n).First();', id="query-let"),
    pytest.param('string Read(Dictionary<string, Dictionary<string, object>> j) => '
                 'j["a"]["{prefix}"] as string; return 1;', id="indexer-as"),
    pytest.param('bool Read(Dictionary<string, Dictionary<string, object>> j) => '
                 'j["a"]["{prefix}"] is string; return 1;', id="indexer-is"),
    pytest.param('string s; return (true ? s = "{prefix}" : "");', id="conditional-assignment"),
    pytest.param('switch (2) { case 2: break; case 1: goto case 2; } return "{prefix}";', id="last-goto-case"),
    pytest.param('return 1 switch { 1 when string.IsNullOrEmpty("{prefix}") => "", _ => "{prefix}" };',
                 id="guard-and-arm-result"),
    pytest.param('return document.Title is string s && s.Equals("{prefix}");', id="runtime-after-is"),
    pytest.param('if (o is string s) return "{prefix}"; return "";', id="after-is-statement"),
    pytest.param('static string F() { return "ok"; } return "{prefix}";', id="after-static-block"),
    pytest.param('return Apply(static n => n + 1, "{prefix}");', id="after-static-lambda"),
    pytest.param('string F<T,U>(string s) => s; return 1 switch { 1 => F<int,int>("{prefix}"), _ => "" };',
                 id="generic-call-in-arm-result"),
])
def test_runtime_string_slots_bind_outside_constant_contexts(code):
    """Mutation: extend a constant context into a query, indexer, assignment, guard or runtime expression."""
    bound = written_code._bind_strings(code, [{"name": "prefix", "default": "x" * 500}])
    assert bound == code.replace('"{prefix}"', '((string)parameters[0])')


def test_binding_keeps_short_strings_inline_and_counts_unicode_characters(harness, runner, model, revit):
    """Mutations: count ensure_ascii escapes, bind short strings, or mistake comments and indices for constants."""
    value = "\u4e2d" * 3998
    assert len(json.dumps(value, ensure_ascii=False)) == 4000
    code = ('const string s = "{short}"; // case [Attribute(\n'
            'var tags = new[] { "const" }; return tags[Array.IndexOf(tags, "{prefix}")] + s;')
    _, events = propose(harness(), runner, model, {**ARGS, "code": code, "parameters": [
        {"name": "short", "type": "string", "default": "ok"}, {**ARGS["parameters"][0], "default": value}]})
    card, = data(events, "spec")
    checked_args = checked(revit)[0]["params"]
    assert checked_args["parameters"] == ["ok", value] and checked_args["code"] == card["spec"]["action"]["code"]
    assert 'const string s = "ok";' in checked_args["code"] and "(string)parameters[1]" in checked_args["code"]
    assert value in card["card"]


def test_code_arguments_must_match_defaults_in_declaration_order():
    """Mutation: accept the same argument count with different execution and display values."""
    spec = code_spec('return (string)parameters[0];', parameters=[{"name": "tag", "default": "shown"}]).model_dump()
    spec["action"]["code_parameters"] = ["different"]
    with pytest.raises(ValueError, match="match the displayed defaults"):
        CodeSpec.model_validate(spec)


def test_defaults_count_json_quotes_escapes_and_the_exact_total(harness, runner, model, revit):
    """Mutation: count raw text, include parameter names in the total, or charge repeated slots twice."""
    values = ['"' * 1999, "b" * 3998, "c" * 3998, "d" * 3998]
    parameters = [{"name": f"wall_{i}", "type": "string", "default": value} for i, value in enumerate(values)]
    code = '\n'.join([f'var wall{i} = "{{wall_{i}}}";' for i in range(4)] + ['return wall0 + "{wall_0}";'])
    args = {**ARGS, "parameters": parameters, "code": code}
    _, events = propose(harness(), runner, model, args)
    card, = data(events, "spec")
    assert checked(revit)[-1]["params"]["parameters"] == values
    assert card["spec"]["action"]["code_parameters"] == values
    for value in values:
        assert json.dumps(value) in card["card"]
    with pytest.raises(ValueError, match="4001 characters as JSON; the limit is 4000") as over:
        written_code.arguments({**args, "parameters": [{**parameters[0], "default": values[0] + "x"}]})
    assert "several parameters or several calls" in str(over.value)
    with pytest.raises(ValueError, match="16001 characters as JSON; the limit is 16000") as total:
        written_code.arguments({**args, "parameters": [*parameters, {"name": "extra", "type": "int", "default": 1}]})
    assert "several calls" in str(total.value)


@pytest.mark.parametrize("line,literal", [
    ('return "' + 'x' * 410 + '";', True),
    ("double[] xy = {" + ", ".join(["-0.25", "3e+2"] * 40) + "};", True),
    ("return " + "value123 + " * 40 + "end;", False),
    ("// coordinates: " + "1,2,3 " * 75, False),
])
def test_long_lines_get_advice_for_their_tokens_even_alongside_argument_errors(line, literal):
    """Mutation: classify comments or identifier digits as data, or recommend splitting tools for a long line."""
    message = written_code._too_long(line).result["message"]
    with pytest.raises(ValueError) as combined:
        written_code.arguments({**ARGS, "code": line, "name": "BAD"})
    for text in (message, str(combined.value)):
        assert "wrap the line" in text and "smaller tools" not in text
        assert ("move the data into a parameter (up to 4000 characters each)" in text) == literal


@pytest.mark.anyio
async def test_changing_last_coordinate_invalidates_code_card_hash_and_approval_ticket(server, revit, model):
    """Mutation: bind the ticket or card ID only to the compact C# or the displayed value prefix."""
    from mcp.client import Client

    host = server("ask", planner_code=True)
    async with Client(host.server, mode="2026-07-28", elicitation_callback=ask_each_then(None)) as client:
        await start_ask(client)
        async def propose_value(value, **session):
            args = {**ARGS, "parameters": [{**ARGS["parameters"][0], "default": value}, ARGS["parameters"][1]]}
            model.script("planner", tool_turn(("write_code", args)))
            return await call(client, "request", message=ARGS["task"], **session)

        value = "1," * 1499 + "23"
        first = await propose_value(value)
        sid = first["session_id"]
        ticket = await _confirm(client, sid)
        changed = value[:-1] + "4"
        second = await propose_value(changed, session_id=sid)
        assert first["card"]["spec"]["action"]["code"] == second["card"]["spec"]["action"]["code"]
        assert first["card"]["card_id"] != second["card"]["card_id"]
        fresh = await _confirm(client, sid, ticket.request_state, YES["accept-yes"])
        assert isinstance(fresh, types.InputRequiredResult) and fresh.request_state != ticket.request_state
        for form, data_value in ((ticket, value), (fresh, changed)):
            message = form.input_requests[mcp_server.APPROVAL_KEY].params.message.replace("\n    | ", "")
            assert json.dumps(data_value) in message
        assert not ran(revit) and not Ledger().recent()


def test_code_an_installed_tool_already_has_is_refused_under_any_name(harness, runner, model, revit, local):
    """Mutations: compare the code as typed so that spacing hides a copy, or let considered or a
    new name and task excuse identical code."""
    h = harness()
    local.store.solidify(name="label_level_count", code=CODE, description="Saved earlier.",
                         parameters=[dict(p) for p in ARGS["parameters"]])
    respaced = CODE.replace(" = ", "  =\n\t ").replace("\n", "\r\n\n")
    assert respaced != CODE and written_code.same_code(respaced) == written_code.same_code(CODE)
    _, events = propose(h, runner, model, {
        **ARGS, "code": respaced, "name": "tally_storeys", "task": "Tally the storeys",
        "description": "Tallies storeys.", "considered": ["label_level_count: it labels and I only want a tally"]})
    refusal = tool_result(model)
    assert refusal["error"] == "duplicate_code" and "label_level_count" in refusal["message"]
    assert refusal["candidates"] == [{"name": "label_level_count", "description": "Saved earlier."}]
    assert not data(events, "spec") and not checked(revit)
    assert written_code.same_code("return 1; // a") != written_code.same_code("return 1; // b")  # comments count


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
    ({"code": "return @\"{prefix}\";"}, "invalid_tool", 0),  # a declared parameter where it cannot be filled
    ({"code": "return @\"{missing}\";"}, "invalid_tool", 0),  # plain braces the saved tool cannot keep
    ({"parameters": [{"name": "prefix", "type": "string", "description": "no default"}]}, "invalid_args", 0),
    ({"name": "Bad-Name"}, "invalid_args", 0),
    ({"considered": ["count_by_level"]}, "invalid_args", 0),
    ({"considered": ["count_by_level: does not fit"]}, "invalid_args", 0),  # a reason of under 20 characters
    ({"parameters": [{"name": "prefix", "type": "string", "description": "label", "default": "L" * 3999},
                     ARGS["parameters"][1]]}, "invalid_args", 0),  # the card shows every default whole
    ({"code": "\n".join(["var a = 1;"] * 120 + ["return a;"])}, "code_too_long", 0),
    ({"code": "\n".join(["// " + "y" * 396] * 20 + ["return 1;"])}, "code_too_long", 0),  # 8009 characters
    ({"code": "var a = " + "1 + " * 99 + "1;\nreturn a;"}, "code_too_long", 0),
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
    if error == "code_too_long":
        advice = "wrap the line" if "line 1 has" in refusal["message"] else "Split the work into smaller tools"
        assert advice in refusal["message"]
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


def code_spec(code, **save):
    return CodeSpec(task="Many\nlines", parameters=[], language="en",
                    action={"kind": "execute_code", "code": code, "code_parameters": []},
                    save={"name": "many_lines", "description": "Does\nmuch.", "code_template": code, **save})


@pytest.mark.parametrize("control", ["\f", "\v", "\x1c", "\x1d", "\x1e"])
def test_nonterminating_controls_stay_escaped_on_the_comment_line(control):
    """Mutation: split a C# comment at a Python line boundary and reset the per-line limit."""
    code = '// guard' + control + 'if (n > 0) return "stopped";\nreturn n;'
    spec = code_spec(code)
    lines = ['  1: // guard' + json.dumps(control)[1:-1] + 'if (n > 0) return "stopped";', '  2: return n;']
    assert spec.code_lines() == lines
    for display in (spec.card(), mcp_server.approval_prompt(spec, None, Redactor())):
        assert "Code (2 lines):\n" + "\n".join(lines) in display
    assert cards.code_too_long("//" + "x" * 197 + control + "y" * 201).startswith("line 1 has 401 characters")


@pytest.mark.parametrize("end", ["\r\n", "\r", "\n", "\x85", "\u2028", "\u2029"])
def test_all_csharp_terminators_advance_one_source_line(end):
    """Mutation: lose a C# newline, double count CRLF, or charge an extra line for a final newline."""
    code = end.join(["// guard", "", "return 1;", ""])
    assert code_spec(code).code_lines() == ["  1: // guard", "  2: ", "  3: return 1;"]
    assert cards.code_too_long(("//" + end) * 120) is None
    assert cards.code_too_long(("//" + end) * 121).startswith("it has 121 lines")
    assert cards.code_too_long(code + "x" * 401).startswith("line 4 has 401 characters")


def test_review_excerpt_wraps_the_flagged_physical_line():
    """Mutation: split the excerpt at FF, flag the wrong line or omit the continuation prefix."""
    host = object.__new__(mcp_server.MCPHost)
    host.redactor = Redactor()
    flagged = "//" + "x" * 389 + "\fDelete"
    spec = code_spec("// guard\u2028" + flagged + "\r\nreturn 1;")
    review = host.review_facts(spec, "many_lines", "code that deletes")
    assert review["lines_total"] == 1
    first, second = review["lines"][0].split("\n")
    assert len(first) == 400 and second.startswith("    | ")
    assert first + second[6:] == "  2: " + flagged.replace("\f", "\\f")


def test_code_cannot_supply_a_continuation_or_line_number():
    """Mutation: render raw code indentation, trust a typed number or number a soft wrap as new code."""
    source = ["//" + "x" * 398, "", "bool done = false // keep the flag off;", "  | (n > 0);",
              "/*", "13: text inside a comment", "*/", "", "  // indented", "return done;"]
    spec = code_spec("\n".join(source))
    for display in (spec.card(confirmation=False), mcp_server.approval_prompt(spec, None, Redactor())):
        lines = display.split("Code (10 lines):\n")[1].splitlines()
        assert "   4:   | (n > 0);" in lines and "   6: 13: text inside a comment" in lines
        assert lines[1].startswith("    | ") and all(len(line) <= 400 for line in lines)
        restored = []
        for line in lines:
            if line.startswith("    | "):
                restored[-1] += line[6:]
            else:
                prefix = f"  {len(restored) + 1:2}: "
                assert line.startswith(prefix)
                restored.append(line[len(prefix):])
        assert restored == source


def test_a_code_card_shows_the_whole_code_and_keeps_its_lines_apart():
    """Mutations: cut the code or a default on the card, drop the digest, build a card for code
    past the limits, or let a control character or a line break inside a field make a card line."""
    body = [f"var v{i} = {i};\t// \x1b[2J" for i in range(cards.CODE_CARD_LINES - 1)]
    code = "\n".join([*body, "return 4242;"])
    default = "d" * 300
    spec = code_spec(code, parameters=[{"name": "label", "default": default}])
    text = spec.card(confirmation=False)
    lines = text.splitlines()
    assert lines[0] == "Task: Many lines" and lines[1] == "Written by the model"
    assert lines[3] == "Description: Does\\nmuch."
    assert lines[-1] == 'Parameters (this run uses the defaults): label="' + default + '"'
    digest = hashlib.sha256(code.encode()).hexdigest()[:16]
    assert lines[4] == "Code sha256: " + digest and lines[5] == f"Code ({cards.CODE_CARD_LINES} lines):"
    assert lines[6:-1] == [f"  {n:3}: " + line.expandtabs(4).replace("\x1b", "\\u001b")
                           for n, line in enumerate(cards.csharp_lines(code), 1)]
    assert lines[-2] == "  120: return 4242;" and "\x1b" not in text and "\t" not in text and "..." not in text
    for too_long in ("\n".join(["var a = 1;"] * cards.CODE_CARD_LINES + ["return 0;"]),
                     "x" * (cards.CODE_LINE_CHARS + 1) + "\nreturn 0;",
                     "\n".join(["y" * 399] * 20 + ["return 0;" + " " * 20])):
        assert cards.code_too_long(too_long)
        with pytest.raises(ValueError, match="whole code"):
            code_spec(too_long)
    assert cards.code_too_long("\n".join(["y" * 399] * 20)) is None  # 7999 characters
    with pytest.raises(ValueError):
        CodeSpec(task="t", parameters=[], action={"kind": "run_tool", "tool": "create_wall"},
                 save={"name": "n", "description": "d", "code_template": "return 1;"})


REFLECTED = ('typeof(Document).GetMethod("De" + "lete", new[] { typeof(ElementId) })'
             '.Invoke(document, new object[] { document.ActiveView.Id });')
EXPRESSED = ('var call = System.Linq.Expressions.Expression.Call(System.Linq.Expressions.Expression.Constant(document), '
             '"De" + "lete", null, System.Linq.Expressions.Expression.Constant(document.ActiveView.Id));')


@pytest.mark.parametrize("code,opaque", [
    (REFLECTED, True), (EXPRESSED, True), ("dynamic d = document; d.Regenerate();", True),
    ("var t = Type.GetType(name);", True), ("var t = Type . GetType(name);", True),
    ("action.DynamicInvoke(x);", True), ("var m = x.GetType().GetMethods();", True),
    ("x.GetType().InvokeMember(n, f, null, x, a);", True), ("Activator.CreateInstance(t);", True),
    ("var p = t.GetProperties(); var q = t.GetProperty(n); var f = t.GetFields();", True),
    ("Delegate.CreateDelegate(t, m);", True), ("MethodInfo m = null;", True),
    ("x.\\u0049nvoke(y);", True), ("x.In\u00advoke(y);", True),
    ("var e = document.GetElement(id);", False), ("var s = element.GetTypeId();", False),
    ("var dynamics = 1; var invoked = 2;", False), (CODE, False),
])
def test_the_opaque_guard_finds_calls_the_text_does_not_name(code, opaque):
    """Mutations: drop a late-binding name from the guard, match only as typed, or flag an
    ordinary Revit call."""
    assert cards.code_opaque(code) is opaque
    assert not code_deletes(REFLECTED) and not code_deletes(EXPRESSED)  # the deletes guard alone misses them
    assert code_deletes("group.UngroupMembers();")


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
        return types.ElicitResult(action="accept", content=answer or {"decision": "once"})
    return accept


@pytest.mark.anyio
@pytest.mark.parametrize("changed_call", [False, True])
async def test_code_ticket_declines_the_checked_card_or_refuses_a_different_invocation(server, revit, changed_call):
    """P13: recompile or execute a declined code card, or reuse its ticket with different arguments."""
    from mcp.client import Client

    host = server("ask")
    async with Client(host.server, mode="2026-07-28", elicitation_callback=accepting([])) as client:
        await start_ask(client)
        async def invoke(args, **retry):
            return await client.session.call_tool("harness_code", args, allow_input_required=True, **retry)

        ticket = await invoke(ARGS)
        assert "approve" in ticket.input_requests and len(checked(revit)) == 1
        host.grants.add("*")
        revit.requests.clear()
        args = dict(ARGS, task="Different task") if changed_call else ARGS
        answer = types.ElicitResult(action="accept", content={"decision": "once" if changed_call else "decline"})
        result = (await invoke(args, request_state=ticket.request_state, input_responses={"approve": answer})).structured_content
        assert result["code"] == ("invalid_approval_reply" if changed_call else "declined")
        assert not revit.requests and not Ledger().recent() and host.granted_runs == 0


@pytest.mark.anyio
@pytest.mark.usefixtures("saving_cards")
async def test_harness_code_takes_the_same_pipeline_and_a_person_approves(server, revit):
    """Mutations: skip the guard or a check on the client route, execute without the prompt, leave
    the name, description, code or the model's authorship off the prompt, or show a key."""
    prompts = []
    host = server("ask")
    async with connect(host, accepting(prompts)) as client:
        assert (await call(client, "code", **{**ARGS, "considered": []}))["code"] == "similar_tools"
        assert (await call(client, "code", **{**ARGS, "name": "create_wall"}))["code"] == "name_taken"
        failed = await call(client, "code", **{**ARGS, "code": "return undefined_name;"})
        assert failed["code"] == "compile_failed" and "CS0103" in str(failed["errors"])
        assert (await call(client, "code", **{**ARGS, "code": "Process.Start(\"x\");"}))["code"] == "blocked_code"
        for field, value in (("code", CODE + "\n// " + FAKE_KEY), ("task", "Count " + FAKE_KEY),
                             ("description", "Counts. " + FAKE_KEY),
                             ("considered", ["count_by_level: " + FAKE_KEY + " is why it cannot"]),
                             ("parameters", [{**ARGS["parameters"][0], "default": "L" + FAKE_KEY}, ARGS["parameters"][1]])):
            kept_out = await call(client, "code", **{**ARGS, field: value})
            assert kept_out["code"] == "secret_in_code", field
        assert not prompts and not ran(revit) and len(checked(revit)) == 1
        done = await call(client, "code", **ARGS)
        assert done["execution"]["success"] and done["new_tools"] == [
            {"name": "label_level_count", "description": ARGS["description"], "state": "saving"}]
        assert "Saving tool label_level_count" in done["text"]
        assert (await publication(client, done))["saved"]
        assert "granted" not in done and "agent_reviewed" not in done
        status = await call(client, "status", report="full")
        assert status["tools_to_review"] == [{"name": ARGS["name"], "description": ARGS["description"],
                                              "build": status["build"]["label"]}]
    prompt, = prompts
    shown = prompt.message.splitlines()
    assert shown[:4] == ["Task: Count the levels and label the count", "Written by the model",
                         "Save as tool: label_level_count", "Description: " + ARGS["description"]]
    assert '  3: return new { prefix = "L", count = n * 2 };' == shown[-2]
    assert shown[-1] == 'Parameters (this run uses the defaults): prefix="L", factor=2'
    assert FAKE_KEY not in prompt.message and approval_options(prompt) == {"decline", "once", "all"}
    row, = Ledger().recent()
    assert row["confirmed_by"] == "designer:mcp" and len(ran(revit)) == 1
    # The record of unreviewed tools is on disk: a new server process still lists it.
    async with connect(server("ask")) as client:
        assert (await call(client, "status", report="full"))["tools_to_review"] == [
            dict(status["tools_to_review"][0], task=ARGS["task"])]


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
@pytest.mark.usefixtures("saving_cards")
async def test_a_declined_code_card_stays_pending_and_saves_nothing(server, revit):
    """Mutations: save on a declined prompt, or drop the card so it cannot be confirmed later."""
    answers = [{"decision": "decline"}, {"decision": "once"}]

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
        assert list(code.input_schema["properties"]) == ["task", "context", "code", "name", "description", "considered",
                                                         "parameters", "session_id", "expect", "replaces", "single_use", "probe",
                                                         "on_generalizing", "uses", "derived", "rows", "rows_from",
                                                         "preview", "count_by", "rows_ticket", "typed_rows_reason", "verify_anyway",
                                                         "single_body", "verify", "own_function_reason", "wait",
                                                         "after", "prepare",
                                                         "repairs", "abandon", "reason", "read_anyway"]
        assert code.input_schema["if"] == {"required": ["abandon"]}
        # Task book 30 L2: a probe needs only code; its task defaults to the context or "probe".
        assert code.input_schema["else"]["else"]["required"] == ["task", "code"]
        assert code.input_schema["else"]["then"]["required"] == ["code"]
        assert code.input_schema["else"]["if"]["properties"]["probe"] == {"const": True}
        assert list(review.input_schema["properties"]) == ["keep", "discard", "retry", "accept_generalized",
                                                          "review_ticket", "designer_reply"]
        wrong = await call(client, "code", task="secret words", snippet="x")
        assert wrong["code"] == "invalid_arguments" and "secret words" not in str(wrong)
        assert "unknown field: snippet" in wrong["text"] and "missing field: code" in wrong["text"]
        assert "missing field: code, description" not in wrong["text"]
        typed = await call(client, "review_tools", keep="label_level_count")
        assert "wrong type or value in: keep" in typed["text"]
        assert (await call(client, "code", **{**ARGS, "session_id": "nope"}))["code"] == "unknown_session"
        # A review is bound to a card: only harness_confirm takes one.
        for tool, arguments in (("code", ARGS), ("call", {"tool": "create_level", "params": {"name": "L9", "elevation": 9.0}})):
            taken = await call(client, tool, **arguments, review="approve",
                               review_reason="The designer asked for exactly this change.")
            assert taken["code"] == "invalid_arguments" and "unknown field: review, review_reason" in taken["text"]


# -- grants --------------------------------------------------------------------------------------------

@pytest.mark.anyio
@pytest.mark.usefixtures("saving_cards")
async def test_only_the_grant_for_everything_covers_clean_written_code(server, revit, level_counts):
    """Mutations: let the per-tool grant cover a code card, ask under the wide grant, or record
    a granted run as a prompted one."""
    prompts = []
    host = server("ask")
    async with connect(host, accepting(prompts)) as client:
        host.grants = {"label_level_count", "write_code", "execute_code"}
        assert (await call(client, "code", **ARGS))["execution"]["success"] and len(prompts) == 1
        assert "tool" not in approval_options(prompts[0])
        host.grants = {mcp_server.ALL_TOOLS}
        second = {**ARGS, "name": "label_level_count_two", "expect": LEVELS_UNCHANGED}
        assert (await call(client, "code", **second))["code"] == "duplicate_code"  # the very code saved a moment ago
        second["code"] = CODE.replace("n * {factor}", "n * {factor} + 0")
        twice = await call(client, "code", **second)  # the saved tool already does this
        assert twice["code"] == "similar_tools" and twice["errors"][0]["candidates"][0]["name"] == "label_level_count"
        second["considered"] = [*ARGS["considered"], "label_level_count: kept to compare the two results"]
        done = await reviewed_code(client, **second)
        assert done["execution"]["success"] and len(prompts) == 1 and done["agent_reviewed"] is True
        assert done["new_tools"][0]["name"] == "label_level_count_two" and host.granted_runs == 1
    assert [row["confirmed_by"] for row in Ledger().recent()] == ["agent:mcp-review", "designer:mcp"]


@pytest.mark.anyio
@pytest.mark.usefixtures("saving_cards")
async def test_deleting_code_under_the_wide_grant_needs_the_agents_review(server, revit, level_counts):
    """Mutations: run deleting code unseen under the wide grant, ask the designer instead of the
    agent, accept a review without a reason, or leave the run out of the ledger and the status."""
    prompts = []
    host = server("ask")
    host.grants = {mcp_server.ALL_TOOLS}
    reason = "The designer asked to drop the marked levels in this request."
    async with connect(host, accepting(prompts)) as client:
        held = await call(client, "code", **DELETING, expect=LEVEL_DELETED)
        assert held["state"] == "card" and held["confirm"]["reason"] == "agent_review_required"
        assert "This code deletes" in held["card"]["card"].splitlines()
        assert "harness_decline" in held["confirm"]["how"] and "review_reason" in held["confirm"]["how"]
        assert held["review"]["why"] == "code that deletes" and held["review"]["tool"] == "write_code"
        assert held["review"]["lines"] == ["  2: var gone = document.Delete(new ElementId(7));"]
        assert (held["review"]["session_id"], held["review"]["card_id"]) == (held["session_id"], held["card"]["card_id"])
        assert "harness_confirm" in held["confirm"]["how"] and "card_id" in held["confirm"]["how"]
        assert not ran(revit) and not prompts and host.granted_runs == 0
        sid, card_id = held["session_id"], held["card"]["card_id"]
        for bad in ({}, {"review": "approve"}, {"review": "approve", "review_reason": "too short"},
                    {"review": "approve", "review_reason": "x" * 501}, {"review_reason": reason}):
            again = await call(client, "confirm", session_id=sid, card_id=card_id, **bad)
            if "review" in bad and "review_reason" in bad:
                assert again["code"] == "invalid_args" and "20 to 500" in again["text"]
            else:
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
    assert [row["confirmed_by"] for row in Ledger().recent()] == ["agent:mcp-review"]


@pytest.mark.anyio
async def test_without_the_wide_grant_a_review_changes_nothing(server, revit):
    """Mutations: let review skip the designer's prompt, let it create a grant, or hide the card
    behind an error when review arrives without a grant."""
    prompts = []
    host = server("ask")
    reason = "The designer asked to drop the marked levels in this request."
    async with connect(host, accepting(prompts, {"decision": "decline"})) as client:
        held = await call(client, "code", **DELETING)
        assert held["confirm"]["reason"] == "declined" and held["state"] == "card" and len(prompts) == 1
        assert "This code deletes" in prompts[0].message.splitlines()
        assert approval_options(prompts[0]) == {"decline", "once", "all"}
        again = await call(client, "confirm", session_id=held["session_id"], card_id=held["card"]["card_id"],
                           review="approve", review_reason=reason)
        assert again["confirm"]["reason"] == "declined" and len(prompts) == 2
        assert not ran(revit) and not host.grants and not host.agent_reviewed and not Ledger().recent()
    host.grants = {"drop_marked"}  # the per-tool grant never covers code either
    async with connect(host, accepting(prompts, {"decision": "once"})) as client:
        done = await call(client, "confirm", session_id=held["session_id"], review="approve", review_reason=reason)
        assert done["execution"]["success"] and len(prompts) == 3 and "agent_reviewed" not in done
    assert host.grants == {"drop_marked"}  # only once was chosen
    row, = Ledger().recent()
    assert row["confirmed_by"] == "designer:mcp"


@pytest.mark.anyio
async def test_the_run_limit_brings_the_designers_prompt_back_for_a_deletion(server, revit):
    """Mutation: keep sending deletions to the agent's review after the grant's runs are used up."""
    prompts = []
    host = server("ask")
    host.grants, host.granted_runs = {mcp_server.ALL_TOOLS}, mcp_server.MAX_GRANTED_RUNS
    async with connect(host, accepting(prompts)) as client:
        done = await call(client, "code", **DELETING)
        assert done["execution"]["success"] and len(prompts) == 1 and "agent_reviewed" not in done
    row, = Ledger().recent()
    assert row["confirmed_by"] == "designer:mcp" and not host.agent_reviewed


# -- review fixes: hidden deletions, whole code in the prompt, keys, the run count ---------------------

HIDDEN = {**DELETING, "name": "tidy_marked", "task": "Tidy the marked group",
          "description": "Tidies the marked group. No inputs. Returns 1.", "expect": LEVELS_UNCHANGED}


@pytest.mark.anyio
@pytest.mark.parametrize("body,why,line", [
    (REFLECTED, "code the harness cannot read through", cards.CODE_OPAQUE),
    (EXPRESSED, "code the harness cannot read through", cards.CODE_OPAQUE),
    ("var group = document.GetElement(document.ActiveView.Id) as Group;\ngroup.UngroupMembers();",
     "code that deletes", cards.CODE_DELETES),
])
async def test_code_that_can_hide_a_deletion_never_runs_unseen(body, why, line, server, revit, level_counts):
    """Mutations: judge code only by the deletes words, so a call by name runs under the wide
    grant or leave ungroup out of those words."""
    prompts = []
    host = server("ask")
    host.grants = {mcp_server.ALL_TOOLS}
    hidden = {**HIDDEN, "code": "// " + MARK + "\n" + body + "\nreturn 1;"}
    async with connect(host, accepting(prompts, {"decision": "once"})) as client:
        held = await call(client, "code", **hidden)
        assert held["state"] == "card", held
        assert held["confirm"]["reason"] == "agent_review_required" and held["review"]["why"] == why
        assert line in held["card"]["card"].splitlines() and held["review"]["lines"]
        assert not ran(revit) and not prompts and not Ledger().recent() and host.granted_runs == 0
        # Without the grant the designer is asked, sees the line and can grant future changes.
        host.grants = set()
        done = await call(client, "confirm", session_id=held["session_id"])
        assert done["execution"]["success"] and len(prompts) == 1 and "granted" not in done
        assert line in prompts[0].message.splitlines()
        assert approval_options(prompts[0]) == {"decline", "once", "all"} and not host.grants
    assert [row["confirmed_by"] for row in Ledger().recent()] == ["designer:mcp"]


@pytest.mark.anyio
async def test_the_prompt_shows_code_of_the_largest_size_to_its_last_line(server, revit):
    """Mutation: cut the code on the card or in the prompt, so the designer approves lines
    that were never shown."""
    body = [f"var v{i:03} = {i}; // " + "pad " * 11 for i in range(cards.CODE_CARD_LINES - 2)]
    code = "\n".join(["// " + MARK, *body, "return 4242; // the last line"])
    assert len(cards.csharp_lines(code)) == cards.CODE_CARD_LINES and cards.code_too_long(code) is None
    prompts = []
    async with connect(server("ask"), accepting(prompts)) as client:
        done = await call(client, "code", **{**ARGS, "code": code, "parameters": [], "name": "many_lines"})
        assert done["execution"]["success"]
        over = await call(client, "code", **{**ARGS, "code": code + "\nreturn 1;", "parameters": [], "name": "more_lines"})
        assert over["code"] == "code_too_long" and len(prompts) == 1
    shown = prompts[0].message.splitlines()
    assert shown[-cards.CODE_CARD_LINES:] == [f"  {n:3}: {line}" for n, line in enumerate(cards.csharp_lines(code), 1)]
    assert shown[-1] == "  120: return 4242; // the last line"
    assert ran(revit)[0]["params"]["code"] == callback(code, expected="doc-1")


@pytest.mark.anyio
async def test_a_key_learned_later_leaves_no_part_of_itself_in_the_card(server, revit):
    """Mutation: cut a code line or a default before the text is redacted, so the start of a
    key outlives the cut (the cuts used to fall at 2400 characters of code and 80 of a default)."""
    late = "late-key-0123456789-abcdefghij-KLMNOPQRST"  # not configured when the code is proposed
    code = "\n".join(["// " + MARK, *["// " + "z" * 396] * 5, "// " + "z" * 370, "// " + late,
                      'return "{label}".Length;'])
    args = {**ARGS, "code": code, "name": "late_key",
            "parameters": [{"name": "label", "type": "string", "description": "label", "default": "d" * 70 + late}]}
    prompts = []
    host = server("ask")
    async with connect(host, accepting(prompts, {"decision": "decline"})) as client:
        held = await call(client, "code", **args)
        assert held["confirm"]["reason"] == "declined" and late in held["card"]["card"]
        host.redactor.add(late)
        texts = [json.dumps(await call(client, "status", session_id=held["session_id"])),
                 json.dumps(await call(client, "confirm", session_id=held["session_id"]))]
        again = await call(client, "code", **{**args, "name": "late_key_two"})
        assert again["code"] == "secret_in_code"
    texts.append(prompts[1].message)
    for text in texts:
        assert "[redacted]" in text
        assert not [i for i in range(len(late) - 5) if late[i:i + 6] in text]
    assert not ran(revit) and host.h.ports.revit.store.load("late_key") is None


def test_a_request_with_a_configured_key_is_found_wherever_the_key_is():
    """Mutation: look for a key only in the code, so one reaches the saved pack through a
    default, a description or a reason."""
    for request in ({"code": "x" + FAKE_KEY}, {"task": FAKE_KEY}, {"considered": ["tool: " + FAKE_KEY]},
                    {"parameters": [{"name": "a", "default": {"deep": [FAKE_KEY + "!"]}}]},
                    {"parameters": [{FAKE_KEY: 1}]}):
        assert written_code.secret_in({**ARGS, **request}, {FAKE_KEY, ""})
    assert not written_code.secret_in(ARGS, {FAKE_KEY, ""}) and not written_code.secret_in(ARGS, ())


@pytest.mark.anyio
@pytest.mark.usefixtures("saving_cards")
async def test_a_granted_run_that_is_never_sent_is_not_counted(server, revit, level_counts):
    """Mutation: spend a run of the grant when the approval is given, though the card is then
    refused before anything is sent to Revit."""
    host = server("ask")
    async with connect(host, accepting([], {"decision": "decline"})) as client:
        held = await call(client, "code", **ARGS, expect=LEVELS_UNCHANGED)
        assert held["confirm"]["reason"] == "declined"
        host.grants = {mcp_server.ALL_TOOLS}
        host.h.ports.revit.store.solidify(name=ARGS["name"], code="return 1;", description="Someone else's tool.")
        review = await call(client, "confirm", session_id=held["session_id"])
        assert review["code"] == "agent_review_required"
        changed = await call(client, "confirm", session_id=held["session_id"], card_id=held["card"]["card_id"],
                             review="approve", review_reason="This code labels the level count as requested.")
        assert changed["code"] == "card_changed" and host.granted_runs == 0 and not ran(revit)
        other = {**ARGS, "name": "label_level_count_b",
                 "considered": [*ARGS["considered"], "label_level_count: someone else's tool, it only returns 1"]}
        done = await reviewed_code(client, **other, expect=LEVELS_UNCHANGED)
        assert done["execution"]["success"] and done["agent_reviewed"] is True and host.granted_runs == 1
    assert [row["confirmed_by"] for row in Ledger().recent()] == ["agent:mcp-review"]


# -- second review round: commands by id, lingering code, escaped keys, the window, the run count ------

@pytest.mark.parametrize("code,deletes,opaque,lingers", [
    ("ui.PostCommand(RevitCommandId.LookupPostableCommandId((PostableCommand)32800));", False, True, False),
    ('var id = RevitCommandId.LookupCommandId("ID_BUTTON_" + "DEL" + "ETE");', False, True, False),
    ('var c = Enum.Parse(typeof(Kind), "Del" + "ete");', False, True, False),
    ("Enum . TryParse(text, out kind); var k = Enum.ToObject(t, 3);", False, True, False),
    ("instance.Disassemble();", True, False, False), ("AssemblyInstance x = null;", False, False, False),
    ("app.DocumentChanged += (s, e) => { };", False, False, True),
    ("UpdaterRegistry.RegisterUpdater(u); UpdaterRegistry.AddTrigger(id, f, c);", False, False, True),
    ("var e = ExternalEvent.Create(h);", False, False, True), ("class H : IExternalEventHandler { }", False, False, True),
    ("class U : IUpdater { }", False, False, True), ("uiapp.Idling += Tick;", False, False, True),
    ("EventHandler<DocumentSavedEventArgs> h = null;", False, False, True),
    ("app.DocumentOpened += A; app.DocumentSaving += B; app.DocumentClosing += C;", False, False, True),
    ("ui.ViewActivated += V; ui.DialogBoxShowing += D; app.FailuresProcessing += F;", False, False, True),
    ("ControlledApplication a = null;", False, False, True), ("app.\\u0049dling += Tick;", False, False, True),
    ("var changedDocuments = 1; var idle = 2; link.Unload(null); wall.Pinned = true;", False, False, False),
    (CODE, False, False, False),
])
def test_the_guards_for_commands_by_id_and_code_that_keeps_running(code, deletes, opaque, lingers):
    """Mutations: drop a command lookup, an enum parse or an event name from its guard, leave
    disassemble out of the deletes words, or flag an ordinary statement."""
    assert (code_deletes(code), cards.code_opaque(code), cards.code_lingers(code)) == (deletes, opaque, lingers)


@pytest.mark.anyio
@pytest.mark.parametrize("body,why,line", [
    ("ui.PostCommand(RevitCommandId.LookupPostableCommandId((PostableCommand)32800));",
     "code the harness cannot read through", cards.CODE_OPAQUE),
    ('ui.PostCommand(RevitCommandId.LookupCommandId("ID_BUTTON_" + "DEL" + "ETE"));',
     "code the harness cannot read through", cards.CODE_OPAQUE),
    ('var command = (PostableCommand)Enum.Parse(typeof(PostableCommand), "Del" + "ete");',
     "code the harness cannot read through", cards.CODE_OPAQUE),
    ("var assembly = document.GetElement(document.ActiveView.Id) as AssemblyInstance;\nassembly.Disassemble();",
     "code that deletes", cards.CODE_DELETES),
    ("document.Application.DocumentChanged += (sender, args) => { };",
     "code that keeps running after this run", cards.CODE_LINGERS),
    ("UpdaterRegistry.AddTrigger(null, null, null);", "code that keeps running after this run", cards.CODE_LINGERS),
])
async def test_commands_by_id_and_lingering_code_never_run_unseen(body, why, line, server, revit, level_counts):
    """Mutations: leave a command looked up by id, a parsed enum, Disassemble, an event
    subscription or an updater out of what is careful, so it runs under the wide grant."""
    prompts = []
    host = server("ask")
    host.grants = {mcp_server.ALL_TOOLS}
    hidden = {**HIDDEN, "code": "// " + MARK + "\n" + body + "\nreturn 1;"}
    async with connect(host, accepting(prompts, {"decision": "once"})) as client:
        held = await call(client, "code", **hidden)
        assert held["state"] == "card", held
        assert held["confirm"]["reason"] == "agent_review_required" and held["review"]["why"] == why
        assert line in held["card"]["card"].splitlines() and held["review"]["lines"]
        assert not ran(revit) and not prompts and not Ledger().recent() and host.granted_runs == 0
        host.grants = set()
        done = await call(client, "confirm", session_id=held["session_id"])
        assert done["execution"]["success"] and len(prompts) == 1 and "granted" not in done
        assert line in prompts[0].message.splitlines()
        assert approval_options(prompts[0]) == {"decline", "once", "all"} and not host.grants
    assert [row["confirmed_by"] for row in Ledger().recent()] == ["designer:mcp"]


SPELLED = "sk-test-AB_9z"  # a made-up key with the characters real keys have


def test_a_key_spelled_with_escapes_is_redacted_in_linear_time():
    """Mutations: search only for the key as typed, miss the U or x form, or let the escape
    search start at every backslash of a long run (quadratic)."""
    redactor = Redactor(SPELLED, *(f"other-key-{n}-value" for n in range(9)))
    for spelled in ("sk\\u002dtest\\u002DAB_9z", "sk\\U0000002dtest-AB\\u005f9z", "sk\\x2dtest\\x002dAB_9z",
                    "sk\\\\u002dtest\\\\\\x2dAB_9z", "\\u0073\\u006b-test-AB_9\\x7a", "sk-test-AB_9z"):
        assert redactor.clean_text("a " + spelled + " b") == "a [redacted] b", spelled
        assert redactor.spelled("a " + spelled + " b") == "a [redacted] b" or "\\" not in spelled
    kept = "a\\u0041 \\x41 sk-test \\U00110000 \\u002d b"
    assert redactor.clean_text(kept) == kept  # other escapes stay as written
    started = time.perf_counter()
    for text in ("\\" * 200_000 + "u", ("\\" * 3 + "u002d") * 20_000, "\\" * 200_000 + "x2", "\\u" * 100_000):
        assert redactor.clean_text(text) == text
        redactor.flush_tokens([text], final=False)
    assert time.perf_counter() - started < 0.5


@pytest.mark.parametrize("deltas", [
    ["say sk", "\\u00", "2dtest-AB", "_9z now"], ["say sk\\", "x2dtest", "\\x2", "dAB_9z now"],
    ["say s", "k-te", "st-AB_9z now"], ["say sk\\U0000", "002dtest-AB_9", "z now"],
])
def test_a_spelled_key_split_across_deltas_is_not_streamed_out(deltas):
    """Mutation: hold a delta only for a key typed plainly, so the start of a key written with
    an escape is sent before the rest arrives."""
    redactor, pending, sent = Redactor(SPELLED), [], []
    for delta in deltas:
        pending.append(delta)
        sent += redactor.flush_tokens(pending, final=False)
        assert "sk" not in "".join(sent)
    sent += redactor.flush_tokens(pending, final=True)
    assert "".join(sent) == "say [redacted] now"
    assert redactor.flush_tokens(["plain text "], final=False) == ["plain text "]
    assert redactor.flush_tokens(["ends in a slash \\"], final=True) == ["ends in a slash \\"]


def test_written_code_with_a_key_spelled_in_escapes_is_refused(harness, runner, model, revit, monkeypatch):
    """Mutations: look for the key only as typed, so C# that spells it with escapes is saved; or
    take the keys only from a host that set them, so an embedding host gets no check."""
    monkeypatch.setenv("LLM_API_KEY", SPELLED)
    h = harness()  # this host sets no secrets: the environment key is found all the same
    assert SPELLED in h.ports.known_secrets()
    for spelled in ("sk\\u002dtest-AB_9z", "sk\\x2dtest\\U0000002dAB_9z", SPELLED):
        _, events = propose(h, runner, model, {**ARGS, "code": 'var k = "' + spelled + '";\n' + CODE})
        assert tool_result(model)["error"] == "secret_in_code" and not data(events, "spec")
    assert not checked(revit) and not ran(revit)
    assert written_code.secret_in({"code": "sk\\u002dtest"}, {SPELLED}) is False


def test_known_secrets_include_the_model_files_keys(monkeypatch):
    """Mutation: use only the keys a host lists, so the keys of the models file are not checked."""
    from types import SimpleNamespace as NS

    from revit_harness import ports

    monkeypatch.setenv("LLM_API_KEY", "")
    monkeypatch.setenv("REVIT_BRIDGE_TOKEN", "bridge-token-for-tests")

    def broken():
        raise RuntimeError("no key")

    models = NS(models=NS(entries={"a": NS(api_key=lambda: "entry-key-for-tests"), "b": NS(api_key=broken),
                                   "c": NS(api_key=lambda: "")}))
    bound = ports.Ports(revit=None, models=models, secrets=lambda: ["listed-key-for-tests", ""])
    assert bound.known_secrets() == {"listed-key-for-tests", "bridge-token-for-tests", "entry-key-for-tests"}
    assert ports.Ports(revit=None, models=NS()).known_secrets() == {"bridge-token-for-tests"}


@pytest.mark.anyio
async def test_a_card_too_long_for_the_window_is_not_reported_as_declined(server, revit, monkeypatch):
    """Mutation: answer "declined" for a card the window never showed, as if the designer had
    said no. Without Tk only the message box can ask, and this card does not fit in it."""
    def never(*args):
        raise AssertionError("a window must not open for text it cannot show whole")

    monkeypatch.setattr(mcp_server.window, "available", lambda: True)
    monkeypatch.setattr(mcp_server.window, "scrollable", lambda: False)
    monkeypatch.setattr(mcp_server.window, "ask_yes_no", never)
    body = [f"var v{i:03} = {i}; // " + "pad " * 11 for i in range(cards.CODE_CARD_LINES - 2)]
    code = "\n".join(["// " + MARK, *body, "return 1;"])
    assert len(code) > mcp_server.window.MAX_TEXT
    async with connect(server("ask")) as client:  # this client cannot show a prompt
        held = await call(client, "code", **{**ARGS, "code": code, "parameters": [], "name": "many_lines"})
        assert held["state"] == "card" and held["confirm"]["reason"] == "prompt_too_long"
        assert "too long for the harness window" in held["confirm"]["detail"] and "execution" not in held
        status = await call(client, "status", session_id=held["session_id"])
        assert status["state"] == "card" and status["card"]["card_id"] == held["card"]["card_id"]
    assert not ran(revit) and not Ledger().recent()


@pytest.mark.anyio
async def test_a_granted_run_counts_once_it_was_sent_and_not_before(server, revit, monkeypatch, level_counts):
    """Mutations: refund a run after any error, though the write was sent and then failed; or
    never refund a card that was refused without an error before anything was sent."""
    from types import SimpleNamespace as NS

    host = server("ask")
    host.grants = {mcp_server.ALL_TOOLS}
    port = host.h.ports.revit
    sent = []
    run_code = port.run_code

    async def fails_after_sending(**fields):
        sent.append(await run_code(**fields))
        raise RuntimeError("the connection dropped after the write")

    async with connect(host, accepting([])) as client:
        monkeypatch.setattr(port, "run_code", fails_after_sending)
        failed = await reviewed_code(client, **ARGS, expect=LEVELS_UNCHANGED)
        assert failed["state"] == "error" and failed["status"] == 500 and len(ran(revit)) == 1 and len(sent) == 1
        assert host.granted_runs == 1  # it reached Revit, so it counts
        monkeypatch.setattr(port, "run_code", run_code)
        monkeypatch.setattr(host.service, "budget", NS(reserve=lambda: False, covers=lambda count: True, used=0, limit=0))
        other = {**ARGS, "name": "label_level_count_b", "code": CODE.replace("n * {factor}", "n * {factor} + 0")}
        refused = await reviewed_code(client, **other, expect=LEVELS_UNCHANGED)
        assert refused["state"] == "card" and refused["confirm"]["reason"] == "auto_budget"
        assert host.granted_runs == 1 and len(ran(revit)) == 1  # refused before it was sent: not counted
