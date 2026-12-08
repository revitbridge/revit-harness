"""Named view activation through the planner, designer approval and native add-in."""
import json
from dataclasses import replace
from pathlib import Path

import pytest
from mcp import types
from revit_bridge.revit.capabilities import MethodUnavailable
from revit_bridge.spec.models import projection_hash

from revit_harness import embed
from revit_harness.models import parse_models
from revit_harness.ports import FileModels
from tests.fake_model import FAKE_KEY, text_turn, tool_turn
from tests.fake_revit import model_handler
from tests.test_app_server import initialize, pipe
from tests.test_assistant_selection import FILTER, propose
from tests.test_command_line import cli
from tests.test_engine import data, harness
from tests.test_mcp_server import anyio_backend, call, connect, server
from tests.test_turn_context import IMAGE, collect, library


OPEN = ("open_view", {"name": "Level 2"})
LIST = ("query", {"kind": "elements", "args": {"category": "OST_Views"}})
ODD_NAME = "Plan\n\x1b[31mEast"
ODD_SHOWN = r"Plan\n\u001b[31mEast"


def activations(fake):
    return [r["params"] for r in fake.requests if r["method"] == "activate_view_in_revit"]


def assert_tool_pair(events, args):
    rows = [e for e in events if e["name"] == "open_view"]
    assert [e["status"] for e in rows] == ["running", "ok"]
    assert rows[0]["id"] == rows[1]["id"]
    assert all(e["args"] == args and e["role"] == "planner" for e in rows)


def test_embed_switch_by_listed_name(runner, harness, model, revit, monkeypatch):
    """Mutations: skip approval, use run_pack, ignore scope/ledger, or lose embed events/guidance."""
    h = harness()
    port = h.ports.revit
    assert callable(embed.RevitPort.open_view)
    monkeypatch.setattr(port, "scope", "test-device")
    monkeypatch.setattr(port, "host", "test-host")
    service = embed.Service(h, embed.Approvals("person"))
    sid = runner.run(service.thread_start())["thread_id"]
    model.script("planner", tool_turn(LIST), tool_turn(OPEN))
    events = runner.run(collect(service.turn_start(sid, "Switch to the second floor plan")))
    names = [row["name"] for row in json.loads(model.requests[1]["messages"][-1]["content"])["items"]]
    assert names == ["Level 1", "Level 2"]
    planner = model.requests[0]
    prompt = planner["messages"][0]["content"]
    assert "switch views, use open_view(name)" in prompt
    assert "runs inside a transaction. It cannot change the active view or open or close documents" in prompt
    tool, = [t["function"] for t in planner["tools"] if t["function"]["name"] == "open_view"]
    assert tool["parameters"] == {"type": "object", "properties": {"name": {"type": "string"}},
                                  "required": ["name"], "additionalProperties": False}
    assert all(s in tool["description"] for s in ("from the Revit model", "OST_Views", "ask the designer", "Never guess"))
    assert_tool_pair([e["data"] for e in events if e["event"] == "tool"], OPEN[1])
    card = events[-1]["data"]["card"]
    assert card["card"] == "Activate view: Level 2" and card["run_reason"] == "lean_needs_person"
    assert service.awaiting_designer(sid) and not activations(revit) and not port.ledger.recent()
    open_native = port.open_view

    async def open_after_redemption(name):
        issued, = port.gate._tokens.values()
        assert issued.used_at and issued.scope == port.scope
        return await open_native(name)

    monkeypatch.setattr(port, "open_view", open_after_redemption)
    before = len(revit.requests)
    done = runner.run(collect(service.approval_respond(sid, "approve", card["card_id"])))
    receipt, = [e["data"] for e in done if e["event"] == "execution"]
    assert receipt["success"] and receipt["view_name"] == "Level 2" and receipt["view_type"] == "FloorPlan"
    assert [r["method"] for r in revit.requests[before:]] == ["get_bridge_capabilities", "activate_view_in_revit"]
    assert activations(revit) == [OPEN[1]] and not service.awaiting_designer(sid)
    row, = port.ledger.recent()
    assert (row["id"], row["tool"], row["confirmed_by"], row["host"], row["scope"], row["params"]) == (
        receipt["evidence_id"], "open_view", "host:ui-only", "test-host", "test-device", OPEN[1])
    token, = port.gate._tokens.values()
    assert token.used_at and token.spec_hash == card["card_id"]
    assert token.projection_hash == projection_hash({"kind": "open_view", "name": "Level 2"})
    assert token.card.startswith(card["card"] + "\n")


