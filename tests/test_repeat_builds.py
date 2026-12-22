"""Task book 32 P3: a repeated creating call does not build twice."""
from types import SimpleNamespace

import pytest

from revit_harness import ablation, element_rows, reply_budgets, written_elements as we
from revit_harness.cards import line_json
from revit_harness.change_evidence import DRY_RUN, Chain
from revit_harness.document_changes import Change, ChangeHistory, DocumentHeader
from revit_harness.repeat_builds import Record
from tests.test_built import Project
from tests.test_element_rows import ROWS
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_write_code import call, compiling

pytestmark = pytest.mark.anyio
TABLE = dict(tool="create_wall", rows=ROWS[:3])


def test_large_repeat_reports_sample_size():
    item = Record({}, "ev_1", list(range(1, 2002)), [], 2001, "doc-1", 1)
    assert "checked 2000 of 2001" in item.answer()["text"]
    # The journal covers every id, so none is sampled.
    assert "the 2001 elements it created still exist" in item.answer(proven=True)["text"]


async def test_same_table_twice_runs_once(server, revit):
    doc = Project(revit)
    async with connect(server(), accepting([])) as client:
        first = await call(client, "call", **TABLE)
        assert first["state"] == "done" and first["ok"] == 3 and "already_ran" not in first, first
        again = await call(client, "call", **TABLE)
        assert again["already_ran"] is True and again["evidence_id"] == first["evidence_id"], again
        assert again["ids"] == first["ids"] and again["ok"] == 3 and again["state"] == "done"
        assert "Nothing was sent" in again["text"]
        assert len(doc.writes) == 1 and not doc.checks  # the journal proves it without a presence read
        # Another table is a new call.
        other = await call(client, "call", tool="create_wall", rows=ROWS[3:5])
        assert "already_ran" not in other and len(doc.writes) == 2


async def test_run_again_forces_a_second_run(server, revit):
    doc = Project(revit)
    async with connect(server(), accepting([])) as client:
        first = await call(client, "call", **TABLE)
        again = await call(client, "call", **TABLE, run_again=True)
        assert again["state"] == "done" and "already_ran" not in again, again
        assert again["evidence_id"] != first["evidence_id"] and len(doc.writes) == 2
        assert set(again["ids"]).isdisjoint(first["ids"])


async def test_deleted_elements_run_again(server, revit):
    doc = Project(revit)
    async with connect(server(), accepting([])) as client:
        first = await call(client, "call", **TABLE)
        outside(doc, deleted=[first["ids"][1]])
        again = await call(client, "call", **TABLE)
        assert "already_ran" not in again and again["ok"] == 1 and len(doc.writes) == 2, again
        assert again["state"] == "done" and [r["index"] for r in again["existing"]] == [0, 2], again


def outside(doc, **change):
    """Another program or the designer changes the model."""
    for key in change.get("deleted", ()):
        del doc.current[key]
    doc.revit.outside_edit(**change)


async def test_without_the_journal_the_presence_read_decides(server, revit):
    """No proof: the base rule for the same call, and equal rows of another call are written."""
    doc = Project(revit)
    async with connect(server(), accepting([])) as client:
        first = await call(client, "call", **TABLE)
        revit.overflow()  # more changes than the add-in keeps
        again = await call(client, "call", **TABLE)
        assert again["already_ran"] is True and doc.checks == [sorted(first["ids"])], again
        revit.overflow()
        mixed = await call(client, "call", tool="create_wall", rows=ROWS[:4])
        assert mixed["ok"] == 4 and "existing" not in mixed, mixed
        doc.unavailable = True
        revit.overflow()
        unknown = await call(client, "call", **TABLE)
        assert unknown["state"] == "done" and "already_ran" not in unknown and unknown["ok"] == 3, unknown


async def test_partial_first_run_lists_the_failed_rows(server, revit):
    doc = Project(revit)
    doc.fail[1] = "exception"
    async with connect(server(), accepting([])) as client:
        first = await call(client, "call", **TABLE)
        assert first["state"] == "partial" and first["ok"] == 2, first
        doc.fail.clear()
        again = await call(client, "call", **TABLE)
        assert again["already_ran"] is True and again["state"] == "partial", again
        assert [f["index"] for f in again["failed"]] == [1] and again["failed"][0]["row"] == ROWS[1]
        assert "Send only the failed rows" in again["text"] and len(doc.writes) == 1
        assert again["evidence_id"] == first["evidence_id"]
        fixed = await call(client, "call", tool="create_wall", rows=[ROWS[1]])
        assert fixed["state"] == "done" and len(doc.writes) == 2


