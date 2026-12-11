"""Named view activation through the planner, designer approval and native add-in."""
import asyncio
import json
import threading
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
from tests.test_mcp_server import approval_options, anyio_backend, call, connect, server
from tests.test_turn_context import IMAGE, collect, library


OPEN = ("open_view", {"name": "Level 2"})
LIST = ("query", {"kind": "views", "args": {"type": "FloorPlan", "name_contains": "2"}})
ODD_NAME = "Plan\n\x1b[31mEast"
ODD_SHOWN = r"Plan\n\u001b[31mEast"
SWITCH_HINT = "This add-in cannot switch views; switch in Revit."
VIEW_FIELDS = {"view_id": 2, "view_name": "Level 2", "view_type": "FloorPlan"}


def activations(fake):
    return [r["params"] for r in fake.requests if r["method"] == "activate_view_in_revit"]


def assert_tool_pair(events, args):
    rows = [e for e in events if e["name"] == "open_view"]
    assert [e["status"] for e in rows] == ["running", "ok"]
    assert rows[0]["id"] == rows[1]["id"]
    assert all(e["args"] == args and e["role"] == "planner" for e in rows)


def propose_view(h, session, runner, model, name="Level 2"):
    model.script("planner", tool_turn(("open_view", {"name": name})))
    card, = data(runner.run(h.collect(h.message, session, "Switch views")), "spec")
    return card


def assert_ambiguous_view_guidance(text):
    text = " ".join(text.lower().split())
    for phrase in ("case-insensitively", "refuses a name shared by multiple views", "floor plan",
                   "ceiling plan", "level 1", "which views share the name", "switch in revit or rename one",
                   "not retry the same name"):
        assert phrase in text


def test_embed_switch_by_listed_name(runner, harness, model, revit, monkeypatch):
    """Mutations: take a third request between lookup and card, skip approval, use run_pack,
    ignore scope/ledger, or lose embed events/guidance."""
    h = harness()
    port = h.ports.revit
    assert callable(embed.RevitPort.open_view)
    open_native = port.open_view

    async def legacy_open(name):
        return await open_native(name)

    monkeypatch.setattr(port, "open_view", legacy_open)
    monkeypatch.setattr(port, "scope", "test-device")
    monkeypatch.setattr(port, "host", "test-host")
    service = embed.Service(h, embed.Approvals("person"))
    sid = runner.run(service.thread_start())["thread_id"]
    model.script("planner", tool_turn(LIST), tool_turn(OPEN))
    events = runner.run(collect(service.turn_start(sid, "Switch to the second floor plan")))
    names = [row["name"] for row in json.loads(model.requests[1]["messages"][-1]["content"])["items"]]
    assert names == ["Level 2"] and len(model.requests) == 2
    planner = model.requests[0]
    prompt = planner["messages"][0]["content"]
    assert "switch views, use open_view(name)" in prompt
    assert_ambiguous_view_guidance(prompt)
    assert "runs inside a transaction. It cannot change the active view or open or close documents" in prompt
    tool, = [t["function"] for t in planner["tools"] if t["function"]["name"] == "open_view"]
    assert tool["parameters"] == {"type": "object", "properties": {"name": {"type": "string"}},
                                  "required": ["name"], "additionalProperties": False}
    assert all(s in tool["description"] for s in ("query(kind='views')", "unless the designer gave an exact name",
                                                 "use ask", "Never guess"))
    assert_tool_pair([e["data"] for e in events if e["event"] == "tool"], OPEN[1])
    card = events[-1]["data"]["card"]
    assert card["card"] == "Activate view: Level 2" and card["run_reason"] == "lean_needs_person"
    assert service.awaiting_designer(sid) and not activations(revit) and not port.gate._tokens
    read, = port.ledger.recent()
    assert (read["action"], read["host"], read["scope"], read["confirmed_by"]) == (
        "dry_run", "test-host", "test-device", None)
    assert read["success"] and read["result_summary"]["rolled_back"]
    async def open_after_redemption(name):
        issued, = port.gate._tokens.values()
        assert issued.used_at and issued.scope == port.scope
        return await open_native(name)

    monkeypatch.setattr(port, "open_view", open_after_redemption)
    before = len(revit.requests)
    done = runner.run(collect(service.approval_respond(sid, "approve", card["card_id"])))
    receipt, = [e["data"] for e in done if e["event"] == "execution"]
    assert receipt["success"] and receipt["view_name"] == "Level 2" and receipt["view_type"] == "FloorPlan"
    assert [r["method"] for r in revit.requests[before:]] == ["activate_view_in_revit"]
    assert activations(revit) == [OPEN[1]] and not service.awaiting_designer(sid)
    row, = [r for r in port.ledger.recent() if r["action"] == "open_view"]
    assert (row["id"], row["tool"], row["confirmed_by"], row["host"], row["scope"], row["params"]) == (
        receipt["evidence_id"], "open_view", "host:ui-only", "test-host", "test-device", OPEN[1])
    token, = port.gate._tokens.values()
    assert token.used_at and token.spec_hash == card["card_id"]
    assert token.projection_hash == projection_hash({"kind": "open_view", "name": "Level 2"})
    assert token.card.startswith(card["card"] + "\n")


