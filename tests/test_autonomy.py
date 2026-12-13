"""Client no-ask policies never count as a designer's reply."""
import pytest

from revit_harness import cli, engine, mcp_server
from revit_harness.errors import ApiError
from tests.fake_model import FAKE_KEY, text_turn, tool_turn
from tests.fake_revit import WALL, model_handler
from tests.test_chat_approval import asked
from tests.test_clients import GRID_CALL
from tests.test_grants_and_review import identities
from tests.test_mcp_route import grid_card
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, DERIVED, REJECT, REVIEW, brief, monitored, reply
from tests.test_write_batch import card_ids, entries, floors
from tests.test_write_code import ARGS, LEVELS_UNCHANGED, call, checked, compiling, level_counts, ran

pytestmark = pytest.mark.anyio
POLICY = '"Never ask the user for approval."'
AUTO = {"designer_decision": "autonomy", "designer_reply": POLICY}
IDENTITY = "agent:mcp-autonomy"


@pytest.mark.parametrize("options,why", [
    (None, "monitor"), ({"no_autonomy": True}, "--no-autonomy"),
    ({"no_chat_approval": True}, "--no-chat-approval"), ({"no_chat_grant": True}, "--no-chat-grant"),
    ({"route": "delegate"}, "direct"), ({"mode": "auto"}, "ask"),
    ({"mode": "client"}, "ask"), ({"mode": "never"}, "ask"),
])
async def test_owner_route_and_monitor_gate(server, monitored, model, options, why):
    host = server() if options is None else monitored(**options)
    async with connect(host) as client:
        access = (await call(client, "status"))["autonomy_access"]
        assert not access["allowed"] and why in access["why"]
        if host.chat_approval:
            card = await call(client, "call", **GRID_CALL)
            ids = asked(card)
            assert card["autonomy"] == access and mcp_server.AUTONOMY_HELP in card["next"]
        else:
            ids = card_ids(await grid_card(client, model))
        refused = await call(client, "confirm", **ids, **AUTO)
        assert refused["code"] == "autonomy_unavailable" and refused["autonomy"] == access
        assert card_ids(await call(client, "status", session_id=ids["session_id"])) == ids
    assert not identities()


def test_owner_flag(capsys):
    assert cli.main(["mcp", "--no-autonomy", "--print-instructions"]) == 0
    assert "ask_in_chat" in capsys.readouterr().out


async def test_first_plain_later_derived_and_renewal(monitored, model, monkeypatch, revit):
    host = monitored()
    diagnostics = []
    monkeypatch.setattr(host.output, "diagnostic", diagnostics.append)
    model.turns.extend([reply(**APPROVE)] * 3)
    async with connect(host) as client, connect(host) as other:
        card = await call(client, "call", **GRID_CALL)
        ids = asked(card)
        assert card["autonomy"]["allowed"] and mcp_server.AUTONOMY_HELP in card["next"]
        assert (await call(other, "confirm", **ids, **AUTO))["code"] == "invalid_args"
        done = await call(client, "confirm", **ids, **dict(AUTO, designer_reply=POLICY + FAKE_KEY))
        assert done["execution"]["success"] and done["monitor_reviewed"] and done["autonomous"]
        data = brief(model.requests[0])
        assert data["operation"] == "review" and "policy" not in data
        assert POLICY not in str(model.requests[0])
        assert ("The server's owner allows the agent to proceed without asking the designer. "
                "Do not judge whether approval was given. Judge only the change.") in model.requests[0]["messages"][0]["content"]
        assert not {"chat_approved", "designer_reply"} & done.keys()
        assert done["autonomy_policy"] == POLICY + "[redacted]" and done["monitor_reason"] == APPROVE["reason"]
        assert data["tool"] == GRID_CALL["tool"] and data["parameters"]
        status = await call(client, "status")
        assert status["grant_scope"] == "autonomy" and not host.project_grants.entries()
        assert (await call(other, "status"))["grant_scope"] == "none"
        assert "chat_approved" not in status
        assert "autonomy" not in status and status["autonomy_access"]["allowed"]
        row, = status["autonomy_runs"]
        assert row["autonomy_policy"] == done["autonomy_policy"] and row["monitor_reason"] == done["monitor_reason"]
        assert status["monitor_reviewed"][0]["reason"] == APPROVE["reason"]
        assert mcp_server.AUTONOMY_NOTICE in diagnostics and not any("designer's reply" in s for s in diagnostics)
        assert not host.granted_runs
        plain = await call(client, "call", tool="create_wall", params=WALL)
        assert plain["autonomous"] and len(model.requests) == 1 and host.granted_runs == 1
        host.granted_runs = mcp_server.MAX_GRANTED_RUNS - 1
        revit.handler = model_handler()
        reviewed = await call(client, "call", **DERIVED)
        assert reviewed["monitor_reviewed"] and "policy" not in brief(model.requests[1])
        assert (await call(client, "status"))["grant_scope"] == "none"
        ids = asked(await call(client, "call", **GRID_CALL))
        assert (await call(client, "confirm", **ids, **AUTO))["monitor_reviewed"]
        assert len(model.requests) == 3 and not host.granted_runs and not host.agent_reviewed
    assert identities() == [IDENTITY] * 4