async def test_rows_from_is_keyed_by_its_final_rows(server, revit):
    doc = Project(revit)
    source = dict(tool="create_wall", rows_from={"with": dict(ROWS[0])})
    async with connect(server(), accepting([])) as client:
        first = await call(client, "call", **source)
        assert first["state"] == "done", first
        # The same final row typed out is the same call.
        again = await call(client, "call", tool="create_wall", rows=[ROWS[0]])
        assert again["already_ran"] is True and len(doc.writes) == 1, again


class Single(Project):
    """The built-in create_wall pack adds one wall to the journal, and code that moves elements modifies them."""
    moves = ()

    def handle(self, request):
        code = request.get("params", {}).get("code", "")
        if "document).Selection.GetElementIds().Take(50" in code:
            return self.revit.code_result(request["id"], [dict(Id=str(i), Name="wall") for i in self.moves])
        if request["method"] == "send_code_to_revit" and ("ElementTransformUtils.MoveElement" in code or "parameterName" in code):
            self.revit.outside_edit(modified=self.moves)
            return self.revit.code_result(request["id"], {"count": len(self.moves)})
        if request["method"] == "send_code_to_revit" and "Wall.Create" in code and "new List<" not in code:
            made = max(self.current) + 1
            self.current[made] = [made, "OST_Walls", "wall", None]
            self.writes.append(code)
            self.revit.outside_edit(added=[made])
            return self.revit.code_result(request["id"], {"Status": "Created", "ElementId": made})
        return super().handle(request)


async def test_confirmed_single_call_is_remembered(server, revit):
    from tests.fake_revit import WALL
    from tests.test_chat_approval import asked
    doc = Single(revit)
    async with connect(server()) as client:
        ids = asked(await call(client, "call", tool="create_wall", params=WALL))
        done = await call(client, "confirm", **ids, designer_reply="yes")
        assert done["execution"]["success"], done
        # A second confirm of the same card stays refused.
        assert (await call(client, "confirm", **ids, designer_reply="yes"))["code"] == "not_ready"
        again = await call(client, "call", tool="create_wall", params=WALL)
        assert again["already_ran"] is True and again["state"] != "card", again
        assert again["execution"]["evidence_id"] == done["execution"]["evidence_id"] == again["evidence_id"]
        assert len(doc.writes) == 1 and not doc.checks
        # run_again asks the designer again; an unconfirmed card is not remembered.
        asked(await call(client, "call", tool="create_wall", params=WALL, run_again=True))
        assert len(doc.writes) == 1


PARAMETERS = [dict(name="level_name", type="string"), dict(name="start_x", type="double"),
              dict(name="top_offset", type="double", default=0), dict(name="type_name", type="string", default="")]
PLAN = dict(name="create_wall", physical="create_wall", files={"create_wall": ["builtin", "x"]}, category="OST_Walls")


def wall_row(i, level="L1", **extra):
    return dict(dict(level_name=level, start_x=i * 1000, start_y=0, end_x=i * 1000, end_y=6000, type_name="Generic"), **extra)


DOC = ("watch-1", "doc")


def written(rows, ids, table=None, call="c1", status="written", since=(0, 1)):
    table = table or we.Table()
    table.add(DOC, "create_wall", PARAMETERS, [dict(row=r, status=status, ids=[i] if i else [], category="OST_Walls",
              error=None if i else "exception: bad") for r, i in zip(rows, ids)], call, since)
    return table


def entry(seq, name="Edit", added=(), modified=(), deleted=(), truncated=False):
    return Change(seq=seq, added=list(added), modified=list(modified), deleted=list(deleted), transactions=[name],
                  truncated=truncated)


def follow(*changes, created=()):
    chain = Chain(1, 0)
    chain.created.extend(created)
    chain.advance({c.seq: c for c in changes})
    return chain


OWN = dict(added=[20], modified=[11])  # a later wall of this connection joined 11


