"""Check the session's record of written elements against real Revit.

usage: python scripts/check_written_elements.py --model <path of the open .rvt>

Open a fresh copy of a blank template first. The script writes levels, walls, columns, beams, floors, rooms,
doors, windows and grids into the active document. Through a separate bridge connection, which the harness sees
as somebody else, it deletes, moves and edits a few of them, undoes one write and makes more changes than the
add-in's journal keeps. It stops when the active document is not the file named by --model. It never saves or
closes a document. It starts this environment's "revit-harness mcp" over stdio with its own data folder and
answers each approval form with "once". It covers ask mode only and needs no model: unattended mode is refused
without a configured monitor role. One PASS, FAIL or SKIP line per case; the exit code is 0 only when every case
passed. A kind without a loaded type is a SKIP.
"""
import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile

from mcp import types
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from revit_bridge.revit.client import RevitClient

from revit_harness.mcp_server import ASK_EACH, MODE_KEY

LEVELS = ["WE-1", "WE-2", "WE-3"]
ELEVATIONS = dict(zip(LEVELS, (60000, 64000, 68000)))
KINDS = {"walls": "OST_Walls", "columns": "OST_StructuralColumns", "beams": "OST_StructuralFraming",
         "floors": "OST_Floors", "rooms": "OST_Rooms", "doors": "OST_Doors", "windows": "OST_Windows"}
FACTS = """return new { path = document.PathName, levels = new FilteredElementCollector(document).OfClass(typeof(Level))
    .Select(l => l.Name).ToList() };"""
TYPES = """var found = new Dictionary<string, List<string>>();
foreach (string name in new[] { "OST_Walls", "OST_StructuralColumns", "OST_StructuralFraming", "OST_Floors", "OST_Doors", "OST_Windows" }) {
    var category = (BuiltInCategory)Enum.Parse(typeof(BuiltInCategory), name);
    var types = new FilteredElementCollector(document).OfCategory(category).WhereElementIsElementType().Cast<ElementType>()
        .Where(t => !(t is WallType w) || w.Kind == WallKind.Basic).ToList();
    // A name used by one type only, so that the row names it without its family.
    found[name] = types.GroupBy(t => t.Name).Where(g => g.Count() == 1).Select(g => g.Key).ToList();
}
return found;"""
ELEMENTS = """var category = (BuiltInCategory)Enum.Parse(typeof(BuiltInCategory), Convert.ToString(parameters[0]));
return new FilteredElementCollector(document).OfCategory(category).WhereElementIsNotElementType()
    .Select(e => e.Id.Value).ToList();"""
DELETE = "return document.Delete(new ElementId(Convert.ToInt64(parameters[0]))).Count;"
MOVE = """ElementTransformUtils.MoveElement(document, new ElementId(Convert.ToInt64(parameters[0])), new XYZ(Convert.ToDouble(parameters[1]) / 304.8, 0, 0));
return true;"""
SET = """var element = document.GetElement(new ElementId(Convert.ToInt64(parameters[0])));
var parameter = element.get_Parameter((BuiltInParameter)Enum.Parse(typeof(BuiltInParameter), Convert.ToString(parameters[1])));
if (parameters[2] is string name)
    return parameter.Set(new FilteredElementCollector(document).OfClass(typeof(Level)).First(l => l.Name == name).Id);
return parameter.Set(Convert.ToDouble(parameters[2]) / 304.8);"""
# A sketch is edited outside the bridge's transaction, when Revit is idle.
FLOOR_EDGE = """long id = Convert.ToInt64(parameters[0]);
var app = new Autodesk.Revit.UI.UIApplication(document.Application);
EventHandler<Autodesk.Revit.UI.Events.IdlingEventArgs> edit = null;
edit = (sender, e) => {
    app.Idling -= edit;
    var sketch = (Sketch)document.GetElement(((Floor)document.GetElement(new ElementId(id))).SketchId);
    using (var scope = new SketchEditScope(document, "Edit floor edge")) {
        scope.Start(sketch.Id);
        using (var change = new Transaction(document, "Move floor edge")) {
            change.Start();
            var line = sketch.GetAllElements().Select(document.GetElement).OfType<ModelLine>()
                .First(l => Math.Abs(((Line)l.GeometryCurve).Direction.Y) > 0.9);
            ElementTransformUtils.MoveElement(document, line.Id, new XYZ(1, 0, 0));
            change.Commit();
        }
        scope.Commit(new HarnessIgnore());
    }
};
app.Idling += edit;
return true;
}
class HarnessIgnore : IFailuresPreprocessor {
    public FailureProcessingResult PreprocessFailures(FailuresAccessor a) => FailureProcessingResult.Continue;"""
