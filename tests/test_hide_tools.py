"""The owner's benchmark catalogue applies to a single MCP host and all its connections."""
import asyncio
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fake_model import text_turn, tool_turn
from tests.fake_revit import WALL
from tests.test_after_review import BODY, CODE, walls
from tests.test_async_calls import collect
from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_grants_and_review import seed
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, brief, monitored, reply
from tests.test_write_code import ARGS, call, compiling, publication


pytestmark = pytest.mark.anyio
HIDDEN = {"create_wall", "create_door"}
FLAGS = ["create_wall,create_door"]


def test_hide_tools_documented():
    for name in ("CLAUDE.md", "README.md", "CHANGELOG.md"):
        assert "--hide-tools" in (Path(__file__).resolve().parents[1] / name).read_text(encoding="utf-8")


def test_hide_tools_cli_validates_before_serving(revit, tmp_path, monkeypatch):
    monkeypatch.delenv("AUTO_RUN_EXCLUDE", raising=False)

    def start(*flags):
        return subprocess.run([sys.executable, "-I", "-m", "revit_harness.cli", "mcp", *flags],
                              cwd=tmp_path, input=b"", capture_output=True, timeout=15)

    bad = start("--hide-tools", "create_wall,bogus_pack")
    assert bad.returncode == 2 and not bad.stdout and b"bogus_pack" in bad.stderr and b"unknown" in bad.stderr.lower()
    good = start("--hide-tools", " Create_Wall, create_door ", "--hide-tools", "create_wall,query_levels")
    assert good.returncode == 0 and not good.stdout, good.stderr
    assert b"3 tools hidden" in good.stderr
    assert all(good.stderr.count(name.encode()) == 1 for name in (*HIDDEN, "query_levels"))


async def test_hidden_catalogue_counts_names_search_and_needs(monitored, model, revit):
    full = monitored()
    host = monitored(hide_tools=[" CREATE_wall ", "create_door,create_wall"])
    async with connect(full) as normal, connect(host) as client:
        for kind in ("tools", "all", "helpers", "guides"):
            before = await call(normal, "tools", kind=kind, limit=100, detail="brief")
            after = await call(client, "tools", kind=kind, limit=100, detail="brief")
            count = 2 if kind in ("tools", "all") else 0
            assert after["total"] == before["total"] - count
            assert after["matched"] == before["matched"] - count
            assert HIDDEN.isdisjoint(row["name"] for row in after["tools"])
        for options in ({}, {"kind": "tools", "wait_s": 1}, {"kind": "all"}):
            result = await call(client, "tools", names=["create_wall", "create_door", "create_grid"], **options)
            assert result["unknown"] == ["create_wall", "create_door"]
            assert [row["name"] for row in result["tools"]] == ["create_grid"]
        for query in ("create wall", "create_door", "wall qux xyz ripple zebra"):
            result = await call(client, "tools", query=query)
            assert HIDDEN.isdisjoint(row["name"] for row in result["tools"] + result.get("nearest", []))
        model.turns.extend([reply(picks=[dict(name="create_wall", why="Wall")], none_fit=False),
                            reply(tools=["create_wall", "create_door", None])])
        result = await call(client, "tools", task="Create a wall")
        assert result["none_fit"] and not result["tools"] and not result["picks"]
        needs = await call(client, "tools", needs=["create a wall", "create a door", "zyxwvu"])
        assert HIDDEN.isdisjoint(row.get("tool") for row in needs["needs"])
        assert [brief(r)["operation"] for r in model.requests] == ["select", "needs"]
        for request in model.requests:
            assert HIDDEN.isdisjoint(row["name"] for row in brief(request)["catalogue"])
        missing = await call(client, "code", task="Draw", description="Draws an arc.")
        assert "missing field: code" in missing["text"]
        assert "create_wall" not in missing["text"]
        assert not revit.requests