@pytest.mark.parametrize("chain,status", [
    (follow(entry(2, modified=[12])), "written"),
    (follow(entry(2, **OWN), created=[{20}]), "written"),
    (follow(entry(2, **OWN)), "changed"),  # another connection's wall
    (follow(entry(2, modified=[11]), entry(3, **OWN), created=[{20}]), "changed"),  # our own move
    (follow(entry(2, **OWN), entry(3, modified=[11]), created=[{20}]), "changed"),
    (follow(entry(2, **OWN, deleted=[11]), created=[{20}]), "removed"),
    (follow(entry(2, deleted=[11]), entry(3, added=[11])), "removed"),  # the undo of a deletion does not bring it back
    (follow(entry(2, DRY_RUN, deleted=[11]), entry(3, DRY_RUN)), "written"),  # rolled back
    (follow(entry(2, truncated=True)), None),  # the add-in could not read this change
    # One limit for all three lists: a deletion can be missing after so many additions, in our own write too.
    (follow(entry(2, added=range(20, 2020), truncated=True), created=[{20}]), None),
])
def test_the_journal_decides_what_happened_to_an_element(chain, status):
    assert chain.status([11], (0, 1)) == status
    assert chain.status([11], (1, 1)) is None  # numbers from before the add-in started them again


def test_a_chain_waits_for_a_missing_entry_and_for_the_end_of_a_write():
    chain = follow(entry(3, modified=[11]))
    assert chain.seq == 1 and chain.status([11], (0, 1)) == "written" and chain.status([11], (0, 3)) is None
    chain.advance({2: entry(2), 3: entry(3, modified=[11])})
    assert chain.seq == 3 and chain.status([11], (0, 1)) == "changed"
    chain.writing = 3
    chain.advance({4: entry(4, **{**OWN, "modified": [12]})})
    assert chain.seq == 3  # the ids of the write are not known yet
    chain.writing = None  # it ended without an answer, so nothing says that 4 is ours
    chain.advance({4: entry(4, **{**OWN, "modified": [12]})})
    assert chain.status([12], (0, 1)) == "changed" and chain.status([13], (0, 1)) == "written"


def test_resolved_rows_compare_by_value():
    row = wall_row(1)
    same = [dict(row, start_x=1000.0), dict(row, top_offset=0), dict(row, start_y=-0.0), dict(row, set={}),
            dict(row, start_x=1000 + 1e-9), dict(reversed(row.items()))]
    other = [dict(row, start_x=1001), dict(row, level_name="L2"), dict(row, top_offset=True), dict(row, set={"Mark": "A"}),
             dict(row, set={"Mark": "B"}), dict(row, type_name="")]
    base = we.digest(PARAMETERS, row)
    assert {we.digest(PARAMETERS, r) for r in same} == {base}
    assert len({base, *(we.digest(PARAMETERS, r) for r in other)}) == len(other) + 1
    door = [dict(name="offset_along_wall", default=0)]
    assert we.digest(door, dict(wall_id=1)) != we.digest(door, dict(wall_id=1, offset_along_wall=0))


def test_one_result_gives_ids_status_and_errors_by_row():
    rows = [wall_row(i) for i in range(4)]
    failed = [dict(index=1, check="verify", error="bad"), *we.skipped({3: (9,)})]
    part = dict(result=dict(created=[11, 12], failed=failed, category=None), additions=2,
                addition_ids={11: "OST_Walls", 12: "OST_Walls"})
    found = we.outcomes(rows, part, PLAN, {3: (9,)})
    assert [(r["row"], r["status"], r["ids"], r.get("error")) for r in found] == [
        (rows[0], "written", [11], None), (rows[2], "written", [12], None), (rows[1], "failed", [], "verify: bad")]
    # An array row owns several ids. An id the journal does not name was not created here.
    part = dict(result=dict(created=[1, 2, 3], failed=[], sizes=[2, 1]), additions=2, addition_ids={1: "OST_Walls", 2: "OST_Walls"})
    assert [r["ids"] for r in we.outcomes(rows[:2], part, PLAN)] == [[1, 2], []]


