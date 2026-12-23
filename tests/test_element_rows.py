"""Typed element calls through a fake bridge, category journal and model."""
import json
import re

import pytest

from revit_harness import reply_budgets
from revit_harness.mcp_server import CAREFUL
from tests.fake_revit import WALL
from tests.test_autonomy import unattended, unattended_card, AUTO, wall_by_id
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, open_repairs, server
from tests.test_monitor import monitored, reply, APPROVE
from tests.test_write_code import call, compiling
from tests.test_write_journal import Model, END, WALL as EXISTING

pytestmark = pytest.mark.anyio
LEVEL = dict(name="make_storey", task="Add levels", parameters=[dict(name="height", type="double")],
             code="return Level.Create(document, height / 304.8);", rows=[dict(height=1000)])
ROWS = [dict(WALL, start_y=i, end_y=i) for i in range(48)]
# These tests exercise the generic row function path with bodies a built-in also creates.
OWN = dict(own_function_reason="This test exercises the generic row function path itself.")


async def test_repeated_run_once_does_not_compare(monitored, model, revit):
    from tests.test_run_history import wall
    from revit_harness import discovery
    assert discovery.DISCOVER_REPEATS is False
    doc = Model(revit)
    async with connect(monitored(), accepting([])) as client:
        for i in (1, 2):
            doc.edit(added=[[50 + i, "OST_Walls", "wall", None]])
            result = await call(client, "code", **{k: v for k, v in wall(i).items() if k != "expect"})
            assert result["state"] == "done", result["text"]
            queue = client.test_host.discovery
            assert not queue.running and not queue.waiting
        assert not model.requests


class Rows(Model):
    def __init__(self, revit):
        super().__init__(revit)
        self.writes = []
        self.fail = {}
        self.errors = {}
        self.missing = 0
        self.opaque = False  # the function returns something else than its element
        self.uncompared = 0  # rows on which the check of the kind found nothing to compare
        self.category = "OST_Walls"
        self.edit()

    def handle(self, request):
        code = request.get("params", {}).get("code", "")
        if "var ids = new ElementId[]" in code:
            wall = {"id": 41, "category": "OST_Walls", "is_type": False}
            return self.revit.code_result(request["id"], {"document_id": "doc-1", "items": [wall]})
        if request["method"] == "dry_run_code_in_revit" and "var rows = new List<" in code:
            made = len(re.findall(r"new \w+Row \{", code)) - len(self.fail) - self.missing + len(self.new)
            counts = dict(added=dict(count=made), modified=dict(count=len(self.modified)),
                          deleted=dict(count=len(self.deleted), ids=list(self.deleted)))
            return self.revit.ok(request["id"], dict(success=True, rolled_back=True, changes=counts,
                                                     result=dict(HarnessDocument="doc-1", Value={})))
        if request["method"] != "send_code_to_revit" or "var rows = new List<" not in code:
            return super().handle(request)
        self.writes.append(code)
        for tool, category in (("CreateDoorOnWall", "OST_Doors"), ("CreateGrid", "OST_Grids"),
                               ("CreateLevel", "OST_Levels"), ("CreateWall", "OST_Walls"),
                               ("CreateWallFromElement", "OST_Walls")):
            if "new List<" + tool + "Row>" in code:
                self.category = category
        if "new List<CreateDoorOnWallRow>" in code:
            assert "HostWallAt(walls," in code and "WallId = 0L" in code
            self.fail = {} if any(x[1] == "OST_Walls" and x[0] > 41 for x in self.current.values()) else {0: "no_host"}
        assert 'if (harnessDoc != "doc-1")' in code
        size = len(re.findall(r"new \w+Row \{", code))
        start = max(self.current, default=100) + 1
        failed = [dict(index=i, error=self.errors.get(i, "bad row"), check=check) for i, check in self.fail.items()]
        skipped = re.search(r"harnessWritten = new HashSet<int> \{ ([\d, ]+) \}", code)  # the callback leaves these rows out
        skipped = {int(i) for i in skipped[1].split(",")} if skipped else ()
        made = [start + i for i in range(size) if i not in self.fail and i not in skipped]
        new = [[key, self.category, "element", None] for key in made[self.missing:]] + list(self.new)
        self.current.update({x[0]: x for x in [*new, *self.modified]})
        self.revit.outside_edit(added=[x[0] for x in new], modified=[x[0] for x in self.modified], deleted=self.deleted)
        result = dict(created=[] if self.opaque else made, failed=failed, category=None if self.opaque else self.category)
        if "int compared = 0;" in code:
            result["compared"] = 0 if self.opaque else len(made) - self.uncompared
        return self.revit.code_result(request["id"], result)