@pytest.fixture(params=[False, True], ids=["by-name", "by-id"])
def view_approval(harness, runner, model, request):
    h = harness()
    service = embed.Service(h, "person")
    sid = runner.run(service.thread_start())["thread_id"]
    if request.param:
        model.script("planner", tool_turn(LIST), tool_turn(("open_view", {"view_id": 2})))
    else:
        model.script("planner", tool_turn(OPEN))
    frames = runner.run(collect(service.turn_start(sid, "Switch views")))
    return h.ports.revit, service, sid, frames[-1]["data"]["card"]


def test_unreachable_view_can_retry_same_approval(view_approval, runner, monkeypatch, revit):
    """Mutation: consume before reaching Revit, including retiring a prematurely issued token."""
    port, service, sid, card = view_approval

    async def unreachable():
        raise embed.ApiError(503, "revit_unreachable")

    def approve():
        return runner.run(collect(service.approval_respond(sid, "approve", card["card_id"])))

    with monkeypatch.context() as patch:
        patch.setattr(port, "client", unreachable)
        failed = approve()
    assert failed[-1]["data"]["code"] == "revit_unreachable"
    assert runner.run(service.thread_status(sid))["card"] == card
    assert not port.gate._tokens and not activations(revit)
    assert [r["action"] for r in port.ledger.recent()] == ["dry_run"]
    assert all(frame["event"] != "execution" for frame in failed)
    assert approve()[-1]["data"]["execution"]["success"] is True
    args = {"view_id": 2} if "view_id" in card["spec"]["action"] else OPEN[1]
    assert activations(revit) == [args] and not service.has_pending_card(sid)


@pytest.mark.parametrize("legacy", ["absent", "noncallable", "protocol-stub"])
def test_legacy_port_skips_tool_and_token(legacy, harness, runner, model, revit, monkeypatch):
    """Mutations: advertise an unimplemented method, accept its proposal, or spend an existing card."""
    h = harness()
    session = h.session()
    card = propose_view(h, session, runner, model)
    port = h.ports.revit
    if legacy == "absent":
        monkeypatch.delattr(type(port), "open_view")
    elif legacy == "noncallable":
        monkeypatch.setattr(port, "open_view", False)
    else:
        monkeypatch.setattr(type(port), "open_view", embed.RevitPort.open_view)

    done = runner.run(h.collect(h.confirm, session, expected=card["card_id"],
                                on_write_start=lambda: pytest.fail("no write was available")))
    receipt, = data(done, "execution")
    assert receipt["error"] == "unsupported_addin" and receipt["success"] is False
    assert SWITCH_HINT in data(done, "token")[0] and h.pending(session) == card["spec"]
    # A model can still send an unadvertised tool call.
    model.script("planner", tool_turn(OPEN), text_turn("Switch in Revit."))
    events = runner.run(h.collect(h.message, h.session(), "Switch views"))
    request = model.requests[-1]
    assert "open_view" not in {tool["function"]["name"] for tool in request["tools"]}
    assert "open_view" not in request["messages"][0]["content"]
    assert SWITCH_HINT in data(events, "tool")[-1]["error"] and not data(events, "spec")
    assert not port.gate._tokens and not activations(revit)


@pytest.mark.parametrize("reply, success, error", [
    ([], False, "bad_reply"), ({}, False, "bad_reply"),
    ({"success": True}, False, "bad_reply"), ({"error": ""}, False, ""),
    (VIEW_FIELDS | {"error": ""}, False, ""),
    ({k: v for k, v in VIEW_FIELDS.items() if k != "view_id"}, False, "bad_reply"),
    (VIEW_FIELDS | {"view_name": None}, False, "bad_reply"),
    (VIEW_FIELDS | {"view_type": None}, False, "bad_reply"),
    (VIEW_FIELDS, True, None), (VIEW_FIELDS | {"error": None}, True, None),
], ids=["non-object", "empty", "bare-success", "empty-error", "fields-with-error", "missing-id",
        "null-name", "null-type", "absent-error", "null-error"])