MATERIAL_OF = """var p = document.GetElement(new ElementId(Convert.ToInt64(parameters[0]))).get_Parameter(BuiltInParameter.STRUCTURAL_MATERIAL_PARAM);
return (document.GetElement(p.AsElementId()) as Material)?.Name ?? "(none)";"""
TOUCH = """document.GetElement(new ElementId(Convert.ToInt64(parameters[0])))
    .get_Parameter(BuiltInParameter.ALL_MODEL_INSTANCE_COMMENTS).Set(Convert.ToString(parameters[1]));
return true;"""
RETYPE = """var wall = (Wall)document.GetElement(new ElementId(Convert.ToInt64(parameters[0])));
wall.WallType = new FilteredElementCollector(document).OfClass(typeof(WallType)).Cast<WallType>()
    .First(t => t.Kind == WallKind.Basic && t.Id != wall.GetTypeId());
return wall.WallType.Name;"""
# Posted: Revit runs it after this callback has returned.
UNDO = """new Autodesk.Revit.UI.UIApplication(document.Application).PostCommand(
    Autodesk.Revit.UI.RevitCommandId.LookupPostableCommandId(Autodesk.Revit.UI.PostableCommand.Undo));
return true;"""
GRIDS = """var made = new List<long>();
for (int i = 0; i < Convert.ToInt32(parameters[0]); i++)
    made.Add(Grid.Create(document, Line.CreateBound(new XYZ(-10 - i, 0, 0), new XYZ(-10 - i, 50, 0))).Id.Value);
return made;"""
OWN_WALL = dict(
    name="own_wall", task="Place walls with an own function",
    own_function_reason="This check exercises the row function path of harness_code itself.",
    parameters=[dict(name="levelName", type="string"), dict(name="x", type="double"), dict(name="y", type="double")],
    code="""var level = new FilteredElementCollector(document).OfClass(typeof(Level)).Cast<Level>().First(l => l.Name == levelName);
return Wall.Create(document, Line.CreateBound(new XYZ(x / 304.8, y / 304.8, level.ProjectElevation),
    new XYZ(x / 304.8, (y + 3000) / 304.8, level.ProjectElevation)), level.Id, false);""")
NEXT_BAY = dict(
    name="next_bay", task="Place the next bay", parameters=[], rows=[{}],
    own_function_reason="This check exercises a row that names no element and no place.",
    code="""var level = new FilteredElementCollector(document).OfClass(typeof(Level)).Cast<Level>().First(l => l.Name == "WE-1");
double x = new FilteredElementCollector(document).OfClass(typeof(Wall)).Cast<Wall>()
    .Max(w => ((LocationCurve)w.Location).Curve.GetEndPoint(0).X) + 10;
return Wall.Create(document, Line.CreateBound(new XYZ(x, 0, level.ProjectElevation), new XYZ(x, 10, level.ProjectElevation)), level.Id, false);""")


async def revit(code, *parameters):
    client = RevitClient()
    client.timeout = 120
    await client.connect()
    try:
        reply = await client.send_code(code, list(parameters))
    finally:
        await client.disconnect()
    if not reply.success:
        raise RuntimeError(f"Revit read failed: {reply.error}")
    return reply.result


async def journal(since=None):
    """The add-in's change number, or its entries after since."""
    client = RevitClient()
    client.timeout = 60
    await client.connect()
    try:
        if since is None:
            return (await client.send_command("get_document_state", {})).result["change_seq"]
        return (await client.send_command("get_document_changes", {"since_seq": since})).result["changes"]
    finally:
        await client.disconnect()


async def elements(category):
    found = await revit(ELEMENTS, category)
    return set(found) if isinstance(found, list) else set()


async def approve(context, params):
    if MODE_KEY in params.requested_schema["properties"]:
        return types.ElicitResult(action="accept", content={MODE_KEY: ASK_EACH})
    return types.ElicitResult(action="accept", content={"decision": "once"})


class Checks:
    def __init__(self, client):
        self.client = client
        self.results = []

    def report(self, name, ok, detail=""):
        self.results.append(ok)
        print({True: "PASS", False: "FAIL", None: "SKIP"}[ok], name, "" if ok else str(detail)[:900], flush=True)

    async def case(self, name, work):
        try:
            problem = await work
            self.report(name, not problem, problem)
        except Exception as exc:
            self.report(name, False, f"{type(exc).__name__}: {exc}")

    async def call(self, name, /, **arguments):
        reply = await self.client.call_tool("harness_" + name, arguments)
        return reply.structured_content

    async def write(self, tool, rows=None, **arguments):
        """The reply of a finished table, or an exception with the refusal."""
        if rows is not None:
            arguments["rows"] = rows
        return await self.finished("call", tool=tool, **arguments)

    async def finished(self, form, /, **arguments):
        result = await self.call(form, **arguments)
        if "ok" not in result:
            raise RuntimeError(json.dumps({k: result.get(k) for k in ("state", "code", "text", "next")}, ensure_ascii=False))
        return result

    async def lookup(self, category, **narrow):
        """Every page of level 3."""
        rows, offset = [], 0
        while offset is not None:
            page = (await self.call("state", elements=dict(category=category, offset=offset, **narrow)))["elements"]
            rows += page["rows"]
            offset = page.get("next_offset")
        return rows

    async def statuses(self, category, **narrow):
        return {row["id"]: row["status"] for row in await self.lookup(category, **narrow) if "id" in row}