async def test_instance_set_is_reserved_and_reusable(server, revit):
    from revit_harness.element_rows import CREATING_BUILTINS
    doc = Rows(revit)
    doc.category = "OST_Levels"
    values = {"名称": "办公室", "Comments": 'quote"\\\n', "Type": {"type": "A"}, "Room": True}
    async with connect(server(), accepting([])) as client:
        first = await call(client, "code", **dict(LEVEL, rows=[dict(height=1000, set=values)]))
        assert first["state"] == "done", first
        assert "Dictionary<string, object> Set" in doc.writes[-1] and "办公室" in doc.writes[-1]
        again = await call(client, "call", tool=LEVEL["name"], rows_from={"with": {"set": values, "height": 1700}})
        assert again["state"] == "done" and again["first"]["set"] == values
        names = [*sorted(CREATING_BUILTINS), LEVEL["name"]]
        for start in range(0, len(names), 10):
            tools = (await call(client, "tools", names=names[start:start + 10]))["tools"]
            assert len(tools) == len(names[start:start + 10])
            for tool in tools:
                for params in [tool["parameters"], *tool.get("overloads", [])]:
                    assert params[-1] == dict(name="set", type="object", required=False,
                                              description="Any instance parameter of the created element.")
        for invalid in ([], {"x": None}, {"x": {"id": 1}}, {"x": {"type": "A", "level": "B"}}):
            denied = await call(client, "call", tool=LEVEL["name"], rows=[dict(height=1000, set=invalid)])
            assert denied["code"] == "invalid_args" and "set" in denied["text"]
        bad = dict(LEVEL, parameters=[dict(name="set", type="string")], rows=[{"set": "a"}])
        assert (await call(client, "code", **bad))["code"] == "invalid_args"


@pytest.mark.parametrize("bad", [False, True])
async def test_wall_rows_one_write(monitored, model, revit, bad):
    doc = Rows(revit)
    if bad:
        doc.fail[6] = "exception"
    doc.edit(added=[[900, "OST_Constraints", "constraint", None]])
    async with connect(monitored()) as client:
        await unattended(client)
        card = await call(client, "call", tool="create_wall", rows=ROWS)
        result = await call(client, "confirm", **unattended_card(card), **AUTO)
        assert result["state"] == ("partial" if bad else "done"), result
        # Task book 32 P1: unattended, the reply shows the first and last four ids and the five checks in one object.
        assert result["rows"] == 48 and result["ok"] == result["ids_total"] == 48 - bad and len(result["ids"]) == 8
        checks = result["row_checks"]
        assert result["counts"] == {"OST_Walls": 48 - bad} and checks["rows_ok"] != bad
        assert checks["verified"] and checks["nothing_removed"] and checks["count_ok"] and checks["nothing_moved"]
        assert len(json.dumps(result, ensure_ascii=False)) < 3000 and len(doc.writes) == 1
        assert not model.requests
        assert len(await open_repairs(client)) == int(bad)
        if bad:
            assert result["failed"] == [dict(index=6, error="bad row", row=ROWS[6], check="exception")]


async def test_rows_fixed_checks_and_reuse(monitored, model, revit):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    # Task book 30 L3: only a deletion the harness knows of is a removal, so delete a baseline wall.
    gone = [77, "OST_Walls", "East wall", "C:0,5000,0/3200,5000,0@7"]
    doc.baseline = [EXISTING, gone]
    doc.current[77] = gone
    model.turns.append(reply(**APPROVE))
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        first = await call(client, "code", **LEVEL)
        assert first["state"] == "done" and first["tool"] == LEVEL["name"], first
        tool, = (await call(client, "tools", names=[LEVEL["name"]]))["tools"]
        assert tool["pending_review"]
        for action in ("clean", "delete", "move", "missing"):
            doc.missing = int(action == "missing")
            doc.edit(deleted=[77] if action == "delete" else [],
                     modified=[[*EXISTING[:3], END]] if action == "move" else [])
            result = await call(client, "call", tool=LEVEL["name"], rows=[dict(height=2000)])
            assert result["state"] == ("done" if action == "clean" else "check"), result
            assert result["nothing_removed"] == (action != "delete")
            assert result["nothing_moved"] == (action != "move")
            assert result["count_ok"] == (action != "missing")
        assert len(model.requests) == 1
        assert {r["check"] for r in await open_repairs(client)} == {
            "nothing_removed", "nothing_moved", "count_ok"}