@pytest.mark.parametrize("mode", ["ask", "unattended", "auto", "legacy"])
async def test_hidden_calls_match_unknown_tools(monitored, model, revit, monkeypatch, mode):
    monkeypatch.setenv("AUTO_RUN_EXCLUDE", "create_wall,create_grid")
    host = monitored(hide_tools=[*FLAGS, "query_levels,delete_elements"], no_chat_approval=mode == "legacy",
                     **({"mode": "auto"} if mode == "auto" else {}))
    async with connect(host) as client:
        if mode == "unattended":
            await unattended(client)
        before = list(revit.requests)
        for batch in (False, True):
            async def attempt(name):
                entry = dict(tool=name, params=WALL)
                return await call(client, "call", **(dict(calls=[entry]) if batch else entry))

            unknown = await attempt("no_such_tool")
            for name in ("create_wall", "query_levels", "delete_elements"):
                result = await attempt(name)
                assert result["state"] == "error" and result["code"] == unknown["code"], result
                assert result["text"] == unknown["text"].replace("no_such_tool", name)
        assert revit.requests == before and not model.requests
        if host.chat_approval:
            state = await call(client, "state")
            assert not state["tools"]
            assert [row["tool"] for row in state["done"]] == [
                "no_such_tool", "create_wall", "query_levels", "delete_elements", *["batch"] * 4]
            assert all(not row["ok"] for row in state["done"])
        if mode in ("auto", "unattended"):
            assert (await call(client, "call", tool="create_grid", params={}))["code"] == "excluded_tool"


async def test_hidden_and_unknown_calls_keep_the_requested_name_in_flight(server, monkeypatch):
    host = server(hide_tools=FLAGS)
    invoke = host._timed_call
    arrived, release = asyncio.Event(), asyncio.Event()

    async def pause(ctx, params):
        if params.name == "harness_call":
            arrived.set()
            await release.wait()
        return await invoke(ctx, params)

    monkeypatch.setattr(host, "_timed_call", pause)
    async with connect(host) as client:
        for name in ("no_such_tool", "create_wall"):
            arrived.clear()
            release.clear()
            pending = asyncio.create_task(call(client, "call", tool=name, params=WALL))
            try:
                await asyncio.wait_for(arrived.wait(), 2)
                flight, = (await call(client, "status"))["in_flight"]
                active, = (await call(client, "state"))["calls"]
                assert flight["tool"] == active["tool"] == name
            finally:
                release.set()
                result = await pending
            assert result["state"] == "error"


async def test_hidden_tools_absent_from_planner_and_suggestions(server, model, compiling):
    seed(server(), "private_wall", "visible_wall", description=ARGS["description"])
    hidden = [*sorted(HIDDEN), "private_wall"]
    model.turns.append(tool_turn(("no_tool_fits", dict(reason="Need a special wall.", considered=hidden))))
    async with connect(server(hide_tools=hidden)) as client:
        result = await call(client, "request", message="Create a wall between two points")
        assert result["no_tool_fits"] and set(hidden).isdisjoint(row["name"] for row in result["nearest_tools"])
        prompt = str(model.requests[0]["messages"])
        assert "create_grid(" in prompt and all(not re.search(rf"\b{name}\b", prompt) for name in hidden)
        similar = await call(client, "code", **dict(ARGS, task="Create a wall between two points", considered=[]))
        assert similar["code"] == "similar_tools"
        candidates = {r["name"] for r in similar["errors"][0]["candidates"]}
        assert "visible_wall" in candidates and candidates.isdisjoint(hidden)


@pytest.mark.parametrize("hidden", [["list_types", "list_mep_types"], ["list_elements", "get_element_parameters"],
                                    ["change_type"]])
async def test_hidden_tool_references_in_catalogue_advice(server, model, hidden):
    model.turns.append(text_turn("Ready."))
    async with connect(server(hide_tools=hidden)) as client:
        names = ["list_types"] if "change_type" in hidden else ["change_type", "select_by_filter", "create_pipe"]
        listed = await call(client, "tools", names=names)
        assert len(listed["tools"]) == len(names) and all(name not in str(listed) for name in hidden)
        await call(client, "request", message="Show the available views.")
        assert all(name not in str(model.requests[0]["tools"]) for name in hidden)