async def recorded(checks, tool, category, rows, level):
    """The ids recorded for a write are the elements Revit gained."""
    before = await elements(category)
    result = await checks.write(tool, rows)
    made = await elements(category) - before
    known = {key for key, status in (await checks.statuses(category, level=level)).items() if status == "written"}
    if result["ok"] != len(rows) or len(made) != len(rows) or not made <= known:
        return dict(reply={k: result.get(k) for k in ("state", "ok", "failed", "ids")}, made=sorted(made), recorded=sorted(known))


async def replayed(checks, tool, category, rows, **arguments):
    """The same rows in another order, so the whole-call answer cannot catch them, write nothing and name the ids."""
    before = await elements(category)
    result = await checks.write(tool, None if arguments else rows[::-1], **arguments)
    after = await elements(category)
    named = {item.get("id") for item in result.get("existing", ())}
    if after != before or result["ok"] or result.get("already_ran") or len(named) != len(rows) or not named <= before:
        return dict(new=sorted(after - before), reply={k: result.get(k) for k in ("state", "text", "ok", "existing", "failed")})


async def deleted_then_written(checks, tool, category, rows, level):
    gone = next(key for key, status in (await checks.statuses(category, level=level)).items() if status == "written")
    start = await journal()
    await revit(DELETE, gone)
    print("      journal of the deletion of", gone, json.dumps([{k: c[k] for k in ("modified", "deleted")} for c in await journal(start)]), flush=True)
    before = await elements(category)
    result = await checks.write(tool, rows[::-1])
    made = await elements(category) - before
    status = await checks.statuses(category, level=level)
    if result["ok"] != 1 or len(made) != 1 or status.get(gone) != "removed" or status.get(*made) != "written":
        return dict(deleted=gone, made=sorted(made), statuses=status, reply=result.get("text"), failed=result.get("failed"))


async def mixed(checks, wall):
    before = await elements("OST_Walls")
    new = dict(wall, start_x=30000, end_x=30000)
    result = await checks.write("create_wall", [wall, new])
    made = await elements("OST_Walls") - before
    if result["ok"] != 1 or len(made) != 1 or [e["index"] for e in result.get("existing", ())] != [0]:
        return dict(made=sorted(made), reply=result)


async def storeys(checks, wall):
    """Two typed storeys, then the same rows as one crossed table for both: nothing new."""
    rows = [dict(wall, start_x=x, end_x=x) for x in (40000, 43000)]
    typed = []
    for base, top in zip(LEVELS, LEVELS[1:]):
        typed += [dict(row, level_name=base, top_level_name=top) for row in rows]
    for start in (0, 2):
        result = await checks.write("create_wall", typed[start:start + 2])
        if result["ok"] != 2:
            return result
    if any(name in (result.get("next") or "").split("listed in")[-1] for name in LEVELS):
        return dict(advice=result["next"])
    constants = {k: {"value": v} for k, v in rows[0].items() if k not in ("level_name", "top_level_name", "start_x", "end_x")}
    source = dict(source="table", text="x\n40000\n43000", cross=dict(source="levels", pairs=True, storeys=LEVELS[:2]),
                  map=dict(constants, level_name="level", top_level_name="next_level", start_x="x", end_x="x"))
    preview = await checks.call("call", tool="create_wall", rows_from=source, preview=True)
    if len(preview.get("existing", ())) != 4:
        return dict(preview=preview)
    return await replayed(checks, "create_wall", "OST_Walls", typed, rows_from=source)


async def set_differs(checks, wall):
    before = await elements("OST_Walls")
    rows = [dict(wall, start_x=50000, end_x=50000, set={"ALL_MODEL_INSTANCE_COMMENTS": mark}) for mark in ("A", "B")]
    first, second = [await checks.write("create_wall", [row]) for row in rows]
    if (first["ok"], second["ok"], len(await elements("OST_Walls") - before)) != (1, 1, 2):
        return dict(first=first, second=second)


async def repaired(checks, wall, door):
    """A door without a wall fails and stays findable by its place. Sent again after the wall, it closes."""
    door = dict(door, x=60000, y=3000)
    failed = await checks.write("create_door", [door])
    place = dict(level=LEVELS[0], at=dict(x=60000, y=3000))
    row, = await checks.lookup("OST_Doors", **place)
    if failed["ok"] or row["status"] != "failed" or not row.get("error"):
        return dict(reply=failed, row=row)
    await checks.write("create_wall", [dict(wall, start_x=60000, end_x=60000, start_y=0, end_y=6000)])
    fixed = await checks.write("create_door", [door])
    rows = await checks.lookup("OST_Doors", **place)
    if fixed["ok"] != 1 or [r["status"] for r in rows] != ["written"] or rows[0]["id"] not in await elements("OST_Doors"):
        return dict(reply=fixed, rows=rows)