@pytest.mark.parametrize("later", [True, False])
@pytest.mark.parametrize("reject", [True, False])
async def test_monitor_failure_needs_personal_answer(monitored, model, later, reject):
    host = monitored()
    if later:
        model.turns.append(reply(**APPROVE))
    model.turns.extend([reply(**REJECT)] if reject else [text_turn("No verdict")] * 2)
    async with connect(host) as client:
        ids = asked(await call(client, "call", tool="create_wall", params=WALL))
        held = await call(client, "confirm", **ids, **AUTO)
        if later:
            held = await call(client, "call", **DERIVED)
            ids = card_ids(held)
        assert "ask_options" in held["next"] and "designer" in held["next"]
        assert held["autonomy"]["allowed"] is not reject
        assert [o["decision"] for o in held["ask_options"]] == ["once", "decline"]
        if reject:
            assert held["code"] == "monitor_rejected" and held["reason"] == REJECT["reason"]
        else:
            assert held["monitor"] == "unavailable" and held["monitor_cause"] == "malformed"
        for attempt in (REVIEW, AUTO if reject else dict(AUTO, designer_reply="different policy")):
            assert card_ids(await call(client, "confirm", **ids, **attempt)) == ids
        assert len(model.requests) == (1 if reject else 2) + later and identities() == [IDENTITY] * later
        assert not host.granted_runs and not host.agent_reviewed
        assert (await call(client, "confirm", **ids, designer_reply="Run once"))["chat_approved"]
        assert identities()[0] == "designer:mcp-chat"


@pytest.mark.parametrize("later", [False, True])
async def test_identical_autonomy_repeat_can_recover_without_renewing_a_later_grant(monitored, model, revit, later):
    host = monitored()
    if later:
        model.turns.append(reply(**APPROVE))
    model.turns.extend([text_turn("No verdict")] * 2 + [reply(**APPROVE)])
    async with connect(host) as client:
        ids = asked(await call(client, "call", tool="create_wall", params=WALL))
        held = await call(client, "confirm", **ids, **AUTO)
        if later:
            revit.handler = model_handler()  # Fresh count delta for the grid.
            held = await call(client, "call", **DERIVED)
            ids = card_ids(held)
        assert held["code"] == "monitor_unavailable" and held["autonomy"]["allowed"]
        assert "repeat harness_confirm" in held["next"]
        assert (await call(client, "confirm", **ids, **REVIEW))["code"] == "monitor_unavailable"
        assert (await call(client, "confirm", **ids, **dict(AUTO, designer_reply="changed")))["code"] == "autonomy_unavailable"
        assert len(model.requests) == 2 + later and held["monitor_cause"] == "malformed"
        done = await call(client, "confirm", **ids, **AUTO)
        assert done["autonomous"] and done["monitor_reviewed"] and done["execution"]["success"]
        assert model.requests[-1] == model.requests[-2] and POLICY not in str(model.requests)
        assert len((await call(client, "status"))["autonomy_runs"]) == 1 + later and host.granted_runs == int(later)
        assert identities() == [IDENTITY] * (1 + later)


async def test_autonomy_repeat_limit_is_per_pending_card(monitored, model):
    host = monitored()
    model.turns.extend([text_turn("No verdict")] * 6 + [reply(**APPROVE)])
    async with connect(host) as client, connect(host) as other:
        ids = asked(await call(client, "call", **GRID_CALL))
        for i in range(3):
            held = await call(client, "confirm", **ids, **AUTO)
            assert held["code"] == "monitor_unavailable" and card_ids(held) == ids
            assert held["autonomy"]["allowed"] == (i < 2)
            assert len(model.requests) == 2 * (i + 1) and not identities()
            if i == 0:
                await call(other, "confirm", **ids)
                assert (await call(other, "confirm", **ids, **AUTO))["code"] == "autonomy_unavailable"
        for _ in range(2):
            blocked = await call(client, "confirm", **ids, **AUTO)
            assert blocked["code"] == "autonomy_unavailable" and "Ask the designer" in blocked["next"]
        assert not identities() and len(model.requests) == 6
        assert (await call(client, "confirm", **ids, designer_reply="Run once"))["chat_approved"]
        next_card = asked(await call(client, "call", tool="create_wall", params=WALL))
        assert (await call(client, "confirm", **next_card, **AUTO))["autonomous"]


