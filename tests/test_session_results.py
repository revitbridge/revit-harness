"""Session execution history, repeat proposals, kept user tools and guidance for the calling agent."""
import json
from types import SimpleNamespace

import pytest
from revit_harness import cli, lean_context, mcp_server, ports
from revit_harness.session import Session
from tests.fake_model import FAKE_KEY, tool_turn
from tests.test_grants_and_review import REASON, STAR, accepting, identities, seed
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_write_code import LEVELS_UNCHANGED, call, compiling, level_counts

READER = "var rows = new FilteredElementCollector(document).OfClass(typeof(Wall)).GetElementCount();\nreturn rows;"
DELETER = "var gone = document.Delete(new ElementId(7L));\nreturn gone.Count;"


def planner_data(model):
    """The per-turn data block of the latest planner request."""
    text = next(m["content"] for m in reversed(model.requests[-1]["messages"]) if m["role"] == "user")
    return json.loads(text[text.index("{"):])


def run_turn(tool, **params):
    return tool_turn(("run", {"tool": tool, "params": params, "task": "Run " + tool}))


def ask(h, runner, model, session, *turns, text="Read the wall tops."):
    model.turns.clear()
    model.requests.clear()
    model.script("planner", *turns)
    return runner.run(h.collect(h.message, session, text))


# -- T5-1: the result reaches later turns --------------------------------------------------------

def remembered(result=None, **receipt):
    session = Session("s")
    session.confirmed_spec = {"action": {"kind": "run_tool", "tool": "read_tops"}, "parameters": [],
                              "snapshot_fingerprint": "f1"}
    lean_context.remember_execution(session, {"success": True, "tool": "read_tops", "result": result, **receipt})
    return session


@pytest.fixture
def record_ports(monkeypatch):
    ports = SimpleNamespace(clock=SimpleNamespace(monotonic=lambda: 100.), known_secrets=lambda: (), revit=None)
    monkeypatch.setattr(lean_context, "current", lambda: ports)
    return ports


def test_a_key_inside_a_result_or_an_error_never_reaches_the_planner(record_ports):
    """Mutation: store the result or the error text without redaction."""
    record_ports.known_secrets = lambda: frozenset({FAKE_KEY})
    good, = remembered({"note": "key " + FAKE_KEY}).executions
    bad, = remembered(success=False, error="refused " + FAKE_KEY).executions
    assert FAKE_KEY not in json.dumps([good, bad]) and "[redacted]" in good["result"] and "[redacted]" in bad["error"]


# -- T5-2: the repeat guard ----------------------------------------------------------------------

def test_memory_bounds_and_redacts_params_including_the_private_key(record_ports):
    """Mutations: keep unbounded parameter values or use their unredacted JSON as the match key."""
    record_ports.known_secrets = lambda: (FAKE_KEY,)
    session = Session("s")
    session.confirmed_spec = {"action": {"kind": "run_tool", "tool": "reader"},
                              "omitted_defaults": {"label": FAKE_KEY + "w" * 40_000}}
    lean_context.remember_execution(session, {"success": True}, read_version=0)
    record, = session.executions
    assert "[redacted]" in record["params"] and "[cut by the host:" in record["params"]
    assert FAKE_KEY not in repr(record) and len(repr(record)) < lean_context.EXECUTION_RESULT_CHARS + 400


# -- T5-4: kept user tools -----------------------------------------------------------------------

async def requested(client, model, tool, *, wide=False):
    model.turns.clear()
    args = {"tool": tool, "params": {}, "task": "Run " + tool}
    if wide:
        args["expect"] = LEVELS_UNCHANGED
    model.script("planner", tool_turn(("run", args)))
    card = await call(client, "request", message="Run " + tool)
    assert card["state"] == "card", card
    return card


@pytest.mark.anyio
@pytest.mark.parametrize("grant,identity", [("kept_reader", "designer:mcp-grant")])
async def test_a_kept_clean_tool_runs_under_a_grant_like_a_built_in(grant, identity, server, model, level_counts):
    """Mutation: treat every tool that is not built in as careful, so the designer who kept it is
    asked each time and the wide grant sends it to the agent's review."""
    prompts = []
    host = server("ask")
    host.h.ports.revit.store.solidify(name="kept_reader", code=READER, description="Reads wall tops.")
    host.h.ports.revit.new_tools.trust(host.h.ports.revit.store, "kept_reader")
    host.grants = {grant}
    async with connect(host, accepting(prompts)) as client:
        card = await requested(client, model, "kept_reader", wide=grant == STAR)
        assert "harness_confirm" in card["next"]
        done = await call(client, "confirm", session_id=card["session_id"])
        assert done["execution"]["success"] and done["granted"] is True and "agent_reviewed" not in done
        row, = (await call(client, "tools", query="kept_reader"))["tools"][:1]
        assert row["name"] == "kept_reader" and row["kept"] and row["careful"] is False and "careful_reason" not in row
    assert not prompts and identities() == [identity]