def test_status_transitions():
    history = ChangeHistory()
    table = written([wall_row(0), wall_row(1), wall_row(1)], [11, 12, 13])
    written([wall_row(2)], [None], table, "c1", "failed")
    chain = table.evidence.chains[DOC] = Chain(1, 0)
    # An equal row is a record of its own.
    assert table.overview(history, DOC) == {"OST_Walls": {"written": 3, "failed": 1}, "as_of": 1}
    # A restarted Revit can give another document the same id. Its watch id differs.
    assert table.overview(history, ("watch-2", "doc")) is None
    chain.deleted[12] = chain.modified[11] = chain.seq = 2
    assert table.overview(history, DOC)["OST_Walls"] == dict(written=1, failed=1, removed=1, changed=1)
    # A repaired row closes its failure. A second failure of the same row replaces the first.
    written([wall_row(2)], [None], table, "c2", "failed")
    assert table.overview(history, DOC)["OST_Walls"]["failed"] == 1
    written([dict(wall_row(2), height=3)], [14], table, "c3", since=(0, 2))
    assert table.overview(history, DOC)["OST_Walls"] == dict(written=2, failed=0, removed=1, changed=1)
    assert table.level_has(history, DOC, "create_wall", "L1") and not table.level_has(history, DOC, "create_wall", "L2")


def test_three_levels_fit_one_reply():
    history = ChangeHistory()
    rows = [wall_row(i, level) for level in ("L1", "L2") for i in range(200)]
    table = written(rows, range(100001, 100401))
    written([wall_row(500)], [None], table, "c2", "failed")
    table.evidence.chains[DOC] = Chain(1, 0)

    def look(**args):
        return table.lookup(history, DOC, we.Lookup(category="OST_Walls", **args))

    assert table.overview(history, DOC)["OST_Walls"] == {"written": 400, "failed": 1}
    second = look()
    assert second == dict(category="OST_Walls", as_of=1, total=2, groups=[
        dict(level="L1", type="Generic", written=200, failed=1), dict(level="L2", type="Generic", written=200)])
    table.evidence.chains[DOC].deleted[100001] = 2
    third, seen, offset = None, [], 0
    while offset is not None:
        page = look(level="L1", offset=offset)
        assert len(line_json(dict(elements=page))) <= we.LIMIT and page["total"] == 201
        third, offset = third or page, page.get("next_offset")
        seen += page["rows"]
    assert len(seen) == 201 and seen[0]["status"] == "removed" and seen[-1] == dict(
        status="failed", at_mm=[500000, 0, 500000, 6000], call="c2", error="exception: bad")
    assert seen[1] == dict(id=100002, status="written", at_mm=[1000, 0, 1000, 6000], call="c1")
    assert third["type"] == "Generic" and len(third["rows"]) >= 30
    # Either end of a wall finds it, without its level.
    assert [(r["id"], r["level"]) for r in look(at=dict(x=1000, y=6000.4))["rows"]] == [(100002, "L1"), (100202, "L2")]
    assert look(type="Other")["rows"] == []


async def test_written_elements_under_the_switches(server, monkeypatch):
    for value in ("", "no-context", "no-row-checks", "no-tables"):
        monkeypatch.setenv("REVIT_HARNESS_ABLATION", value)
        host = server()
        async with ablation.request(host, "harness_call"):
            assert we.guarded(PLAN) == (value != "no-row-checks")
            # Only the harness's own creating tools: an equal row of another function can mean the next element.
            for other in (dict(run_again=True), dict(existing=True), dict(files={"create_wall": ["user", "x"]}),
                          dict(name="set_parameter")):
                assert not we.guarded({**PLAN, **other})
        async with connect(host, accepting([])) as client:
            state = next(t for t in (await client.list_tools()).tools if t.name == "harness_state")
            field = state.input_schema["properties"].get("elements")
            assert (field is None) == (value == "no-context")
            assert not field or "table" not in field["description"] and " row" not in field["description"]
            assert "elements" not in await call(client, "state")  # nothing written: the reply is unchanged
            bad = await call(client, "state", elements={"level": "L1"})
            assert bad["code"] == "invalid_arguments" and (bad["text"] == we.SHAPE) == (value != "no-context")