async def test_two_timed_out_attempts_leave_a_repeatable_autonomy_ticket(monitored, model, monkeypatch):
    host = monitored(monitor_budget=.15)
    diagnostics = []
    monkeypatch.setattr(host.output, "diagnostic", diagnostics.append)
    model.turns.extend([{"hang": True}, {"hang": True}, reply(**APPROVE)])
    async with connect(host) as client:
        ids = asked(await call(client, "call", **GRID_CALL))
        held = await call(client, "confirm", **ids, **AUTO)
        assert held["code"] == "monitor_unavailable" and held["monitor_cause"] == "timeout"
        assert not identities() and held["usage"][0]["calls"] == 2
        assert len([s for s in diagnostics if "timeout" in s and "characters" in s]) == 2
        assert (await call(client, "confirm", **ids, **AUTO))["monitor_reviewed"]
        assert model.requests[0] == model.requests[1] == model.requests[2]
        assert identities() == [IDENTITY]
        stats = (await call(client, "status"))["monitor"]
        assert (stats["calls"], stats["timeouts"], stats["reasks"], stats["approvals"]) == (3, 2, 1, 1)


async def test_first_and_later_code_require_expect_and_review(monitored, model, level_counts, revit):
    host = monitored()
    model.turns.extend([reply(**APPROVE), reply(**APPROVE)])
    async with connect(host) as client:
        ids = asked(await call(client, "code", **ARGS))
        assert (await call(client, "confirm", **ids, **AUTO))["code"] == "expect_required"
        assert not identities() and not model.requests
        await call(client, "decline", session_id=ids["session_id"])
        ids = asked(await call(client, "call", **GRID_CALL))
        await call(client, "confirm", **ids, **AUTO)
        assert (await call(client, "code", **ARGS))["code"] == "expect_required"
        assert len(checked(revit)) == 1
        done = await call(client, "code", **ARGS, expect=LEVELS_UNCHANGED)
        assert done["monitor_reviewed"] and done["execution"]["success"] and len(ran(revit)) == 1
        assert brief(model.requests[-1])["expect"] == LEVELS_UNCHANGED
    assert identities() == [IDENTITY] * 2


async def test_ordinary_planner_card_and_native_view_each_need_a_verdict(monitored, model):
    host = monitored()
    async with connect(host) as client:
        card = await grid_card(client, model)
        ids = asked(await call(client, "confirm", **card_ids(card)))
        model.turns.append(reply(**APPROVE))
        done = await call(client, "confirm", **ids, **AUTO)
        assert done["monitor_reviewed"] and identities() == [IDENTITY]
        assert brief(model.requests[-1])["designer_request"]
        model.turns.extend([tool_turn(("open_view", {"name": "Level 2"})), reply(**APPROVE)])
        card = await call(client, "request", message="Open Level 2")
        done = await call(client, "confirm", **card_ids(card))
        assert done["monitor_reviewed"] and host.granted_runs == 1
        assert brief(model.requests[-1])["view"]["name"] == "Level 2"


async def test_batch_fresh_then_whole_derived_card(monitored, model, revit):
    floors(revit)
    host = monitored()
    host.granted_runs = mcp_server.MAX_GRANTED_RUNS
    model.turns.extend([reply(**APPROVE)] * 2)
    async with connect(host) as client:
        ids = asked(await call(client, "call", calls=entries()))
        done = await call(client, "confirm", **ids, **AUTO)
        assert done["monitor_reviewed"] and not host.granted_runs
        calls = entries()
        calls[1]["derived"] = ["width"]
        done = await call(client, "call", calls=calls)
        assert done["monitor_reviewed"] and host.granted_runs == 2
        assert [len(brief(r)["entries"]) for r in model.requests] == [2, 2]
    assert identities() == [IDENTITY] * 4


async def test_changed_prompt_and_failed_preflight_cannot_grant(monitored, model, monkeypatch):
    host = monitored()
    model.turns.append(reply(**APPROVE))
    async with connect(host) as client:
        ids = asked(await call(client, "call", **GRID_CALL))
        original = mcp_server.approval_prompt
        monkeypatch.setattr(mcp_server, "approval_prompt", lambda *a, **kw: original(*a, **kw) + "!")
        assert asked(await call(client, "confirm", **ids, **AUTO)) == ids and not model.requests

        def invalid(*args):
            raise ApiError(422, "invalid_spec", "Failed preflight.")

        monkeypatch.setattr(engine, "_validate_card", invalid)
        assert (await call(client, "confirm", **ids, **AUTO))["code"] == "invalid_spec"
        assert (await call(client, "status"))["grant_scope"] == "none"
    assert not host.chat_approved and not identities()