async def test_rows_verifier_and_pending_round_trip(server, revit):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    doc.fail[2] = "verify"
    rows = [dict(height=i * 1000) for i in range(4)]
    async with connect(server(), accepting([])) as client:
        first = await call(client, "code", **dict(LEVEL, rows=rows, verify="return row.Height != 2000;"))
        assert first.get("state") == "check" and first["verified"] is False, first
        assert first["failed"][0]["check"] == "verify" and first["ok"] == 3
        doc.fail.clear()
        good = await call(client, "code", **dict(LEVEL, rows=rows, verify="return row.Height != 2000;"))
        assert good["state"] == "done"
    async with connect(server(), accepting([])) as client:
        again = await call(client, "call", tool=LEVEL["name"], rows=rows[:1])
        assert again["verified"] and "return row.Height != 2000;" in doc.writes[-1]


async def test_rows_overloads_and_versions(server, revit):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    name = LEVEL["name"]
    async with connect(server(), accepting([])) as client:
        assert (await call(client, "code", **LEVEL))["state"] == "done"
        added = dict(name="label", type="string")
        extra = dict(LEVEL, parameters=[*LEVEL["parameters"], added], rows=[dict(height=2, label="A")],
                     code="var level = (Level)MakeStorey(height); level.Name = label; return level;")
        result = await call(client, "code", **extra)
        assert result["state"] == "done", result
        assert doc.writes[-1].count("object MakeStorey(") == 2
        for data in (LEVEL, extra):
            assert (await call(client, "call", tool=name, rows=data["rows"]))["state"] == "done"
            assert ("Label =" in doc.writes[-1]) == (data is extra)
        mixed = await call(client, "call", tool=name, rows=LEVEL["rows"] + extra["rows"])
        assert mixed["code"] == "invalid_args"
        unmatched = await call(client, "call", tool=name, rows=[dict(point=0)])
        assert all(k in unmatched["text"] for k in ("point", "height", "label"))
        tool, = (await call(client, "tools", names=[name]))["tools"]
        assert len(tool["overloads"]) == 2
        assert (await call(client, "code", **dict(LEVEL, code="return 4;")))["state"] == "error"
        changed = dict(LEVEL, parameters=[*LEVEL["parameters"], dict(name="scale", type="double", default=2)],
                       code="return Level.Create(document, height * scale);")
        version = await call(client, "code", **changed)
        assert version["state"] == "done" and "save_error" not in version, version.get("save_error", version)
        assert (await call(client, "call", tool=name, rows=LEVEL["rows"]))["state"] == "done"
        assert "Scale = 2" in doc.writes[-1]
        # The older overload's call to MakeStorey(height) must still compile.
        assert (await call(client, "call", tool=name, rows=extra["rows"]))["state"] == "done"
        assert "object MakeStorey(double height, double scale = 2)" in doc.writes[-1]
        tool, = (await call(client, "tools", names=[name]))["tools"]
        assert len(tool["overloads"]) == 2


async def test_same_arity_overload_uses_other_type(server, revit):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    async with connect(server(), accepting([])) as client:
        assert (await call(client, "code", **LEVEL))["state"] == "done"
        data = dict(LEVEL, parameters=[dict(name="label", type="string")], rows=[dict(label="L3")],
                    code="double elevation = 3000; var level = (Level)MakeStorey(elevation); level.Name = label; return level;")
        result = await call(client, "code", **data)
        assert result["state"] == "done", result
        assert doc.writes[-1].count("object MakeStorey(") == 2