def test_bridge_view_reply(reply, success, error, harness, runner, model, monkeypatch):
    """Mutations: assume a dict, treat falsy errors as success, or omit a bridge success field."""
    h = harness()
    session = h.session()
    propose_view(h, session, runner, model)

    async def port_reply(name):
        return reply

    monkeypatch.setattr(h.ports.revit, "open_view", port_reply)
    done = runner.run(h.collect(h.confirm, session))
    receipt, = data(done, "execution")
    assert receipt["success"] is success and receipt.get("error") == error
    assert ("Active view: Level 2" in data(done, "token")[0]) is success


def test_engine_refuses_unattended_view(harness, runner, model, revit):
    """Mutation: bypass the engine's unattended guard for open_view, leaving the CLI guard intact."""
    h = harness()
    session = h.session()
    card = propose_view(h, session, runner, model)
    with pytest.raises(embed.ApiError) as refused:
        runner.run(h.collect(h.confirm, session, unattended=True))
    assert (refused.value.status, refused.value.payload["error"]) == (422, "lean_needs_person")
    assert h.pending(session) == card["spec"] and not h.ports.revit.gate._tokens and not activations(revit)


def test_interrupt_during_view_switch_keeps_receipt(view_approval, runner, revit):
    """Mutation: omit on_write_start or delay it until after the native command returns."""
    port, service, sid, card = view_approval
    received, release = threading.Event(), threading.Event()
    original = revit.handler

    def hold_switch(request):
        if request["method"] == "activate_view_in_revit":
            received.set()
            assert release.wait(5)
        return original(request)

    async def interrupt():
        approval = asyncio.create_task(collect(service.approval_respond(sid, "approve", card["card_id"])))
        try:
            assert await asyncio.to_thread(received.wait, 5)
            interrupted = await service.turn_interrupt(sid)
        finally:
            release.set()
            frames = await approval
        assert interrupted == {"interrupted": False}
        receipt, = [f["data"] for f in frames if f["event"] == "execution"]
        assert frames[-1]["data"]["execution"] == receipt and receipt["success"] is True
        row, = [r for r in port.ledger.recent() if r["action"] == "open_view"]
        args = {"view_id": 2} if "view_id" in card["spec"]["action"] else OPEN[1]
        assert receipt["evidence_id"] == row["id"] and activations(revit) == [args]

    revit.handler = hold_switch
    runner.run(interrupt())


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


@pytest.mark.parametrize("by_id", [False, True])
def test_unattended_open_view(by_id, cli, model, revit):
    """Mutation: treat a UI-only activation as a direct read or let --yes approve it."""
    if by_id:
        model.script("planner", tool_turn(LIST), tool_turn(("open_view", {"view_id": 2})))
    else:
        model.script("planner", tool_turn(OPEN))
    result = cli("run", "--yes", "--json", "Switch views")
    assert result.code == 6 and "lean_needs_person" in result.err
    assert data(result.events, "spec") and not data(result.events, "execution") and not activations(revit)