def test_left_alone_rows_fit_the_write_reply():
    existing = we.skipped({i: (100000 + i,) for i in range(300)})
    result = dict(session_id="s", state="done", rows=300, ok=0, failed=[], ids=[], existing=existing, usage=[],
                  text=" ".join(["0 of 300 rows succeeded.", *we.left(existing)]))
    reply = reply_budgets.write_reply(result, reply_budgets.Memory(), seen=True)
    assert len(line_json(reply)) <= reply_budgets.WRITE and reply["existing_more"] == 295 and len(result["existing"]) == 300
    # A notice needs room: the reminder waits for a later reply, then fewer of these rows are listed.
    long = dict(reply, existing=list(reply["existing"]), notices=["n" * 400], next="At task end " + "x" * 160)
    assert reply_budgets.fit(long) and "next" not in long and len(line_json(long)) <= reply_budgets.WRITE
    assert 0 < len(long["existing"]) < 5 and len(long["existing"]) + long["existing_more"] == 300
    named = [dict(index=i, check="exists", error="Type A already exists.", row={}) for i in range(8)]
    assert reply_budgets.write_reply(dict(result, existing=named), reply_budgets.Memory(), seen=True)["existing"] == named
    # An array row names three of its ids and their number.
    result["existing"] = we.skipped({i: tuple(range(100000 + i, 100700 + i)) for i in range(300)})
    reply = reply_budgets.write_reply(result, reply_budgets.Memory(), seen=True)
    assert len(line_json(reply)) <= reply_budgets.WRITE and result["existing"][0]["ids_total"] == 700
    # The harness's own named kinds were found, not written by this session.
    assert we.left(named) == ["8 already existed and were left as they are."]
    assert we.left(existing) == ["This session wrote 300 earlier, left as they are. run_again: true builds a second copy."]


def test_ids_of_one_row_are_paged():
    table = we.Table()
    ids = list(range(100000, 100700))
    table.add(DOC, "create_walls_by_points", [], [dict(row=dict(level_name="L1", points="0,0;1,1"), status="written",
              ids=ids, category="OST_Walls")], "c1")
    page = table.lookup(ChangeHistory(), DOC, we.Lookup(category="OST_Walls", level="L1"))
    row, = page["rows"]
    assert len(row["ids"]) == we.IDS_SHOWN and row["ids_total"] == 700 and len(line_json(page)) < 400
    seen, offset = [], 0
    while offset is not None:
        page = table.lookup(ChangeHistory(), DOC, we.Lookup(category="OST_Walls", ids_of=row["id"], offset=offset))
        assert len(line_json(page)) <= we.LIMIT and page["total"] == 700
        seen, offset = seen + page["ids"], page.get("next_offset")
    assert seen == ids


def test_overview_stays_within_its_share():
    table = we.Table()
    for i in range(20):
        table.add(DOC, "own_tool", [], [dict(row=dict(x=i), status="written", ids=[i + 1], category=f"OST_LongCategory{i:02d}")])
    shown = table.overview(ChangeHistory(), DOC)
    assert len(line_json(shown)) <= we.OVERVIEW and shown["more"] == 20 - len(shown) + 1


async def test_a_deleted_element_is_rebuilt_after_a_partly_skipped_call(server, revit):
    """The whole-call memory knew only the ids that call wrote, so it said that all of them existed."""
    doc = Project(revit)
    async with connect(server(), accepting([])) as client:
        first = await call(client, "call", tool="create_wall", rows=ROWS[:2])
        second = await call(client, "call", **TABLE)
        assert second["ok"] == 1 and [r["id"] for r in second["existing"]] == first["ids"], second
        outside(doc, deleted=[first["ids"][0]])
        third = await call(client, "call", **TABLE)
        assert "already_ran" not in third and third["ok"] == 1 and len(doc.writes) == 3, third
        assert [r["index"] for r in third["existing"]] == [1, 2]


async def test_only_an_own_creating_write_leaves_an_element_unchanged(server, revit):
    doc = Project(revit)
    async with connect(server(), accepting([])) as client:
        first = await call(client, "call", **TABLE)
        # A later wall of this session joins the first one.
        doc.modified = [doc.current[first["ids"][0]]]
        await call(client, "call", tool="create_wall", rows=ROWS[3:4])
        doc.modified = []
        same = await call(client, "call", tool="create_wall", rows=TABLE["rows"][::-1])
        assert len(same["existing"]) == 3 and len(doc.writes) == 2, same
        outside(doc, modified=first["ids"][:2])
        again = await call(client, "call", **TABLE)
        assert "already_ran" not in again and again["ok"] == 2 and [r["index"] for r in again["existing"]] == [2], again
        counts = (await call(client, "state"))["elements"]
        assert counts["OST_Walls"] == dict(written=4, failed=0, changed=2) and counts["as_of"] == revit.change_seq
        # Another document has its own records.
        revit.switch_document()
        doc.revit.document_id = "doc-1"
        assert (await call(client, "call", tool="create_wall", rows=ROWS[:4]))["ok"] == 4