async def deleted_after_partly_skipped(checks, wall):
    """The reply for the whole earlier call must not answer for the rows that call left alone."""
    rows = [dict(wall, start_x=x, end_x=x) for x in (70000, 71000, 72000)]
    first = await checks.write("create_wall", rows[:2])
    second = await checks.write("create_wall", rows)
    await revit(DELETE, first["ids"][0])
    before = await elements("OST_Walls")
    third = await checks.write("create_wall", rows)
    made = await elements("OST_Walls") - before
    if second["ok"] != 1 or third.get("already_ran") or third["ok"] != 1 or len(made) != 1:
        return dict(second=second, third=third, made=sorted(made))


async def undone_then_other_elements(checks, wall):
    """The designer undoes the write and draws grids. Revit 2026 gives them new ids. If a release gives them the
    ids of the undone walls, the rows must be written all the same."""
    rows = [dict(wall, start_x=x, end_x=x) for x in (80000, 81000, 82000)]
    first = await checks.write("create_wall", rows)
    await revit(UNDO)
    for _ in range(40):
        if not set(first["ids"]) & await elements("OST_Walls"):
            break
        await asyncio.sleep(0.25)
    else:
        return "Revit did not undo the write."
    grids = await revit(GRIDS, 12)
    shared = sorted(set(first["ids"]) & set(grids))
    before = await elements("OST_Walls")
    again = await checks.write("create_wall", rows)
    made = await elements("OST_Walls") - before
    print("      ids of the undone walls that grids have now:", shared, flush=True)
    if again.get("already_ran") or again["ok"] != 3 or len(made) != 3:
        return dict(first=first["ids"], grids=grids, again=again)


async def altered_then_written(checks, tool, category, row, code, *parameters, refused=False):
    """Somebody else edits the element. Its record reads changed and the row is sent. refused: Revit itself then
    rejects the second copy, here for a name in use."""
    old, = (await checks.write(tool, [row]))["ids"]
    before, start = await elements(category), await journal()
    await revit(code, old, *parameters)
    for _ in range(40):
        if changes := await journal(start):
            break
        await asyncio.sleep(0.25)
    if not any(old in change["modified"] for change in changes):
        return dict(journal=changes)
    again = await checks.write(tool, [row])
    made = await elements(category) - before
    status = await checks.statuses(category, **({"level": row["level_name"]} if "level_name" in row else {"at": {"name": row["name"]}}))
    if status.get(old) != "changed" or again.get("existing") or again.get("already_ran"):
        return dict(reply=again, old=status.get(old))
    if (len(made), again["ok"], len(again["failed"])) != ((0, 0, 1) if refused else (1, 1, 0)):
        return dict(reply=again, made=sorted(made))


async def own_edit_then_written(checks, wall, place, tool, **params):
    """The model edits its own wall and sends the row again: the wall at the old place is missing, so it is built."""
    row = dict(wall, start_x=place, end_x=place)
    old, = (await checks.write("create_wall", [row]))["ids"]
    edit = await checks.call("call", tool=tool, params=dict(params, element_ids=str(old)))
    if not (edit.get("execution") or {}).get("success"):
        return dict(edit=edit)
    before = await elements("OST_Walls")
    again = await checks.write("create_wall", [row])
    made = await elements("OST_Walls") - before
    status = await checks.statuses("OST_Walls", level=row["level_name"])
    if (again["ok"] != 1 or len(made) != 1 or again.get("already_ran") or status.get(old) != "changed"
            or not again.get("notices") or f"element {old}," not in again["notices"][0]):
        return dict(reply=again, made=sorted(made), old=status.get(old))


async def moved_in_one_batch(checks, wall):
    """The model moves its own wall and sends the three rows again in the same calls batch."""
    rows = [dict(wall, start_x=x, end_x=x) for x in (200000, 201000, 202000)]
    first = await checks.write("create_wall", rows)
    old = first["ids"][0]
    before = await elements("OST_Walls")
    again = await checks.finished("call", calls=[
        dict(tool="move_elements", params=dict(element_ids=str(old), x=0, y=20000, z=0)),
        *(dict(tool="create_wall", params=row) for row in rows)])
    made = await elements("OST_Walls") - before
    print("      ", again["text"], again.get("notices"), flush=True)
    if len(made) != 1 or [e["id"] for e in again.get("existing", ())] != first["ids"][1:] or f"element {old}," not in str(again.get("notices")):
        return dict(made=sorted(made), first=first["ids"], reply=again)