@pytest.mark.parametrize("names, previews", [
    ((" Level 2", "Level 2 "), (r"\s{1}Level 2", r"Level 2\s{1}")),
    (("x" * 199 + "\n" + "a" * 800, "x" * 199 + "\n" + "b" * 800),
     ("x" * 199 + " ... (1000 characters)",) * 2),
], ids=["edge-spaces", "same-preview"])
def test_view_name_preview_preserves_raw_identity(names, previews, harness, runner, model, revit):
    """Mutations: hide edge spaces, split an escape, drop the cap/count, or hash/send the displayed head."""
    h = harness()
    session = h.session()
    revit.handler = model_handler(views=("Level 1", *names))
    cards = [propose_view(h, session, runner, model, name) for name in names]
    assert cards[0]["card_id"] != cards[1]["card_id"]
    for card, preview, name in zip(cards, previews, names):
        assert card["card"] == "Activate view: " + preview
        assert card["spec"]["action"] == {"kind": "open_view", "name": name}
        assert card["card_id"] == projection_hash(card["spec"])
    done = runner.run(h.collect(h.confirm, session, expected=cards[1]["card_id"]))
    assert data(done, "execution")[0]["success"] is True and activations(revit) == [{"name": names[1]}]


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
    at_proposal = model_handler(views=("Level 1", missing))

    def missing_method(request):
        if mode == "unlisted" and request["method"] == "get_bridge_capabilities":
            return revit.ok(request["id"], {"methods": []})
        if mode == "method_not_found" and request["method"] == "activate_view_in_revit":
            return revit.error(request["id"], -32601, "Method not found")
        if request["method"] == "dry_run_code_in_revit":
            return at_proposal(request)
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
        assert f"View '{shown}' not found" in receipt["error"] and f"View '{shown}' not found" in report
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
@pytest.mark.parametrize("by_id", [False, True])
async def test_mcp_existing_confirmation_prompts_for_the_view(by_id, server, model, revit, monkeypatch):
    """Mutation: require a pack lookup to render a native command's approval prompt."""
    revit.handler = model_handler(views=("Level 1", ODD_NAME))
    args = {"view_id": 2} if by_id else {"name": ODD_NAME}
    if by_id:
        model.script("planner", tool_turn(("query", {"kind": "views", "args": {}})))
    model.script("planner", tool_turn(("open_view", args)))
    prompts = []

    async def approve(ctx, params):
        prompts.append(params.message)
        return types.ElicitResult(action="accept", content={"decision": "once"})

    host = server("ask")

    def unexpected_pack(spec):
        pytest.fail("A native view command has no pack")

    monkeypatch.setattr(host.h.ports.revit, "pack_for", unexpected_pack)
    async with connect(host, approve) as client:
        pending = await call(client, "request", message="Switch views")
        assert not activations(revit)
        done = await call(client, "confirm", session_id=pending["session_id"])
        title = "Activate view: " + ("id 2, FloorPlan - " if by_id else "") + ODD_SHOWN
        # The designer's prompt is the card without the line that tells the agent which tool to call.
        shown = pending["card"]["card"].splitlines()
        assert "harness_confirm" in shown[-1] and prompts == [chr(10).join(shown[:-1])] and shown[0] == title
        assert done["execution"]["success"] and activations(revit) == [args]


def test_open_view_release_notes_and_tool_list():
    """Mutations: drop the tool or ambiguous-name guidance, or omit a 0.1.2 Changed compatibility note."""
    root = Path(__file__).resolve().parents[1]
    notes = (root / "CHANGELOG.md").read_text(encoding="utf-8").split("## [0.1.2]", 1)[1].split("\n## ", 1)[0]
    assert "open_view" in notes.split("### Added", 1)[1].split("\n### ", 1)[0]
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "open_view(name)" in readme
    assert_ambiguous_view_guidance(readme)
    changed = " ".join(notes.split("### Changed", 1)[1].split("\n### ", 1)[0].split())
    for phrase in ("`RevitPort`", "`revit_harness.embed`", "async open_view(name) -> dict",
                   "offers the tool only when the port implements the method",
                   'action: {"kind": "open_view", "name": ...}', "with no `tool`",
                   "`revit-bridge` writes the ledger entry for a view switch", "omits the approver's identity"):
        assert phrase in changed


@pytest.mark.anyio
async def test_mcp_the_designer_can_stop_being_asked_for_one_tool(server, model, revit):
    """The grant is the designer's answer in the client's prompt. Mutations: grant on a refusal,
    grant every tool on a tool choice (P7), keep no limit on runs, or hide the grant from status."""
    from revit_harness import mcp_server
    from tests.fake_revit import WALL

    revit.handler = model_handler(views=("Level 1", "Level 2"))
    asked, answers = [], [{"decision": "decline"}, {"decision": "tool"}]

    async def answer(ctx, params):
        asked.append(params)
        return types.ElicitResult(action="accept", content=answers.pop(0) if answers else {"decision": "once"})

    async def switch(client):
        model.script("planner", tool_turn(("open_view", {"name": "Level 2"})))
        pending = await call(client, "request", message="Switch views")
        return await call(client, "confirm", session_id=pending["session_id"])

    host = server("ask")
    async with connect(host, answer) as client:
        assert (await switch(client))["confirm"]["reason"] == "declined" and not host.grants
        assert (await switch(client))["execution"]["success"] and host.grants == {"open_view"}
        assert (await call(client, "status"))["session_grants"] == ["open_view"]
        tool_option = next(o for o in asked[-1].requested_schema["properties"]["decision"]["oneOf"] if o["const"] == "tool")
        assert "derived" not in tool_option["title"]
        assert "tool" in approval_options(asked[0]) and len(asked) == 2
        for _ in range(mcp_server.MAX_GRANTED_RUNS):  # no prompt while the grant lasts
            assert (await switch(client))["execution"]["success"]
        assert len(asked) == 2 and (await call(client, "status"))["session_grants"] == ["open_view"]
        assert (await switch(client))["execution"]["success"] and len(asked) == 3  # asked again after the limit
        # A card with values the model chose is always shown, and offers no grant.
        model.script("planner", tool_turn(("run", {"tool": "create_wall", "params": WALL, "task": "One wall"})))
        wall = await call(client, "request", message="Build one wall.")
        answers.append({"decision": "once"})
        assert (await call(client, "confirm", session_id=wall["session_id"]))["execution"]["success"]
        assert "tool" not in approval_options(asked[-1]) and host.grants == {"open_view"}
    assert len(activations(revit)) == mcp_server.MAX_GRANTED_RUNS + 2