async def test_rows_generated_order(server, revit):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    each = dict(x=[0, 6, 12], y=[0, 6], baseLevel=["F1", "F2"])
    extra = dict(x=99, y=0, baseLevel="F3")
    query = {"each": each, "skip": [dict(x=6, y=0, baseLevel="F1")], "plus": [extra]}
    args = dict(LEVEL, parameters=[dict(name=k, type="string" if k == "baseLevel" else "double") for k in each],
                code="return Level.Create(document, x + y);", rows_from=query)
    del args["rows"]
    async with connect(server(), accepting([])) as client:
        result = await call(client, "code", **args)
        assert result.get("rows") == 12 and result["first"] == dict(x=0, y=0, baseLevel="F1"), result
        assert result["last"] == extra
        assert re.findall(r'BaseLevel = "(F\d)"', doc.writes[0]) == ["F1", "F2"] * 2 + ["F2"] + ["F1", "F2"] * 3 + ["F3"]
        huge = await call(client, "call", tool="create_wall", rows_from={"each": {"x": list(range(5001))}})
        assert huge["code"] == "invalid_args" and "5000" in huge["text"]


@pytest.mark.parametrize("args,term", [(dict(LEVEL, rows_from={"each": {"height": [1]}}), "rows_from")])
async def test_invalid_element_code(server, revit, args, term):
    doc = Rows(revit)
    async with connect(server(), accepting([])) as client:
        result = await call(client, "code", **args)
        assert result["state"] == "error" and term.lower() in result["text"].lower(), result
        assert not doc.writes


async def test_placeholder_table_and_card_size(monitored, revit, model):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    model.turns.append(reply(**APPROVE))
    async with connect(monitored()) as client:
        await unattended(client)
        tools = {item.name: item for item in (await client.list_tools()).tools}
        for name in ("harness_code", "harness_call"):
            props = tools[name].input_schema["properties"]
            assert "omit expect" in props["rows"]["description"]
            assert "omit expect" in props["rows_from"]["description"]
        args = dict(LEVEL, rows=[dict(height=n) for n in range(200)],
                    code="return Level.Create(document, {height} / 304.8);")
        pending = await call(client, "code", **args)
        assert "sealed class ElementRun" not in json.dumps(pending) and len(json.dumps(pending)) < 12000
        result = await call(client, "confirm", **unattended_card(pending), **AUTO)
        assert result["state"] == "done", result
        assert "Level.Create(document, height / 304.8)" in doc.writes[-1]
        repeat = await call(client, "call", tool=LEVEL["name"], rows=LEVEL["rows"])
        assert repeat["state"] == "done" and len(model.requests) == 1


@pytest.mark.parametrize("category,observed,n", [("OST_Rooms", "(other)", 44)])
async def test_returned_ids_count_without_dependants(server, revit, category, observed, n):
    doc = Rows(revit)
    doc.category = category
    dependants = ["(none)", "(other)"] if n == 44 else [observed]*n
    doc.edit(added=[[900+i, key, "dependant", None] for i, key in enumerate(dependants)])
    handle = revit.handler

    def respond(request):
        if "harnessPositions" in request.get("params", {}).get("code", ""):
            for row in doc.current.values():
                if 41 < row[0] < 900:
                    row[1] = observed
        return handle(request)

    revit.handler = respond
    body = {"(types)": "return ((WallType)document.GetElement(new ElementId(42L))).Duplicate(height.ToString());",
            "OST_Walls": "return Wall.Create(document, curve, level.Id, false);"
            }.get(observed, "return document.Create.NewRoom(level, new UV(height, 0));")
    async with connect(server(), accepting([])) as client:
        result = await call(client, "code", **dict(LEVEL, code=body, rows=[dict(height=i) for i in range(n)], **OWN))
        assert result.get("state") == "done" and result["count_ok"], result
        assert result["counts"] == {category: n} and len(result["ids"]) == n
        assert result["classes"]["added"] == n + len(doc.new)
        read = next(r[1] for r in doc.reads if r[0] == "positions")
        assert '"(types)"' in read and "e == null || e is ElementType" not in read
        assert "catch (Autodesk.Revit.Exceptions.InvalidOperationException)" in read


@pytest.mark.parametrize("created", [[42, 42], [42, 44], [41, 42]])
async def test_equal_category_count_cannot_hide_wrong_ids(server, revit, created):
    doc = Rows(revit)
    handle = revit.handler

    def respond(request):
        reply = handle(request)
        if "new List<CreateWallRow>" in request.get("params", {}).get("code", ""):
            return revit.code_result(request["id"], dict(created=created, category=doc.category, failed=[]))
        return reply

    revit.handler = respond
    async with connect(server(), accepting([])) as client:
        result = await call(client, "call", tool="create_wall", rows=ROWS[:2])
        assert result["state"] == "check" and not result["count_ok"]