@pytest.mark.parametrize("tool,params", [
    ("move_elements", dict(x=1000, y=0, z=0)),
    ("set_parameter", dict(parameter_name="ALL_MODEL_INSTANCE_COMMENTS", value="A"))])
async def test_an_own_edit_is_a_change(server, revit, tool, params):
    """Only a creating write is harmless. The model moved its own wall, so the row builds it at the old place."""
    doc = Single(revit)
    async with connect(server(), accepting([])) as client:
        first = await call(client, "call", **TABLE)
        doc.moves = first["ids"][:1]
        done = await call(client, "call", tool=tool, params=dict(params, element_ids=str(doc.moves[0])))
        assert "execution" in done, done
        preview = await call(client, "call", **TABLE, preview=True)
        assert f"Row 0 would be written again: element {doc.moves[0]}, same values, changed since" in preview["text"], preview
        again = await call(client, "call", **TABLE)
        assert "already_ran" not in again and again["ok"] == 1 and [r["index"] for r in again["existing"]] == [1, 2], again
        assert again["notices"][0].startswith(f"Row 0 written again: element {doc.moves[0]}, same values, changed since"), again
        # The new wall is left out now, and nothing is said of the old one. A single call that is written says it.
        assert "notices" not in await call(client, "call", tool="create_wall", rows=ROWS[:2])
        doc.moves = again["ids"]
        await call(client, "call", tool=tool, params=dict(params, element_ids=str(doc.moves[0])))
        single = await call(client, "call", tool="create_wall", params=ROWS[0])
        assert f"elements {first['ids'][0]}, {again['ids'][0]}, same" in single["notices"][0], single
        doc.moves = ()
        assert (await call(client, "state"))["elements"]["OST_Walls"] == dict(written=3, failed=0, changed=2)


@pytest.mark.parametrize("last", [False, True])
async def test_an_edit_in_the_same_batch_counts_when_it_comes_first(server, revit, last):
    doc = Single(revit)
    async with connect(server(), accepting([])) as client:
        first = await call(client, "call", **TABLE)
        doc.moves = first["ids"][:1]
        move = dict(tool="move_elements", params=dict(x=1000, y=0, z=0, element_ids=str(doc.moves[0])))
        walls = [dict(tool="create_wall", params=row) for row in TABLE["rows"]]
        done = await call(client, "call", calls=[*walls, move] if last else [move, *walls])
        assert done["ok"] == (1 if last else 2) and [r["index"] for r in done["existing"]] == ([0, 1, 2] if last else [2, 3]), done
        assert last or done["notices"][0].startswith(f"Row 1 written again: element {doc.moves[0]}, "), done


def test_a_row_follows_the_element_it_names():
    door = dict(type_name="D", wall_id=5, offset_along_wall=0.5)
    table = we.Table()
    table.add(DOC, "create_door", [], [dict(row=door, status="written", ids=[11], category="OST_Doors")], "c1", (0, 1))
    record, = table.documents[DOC].records
    for change, created, status in ((dict(OWN, modified=[5]), [{20}], "written"), (dict(modified=[5]), [], "changed"),
                                    (dict(deleted=[5]), [], "changed"), (dict(modified=[5], deleted=[11]), [], "removed"),
                                    (dict(truncated=True), [], None)):
        assert we.Table.unchanged(follow(entry(2, **change), created=created), record) == status
    assert we.named(dict(wall_id=0, x=5)) == ()


async def test_a_table_in_two_writes_is_followed_from_the_first(server, revit, monkeypatch):
    from revit_harness.repeat_builds import Memory
    doc, kept, remember = Project(revit), [], Memory.remember
    monkeypatch.setattr(Memory, "remember", lambda self, key, item: (kept.append(item), remember(self, key, item)))
    monkeypatch.setattr(element_rows, "CODE_LIMIT", 40_000)
    table = dict(tool="create_wall", rows=[dict(ROWS[0], start_x=10 * i) for i in range(200)])
    async with connect(server(), accepting([])) as client:
        start = revit.change_seq
        first = await call(client, "call", **table)
        assert len(doc.writes) == 2, len(doc.writes)
        assert kept[0].since == (0, start) and revit.change_seq == start + 2, first
        outside(doc, deleted=first["ids"][:1])
        again = await call(client, "call", **table)
        assert "already_ran" not in again and again["ok"] == 1 and len(again["ids"]) == 1, again