async def test_dsh_parameterless_user_tool_one_confirm(monitored, model, level_counts):
    from tests.test_project_grants import designer

    host = monitored()
    port = host.h.ports.revit
    tool = "make_slab_type"
    body = '// LabelMarker\nreturn document.GetElement(new ElementId(42)).Duplicate("Slab");'
    description = "Duplicate the requested floor type."
    port.store.solidify(name=tool, code=body, description=description)
    model.turns.append(reply(**APPROVE))
    async with designer(host, name="dsh-mcp-client") as client:
        args = {"tool": tool, "params": {}, "task": description}
        proposal = await call(client, "call", **args)
        ids = asked(proposal)
        assert (await call(client, "confirm", **ids, **AUTO))["code"] == "expect_required"
        assert not model.requests and not identities()
        proposal = await call(client, "call", **args, expect=LEVELS_UNCHANGED)
        assert proposal["ask_with"] == "ask_user_question" and "once with this session_id" in proposal["next"]
        assert proposal["card"]["card_id"] != ids["card_id"]
        assert "Expect:" in proposal["text"] and "Expect:" in proposal["card"]["card"]
        done = await call(client, "confirm", **asked(proposal), **AUTO)
        assert done["checks"][0]["passed"] and identities() == [IDENTITY]
        assert done["autonomous"] and "chat_approved" not in done and "designer_reply" not in done
        data = brief(model.requests[0])
        assert data["description"] == description and data["expect"] == LEVELS_UNCHANGED
        assert data["parameters"] == [] and "declared_parameters" not in data
        assert data["flagged"] == [{"line": 2, "literals": ["42"]}]
        assert data["code"] == ["  1: // LabelMarker", '  2: ' + body.splitlines()[1]]
        assert POLICY not in str(model.requests)
        assert (await call(client, "call", **args))["code"] == "expect_required"


@pytest.mark.parametrize("exclude", ["create_grid", "no_such_pack"])
async def test_autonomy_requires_readable_exclusions_and_eligible_tool(monitored, model, monkeypatch, exclude):
    monkeypatch.setenv("AUTO_RUN_EXCLUDE", exclude)
    host = monitored()
    async with connect(host) as client:
        card = await call(client, "call", **GRID_CALL)
        assert not card["autonomy"]["allowed"]
        assert (await call(client, "confirm", **asked(card), **AUTO))["code"] == "autonomy_unavailable"
        assert not model.requests and not identities()


async def test_autonomy_renewal_cannot_refill_another_connection(monitored, model, monkeypatch):
    from tests.test_clients import CONVERSATION

    monkeypatch.setattr(mcp_server, "MAX_GRANTED_RUNS", 1)
    host = monitored()
    model.turns.extend([reply(**APPROVE)] * 2)
    async with connect(host) as personal, connect(host) as agent:
        for client, decision in ((personal, CONVERSATION), (agent, AUTO)):
            ids = asked(await call(client, "call", **GRID_CALL))
            assert "execution" in await call(client, "confirm", **ids, **decision)
            assert "execution" in await call(client, "call", **GRID_CALL)
            assert (await call(client, "status"))["grant_scope"] == "none"
        renewal = asked(await call(agent, "call", **GRID_CALL))
        assert (await call(agent, "confirm", **renewal, **AUTO))["autonomous"]
        assert (await call(agent, "status"))["grant_scope"] == "autonomy"
        assert (await call(personal, "status"))["grant_scope"] == "none"
        asked(await call(personal, "call", **GRID_CALL))


def test_approval_and_background_contracts_are_documented():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    for name in ("CLAUDE.md", "CHANGELOG.md"):
        text = (root / name).read_text(encoding="utf-8").split("## [0.2.0]", 1)[0]
        for term in ("harness_call", "expect", "autonomy_access", "autonomy_runs", "monitor_rejected",
                     "generalize_dry_run", "probe_refused", "dry_run_unavailable", "per connection",
                     "policy quote", "restore", "--no-chat-approval"):
            assert term in " ".join(text.split()), (name, term)


def test_owner_controls_and_save_checks_are_documented():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    readme = (root / "README.md").read_text(encoding="utf-8")
    ask = next(line for line in readme.splitlines() if line.startswith("| `ask` (default)"))
    changes = (root / "CHANGELOG.md").read_text(encoding="utf-8").split("### Added", 1)[1].split("\n##", 1)[0]
    for text in (ask, changes):
        for term in ("autonomy by default", "chat grants", "configured monitor", "--no-autonomy",
                     IDENTITY, "renewal", "save time", "token equality"):
            assert term in " ".join(text.split())