async def test_mixed_type_category_totals(server, revit):
    doc = Rows(revit)
    handle = revit.handler

    def respond(request):
        if "harnessPositions" in request.get("params", {}).get("code", ""):
            for i, category in enumerate(("OST_Walls", "OST_Floors")):
                doc.current[42+i] = [42+i, "(types)", category, None]
        return handle(request)

    revit.handler = respond
    async with connect(server(), accepting([])) as client:
        result = await call(client, "code", **dict(LEVEL, rows=[dict(height=1), dict(height=2)]))
        assert result["count_ok"] and result["counts"] == {"OST_Walls": 1, "OST_Floors": 1}
        totals = (await call(client, "status"))["built"]["totals"]
        assert totals["OST_Floors"]["created"] == totals["OST_Walls"]["created"] == 1


async def test_object_result_uses_journal_ids_and_pinned_category(server, revit):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    original = revit.handler

    def handle(request):
        reply = original(request)
        if "new List<MakeStoreyRow>" in request.get("params", {}).get("code", "") and request["method"] == "send_code_to_revit":
            return revit.code_result(request["id"], dict(created=[], failed=[], category=None))
        return reply

    revit.handler = handle
    async with connect(server(), accepting([])) as client:
        code = "Level.Create(document, height / 304.8); return true;"
        first = await call(client, "code", **dict(LEVEL, code=code))
        assert first["state"] == "done" and first["ids"] == [42], first
        doc.category = "OST_Grids"
        other = await call(client, "call", tool=LEVEL["name"], rows=LEVEL["rows"])
        assert other["state"] == "check" and other["counts"] == {"OST_Levels": 0}


@pytest.mark.parametrize("tool,params,reason", [
    ("change_type", dict(category="OST_Walls", type_id=43, element_ids="42"), CAREFUL["change_type"]),
    ("delete_elements", dict(element_ids="42"), "deletes"),
])
async def test_row_batch_refuses_careful_sibling(monitored, model, revit, wall_by_id, tool, params, reason):
    host = monitored()
    async with connect(host, accepting([])) as client:
        if tool == "change_type":
            await unattended(client)
        else:
            host.grants.add("*")
        calls = [dict(tool="create_wall", params=p) for p in ROWS[:2]]
        revit.requests.clear()
        result = await call(client, "call", calls=[*calls, dict(tool=tool, params=params)])
        assert result.get("code") == "invalid_args" and f"3 ({tool}): {reason}" in result["text"], result
        assert "card" not in result and not model.requests and not revit.requests


async def test_rows_batch_and_reads(server, revit):
    doc = Rows(revit)
    read = dict(tool="query_levels", params={})
    async with connect(server(), accepting([])) as client:
        result = await call(client, "call", calls=[read, *[dict(tool="create_wall", params=p) for p in ROWS[:6]], read])
        assert result["state"] in ("done", "answered") and len(doc.writes) == 1, result
        assert len(result["results"]) == 8


@pytest.mark.parametrize("missing", [False, True])
async def test_door_host_after_wall(server, revit, missing):
    doc = Rows(revit)
    if missing:
        doc.fail[0] = "exception"
    async with connect(server(), accepting([])) as client:
        wall = await call(client, "call", tool="create_wall", rows=[WALL])
        assert wall["ok"] == int(not missing)
        result = await call(client, "call", tool="create_door_on_wall",
                            rows=[dict(level_name="L1", type_name="OST_Doors-TypeA", x=2500, y=0)])
        assert result.get("ok") == int(not missing), result
        if missing:
            assert result["failed"][0]["check"] == "no_host"


async def test_multiple_kinds_are_separate_transactions(server, revit):
    from tests.test_clients import GRID_CALL
    doc = Rows(revit)
    wall = dict(tool="create_wall", params=WALL)
    level = dict(tool="create_level", params=dict(name="L9", elevation=10000))
    prompts = []
    async with connect(server(), accepting(prompts)) as client:
        result = await call(client, "call", calls=[GRID_CALL, wall, wall, level, GRID_CALL])
        assert all(item in str(prompts) for item in ("Tool: create_grid", "Tool: create_wall", "Tool: create_level", "L9"))
        assert result.get("state") == "done", result
        assert len(result["results"]) == 5 and len(doc.writes) == 3
        assert all("new List<Create" + kind + "Row>" in source for kind, source in
                   zip(["Grid", "Wall", "Level"], doc.writes))
        assert result["counts"] == {"OST_Walls": 2, "OST_Levels": 1, "OST_Grids": 2}


