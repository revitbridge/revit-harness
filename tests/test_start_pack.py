"""Task book 30 L1: the first settled harness_mode answer carries what the calling agent starts from."""
from types import SimpleNamespace

import pytest

from revit_harness import guides, mcp_server, start_pack
from revit_harness.cards import compact
from tests.test_approved_tools import first_storey
from tests.test_element_rows import LEVEL, Rows
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import monitored
from tests.test_write_code import call, compiling

pytestmark = pytest.mark.anyio


async def question_and_answer(client, mode="ask"):
    question = await call(client, "status")
    assert question["mode_pending"], question
    answer = await call(client, "mode", mode=mode, mode_ticket=question["mode_ticket"])
    return question, answer


async def test_first_answer_lists_creating_tools_sources_guides_and_an_approved_tool(monitored, model, revit):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        await first_storey(host, model, client)  # the monitor approves the row function's first run
    other = monitored()  # a new process on the same data folder
    async with connect(other, settle=False) as client:
        question, answer = await question_and_answer(client)
        assert "carries start" in question["next"]
        start = answer["start"]
        assert answer["mode"] == "ask" and len(compact(start)) <= start_pack.LIMIT
        assert not any(key.endswith("_more") for key in start), start
        assert "create_structural_column: type_name level_name x y top_level_name? top_offset? base_offset?" in " ".join(
            start["creating"])
        assert any(line.startswith("ensure_material: name") for line in start["creating"])
        assert "grid_intersections(grids): x y grid_a grid_b" in start["sources"]
        tool, = [row for row in start["tools"] if row["name"] == LEVEL["name"]]
        assert tool["approved"] is True and tool["params"] == [p["name"] for p in LEVEL["parameters"]]
        assert start["guides"]["planning"] and start["guides"]["defaults"]
        assert start["guides"]["planning"] == list(guides.catalogue["planning"].short)
        assert len(start["guides"]["planning"]) == len(guides.catalogue["planning"].rules)
        assert "reference-geometry" in start["guides"]["other"]
        table, typed, reads = (example["harness_call"] for example in start["examples"])
        assert table["rows_from"]["cross"] == {"source": "levels", "pairs": True}
        assert table["rows_from"]["map"]["top_level_name"] == "next_level"
        # Task book 32 N3: the second example types one storey as a table and crosses it with levels.
        assert typed["rows_from"]["source"] == "table" and typed["rows_from"]["cross"]["pairs"] is True
        assert typed["rows_from"]["cross"]["storeys"] == ["F2", "F3"]
        assert typed["rows_from"]["map"]["level_name"] == "level"
        assert [entry["tool"] for entry in reads["calls"]] == ["query_levels", "list_types"]
        status = await call(client, "status")
        assert {"planning", "defaults"} <= set(status["guides_read"])
        # Only the first settled answer carries it; later answers on this connection do not.
        again = await call(client, "mode", mode="ask", mode_ticket=status["mode_ticket"])
        assert "start" not in again and again["mode"] == "ask"
        tools = await call(client, "tools")  # harness_tools works as before
        assert tools["creating"] and tools["tools"]


async def test_without_a_record_the_tool_is_listed_unapproved(server, revit):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    host = server()
    async with connect(host, accepting([])) as client:
        first = await call(client, "code", **LEVEL)
        assert first["state"] == "done", first
    async with connect(server(), settle=False) as client:
        _, answer = await question_and_answer(client)
        tool, = [row for row in answer["start"]["tools"] if row["name"] == LEVEL["name"]]
        assert "approved" not in tool


async def test_a_cut_list_names_its_count_and_page(server, monkeypatch):
    monkeypatch.setattr(start_pack, "LIMIT", 4200)
    async with connect(server(), settle=False) as client:
        _, answer = await question_and_answer(client, "ask")
    start = answer["start"]
    assert len(compact(start)) <= 4200
    assert start["sources_more"] >= 1 and start["sources_page"] == start_pack.PAGES["sources"]
    assert len(start["sources"]) + start["sources_more"] == len(mcp_server.row_sources.SOURCES)
    assert len(start["examples"]) == 3 and start["guides"]["planning"]


def test_build_cuts_saved_tools_first():
    tools = [dict(name=f"tool_{i:03}", description="x" * 90, params=["a", "b"]) for i in range(200)]
    pack = start_pack.build(["c"] * 5, ["s"] * 5, tools, guides.catalogue)
    assert len(compact(pack)) <= start_pack.LIMIT
    assert pack["tools_more"] == 200 - len(pack["tools"]) > 0 and pack["tools_page"] == start_pack.PAGES["tools"]
    assert "sources_more" not in pack and "creating_more" not in pack
    assert start_pack.short("A " * 200).endswith("...")
    assert start_pack.short("First sentence here. " * 10, 50) == ("First sentence here. " * 2).strip()
    assert start_pack.tool_line(SimpleNamespace(name="t", description="d", parameters=[]), False) == dict(
        name="t", description="d", params=[])


def test_unattended_pack_keeps_room_for_saved_tools():
    """The real run of 2026-12-21: 2,319 characters of creating tools and 191 of editing. Its start answer was 5,615
    characters at 5f0c3a7 and listed 1, 2 and 1 of 1, 2 and 3 saved tools of 189 characters."""
    creating, editing = ["c" * 2315], ["e" * 187]
    listed = []
    for count in range(4):
        tools = [dict(name="t" * 40, description="d" * 75, params=["p" * 16], approved=True)] * count
        assert all(len(compact(tool)) == 189 for tool in tools), [len(compact(tool)) for tool in tools]
        pack = start_pack.build(creating, start_pack.source_lines(), tools, guides.catalogue, editing=editing,
                                unattended=True)
        assert count or len(compact(pack)) <= 5615
        assert len(pack["sources"]) == len(mcp_server.row_sources.SOURCES)
        listed.append(len(pack["tools"]))
    assert listed == [0, 1, 2, 1]


@pytest.mark.parametrize("form", ["typed", "single", "table", "grid_segments"])
async def test_only_a_rows_from_winner_replaces_the_table_example(monitored, revit, monkeypatch, form):
    Rows(revit)
    monkeypatch.setattr(mcp_server.experience, "winners",
                        lambda revit: {"OST_Walls": dict(tool="create_wall", form=form)})
    async with connect(monitored(), settle=False) as client:
        _, answer = await question_and_answer(client, "unattended")
    example = answer["start"]["examples"][1]
    if form in ("typed", "single"):
        assert example == start_pack.EXAMPLES[1]
    else:
        assert example["use"] == "Example for create_wall."
        assert example["harness_call"]["rows_from"]["source"] == form


async def test_frozen_protocol_has_no_mode_answer(server):
    async with connect(server(no_chat_approval=True)) as client:
        names = {tool.name for tool in (await client.list_tools()).tools}
    assert "harness_mode" not in names


def test_short_forms_need_one_per_rule_and_stay_out_of_full_reads():
    data = guides.catalogue["planning"].model_dump()
    data["short"] = data["short"][:-1]
    with pytest.raises(ValueError, match="one short form per rule"):
        guides.Guide.model_validate(data)
    assert "short" not in guides.catalogue["planning"].row(full=True)
    assert len(guides.catalogue["defaults"].short) == len(guides.catalogue["defaults"].rules)
