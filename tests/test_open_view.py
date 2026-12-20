"""Named view activation through the planner, designer approval and native add-in."""
import pytest
from mcp import types
from revit_harness import embed
from tests.fake_model import tool_turn
from tests.test_command_line import cli
from tests.test_engine import data, harness
from tests.test_mcp_server import approval_options, anyio_backend, call, connect, server
OPEN = ("open_view", {"name": "Level 2"})
LIST = ("query", {"kind": "views", "args": {"type": "FloorPlan", "name_contains": "2"}})
def activations(fake):
    return [r["params"] for r in fake.requests if r["method"] == "activate_view_in_revit"]


def propose_view(h, session, runner, model, name="Level 2"):
    model.script("planner", tool_turn(("open_view", {"name": name})))
    card, = data(runner.run(h.collect(h.message, session, "Switch views")), "spec")
    return card


def test_engine_refuses_unattended_view(harness, runner, model, revit):
    """Mutation: bypass the engine's unattended guard for open_view, leaving the CLI guard intact."""
    h = harness()
    session = h.session()
    card = propose_view(h, session, runner, model)
    with pytest.raises(embed.ApiError) as refused:
        runner.run(h.collect(h.confirm, session, unattended=True))
    assert (refused.value.status, refused.value.payload["error"]) == (422, "lean_needs_person")
    assert h.pending(session) == card["spec"] and not h.ports.revit.gate._tokens and not activations(revit)


def test_unattended_open_view(cli, model, revit):
    """Mutation: treat a UI-only activation as a direct read or let --yes approve it."""
    model.script("planner", tool_turn(LIST), tool_turn(("open_view", {"view_id": 2})))
    result = cli("run", "--yes", "--json", "Switch views")
    assert result.code == 6 and "lean_needs_person" in result.err
    assert data(result.events, "spec") and not data(result.events, "execution") and not activations(revit)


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
        assert (await wall(client))["execution"]["success"] and not host.grants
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