async def door_on_own_wall(checks, wall, kind):
    """A door changes the wall it is on. The wall's table is still left out, and so is the door that names the wall."""
    rows = [dict(wall, start_x=x, end_x=x) for x in (205000, 210000)]
    first = await checks.write("create_wall", rows)
    door = dict(type_name=kind, wall_id=first["ids"][0], x=205000, y=3000)
    start = await journal()
    made = await checks.write("create_door", [door])
    changed = any(first["ids"][0] in c["modified"] for c in await journal(start))
    walls = await checks.write("create_wall", rows[::-1])
    doors = await checks.write("create_door", [door, dict(door, y=1000)])
    if not changed or made["ok"] != 1 or walls["ok"] or len(walls["existing"]) != 2 or doors["ok"] != 1 or len(doors["existing"]) != 1:
        return dict(wall_modified=changed, door=made, walls=walls, doors=doors)


async def two_writes(checks, wall):
    """A table over levels goes in writes of up to 128 rows. One wall of the first is deleted by the model."""
    constants = {k: {"value": v} for k, v in wall.items() if k not in ("level_name", "top_level_name", "start_x", "end_x")}
    text = "x\n" + "\n".join(str(150000 + 500 * i) for i in range(70))
    table = dict(rows_from=dict(source="table", text=text, cross=dict(source="levels", pairs=True, storeys=LEVELS[:2]),
                                map=dict(constants, level_name="level", top_level_name="next_level", start_x="x", end_x="x")))
    start = await journal()
    first = await checks.write("create_wall", **table)
    writes = sum(bool(c["added"]) for c in await journal(start))
    ids = first["ids"]
    gone = await checks.call("call", tool="delete_elements", params=dict(element_ids=str(ids[0])))
    if not (gone.get("execution") or {}).get("success"):
        return dict(delete=gone)
    before = await elements("OST_Walls")
    again = await checks.write("create_wall", **table)
    made = await elements("OST_Walls") - before
    print(f"      rows: {first['ok']}, writes: {writes}, written again: {again['ok']}, left out: {len(again.get('existing', ()))}", flush=True)
    if writes < 2 or first["ok"] != 140 or again.get("already_ran") or again["ok"] != 1 or len(made) != 1:
        return dict(writes=writes, first=first["ok"], again={k: again.get(k) for k in ("text", "ok", "ids", "failed")})


async def joined_wall(checks, wall):
    """A later wall of this session joins this one, so the journal names it as modified. A creating write of this session is the one
    change that does not count."""
    row = dict(wall, start_x=100000, end_x=106000, start_y=0, end_y=0)
    old, = (await checks.write("create_wall", [row]))["ids"]
    start = await journal()
    await checks.write("create_wall", [dict(row, start_x=106000, end_x=106000, end_y=3000)])
    changes = await journal(start)
    again = await checks.write("create_wall", [row, dict(row, start_y=9000, end_y=9000)])
    print("      journal of the later wall:", json.dumps([{k: c[k] for k in ("added", "modified")} for c in changes]), flush=True)
    if not any(old in c["modified"] for c in changes) or [e.get("id") for e in again.get("existing", ())] != [old] or again["ok"] != 1:
        return dict(wall=old, reply=again)


async def equal_rows(checks, wall):
    """Two equal rows are two walls. When one is deleted, that one is built again."""
    rows = [dict(wall, start_x=130000, end_x=130000)] * 2
    first = await checks.write("create_wall", rows, run_again=True)
    left = await checks.write("create_wall", [*rows, dict(rows[0], start_x=131000, end_x=131000)])
    await revit(DELETE, first["ids"][1])
    again = await checks.write("create_wall", rows)
    if (first["ok"], left["ok"], again["ok"]) != (2, 1, 1) or [e["id"] for e in again["existing"]] != first["ids"][:1]:
        return dict(first=first, left=left, again=again)


async def single_and_table(checks, wall):
    """A single call and a table of one tool leave out each other's rows."""
    one, two = (dict(wall, start_x=x, end_x=x) for x in (133000, 134000))
    before = await elements("OST_Walls")
    await checks.call("call", tool="create_wall", params=one)
    table = await checks.write("create_wall", [one])
    await checks.write("create_wall", [two])
    single = await checks.call("call", tool="create_wall", params=two)
    made = await elements("OST_Walls") - before
    if len(made) != 2 or {r["existing"][0]["id"] for r in (table, single)} != made:
        return dict(made=sorted(made), table=table, single=single)


async def other_functions(checks, base):
    """Rows of harness_code and of a saved tool of the user are never left out by the table."""
    rows = [dict(levelName=base, x=x, y=0) for x in (136000, 137000)]
    counts = []
    for form in (dict(rows=rows), dict(rows=rows), dict(rows=[{}], **{k: v for k, v in NEXT_BAY.items() if k != "rows"}),
                 dict(rows=[{}], **{k: v for k, v in NEXT_BAY.items() if k != "rows"})):
        counts.append((await checks.finished("code", **({} if "name" in form else OWN_WALL), **form))["ok"])
    counts.append((await checks.write(OWN_WALL["name"], rows[::-1]))["ok"])
    if counts != [2, 2, 1, 1, 2]:
        return dict(written=counts)


