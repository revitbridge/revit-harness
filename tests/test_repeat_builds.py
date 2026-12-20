"""Task book 32 P3: a repeated creating call does not build twice."""
import pytest

from revit_harness.repeat_builds import Record
from tests.test_built import Project
from tests.test_element_rows import ROWS
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_write_code import call

pytestmark = pytest.mark.anyio
TABLE = dict(tool="create_wall", rows=ROWS[:3])


def test_large_repeat_reports_sample_size():
    item = Record({}, "ev_1", list(range(1, 2002)), [], 2001, "doc-1", 1)
    assert "checked 2000 of 2001" in item.answer()["text"]


async def test_same_table_twice_runs_once(server, revit):
    doc = Project(revit)
    async with connect(server(), accepting([])) as client:
        first = await call(client, "call", **TABLE)
        assert first["state"] == "done" and first["ok"] == 3 and "already_ran" not in first, first
        again = await call(client, "call", **TABLE)
        assert again["already_ran"] is True and again["evidence_id"] == first["evidence_id"], again
        assert again["ids"] == first["ids"] and again["ok"] == 3 and again["state"] == "done"
        assert "Nothing was sent" in again["text"]
        assert len(doc.writes) == 1 and doc.checks[-1] == sorted(first["ids"])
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
        del doc.current[first["ids"][1]]
        again = await call(client, "call", **TABLE)
        assert "already_ran" not in again and again["ok"] == 3 and len(doc.writes) == 2, again
        # An unknown presence runs normally too.
        doc.unavailable = True
        third = await call(client, "call", **TABLE)
        assert "already_ran" not in third and len(doc.writes) == 3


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
    """The built-in create_wall pack adds one wall to the journal."""
    def handle(self, request):
        code = request.get("params", {}).get("code", "")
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
        assert len(doc.writes) == 1 and doc.checks
        # run_again asks the designer again; an unconfirmed card is not remembered.
        asked(await call(client, "call", tool="create_wall", params=WALL, run_again=True))
        assert len(doc.writes) == 1