@pytest.mark.anyio
async def test_a_kept_tool_that_deletes_and_a_tool_pending_review_stay_careful(server, model, level_counts):
    """Mutations: trust a kept tool whatever its template does, or treat a new tool the designer
    has not reviewed like a kept one."""
    prompts = []
    host = server("ask")
    store = host.h.ports.revit.store
    store.solidify(name="kept_deleter", code=DELETER, description="Drops element 7.")
    store.solidify(name="kept_caller", code='typeof(Wall).GetMethod("Flip").Invoke(w, null); return 1;', description="Flips.")
    seed(host, "fresh_tool")
    for name in ("kept_deleter", "kept_caller"):
        host.h.ports.revit.new_tools.trust(store, name)
    assert host.careful(None, "kept_deleter") == "code that deletes"
    assert host.careful(None, "kept_caller") == "code the harness cannot read through"
    assert host.careful(None, "fresh_tool") == "pending review"
    # A file system that keeps case finds no pack under the other spelling: still careful, never clean.
    assert host.careful(None, "FRESH_TOOL") in ("pending review", "tool not built in")
    assert host.careful(None, "no_such_tool") == "tool not built in" and host.careful(None, "create_wall") is None
    host.grants = {STAR}
    async with connect(host, accepting(prompts)) as client:
        for tool, why in (("kept_deleter", "code that deletes"), ("fresh_tool", "pending review")):
            card = await requested(client, model, tool, wide=True)
            held = await call(client, "confirm", session_id=card["session_id"])
            assert held["confirm"]["reason"] == "agent_review_required" and held["review"]["why"] == why
            assert "review_reason" in held["next"] and "execution" not in held
        found = await call(client, "tools", limit=50, query="kept fresh tool")
        rows = {row["name"]: row for row in found["tools"]}
        assert "kept_deleter" not in rows and "none_fit" not in found
        assert rows["fresh_tool"]["careful_reason"] == "pending review" and rows["fresh_tool"]["pending_review"] is True
        deleter, = (await call(client, "tools", query="kept deleter"))["tools"]
        assert deleter["name"] == "kept_deleter" and deleter["careful_reason"] == "code that deletes"
        # One of three distinct terms is enough for a suggestion, but below the match floor.
        miss = await call(client, "tools", query="deleter fresh zircon")
        assert miss["tools"] == [] and miss["matched"] == 0 and miss["none_fit"] is True
        assert {row["name"] for row in miss["nearest"]} == {"kept_deleter", "fresh_tool"}
        done = await call(client, "confirm", session_id=card["session_id"], card_id=card["card"]["card_id"],
                          review="approve", review_reason=REASON)
        assert done["agent_reviewed"] is True
    assert not prompts and identities() == ["agent:mcp-review"]


# -- T6: the protocol reaches the agent from the server -------------------------------------------

@pytest.mark.parametrize("chat", [True, False])
def test_the_instructions_hold_the_six_rules_and_stay_short(chat):
    """Mutations: drop a rule from the instructions, or let them grow past what clients keep."""
    text = mcp_server.instructions_for("direct", chat)
    approval = (("first tool call", "mode_notice", "harness_mode", "mode_ticket", "Answer once",
                 "ask_in_chat", "ask_options", "designer_reply", "never answer for the designer",
                 "Leave tools pending unattended", "autonomy_ready", "report every assumption", "use harness_code",
                 "only for unmapped sentences", "call harness_review_tools once") if chat else
                ("Never ask the designer in chat to confirm", "typed confirmation", "covers later runs",
                 "submit code with harness_code", "only for a sentence you cannot map", "saves the code as a new tool",
                 "do not stop to report it", "call harness_review_tools once before your final summary"))
    assert len(text) < 2500
    assert "compare the storeys" not in text and "build one, check it" not in text
    report = ("Report the harness's results and checks in text and do not write scripts or render images, "
              "plots or files to illustrate or re-check them unless the designer asks.")
    assert (report in text) == chat
    guide = 'Before geometry edits or creation, call harness_tools with names: ["reference-geometry"].'
    assert (guide in text) == chat
    for phrase in ("harness_tools lists", "Use harness_call", "Batch 1-50", "derived", "Never send a request again",          # 1 routing
                   *approval,                                                                  # 2 approval
                   "agent_review_required", 'review "approve" and a review_reason', "harness_decline",  # 3 review
                   "C# method body", "harness_review_tools",
                   "Report element ids", "do not invent", "declared units"):                     # 6 results
        assert phrase in text, phrase
    assert [text.index(f"{n}. ") for n in range(1, 7)] == sorted(text.index(f"{n}. ") for n in range(1, 7))


def test_the_instructions_can_be_printed_for_a_client_that_needs_them_pasted(capsys):
    """Mutation: start the server, or print something other than what the server sends."""
    assert cli.main(["mcp", "--print-instructions"]) == 0
    out = capsys.readouterr()
    assert out.out == mcp_server.INSTRUCTIONS + "\n" and out.err == ""