async def test_no_verifier_and_method_reference(server, revit):
    doc = Rows(revit)
    async with connect(server(), accepting([])) as client:
        result = await call(client, "call", tool="create_wall_from_element",
                            rows=[dict(reference_id=41, anchor="start", direction="X", length=1000)])
        assert result.get("state") == "done" and result["verifier"] is False, result
        source = 'return CreateLevel("Custom", height, false);'
        result = await call(client, "code", **dict(LEVEL, code=source))
        assert result["state"] == "done" and "Element CreateLevel(" in doc.writes[-1]
        result = await call(client, "code", **dict(LEVEL, name="again", code="return Again(height);"))
        assert result["code"] == "invalid_args" and "Recursive" in result["text"]


@pytest.mark.parametrize("returned", [[300, 301, 302], [300, 301, 299]])
async def test_array_row_counts_its_returned_ids(server, revit, returned):
    """Mutation: compare the ids of an array row with the number of rows instead of the journal."""
    doc = Rows(revit)
    handle = doc.handle

    def respond(request):
        code = request.get("params", {}).get("code", "")
        if (request["method"] == "send_code_to_revit" and "Grid.Create(document" in code
                and "var rows = new List<" not in code and "GetElementCount" not in code):
            new = [[key, "OST_Grids", "grid", None] for key in (300, 301, 302)]
            doc.current.update({x[0]: x for x in new})
            revit.outside_edit(added=[x[0] for x in new])
            return revit.code_result(request["id"], dict(Status="Created", ElementIds=returned, Count=3))
        return handle(request)

    revit.handler = respond
    good = returned[-1] == 302
    async with connect(server(), accepting([])) as client:
        result = await call(client, "call", tool="create_grids_array",
                            rows=[dict(direction="X", count=3, spacing=6000, start_name="A")])
        assert result.get("ids") == returned and result["ok"] == 1, result
        assert result["count_ok"] == good and result["state"] == ("done" if good else "check"), result
        if good:
            assert result["counts"] == {"OST_Grids": 3}


async def test_per_entry_fallback(server, revit, individual_entries):
    from tests.test_write_batch import floors
    floors(revit)
    async with connect(server(), accepting([])) as client:
        from tests.test_document_changes import FLOOR
        result = await call(client, "call", tool="create_floor", rows=[FLOOR] * 2)
        assert result.get("looped") is False and result["ok"] == 2, result


async def test_rows_pairs_chunk_and_notice(server, revit, monkeypatch):
    from revit_harness import element_rows
    doc = Rows(revit)
    doc.category = "OST_Levels"
    async with connect(server(), accepting([])) as client:
        data = dict(each=dict(elevation=list(range(100, 110))), pairs=dict(fields=["x", "y"], along=[1, 2, 3, 4]))
        assert len(element_rows.expand(data)) == 30
        args = dict(tool="create_level", rows_from={"each": {"elevation": list(range(100, 130))}, "with": {"name": "L"}})
        assert (await call(client, "call", **args))["state"] == "done"
        source = doc.writes.pop()
        width = len(next(line for line in source.splitlines() if "new CreateLevelRow {" in line)) + 1
        monkeypatch.setattr(element_rows, "CODE_LIMIT", len(source) - 20 * width)
        args["rows_from"]["each"] = {"elevation": list(range(200, 230))}
        result = await call(client, "call", **args)
        assert result["state"] == "done" and result["ok"] == 30 and len(doc.writes) == 3, result
        for i in range(2):
            args = dict(LEVEL, name="fixed_level", parameters=[], rows=[{}], code="return Level.Create(document, 1);")
            assert ("element_level" in await call(client, "code", **args)) == (i == 0)


GRIDS = [dict(name=n, start_x=i * 6000, start_y=0, end_x=i * 6000, end_y=20000) for i, n in enumerate("ABC")]
MAKE_GRID = dict(name="make_grid", task="Add grids", parameters=[dict(name="name", type="string"), dict(name="x", type="double")],
                 code="var grid = Grid.Create(document, Line.CreateBound(new XYZ(x / 304.8, 0, 0), new XYZ(x / 304.8, 60, 0)));\n"
                      "grid.Name = name;\nreturn grid;")