@pytest.mark.parametrize("wire", [False, True], ids=["terminal", "json"])
def test_cli_escapes_view_name(wire, cli, model, revit):
    """Mutations: suppress CLI tool events, print raw controls, or escape the name sent to Revit."""
    revit.handler = model_handler(views=("Level 1", ODD_NAME))
    model.script("planner", tool_turn(("open_view", {"name": ODD_NAME})))
    result = cli("run", "Switch views", "--confirm", "ask", *(["--json"] if wire else []), stdin="yes\n", tty=True)
    assert result.code == 0 and activations(revit) == [{"name": ODD_NAME}]
    assert ODD_NAME not in result.out and "\x1b[31m" not in result.out
    if wire:
        assert_tool_pair(data(result.events, "tool"), {"name": ODD_NAME})
        card, = data(result.events, "spec")
        assert card["card"].splitlines()[0] == "Activate view: " + ODD_SHOWN
        assert data(result.events, "execution")[0]["view_name"] == ODD_NAME
    else:
        assert "tool open_view " in result.out
        assert "Activate view: " + ODD_SHOWN in result.out.splitlines()
        assert "Active view: " + ODD_SHOWN in result.out.splitlines()


def test_unattended_open_view(cli, model, revit):
    """Mutation: treat a UI-only activation as a direct read or let --yes approve it."""
    model.script("planner", tool_turn(OPEN))
    result = cli("run", "--yes", "--json", "Switch views")
    assert result.code == 6 and "lean_needs_person" in result.err
    assert data(result.events, "spec") and not data(result.events, "execution") and not activations(revit)


def test_two_view_proposals(harness, runner, model, revit):
    """Mutation: omit open_view from the existing one-proposal-per-message check."""
    model.script("planner", tool_turn(OPEN, ("open_view", {"name": "Level 1"})))
    h = harness()
    events = runner.run(h.collect(h.message, h.session(), "Switch views"))
    assert data(events, "error")[0]["feature"] == "more than one write in one message"
    assert not data(events, "spec") and not activations(revit)


@pytest.mark.anyio
async def test_app_server_view_events_and_stale_card(pipe, revit):
    """Mutations: drop app-server notifications or exclude the view name from the card ID."""
    async with pipe([tool_turn(("open_view", {"name": "Level 1"})), tool_turn(OPEN)], "--approvals", "person") as peer:
        sid = await initialize(peer, "person")
        async def propose():
            return (await peer.request("turn/start", threadId=sid, text="Switch views"))["result"]["card"]["card_id"]
        first, second = await propose(), await propose()
        assert first != second
        assert_tool_pair([f["params"]["data"] for f in peer.events if f["params"].get("event") == "tool"], OPEN[1])
        rejected = await peer.request("approval/respond", threadId=sid, decision="approve", cardId=first)
        assert rejected["error"]["data"]["code"] == "card_changed" and not activations(revit)
        done = await peer.request("approval/respond", threadId=sid, decision="approve", cardId=second)
        receipt, = [f["params"]["data"] for f in peer.events if f["params"].get("event") == "execution"]
        assert receipt == done["result"]["execution"] and receipt["success"] and activations(revit) == [OPEN[1]]


@pytest.mark.parametrize("mode", ["unknown", "candidates", "unlisted", "method_not_found", "exception"])
def test_view_errors_reach_designer_and_next_model_turn(mode, harness, runner, model, revit, monkeypatch):
    """Mutations: replace the native error, drop candidates, or let an unsupported command crash."""
    h = harness()
    session = h.session()
    missing = ODD_NAME if mode == "unknown" else "Roof plan"
    unknown = f"View '{missing}' not found"
    candidates = ["Roof framing", ODD_NAME]
    original = revit.handler

    def missing_method(request):
        if mode == "unlisted" and request["method"] == "get_bridge_capabilities":
            return revit.ok(request["id"], {"methods": []})
        if mode == "method_not_found" and request["method"] == "activate_view_in_revit":
            return revit.error(request["id"], -32601, "Method not found")
        return original(request)

    async def port_reply(name):
        if mode == "exception":
            raise MethodUnavailable("activate_view_in_revit")
        return {"error": unknown, "candidates": candidates}

    revit.handler = missing_method
    if mode in ("exception", "candidates"):
        monkeypatch.setattr(h.ports.revit, "open_view", port_reply)
    model.script("planner", tool_turn(("open_view", {"name": missing})), text_turn("OK"))
    runner.run(h.collect(h.message, session, "Open the roof plan"))
    done = runner.run(h.collect(h.confirm, session))
    receipt, = data(done, "execution")
    report, = data(done, "token")
    assert receipt["success"] is False and not h.pending(session)
    if mode in ("unknown", "candidates"):
        shown = ODD_SHOWN if mode == "unknown" else missing
        assert unknown in receipt["error"] and f"View '{shown}' not found" in report
    else:
        assert receipt["error"] == "unsupported_addin" and "This add-in cannot switch views; switch in Revit." in report
    if mode == "candidates":
        assert receipt["candidates"] == candidates and "Roof framing" in report and ODD_SHOWN in report
    runner.run(h.collect(h.message, session, "What happened?"))
    block = json.loads(model.requests[-1]["messages"][-1]["content"].split("\n\n", 1)[1])
    assert report in block["last_execution"] and block["project"]["active_view"]["name"] == "Level 1"


