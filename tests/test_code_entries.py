"""Who writes code when no tool fits, what harness_code tells its caller, and a planner reply cut at its limit."""
import argparse
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from revit_bridge.capabilities import ToolStore

from revit_harness import cli, written_code
from revit_harness.entry import Entry
from revit_harness.ports import TurnOptions
from revit_harness.profiles import Budget, HarnessProfile
from revit_harness.service import Approvals, Service
from tests.fake_model import FAKE_KEY, text_turn, tool_turn
from tests.test_engine import data, harness
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_write_code import ARGS, call, checked, compiling, propose, ran, tool_names, tool_result

REASON = "No listed tool builds a floor from the exterior walls."
DECLINE = tool_turn(("no_tool_fits", {"reason": REASON, "considered": ["count_by_level", "not_a_tool"]}))
# Braces that are plain C#: a collection initializer, an object initializer, a lambda with a body,
# an interpolated string with holes and doubled braces, text in a string literal and a comment.
BRACES = ('var outer = new CurveLoop();\n'
          'var loops = new List<CurveLoop>{outer};\n'
          'var box = new Outline(XYZ.Zero, XYZ.BasisZ){tag};\n'
          'var names = new Dictionary<string, int>{{"a", 1}};\n'
          '// {outer} is the boundary\n'
          'var count = loops.Count; var total = 2.5;\n'
          'var text = $"{count} of {total:F2} {{literal}}";\n'
          'var plain = "{plain} {label}";\n'
          'Func<int, int> twice = v => {return v * {factor};};\n'
          'return new { text, plain, value = twice(2) };')
BRACE_ARGS = {**ARGS, "name": "floor_from_loops", "task": "Build a floor from the outer loops", "code": BRACES,
              "description": "Builds a floor from loops. Inputs: label, factor. Returns text and a value.",
              "parameters": [{"name": "label", "type": "string", "description": "label", "default": "L"},
                             {"name": "factor", "type": "int", "description": "multiplier", "default": 3}],
              "considered": []}


# -- S1: the entry decides whether the planner writes code ---------------------------------------------

@pytest.mark.parametrize("entry,writes", [
    (Entry.neutral(), True), (Entry.terminal(), True), (Entry.mcp(), False),
    (replace(Entry.mcp(), planner_code=True), True), (replace(Entry.neutral(), planner_code=False), False),
])
def test_the_entry_decides_whether_the_planner_is_offered_write_code(entry, writes, harness, runner, model):
    """Mutations: offer write_code where a calling agent is present, offer both functions or neither,
    or leave the matching instruction out of the planner's prompt."""
    h = harness(options=TurnOptions(entry=entry))
    model.script("planner", text_turn("Nothing to do."))
    runner.run(h.collect(h.message, h.session(), "Count the levels."))
    names, prompt = tool_names(model.requests[0]), model.requests[0]["messages"][0]["content"]
    assert ("write_code" in names, "no_tool_fits" in names) == (writes, not writes)
    assert ("use write_code" in prompt, "call no_tool_fits at once" in prompt) == (writes, not writes)


def test_a_profile_without_written_code_gets_neither_function(harness, runner, model):
    """Mutation: offer no_tool_fits when written code is off, sending the agent to a route that refuses."""
    h = harness(options=TurnOptions(entry=Entry.mcp()))
    off = HarnessProfile("plain", "lean", budget=Budget(), write_code=False)
    model.script("planner", text_turn("Nothing to do."))
    runner.run(h.collect(h.message, h.session(), "Count the levels.", profile=off))
    assert not {"write_code", "no_tool_fits"} & set(tool_names(model.requests[0]))