ENDS = [dict(name=k, type="double") for k in ("startX", "startY", "endX", "endY")]
MAKE_WALL = dict(name="make_wall", task="Add walls", parameters=[dict(name="levelName", type="string"), *ENDS],
                 code="return Wall.Create(document, Line.CreateBound(new XYZ(startX, startY, 0), new XYZ(endX, endY, 0)), "
                      "LevelByName(document, levelName).Id, false);", uses=["LevelByName"])


async def repair_rows(client):
    from tests.test_mcp_server import status_entries
    return {row.pop("id"): {k: v for k, v in row.items() if k not in ("build", "task")} for row in await status_entries(client, "repairs")}


def closed_as(row, **outcome):
    return {**{k: v for k, v in row.items() if k != "id"}, **outcome}


async def test_one_error_on_many_rows_is_one_entry_and_every_row_on_request(monitored, model, revit):
    """Run t23a: 38 rows with one 1,100-character error made a 7,433-character reply and a 49,929-character board."""
    doc = Rows(revit)
    error = "start_offset: No such parameter. Writable: " + ", ".join(f"Name {i} (MEMBER_{i})" for i in range(45)) + "."
    rows = [dict(ROWS[0], start_x=5, start_y=1000 * i, end_y=1000 * i) for i in range(38)]
    async with connect(monitored(), accepting([])) as client:
        await unattended(client)
        card = await call(client, "call", tool="create_wall", rows=ROWS[:1])
        await call(client, "confirm", **unattended_card(card), **AUTO)
        doc.fail = {i: "set" for i in range(38) if i != 5}
        doc.errors = dict.fromkeys(range(38), error)
        result = await call(client, "call", tool="create_wall", rows=rows)
        failed, = result["failed"]
        assert (failed["index"], failed["count"], failed["indexes"], failed["error"]) == (0, 37, "0-4, 6-37", error)
        assert failed["row"] == rows[0] and "failed_more" not in result
        assert len(json.dumps(result, ensure_ascii=False)) <= reply_budgets.budget("call", result)
        reply = await client.call_tool("harness_state", {})
        board = reply.structured_content
        group, = board["repairs"]
        assert board["repairs_open"] == group["count"] == 37 and group["tool"] == "create_wall" and group["check"] == "set"
        assert group["error"].startswith("start_offset: No such parameter.") and len(group["error"]) == 160
        assert len(json.dumps(board["repairs"], ensure_ascii=False)) <= reply_budgets.REPAIRS
        listed = await open_repairs(client)
        assert [(r["index"], r["row"], r["error"]) for r in listed] == [(i, r, error) for i, r in enumerate(rows) if i != 5]
        assert (await call(client, "state", repairs=dict(group="gone")))["repairs"] == dict(
            group="gone", open_groups=[group["group"]], total=0, rows=[])
        for bad in (dict(repairs=dict(ids=[1])), dict(repairs={}, since=1), dict(repairs={}, elements=dict(category="OST_Walls"))):
            assert (await call(client, "state", **bad))["code"] == "invalid_arguments", bad
        doc.fail = {i: "verify" for i in range(9)}
        doc.errors = {i: f"bad {i}" * 40 for i in range(9)}
        many = await call(client, "call", tool="create_wall", rows=[dict(r, start_x=7) for r in rows[:9]])
        assert len(many["failed"]) == 5 and many["failed_more"] == 4 and not any("count" in f for f in many["failed"])
        board = await call(client, "state")
        assert len(board["repairs"]) + board["repairs_more"] == 10
        assert len(json.dumps(board["repairs"], ensure_ascii=False)) <= reply_budgets.REPAIRS
        assert len(await open_repairs(client)) == board["repairs_open"] == 46
        doc.fail = {}
        fixed = await call(client, "call", tool="create_wall", rows=rows[::-1])
        assert (await call(client, "state"))["repairs_open"] == 9, fixed