@pytest.mark.usefixtures("saving_cards")
async def test_hidden_duplicates_allow_a_new_wall_tool(monitored, model, walls):
    port = monitored().h.ports.revit
    for name, code in (("private_wall", BODY), ("wall_survey", "return 2;")):
        port.store.solidify(name=name, code=code, description=CODE["description"], source_query=CODE["task"])
    host = monitored(hide_tools=[*FLAGS, "PRIVATE_WALL"])
    model.turns.extend([reply(relation="new", tool=None, why="Survey only."), reply(**APPROVE)])
    async with connect(host) as client:
        await unattended(client)
        card = await call(client, "code", **dict(CODE, considered=[]))
        assert card.get("code") == "autonomy_ready", card
        done = await call(client, "confirm", **unattended_card(card), **AUTO)
        assert (await publication(client, done))["saved"]
        relation, review = map(brief, model.requests[:2])
        assert [c["name"] for c in relation["candidates"]] == ["wall_survey"]
        assert review["operation"] == "review" and all(n not in str(review) for n in (*HIDDEN, "private_wall"))
        assert port.store.load(CODE["name"]).code_template == BODY
        assert port.store.load("private_wall").code_template == BODY


async def test_hidden_user_review_and_name_reservation(server, compiling):
    normal = server()
    seed(normal, "private_tool", "public_tool")
    port = normal.h.ports.revit
    original = port.new_tools.pending()[0]
    host = server(hide_tools=["PRIVATE_TOOL", "create_wall"])
    async with connect(host) as client:
        assert "private_tool" not in str(await call(client, "status"))
        visible = await call(client, "review_tools")
        assert visible["still_pending"] == ["public_tool"] and "private_tool" not in str(visible)
        kept = await call(client, "review_tools", keep=["public_tool"], review_ticket=visible["review_ticket"],
                          designer_reply="Keep the public tool.")
        assert kept["kept"] == ["public_tool"] and not kept["still_pending"]
        assert port.new_tools.pending() == [original]
        for name in ("private_tool", "create_wall"):
            result = await call(client, "code", **dict(ARGS, name=name))
            assert result["code"] == "name_taken"
            assert result["text"] == f"The name {name} is not available. Call harness_code with another name."
            assert "harness_call" not in result.get("next", "")
        replaced = await call(client, "code", **dict(ARGS, name="private_tool", replaces="private_tool"))
        assert replaced["code"] == "not_an_extension" and "installed user tool" in replaced["text"]
        assert not (await call(client, "state"))["tools"]
        assert port.store.load("private_tool").code_template == "return 1;"


async def test_hidden_rewrite_is_left_for_a_visible_server(server):
    normal = server()
    seed(normal, "private_tool")
    registry = normal.h.ports.revit.new_tools
    row = dict(registry.pending()[0], state="generalizing", job="abandoned")
    registry.file.write({"tools": [row]})
    async with connect(server(hide_tools=["private_tool"])) as client:
        assert registry.pending() == [row]
        assert "private_tool" not in str(await call(client, "status"))


@pytest.mark.parametrize("prepare", [False, True])
async def test_hidden_save_name_cannot_be_redirected_by_relation(monitored, model, walls, prepare):
    seed(monitored(), "visible_tool", description=CODE["description"])
    model.turns.append(reply(relation="same", tool="visible_tool", why="Already installed."))
    async with connect(monitored(hide_tools=FLAGS)) as client:
        await unattended(client)
        result = await call(client, "code", **dict(CODE, name="create_wall", prepare=prepare, considered=[]))
        if prepare:
            result = await collect(client, result)
        assert result["code"] == "name_taken" and not model.requests
        assert result["text"] == "The name create_wall is not available. Call harness_code with another name."
        assert not (await call(client, "state"))["tools"]