def test_the_command_decides_the_entry_setting(monkeypatch, tmp_path, harness, runner):
    """Mutations: leave the planner writing code under mcp or app-server, turn it off for run, chat
    or bench (whatever entry wording the bench asks for), ignore --planner-code, or let a thread's
    entry undo the host's setting."""
    monkeypatch.chdir(tmp_path)
    for name, value in (("LLM_API_KEY", FAKE_KEY), ("LLM_MODEL", "scripted"), ("LLM_BASE_URL", "https://fake.example/v1")):
        monkeypatch.setenv(name, value)

    def built(command, **fields):
        options = cli.BuildOptions.from_cli(SimpleNamespace(command=command, **fields))
        return cli.build(options)[0].options.entry

    assert [built(c, entry="terminal").planner_code for c in ("run", "chat")] == [True, True]
    assert [built("bench", entry=e).planner_code for e in ("neutral", "terminal", "mcp")] == [True, True, True]
    assert (built("mcp", entry="mcp").planner_code, built("app-server").planner_code) == (False, False)
    assert built("mcp", entry="mcp", planner_code=True).planner_code is True
    assert built("app-server", planner_code=True).planner_code is True
    assert built("mcp", entry="mcp").name == "mcp" and built("mcp", entry="mcp").card_hint == Entry.mcp().card_hint

    parser = argparse.ArgumentParser()
    cli._driving_options(parser.add_subparsers(dest="command"))
    assert parser.parse_args(["mcp", "--planner-code"]).planner_code is True
    assert parser.parse_args(["mcp"]).planner_code is None  # the route supplies the default
    assert parser.parse_args(["app-server", "--planner-code"]).planner_code is True
    assert not hasattr(parser.parse_args(["chat"]), "planner_code")

    for host_setting in (False, True):
        h = harness(options=TurnOptions(entry=replace(Entry.neutral(), planner_code=host_setting)))
        service = Service(h, Approvals("person", "designer:test"))
        for name in ("terminal", "mcp", "neutral"):
            sid = runner.run(service.thread_start(entry=name))["thread_id"]
            entry = h.session(sid).service_thread.harness.options.entry
            assert (entry.name, entry.planner_code) == (name, host_setting)


def test_no_tool_fits_ends_the_turn_after_one_model_call(harness, runner, model, revit):
    """Mutations: go on to another model call after no_tool_fits, accept it where the planner writes
    code itself, or accept a call without a reason."""
    h = harness(options=TurnOptions(entry=Entry.mcp()))
    model.script("planner", DECLINE, text_turn("unused"))
    events = runner.run(h.collect(h.message, h.session(), "Add a floor along the exterior walls."))
    found, = data(events, "no_tool_fits")
    assert len(model.requests) == 1 and not data(events, "spec") and not data(events, "error")
    assert found["reason"] == REASON and found["nearest_tools"][0]["name"] == "count_by_level"
    assert "not_a_tool" not in str(found) and all(set(row) == {"name", "description", "parameters"} for row in found["nearest_tools"])
    assert "".join(data(events, "token")).startswith("No installed tool can do this: " + REASON)
    assert not checked(revit) and not ran(revit)

    model.requests.clear(), model.turns.clear()
    model.script("planner", tool_turn(("no_tool_fits", {"considered": []})), text_turn("Said so."))
    events = runner.run(h.collect(h.message, h.session(), "Add a floor along the exterior walls."))
    assert tool_result(model)["error"] == "invalid_args" and not data(events, "no_tool_fits")

    writer = harness()
    model.requests.clear(), model.turns.clear()
    model.script("planner", DECLINE, text_turn("Said so."))
    events = runner.run(writer.collect(writer.message, writer.session(), "Add a floor along the exterior walls."))
    assert "unknown function no_tool_fits" in tool_result(model)["message"] and not data(events, "no_tool_fits")


@pytest.mark.anyio
async def test_the_mcp_result_tells_the_agent_to_write_the_code_and_harness_code_takes_it(server, revit, model):
    """Mutations: leave no_tool_fits, the nearest tools or the harness_code advice out of the MCP
    result, offer the planner write_code on MCP, or refuse harness_code because the planner's
    function is off."""
    prompts = []

    async def accept(ctx, params):
        from mcp import types
        prompts.append(params)
        return types.ElicitResult(action="accept", content={"decision": "once"})

    async with connect(server("ask"), accept) as client:
        model.script("planner", DECLINE, text_turn("unused"))
        result = await call(client, "request", message="Add a floor along the exterior walls.")
        assert len(model.requests) == 1 and "write_code" not in tool_names(model.requests[0])
        assert result["state"] == "answered" and result["no_tool_fits"] is True and result["no_tool_reason"] == REASON
        assert result["nearest_tools"][0]["name"] == "count_by_level"
        assert "submit it with harness_code" in result["text"] and "considered" in result["text"]
        assert not prompts and not checked(revit)
        done = await call(client, "code", **ARGS)
        assert done["execution"]["success"] and "new_tools" not in done and "Run once" in done["text"]
        assert len(prompts) == 1 and len(ran(revit)) == 1 and "no_tool_fits" not in done
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert {"no_tool_fits", "nearest_tools", "no_tool_reason"} <= set(tools["harness_request"].output_schema["properties"])
    async with connect(server("ask", planner_code=True)) as client:
        model.requests.clear()
        model.script("planner", text_turn("Nothing to do."))
        await call(client, "request", message="Count the levels.")
        assert "write_code" in tool_names(model.requests[0]) and "no_tool_fits" not in tool_names(model.requests[0])