async def gap(checks, wall):
    """More outside changes than the add-in keeps: nothing is proven, so the call runs as without the record."""
    rows = [dict(wall, start_x=x, end_x=x) for x in (140000, 141000)]
    await checks.write("create_wall", rows)
    other, = (await checks.write("create_wall", [dict(wall, start_x=139000, end_x=139000)]))["ids"]
    start = await journal()
    client = RevitClient()
    await client.connect()
    try:
        for i in range(510):
            await client.send_code(TOUCH, [other, str(i)])
    finally:
        await client.disconnect()
    kept = await journal(start)
    again = await checks.write("create_wall", rows[::-1])
    after = await checks.write("create_wall", rows[::-1] + [dict(wall, start_x=142000, end_x=142000)])
    print(f"      changes made: {await journal() - start}, entries the add-in still had: {len(kept)}", flush=True)
    if len(kept) > 500 or again["ok"] != 2 or again.get("existing") or after["ok"] != 1 or len(after["existing"]) != 2:
        return dict(entries=len(kept), again=again, after=after)


async def run_again_forms(checks, wall, base):
    """The same call is left alone, and run_again: true builds a second copy. One line per call form."""
    def at(x):
        return dict(wall, start_x=x, end_x=x)

    source = dict(source="table", text="x\n112000\n113000", map=dict(
        {k: {"value": v} for k, v in wall.items() if k not in ("start_x", "end_x")}, start_x="x", end_x="x"))
    forms = {
        "rows": ("call", dict(tool="create_wall", rows=[at(110000), at(111000)]), 2),
        "rows_from": ("call", dict(tool="create_wall", rows_from=source), 2),
        "calls": ("call", dict(calls=[dict(tool="create_wall", params=at(x)) for x in (114000, 115000)]), 2),
        "one call with params": ("call", dict(tool="create_wall", params=at(118000)), 1)}
    for name, (tool, form, size) in forms.items():
        async def one():
            counts, replies = [], []
            for again in (False, False, True):
                before = await elements("OST_Walls")
                reply = await checks.call(tool, **form, **({"run_again": True} if again else {}))
                replies.append({k: reply.get(k) for k in ("state", "code", "text")})
                counts.append(len(await elements("OST_Walls") - before))
            if counts != [size, 0, size]:
                return dict(written=counts, replies=replies)
        await checks.case(f"run_again builds a second copy: {name}", one())


async def one_error_many_rows(checks, beam):
    """38 rows with the same wrong parameter are one group. A lookup gives every row, and the corrected table closes them."""
    rows = [dict(beam, start_y=300000 + 1000 * i, end_y=300000 + 1000 * i) for i in range(38)]
    before = (await checks.call("state"))["repairs_open"]
    failed = await checks.write("create_beam", [dict(row, set={"start_offset": 0}) for row in rows])
    board = await checks.call("state")
    group = board["repairs"][-1]
    found, offset, pages, errors = [], 0, 0, set()
    while offset is not None:
        page = (await checks.call("state", repairs=dict(group=group["group"], offset=offset)))["repairs"]
        found += page["rows"]
        errors |= {page["error"]} if "error" in page else set()
        offset, pages = page.get("next_offset"), pages + 1
    print(f"      repairs in harness_state: {len(json.dumps(board['repairs'], ensure_ascii=False))} characters, {pages} pages", flush=True)
    fixed = await checks.write("create_beam", rows)
    after = (await checks.call("state"))["repairs_open"]
    if (failed["ok"], group["count"], fixed["ok"], after) != (0, 38, 38, before) or errors != {failed["failed"][0]["error"]} \
            or [r["index"] for r in found] != list(range(38)) or [r["row"]["start_y"] for r in found] != [r["start_y"] for r in rows]:
        return dict(failed=failed["text"], group=group, rows=len(found), errors=len(errors), fixed=fixed["text"], open=after)


async def type_material(checks, category, seed, tool, row):
    """A material set on a new type arrives on its instances, and the reply says when the type itself reads back empty."""
    name = "WE material " + category
    await checks.write("ensure_material", [dict(name=name)])
    made = await checks.write("ensure_family_type", [
        dict(category=category, name="WE " + category, seed_type=seed, set={"STRUCTURAL_MATERIAL_PARAM": {"material": name}})])
    if made["ok"] != 1:
        return made
    told = any("STRUCTURAL_MATERIAL_PARAM is set on type" in note for note in made.get("notices", ()))
    placed = await checks.write(tool, [dict(row, type_name="WE " + category)])
    on_type, on_instance = [await revit(MATERIAL_OF, key) for key in (made["ids"][0], placed["ids"][0])]
    if on_instance != name or told != (on_type == "(none)"):
        return dict(type=on_type, instance=on_instance, notices=made.get("notices"))