async def test_failed_grid_rows_close_when_a_later_function_creates_them(server, revit):
    """Mutations: match across kinds or documents, ignore the name, or omit closed_by."""
    doc = Rows(revit)
    doc.category = "OST_Levels"
    doc.fail = {i: "verify" for i in range(3)}
    async with connect(server(), accepting([])) as client:
        first = await call(client, "call", tool="create_grid", rows=GRIDS)
        assert first["ok"] == 0 and first["state"] == "check", first
        a, b, c = await open_repairs(client)
        assert [r["row"]["name"] for r in (a, b, c)] == ["A", "B", "C"]
        doc.fail = {}
        doc.category = "OST_Levels"
        # A level named A is another kind and closes nothing.
        level = await call(client, "call", tool="create_level", rows=[dict(name="A", elevation=9000)])
        assert level["state"] == "done" and len(await open_repairs(client)) == 3, level
        doc.category = "OST_Grids"
        made = await call(client, "code", **MAKE_GRID, rows=[dict(name="A", x=0), dict(name="B", x=50), dict(name="D", x=90)])
        assert made["state"] == "done", made
        board = await call(client, "state")
        assert board["repairs_open"] == 1 and await open_repairs(client) == [c]
        evidence = board["done"][-1]["evidence_id"]
        assert evidence
        for mode in ("brief", "full"):
            assert (await call(client, "status", report=mode))["repairs_open"] == 1
        rows = await repair_rows(client)
        assert rows[a["id"]] == closed_as(a, outcome="repaired", closed_by=evidence)
        assert rows[b["id"]] == closed_as(b, outcome="repaired", closed_by=evidence)
        assert rows[c["id"]] == closed_as(c, outcome="open")


async def test_placed_rows_close_by_coordinates_and_abandon_shapes(server, revit):
    """Mutations: widen the 1 mm tolerance, ignore the level, supersede an earlier kind, or refuse ids with one reason."""
    from revit_harness import board as progress
    doc = Rows(revit)
    doc.fail = {1: "exception", 2: "exception"}
    walls = [dict(WALL, start_y=i * 1000, end_y=i * 1000) for i in range(3)]
    ends = dict(startX=WALL["start_x"], endX=WALL["end_x"])
    async with connect(server(), accepting([])) as client:
        first = await call(client, "call", tool="create_wall", rows=walls)
        assert first["ok"] == 1, first
        moved, other = await open_repairs(client)
        doc.fail = {}
        rows = [dict(ends, levelName="L1", startY=1000.4, endY=999.6),
                dict(ends, levelName="L2", startY=2000, endY=2000),
                dict(ends, levelName="L1", startY=2001.5, endY=2001.5)]
        made = await call(client, "code", **MAKE_WALL, rows=rows, **OWN)
        assert made["state"] == "done", made
        board = await call(client, "state")
        assert board["repairs_open"] == 1 and await open_repairs(client) == [other]
        walls_evidence = board["done"][-1]["evidence_id"]
        doc.fail = {0: "verify"}
        doc.category = "OST_Grids"
        await call(client, "call", tool="create_grid", rows=GRIDS[:1])
        grid = (await open_repairs(client))[-1]
        assert grid["row"]["name"] == "A"
        count = len(revit.requests)
        reason = "The owner moved this element to the next phase."
        for bad in (dict(abandon=[other["id"]]), dict(abandon="everything"), dict(abandon=[]),
                    dict(abandon=[dict(id=other["id"])]), dict(reason=reason),
                    dict(repairs=[other["id"]]), dict(abandon=progress.SUPERSEDED, probe=True, code="return 1;")):
            tool = "code" if "probe" in bad else "call"
            refused = await call(client, tool, **bad)
            assert refused["code"] == "invalid_args" and refused["status"] == 422, (bad, refused)
            error, = refused["errors"]
            assert error["expected"] == progress.ABANDON_SHAPE and error["example"] == progress.ABANDON_EXAMPLE
            assert "Example: " in refused["text"] and "all_superseded" in refused["text"]
        closed = await call(client, "call", abandon=progress.SUPERSEDED, task="Close what later writes replaced")
        assert closed["state"] == "answered" and closed["text"].startswith("Closed 1 superseded repairs."), closed
        assert await open_repairs(client) == [grid] and len(revit.requests) == count
        assert (await call(client, "status"))["repairs_open"] == 1
        done = await call(client, "call", abandon=[grid["id"], moved["id"]], reason=reason)
        assert done["state"] == "answered" and done["text"] == "Abandoned 1 repairs.", done
        assert (await call(client, "status"))["repairs_open"] == 0
        outcomes = await repair_rows(client)
        assert outcomes[moved["id"]] == closed_as(moved, outcome="repaired", closed_by=walls_evidence)
        assert outcomes[other["id"]] == closed_as(other, outcome="superseded", closed_by=walls_evidence)
        assert outcomes[grid["id"]] == closed_as(grid, outcome="abandoned", reason=reason)