# -- S2: braces, rules and refusals --------------------------------------------------------------------

def test_braces_that_are_not_parameters_reach_revit_unchanged(harness, runner, model, revit, tmp_path):
    """Mutations: read {outer} as a placeholder, change a brace of the submitted code in the first
    run, stop substituting a declared parameter, or save a template that renders differently."""
    h = harness()
    session, events = propose(h, runner, model, BRACE_ARGS)
    card, = data(events, "spec")
    expected = BRACES.replace("{factor}", "3").replace("{label}", "L")
    assert card["spec"]["action"]["code"] == expected and checked(revit)[-1]["params"]["code"] == expected
    assert "new List<CurveLoop>{outer};" in expected and '$"{count} of {total:F2} {{literal}}"' in expected
    assert '"{plain} L"' in expected and "v => {return v * 3;};" in expected
    # The saved template is a pack the bridge accepts; it differs from the submitted code only in
    # spelling that means the same to the compiler, and other values still substitute.
    template = card["spec"]["save"]["code_template"]
    store = ToolStore(user_dir=tmp_path / "user", builtin_dir=tmp_path / "builtin")
    store.solidify(name="floor_from_loops", code=template, description="d", source_query="t",
                   parameters=[dict(p) for p in BRACE_ARGS["parameters"]])
    later, problems = store.render("floor_from_loops", {"label": "Z", "factor": 7})
    assert not problems and "v => {return v * 7;};" in later and "{ outer }" in later
    back = (later.replace("{ outer }", "{outer}").replace("{ tag }", "{tag}").replace("\\u007bplain}", "{plain}")
            .replace('{{{""}literal}}', "{{literal}}"))
    assert back == BRACES.replace("{factor}", "7").replace("{label}", "Z")
    # Without such braces the template is the code as written.
    assert written_code.shielded(ARGS["code"], {"prefix", "factor"}) == (ARGS["code"], [])


@pytest.mark.parametrize("code,kept", [
    ('return @"{missing}";', False), ('return """\n  {missing}\n  """;', False),
    ('return "{missing}";', True), ('return $@"{{missing}}";', True),
])
def test_braces_a_saved_tool_cannot_keep_are_refused_by_name(code, kept, harness, runner, model, revit):
    """Mutation: save a template whose text the bridge would read as a missing parameter."""
    h = harness()
    session, events = propose(h, runner, model, {**ARGS, "code": code, "parameters": [], "name": "brace_text"})
    if kept:
        card, = data(events, "spec")
        assert card["spec"]["action"]["code"] == code
    else:
        refusal = tool_result(model)
        assert refusal["error"] == "invalid_tool" and "{missing}" in refusal["message"] and not checked(revit)


def test_every_argument_problem_comes_in_one_refusal():
    """Mutations: stop at the first problem, echo a value, or accept a parameter without a default."""
    bad = {"task": " ", "code": "x = 1;\n" * 130, "name": "Bad-Name", "description": "d" * 501,
           "considered": ["count_by_level: short", "no colon"], "snippet": "private words",
           "parameters": [{"name": "depth", "type": "number"}, {"name": "private words", "type": "string"},
                          {"name": "wide", "default": "w" * 3999}]}
    with pytest.raises(ValueError) as caught:
        written_code.arguments(bad)
    text = str(caught.value)
    assert text.startswith("9 problems. (1) ") and "private words" not in text.replace("Unknown: snippet", "")
    for part in ("Unknown: snippet", "task must be", "name must be snake_case", "description must say",
                 "parameter depth needs a default", "parameter 2 needs a default", "the default of parameter wide",
                 "considered entry 1, 2:", "code cannot be shown whole on a card: it has 130 lines"):
        assert part in text, part
    with pytest.raises(ValueError, match=r"^parameter depth needs a default: the first run uses the defaults\.$"):
        written_code.arguments({**ARGS, "parameters": [{"name": "depth", "type": "number", "default": None}]})
    assert written_code.arguments(ARGS)["parameters"] == ARGS["parameters"]