@pytest.mark.parametrize("args", [{}, {"name": "\n "}, {"name": 2}, {"name": "Level 2", "other": True}])
def test_invalid_view_arguments_are_repairable(args, harness, runner, model, revit):
    """Mutation: accept empty, non-string, or extra arguments or end the turn on a bad call."""
    model.script("planner", tool_turn(("open_view", args)), tool_turn(OPEN))
    h = harness()
    events = runner.run(h.collect(h.message, h.session(), "Activate the second floor plan"))
    assert [e["status"] for e in data(events, "tool")] == ["running", "error", "running", "ok"]
    assert data(events, "spec")[0]["card"] == "Activate view: Level 2" and not activations(revit)


def test_next_turn_refreshes_view_and_look(harness, runner, model, monkeypatch, tmp_path):
    """Mutation: reuse the previous snapshot, replay the old image, or reuse a capture across turns."""
    monkeypatch.setenv("LLM_API_KEY", FAKE_KEY)
    h = harness()
    h.ports = replace(h.ports, models=FileModels(parse_models(library(), tmp_path / "models.yml")))
    captures = []

    async def capture():
        revit = h.ports.revit
        snap = await revit.snapshot_now(await revit.client(), [])
        captures.append(snap.active_view.name)
        return {"png_base64": IMAGE["data"], "width": 1, "height": 1}

    monkeypatch.setattr(h.ports.revit, "capture_active_view", capture)
    session = h.session()
    model.script("planner", tool_turn(("look", {})), tool_turn(OPEN), tool_turn(("look", {})), text_turn("Done"))
    first = runner.run(h.collect(h.message, session, "Inspect this view and switch to the second floor plan"))
    assert data(first, "look") and data(first, "spec")
    runner.run(h.collect(h.confirm, session))
    second = runner.run(h.collect(h.message, session, "Inspect the current view"))
    assert data(second, "look") and captures == ["Level 1", "Level 2"]
    fresh = model.requests[2]["messages"]
    assert IMAGE["data"] not in str(fresh) and IMAGE["data"] in str(model.requests[1]["messages"])
    assert json.loads(fresh[-1]["content"].split("\n\n", 1)[1])["project"]["active_view"]["name"] == "Level 2"


def test_view_switch_keeps_only_matching_selection_attribution(harness, runner, model, selection, propose):
    """Mutation: attribute a changed selection to the assistant, or mix the view into the membership digest."""
    h = harness()
    session = h.session()
    propose(h, session, "select_by_filter", FILTER)
    runner.run(h.collect(h.confirm, session))
    model.script("planner", tool_turn(OPEN))
    runner.run(h.collect(h.message, session, "Switch views"))
    runner.run(h.collect(h.confirm, session))
    assert propose(h, session)["spec"]["selection"]["set_by"] == {"tool": "select_by_filter", "count": 2}
    selection.update(ids=["101"], count=1)
    assert "set_by" not in propose(h, session)["spec"]["selection"]


@pytest.mark.anyio
async def test_mcp_existing_confirmation_prompts_for_the_view(server, model, revit, monkeypatch):
    """Mutation: require a pack lookup to render a native command's approval prompt."""
    revit.handler = model_handler(views=("Level 1", ODD_NAME))
    model.script("planner", tool_turn(("open_view", {"name": ODD_NAME})))
    prompts = []

    async def approve(ctx, params):
        prompts.append(params.message)
        return types.ElicitResult(action="accept", content={"yes": True})

    host = server("ask")

    def unexpected_pack(spec):
        pytest.fail("A native view command has no pack")

    monkeypatch.setattr(host.h.ports.revit, "pack_for", unexpected_pack)
    async with connect(host, approve) as client:
        pending = await call(client, "request", message="Switch views")
        assert not activations(revit)
        done = await call(client, "confirm", session_id=pending["session_id"])
        assert prompts == [pending["card"]["card"]] and prompts[0].splitlines()[0] == "Activate view: " + ODD_SHOWN
        assert done["execution"]["success"] and activations(revit) == [{"name": ODD_NAME}]


def test_open_view_release_notes_and_tool_list():
    """Mutation: remove open_view from the 0.1.2 Added section or README tool list."""
    root = Path(__file__).resolve().parents[1]
    notes = (root / "CHANGELOG.md").read_text(encoding="utf-8").split("## [0.1.2]", 1)[1].split("\n## ", 1)[0]
    assert "open_view" in notes.split("### Added", 1)[1].split("\n### ", 1)[0]
    assert "open_view(name)" in (root / "README.md").read_text(encoding="utf-8")