async def test_the_presence_read_alone_decides_without_the_guard(server, revit):
    """no-row-checks, and a table of a saved tool: as before the journal."""
    doc = Project(revit)
    host = server()
    async with connect(host, accepting([])) as client:
        first = await call(client, "call", **TABLE)
        host.ablation = frozenset({"no-row-checks"})
        outside(doc, modified=first["ids"][:1])
        assert (await call(client, "call", **TABLE))["already_ran"] is True and len(doc.checks) == 1
    doc.category = "OST_Levels"
    async with connect(server(), accepting([])) as client:
        await call(client, "code", name="next_bay", task="Add a bay", code="return Level.Create(document, x);",
                   rows=[dict(x=1)], parameters=[dict(name="x", type="double")])
        saved = dict(tool="next_bay", rows=[dict(x=2), dict(x=3)])
        first = await call(client, "call", **saved)
        assert first.get("ok") == 2, first
        outside(doc, modified=first["ids"][:1])
        assert (await call(client, "call", **saved))["already_ran"] is True and len(doc.checks) == 2


async def test_equal_rows_and_single_calls_count_one_by_one(server, revit):
    doc = Single(revit)
    WALL = dict(ROWS[0], start_y=70)
    async with connect(server(), accepting([])) as client:
        twice = await call(client, "call", tool="create_wall", rows=[ROWS[0]] * 2)
        outside(doc, deleted=[twice["ids"][1]])
        again = await call(client, "call", tool="create_wall", rows=[ROWS[0]] * 2)
        assert again["ok"] == 1 and [r["id"] for r in again["existing"]] == twice["ids"][:1], again
        # A single call and a table of one tool share their records, both ways.
        single = await call(client, "call", tool="create_wall", params=WALL)
        ident = single["execution"]["result"]["ElementId"]
        writes = len(doc.writes)
        table = await call(client, "call", tool="create_wall", rows=[WALL])
        assert table["ok"] == 0 and [r["id"] for r in table["existing"]] == [ident], table
        back = await call(client, "call", tool="create_wall", params=ROWS[0])
        assert back["existing"][0]["id"] in (twice["ids"][0], *again["ids"]) and len(doc.writes) == writes, back


async def test_run_again_on_every_call_form(server, revit):
    doc = Project(revit)
    batch = [dict(tool="create_wall", params=row) for row in ROWS[10:12]] + [
        dict(tool="create_grid", params=dict(name=n, start_x=0, start_y=0, end_x=0, end_y=5)) for n in "AB"]
    forms = [("call", dict(tool="create_wall", rows=ROWS[:2]), 2),
             ("call", dict(tool="create_wall", rows_from={"with": dict(ROWS[5])}), 1),
             ("call", dict(calls=batch), 4)]
    async with connect(server(), accepting([])) as client:
        for tool, form, size in forms:
            first = await call(client, tool, **form)
            assert first.get("ok") == size, first
            writes = len(doc.writes)
            left = await call(client, tool, **form)
            assert len(doc.writes) == writes and (left.get("already_ran") or len(left["existing"]) == size), left
            if "existing" in left:
                assert "This session wrote" in left["text"] and "run_again: true" in left["text"]
            assert not [t for t in (await call(client, "state"))["tools"] if t["state"] == "preparing" or t["review"] == "pending"]
            again = await call(client, tool, **form, run_again=True)
            assert again["ok"] == size and "existing" not in again and len(doc.writes) > writes, again


async def test_rows_of_other_functions_run_each_time(server, revit):
    """The body may place the next bay, so an equal row is a new element, with or without values."""
    doc = Project(revit)
    doc.category = "OST_Levels"
    code = dict(name="next_bay", task="Add a bay", code="return Level.Create(document, 1);")
    async with connect(server(), accepting([])) as client:
        for shape in (dict(rows=[{}], parameters=[]), dict(rows=[dict(x=1)], parameters=[dict(name="x", type="double")])):
            for i in range(2):
                result = await call(client, "code", **dict(code, name=f"next_bay_{len(shape['parameters'])}", **shape))
                assert result.get("ok") == 1 and "existing" not in result, result
        saved = await call(client, "call", tool="next_bay_1", rows=[dict(x=1), dict(x=2)])
        assert saved["ok"] == 2 and "existing" not in saved and len(doc.writes) == 5, saved