async def levels_agree(checks):
    """Level 1 and level 2 count what level 3 lists, and Revit has every id listed as written."""
    overview = (await checks.call("state"))["elements"]
    print("      as_of", overview.pop("as_of"), "journal", await journal(), flush=True)
    problems = {}
    for category, counts in overview.items():
        rows = []
        page = (await checks.call("state", elements=dict(category=category)))["elements"]
        for name in dict.fromkeys(group["level"] for group in page["groups"]):
            rows += await checks.lookup(category, level=name)
        real = await elements(category)
        listed = [row["id"] for row in rows if row["status"] in ("written", "existing")]
        sums = {status: sum(group.get(status, 0) for group in page["groups"]) for status in counts}
        if not set(listed) <= real or len(listed) != counts["written"] or sums != counts:
            problems[category] = dict(level1=counts, level2=sums, level3=len(listed), missing=sorted(set(listed) - real))
        print("     ", category, json.dumps(counts), "ids", listed[:4], flush=True)
    return problems


async def run(checks):
    await checks.write("create_level", [dict(name=n, elevation=z) for n, z in ELEVATIONS.items()])
    names = await revit(TYPES)
    first = {category: found[0] for category, found in names.items() if found}
    if "OST_Walls" not in first:
        raise RuntimeError("The document has no basic wall type with a unique name.")
    base, top = LEVELS[:2]
    wall = dict(level_name=base, top_level_name=top, start_x=20000, start_y=0, end_x=20000, end_y=6000, type_name=first["OST_Walls"])
    corners = [(0, 0), (12000, 0), (12000, 8000), (0, 8000)]
    room = [dict(wall, start_x=a[0], start_y=a[1], end_x=b[0], end_y=b[1]) for a, b in zip(corners, corners[1:] + corners[:1])]
    # A beam's elevation is an absolute Z, and Revit gives the beam the reference level nearest to it. create_beam
    # verifies the ends at that Z and the reference level against level_name, so both must name the same storey.
    tables = {
        "walls": ("create_wall", [*room, wall]),
        "columns": ("create_structural_column", [dict(level_name=base, top_level_name=top, x=x, y=20000) for x in (0, 6000)]),
        "beams": ("create_beam", [dict(level_name=top, start_x=0, start_y=y, end_x=6000, end_y=y, elevation=ELEVATIONS[top])
                                  for y in (20000, 26000)]),
        "floors": ("create_floor", [dict(level_name=base, x=x, y=30000, width=5000, length=4000) for x in (0, 10000)]),
        "rooms": ("create_room", [dict(level_name=base, x=6000, y=4000)]),
        "doors": ("create_door", [dict(level_name=base, x=x, y=0) for x in (3000, 9000)]),
        "windows": ("create_window", [dict(level_name=base, x=x, y=8000, sill_height=900) for x in (3000, 9000)]),
    }
    for kind, (tool, rows) in tables.items():
        category = KINDS[kind]
        if kind != "rooms":
            if category not in first:
                checks.report(f"{kind}: ids recorded, replay writes nothing", None, "no loaded type with a unique name")
                continue
            rows = [dict(row, type_name=first[category]) for row in rows]
            tables[kind] = tool, rows
        level = rows[0]["level_name"]
        await checks.case(f"{kind}: ids recorded on write", recorded(checks, tool, category, rows, level))
        if len(rows) == 1:
            # One row has no other order. Give the default of an optional argument, which is the same row.
            rows = [dict(rows[0], room_name="")]
        await checks.case(f"{kind}: replay writes nothing", replayed(checks, tool, category, rows))
    if KINDS["columns"] in first:
        tool, rows = tables["columns"]
        await checks.case("deleted in Revit, then written again", deleted_then_written(checks, tool, KINDS["columns"], rows, base))
    else:
        checks.report("deleted in Revit, then written again", None, "no column type")
    await checks.case("one repeated and one new row write one", mixed(checks, wall))
    await checks.case("typed rows and rows_from are the same rows", storeys(checks, wall))
    await checks.case("rows that differ only in set are both written", set_differs(checks, wall))
    if KINDS["doors"] in first:
        await checks.case("a failed row is found by its place and closes when repaired",
                          repaired(checks, wall, dict(level_name=base, type_name=first["OST_Doors"])))
    else:
        checks.report("a failed row is found by its place and closes when repaired", None, "no door type")
    await checks.case("deleted after a partly skipped call, then written again", deleted_after_partly_skipped(checks, wall))
    await checks.case("undone, other elements drawn, then written again", undone_then_other_elements(checks, wall))
    def at(x):
        return dict(wall, start_x=x, end_x=x)

    edits = {
        "moved": ("create_wall", KINDS["walls"], at(90000), MOVE, 700),
        "moved by 100 mm along its own line": ("create_wall", KINDS["walls"], dict(at(0), start_y=-9000, end_x=6000, end_y=-9000), MOVE, 100),
        "retyped": ("create_wall", KINDS["walls"], at(92000), RETYPE),
        "raised": ("create_wall", KINDS["walls"], at(94000), SET, "WALL_BASE_OFFSET", 500),
        "put on another level": ("create_wall", KINDS["walls"], {**{k: v for k, v in at(96000).items() if k != "top_level_name"}, "height": 3000}, SET, "WALL_BASE_CONSTRAINT", LEVELS[2]),
        "floor edge edited": ("create_floor", KINDS["floors"], dict(tables["floors"][1][0], y=50000), FLOOR_EDGE)}
    if KINDS["windows"] in first:
        window = dict(tables["windows"][1][0], x=6000)
        edits["window sill raised"] = "create_window", KINDS["windows"], window, SET, "INSTANCE_SILL_HEIGHT_PARAM", 1200
    for name, edit in edits.items():
        await checks.case(f"{name}: reads changed and the row is written", altered_then_written(checks, *edit))
    await checks.case("grid moved: reads changed and Revit decides about the name", altered_then_written(
        checks, "create_grid", "OST_Grids", dict(name="WE-A", start_x=-90000, start_y=0, end_x=-90000, end_y=9000), MOVE, 700, refused=True))
    await checks.case("a wall that a later wall of this session joined is left out", joined_wall(checks, wall))
    await checks.case("moved by move_elements: reads changed and the row is written",
                      own_edit_then_written(checks, wall, 145000, "move_elements", x=700, y=0, z=0))
    await checks.case("edited by set_parameter: reads changed and the row is written", own_edit_then_written(
        checks, wall, 147000, "set_parameter", parameter_name="ALL_MODEL_INSTANCE_COMMENTS", value="A"))
    await checks.case("moved and sent again in one calls batch: that row alone is written", moved_in_one_batch(checks, wall))
    if KINDS["doors"] in first:
        await checks.case("a door on an own wall: wall and door are left out", door_on_own_wall(checks, wall, first["OST_Doors"]))
    await checks.case("a table in two writes, one element of the first deleted: it is built again", two_writes(checks, wall))
    await checks.case("equal rows are walls of their own", equal_rows(checks, wall))
    await checks.case("a single call and a table leave out each other's rows", single_and_table(checks, wall))
    await run_again_forms(checks, wall, base)
    await checks.case("rows of harness_code and of a user tool are written each time", other_functions(checks, base))
    await checks.case("a gap in the journal: the rows are written", gap(checks, wall))
    await checks.case("the three levels agree with Revit", levels_agree(checks))
    # Last: the record counts a new type under its category, and levels_agree compares instances only.
    for kind in ("columns", "beams"):
        category = KINDS[kind]
        if category in first:
            tool, rows = tables[kind]
            await checks.case(f"{kind}: a material set on a new type is on its instances and the reply says where", type_material(
                checks, category, first[category], tool, {k: v + 90000 if k in ("y", "start_y", "end_y") else v for k, v in rows[0].items()}))
        else:
            checks.report(f"{kind}: a material set on a new type is on its instances and the reply says where", None, "no type")
    if KINDS["beams"] in first:
        await checks.case("38 rows with one error: one group, every row on request, closed when written", one_error_many_rows(checks, tables["beams"][1][0]))
    else:
        checks.report("38 rows with one error: one group, every row on request, closed when written", None, "no beam type")


