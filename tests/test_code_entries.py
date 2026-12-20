"""Who writes code when no tool fits, what harness_code tells its caller, and a planner reply cut at its limit."""
import pytest
from revit_harness import written_code
from revit_harness.entry import Entry
from revit_harness.ports import TurnOptions
from tests.fake_model import text_turn, tool_turn
from tests.test_engine import data, harness
from tests.test_lean import run
from tests.test_mcp_server import anyio_backend
from tests.test_write_code import ARGS, checked, compiling, propose, tool_result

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

# -- S2: braces, rules and refusals --------------------------------------------------------------------

# -- S3: a planner reply cut at its output limit -------------------------------------------------------

@pytest.mark.parametrize("calls", [(run(), DECLINE["tool_calls"][0])])
def test_a_card_and_no_tool_fits_in_one_planner_message_are_rejected(calls, harness, runner, model):
    """Mutation: stop counting no_tool_fits as turn-ending, so a card is proposed and the agent is
    also told that no tool fits."""
    turn = tool_turn(*[(c["name"], c["arguments"]) if isinstance(c, dict) else c for c in calls])
    h = harness(options=TurnOptions(entry=Entry.mcp()))
    session = h.session()
    model.script("planner", turn, text_turn("unused"))
    events = runner.run(h.collect(h.message, session, "Add a floor along the exterior walls."))
    error, = data(events, "error")
    assert error["code"] == "lean_unsupported" and "more than one write" in error["detail"]
    assert not data(events, "spec") and not data(events, "no_tool_fits") and h.pending(session) is None
    assert len(model.requests) == 1


def test_brace_code_resubmitted_under_another_name_is_a_duplicate(harness, runner, model, revit):
    """Mutation: compare the submitted code with the saved templates as typed, so code whose braces
    were respelled on saving is accepted again under a new name."""
    h = harness()
    session, events = propose(h, runner, model, BRACE_ARGS)
    assert data(events, "spec")
    assert data(runner.run(h.collect(h.confirm, session)), "execution")[0]["saved_tool"]["saved"] is True
    saved = h.ports.revit.store.load(BRACE_ARGS["name"])
    assert saved.code_template != BRACE_ARGS["code"]  # respelled, so a plain comparison would miss it
    before = len(checked(revit))
    propose(h, runner, model, {**BRACE_ARGS, "name": "floor_from_loops_again"})
    refusal = tool_result(model)
    assert refusal["error"] == "duplicate_code" and refusal["candidates"][0]["name"] == BRACE_ARGS["name"]
    assert len(checked(revit)) == before


def test_the_refusal_of_unkeepable_braces_reads_as_a_sentence():
    """Mutation: write "a interpolated" before a context that starts with a vowel."""
    from revit_harness import written_code

    gap = chr(10)
    kept, problems = written_code.shielded('return $$"""' + gap + "  {missing}" + gap + '  """;', set())
    assert kept is None and "{missing} inside an interpolated raw string literal cannot be kept" in problems[0]
    kept, verbatim = written_code.shielded('return @"{missing}";', set())
    assert kept is None and "inside a verbatim string literal" in verbatim[0]