async def test_a_partly_failed_table_writes_only_the_failed_rows(server, revit):
    doc = Project(revit)
    doc.fail[1] = "exception"
    async with connect(server(), accepting([])) as client:
        first = await call(client, "call", **TABLE)
        assert first["ok"] == 2
        doc.fail.clear()
        # Another order, so that the whole-call memory does not answer.
        again = await call(client, "call", tool="create_wall", rows=TABLE["rows"][::-1])
        assert again["ok"] == 1 and [r["index"] for r in again["existing"]] == [0, 2], again
        assert "harnessWritten = new HashSet<int> { 0, 2 }" in doc.writes[-1]


async def test_a_row_left_out_repairs_nothing(server, revit):
    doc = Project(revit)
    async with connect(server(), accepting([])) as client:
        await call(client, "call", tool="create_wall", rows=ROWS[:2])
        doc.fail[0] = "exception"
        # On the line of the first wall, with another height.
        await call(client, "call", tool="create_wall", rows=[dict(ROWS[0], height=4500)])
        doc.fail.clear()
        repair, = (await call(client, "state"))["repairs"]
        await call(client, "call", tool="create_wall", params=ROWS[0])
        for rows in (ROWS[1::-1], [ROWS[1], ROWS[0], ROWS[5]]):
            await call(client, "call", tool="create_wall", rows=rows)
            assert (await call(client, "state"))["repairs"] == [repair]
        writes = len(doc.writes)
        done = await call(client, "call", tool="create_wall", rows=ROWS[1::-1], repairs=[repair["id"]])
        assert done["state"] == "done" and done["ok"] == 0 and len(doc.writes) == writes, done
        assert not (await call(client, "state"))["repairs"]
        doc.fail[0] = "exception"
        await call(client, "call", tool="create_wall", rows=[dict(ROWS[0], height=4600)])
        repair, = (await call(client, "state"))["repairs"]
        done = await call(client, "call", tool="create_wall", params=ROWS[0], repairs=[repair["id"]])
        assert done["ok"] == 0 and done["existing"] and not (await call(client, "state"))["repairs"], done


async def test_the_lookup_cannot_hide_board_changes(server, revit):
    Project(revit)
    async with connect(server(), accepting([])) as client:
        await call(client, "call", **TABLE)
        found = await call(client, "state", elements=dict(category="OST_Walls"))
        assert "seq" not in found and found["elements"]["total"] == 1
        for extra in (dict(since=1), dict(wait_s=1), dict(plan=[])):
            refused = await call(client, "state", elements=dict(category="OST_Walls"), **extra)
            assert refused["code"] == "invalid_arguments" and refused["text"] == we.ALONE


async def test_the_journal_is_read_once_per_call_and_a_failure_proves_nothing(monkeypatch):
    from revit_harness import change_evidence
    from revit_harness.call_timing import Activity, activity
    table, writes, asked = we.Table(), SimpleNamespace(history=ChangeHistory()), []
    rows = [("create_wall", PARAMETERS, [wall_row(0)])]
    written([wall_row(0)], [11], table)

    async def state(client, writes):
        asked.append(client)
        return None if client == "busy" else header

    header = DocumentHeader(watch_id=DOC[0], document_id=DOC[1], change_seq=1, selection_seq=0, active_view_id=1, title="",
                            path_hash="", is_modifiable=False, oldest_seq=2)
    monkeypatch.setattr(change_evidence, "document_state", state)
    assert await table.existing("client", writes, DOC, rows) == [{}] and not asked  # no journal known: no read
    table.evidence.chains[DOC] = Chain(1, 0)
    for client, found in (("busy", {}), ("client", {0: (11,)})):
        token = activity.set(Activity("create_wall", 0))
        try:
            writes.history.observe(header)
            asked.clear()
            for _ in range(2):  # a retry, or the confirmation inside the same call
                assert await table.existing(client, writes, DOC, rows) == [found]
            assert asked == [client]
        finally:
            activity.reset(token)