@pytest.mark.anyio
async def test_mcp_the_designer_can_grant_every_tool_but_not_deletions(server, model, revit):
    """Mutations: run a model-chosen card unseen without the wide grant, let the wide grant cover an
    excluded tool, keep no run limit, or take the grant from a refusal."""
    from revit_harness import mcp_server
    from tests.fake_revit import WALL
    from tests.test_command_line import writes

    asked, answers = [], [{"decision": "decline"}, {"decision": "all"}]

    async def answer(ctx, params):
        asked.append(params)
        return types.ElicitResult(action="accept", content=answers.pop(0) if answers else {"decision": "once"})

    async def wall(client):
        model.script("planner", tool_turn(("run", {"tool": "create_wall", "params": WALL, "task": "One wall"})))
        pending = await call(client, "request", message="Build one wall.")
        return await call(client, "confirm", session_id=pending["session_id"])

    host = server("ask")
    async with connect(host, answer) as client:
        assert (await wall(client))["confirm"]["reason"] == "declined" and not host.grants
        offered = approval_options(asked[0])
        assert "all" in offered and "tool" not in offered  # the model chose these values
        assert (await wall(client))["execution"]["success"] and host.grants == {mcp_server.ALL_TOOLS}
        # The fake returns one element id for every wall, so a later receipt may fail validation;
        # what matters is that the write is sent without a prompt.
        assert "execution" in await wall(client) and len(asked) == 2 and len(writes(revit)) == 2
        assert host.granted_runs == 1 and (await call(client, "status"))["session_grants"] == ["*"]
        host.granted_runs = mcp_server.MAX_GRANTED_RUNS  # at the limit the designer is asked again
        assert "execution" in await wall(client) and len(asked) == 3
        assert "all" in approval_options(asked[-1])
    assert not host.grantable(None, "delete_elements") and host.grantable(None, "create_wall")
    for mode in ("auto", "client", "never"):
        assert not server(mode).grantable(None, "create_wall")


@pytest.mark.anyio
async def test_a_grant_covers_only_cards_the_harness_can_vouch_for(server, monkeypatch):
    """Mutations: treat a value found in the request text or chosen by the model as traceable,
    grant an excluded tool, grant a structured call, or grant outside ask mode."""
    from types import SimpleNamespace as NS

    from revit_harness import mcp_server

    def card(*bindings):
        return NS(parameters=[NS(source=source, evidence=evidence) for source, evidence in bindings],
                  selection=NS(set_by=None))

    own = card(("default", "default:create_wall"), ("tool", "tool:current_selection"))
    assert mcp_server.traceable(own)
    for source, evidence in (("designer", "literal:3000"), ("preference", "preference:model_choice"),
                             ("preference", "preference:sketch_match"), ("tool", ""), ("tool", "choice:level")):
        assert not mcp_server.traceable(card(("default", "default:create_wall"), (source, evidence)))
    host = server("ask")
    assert host.grantable(own, "create_wall") and not host.grantable(own, "Delete_Elements")
    assert not host.grantable(own, "create_wall", structured=True)
    assert not host.grantable(card(("preference", "preference:model_choice")), "create_wall")
    assert not host.grantable(card(("designer", "literal:3000")), "create_wall")
    for mode in ("auto", "client", "never"):
        assert not server(mode).grantable(own, "create_wall")
    monkeypatch.setenv("AUTO_RUN_EXCLUDE", "no_such_tool")
    assert not server("ask").grantable(own, "create_wall")