@pytest.mark.anyio
async def test_harness_code_states_its_rules_and_reports_all_problems_at_once(server, revit):
    """Mutations: drop a rule from the tool description or a field description, or report one
    problem per call on the MCP route."""
    async with connect(server("ask")) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        tool = tools["harness_code"]
        catalog = await call(client, "tools", limit=1)
        for shown in (catalog["text"], tool.description, tools["harness_tools"].description):
            for rule in ("4000 JSON characters each", "16000 in total per call", "120 lines",
                         "8000 characters", "400 characters per line"):
                assert rule in shown
        fields = tool.input_schema["properties"]
        for rule in ("only document and parameters", "120 lines, 8000 characters and 400 characters per line",
                     "placeholder only when name is a declared parameter", "all other braces are plain C#",
                     "Every parameter needs a default", "already has is refused", "lists every problem"):
            assert rule in " ".join(tool.description.split()), rule
        assert "only document and parameters are in scope" in fields["code"]["description"]
        assert "inside an ordinary string literal, or bare for a number or boolean" in fields["code"]["description"]
        assert "at least 20 characters" in fields["considered"]["description"]
        assert "'tool_name: reason it does not fit'" in fields["considered"]["description"]
        assert "Every parameter needs a default" in fields["parameters"]["description"]
        refused = await call(client, "code", **{**ARGS, "name": "Bad-Name", "considered": ["count_by_level"],
                                                "parameters": [{"name": "prefix", "type": "string"}]})
        assert refused["code"] == "invalid_args" and refused["text"].startswith("3 problems.")
        for part in ("name must be snake_case", "parameter prefix needs a default", "considered entry 1:"):
            assert part in refused["text"], part
        assert not checked(revit)


# -- S3: a planner reply cut at its output limit -------------------------------------------------------

CUT_CALL = {"tool_calls": [{"name": "write_code", "raw": '{"task": "Add a floor", "code": "var loops = new Li'}],
            "finish": "length"}


@pytest.mark.parametrize("turn", [CUT_CALL, {"content": "The floor needs", "finish": "length"}, {"finish": "length"},
                                  {**tool_turn(("query", {"kind": "levels", "args": {}})), "finish": "length"}])
@pytest.mark.parametrize("entry,agent", [(Entry.mcp(), True), (Entry.terminal(), False)])
def test_a_planner_reply_cut_at_its_limit_ends_the_turn_without_another_call(turn, entry, agent, harness, runner, model, revit):
    """Mutations: send the cut tool call back to the model as bad arguments and ask again, run a
    tool call that arrived whole in a cut reply, show the cut text as the answer, or advise
    harness_code where no calling agent is present."""
    h = harness(options=TurnOptions(entry=entry, llm_max_tokens=712))
    model.script("planner", turn, text_turn("Recovered."), text_turn("Recovered."))
    session = h.session()
    events = runner.run(h.collect(h.message, session, "Add a floor along the exterior walls."))
    error, = data(events, "error")
    assert len(model.requests) == 1 and error["error"] == "planner_output_cut"
    assert not data(events, "spec") and not data(events, "token") and h.pending(session) is None
    assert not [e for e in data(events, "tool")] and not [r for r in revit.requests if r.get("method") == "query"]
    assert "712" in error["detail"] and "Narrow the request to one step." in error["detail"]
    assert ("submit it with harness_code" in error["detail"]) == agent
    assert len(error["detail"]) < 700


@pytest.mark.anyio
async def test_a_cut_planner_reply_is_a_coded_error_on_mcp(server, model):
    """Mutation: report the cut as a generic turn error, so the agent cannot tell it from an outage."""
    async with connect(server("ask")) as client:
        model.script("planner", CUT_CALL, text_turn("Recovered."))
        result = await call(client, "request", message="Add a floor along the exterior walls.")
        assert result["state"] == "error" and result["code"] == "planner_output_cut" and len(model.requests) == 1
        assert "submit it with harness_code" in result["text"]