async def main(options):
    facts = await revit(FACTS)
    active, wanted = (os.path.normcase(os.path.abspath(p)) if p else "" for p in (facts["path"], options.model))
    if active != wanted:
        print(f"STOP: the active document is {facts['path'] or 'unsaved'}, not {options.model}")
        return 2
    if set(LEVELS) & set(facts["levels"]):
        print("STOP: this document was used by an earlier run. Open a fresh copy.")
        return 2
    command = Path(sys.executable).with_name("revit-harness" + (".exe" if os.name == "nt" else ""))
    with tempfile.TemporaryDirectory(prefix="written-elements-", ignore_cleanup_errors=True) as data:
        env = {**os.environ, "REVIT_BRIDGE_DATA_DIR": data, "REVIT_HARNESS_ABLATION": ""}
        server = StdioServerParameters(command=str(command), args=["mcp", "--confirm", "ask", *options.harness_args], env=env, cwd=data)
        async with stdio_client(server) as streams, ClientSession(*streams, elicitation_callback=approve) as client:
            await client.initialize()
            checks = Checks(client)
            status = await checks.call("status")
            if status.get("mode_pending"):
                await checks.call("mode", mode="ask", mode_ticket=status["mode_ticket"])
            try:
                await run(checks)
            except Exception as exc:
                checks.report("run to the end", False, f"{type(exc).__name__}: {exc}")
    passed, failed, skipped = (sum(r is value for r in checks.results) for value in (True, False, None))
    print(f"{passed} passed, {failed} failed, {skipped} skipped")
    return int(passed != len(checks.results))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", required=True, help="the .rvt that must be the active document")
    parser.add_argument("harness_args", nargs="*", help="more arguments for revit-harness mcp, after --")
    sys.exit(asyncio.run(main(parser.parse_args())))
