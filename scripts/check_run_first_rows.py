"""Check against real Revit that a new row function runs first and is reviewed and saved afterwards.

usage: python scripts/check_run_first_rows.py --model <path of the open .rvt> [--delay 8]

Open a fresh copy of a blank template first. The script writes levels, floors, walls, openings and model lines
into the active document, in unattended mode. It stops when the active document is not the file named by --model.
It never saves or closes a document. It starts this environment's "revit-harness mcp" over stdio with its own data
folder. The monitor is a stub in this process on a loopback port: it waits --delay seconds, then sends the verdict
the case chose. No model provider is contacted. One PASS, FAIL or SKIP line per case, with the measured seconds of
each call; the exit code is 0 only when every case passed.
"""
import argparse
import asyncio
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import tempfile
from threading import Thread
import time

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from check_written_elements import FACTS, Checks, elements, revit

LEVELS = ["RF-1", "RF-2", "RF-3"]
OWN = dict(own_function_reason="This check exercises the row function path of harness_code itself.")
SETUP = """var levels = new FilteredElementCollector(document).OfClass(typeof(Level)).Cast<Level>().ToDictionary(l => l.Name);
var type = new FilteredElementCollector(document).OfClass(typeof(FloorType)).Cast<FloorType>().First(t => !t.IsFoundationSlab);
CurveLoop Box(double z) {
    var p = new[] { new XYZ(0, 0, z), new XYZ(100, 0, z), new XYZ(100, 50, z), new XYZ(0, 50, z) };
    var loop = new CurveLoop();
    for (int i = 0; i < 4; i++) loop.Append(Line.CreateBound(p[i], p[(i + 1) % 4]));
    return loop;
}
foreach (string name in new[] { "RF-1", "RF-2" })
    Floor.Create(document, new List<CurveLoop> { Box(levels[name].ProjectElevation) }, type.Id, levels[name].Id);
var walls = new List<long>();
for (int i = 0; i < 4; i++) {
    var line = Line.CreateBound(new XYZ(10 + 20 * i, 5, 0), new XYZ(10 + 20 * i, 20, 0));
    var wall = Wall.Create(document, line, levels["RF-2"].Id, false);
    wall.get_Parameter(BuiltInParameter.WALL_USER_HEIGHT_PARAM).Set(14.0);
    walls.Add(wall.Id.Value);
}
if (!new FilteredElementCollector(document).OfClass(typeof(ViewPlan)).Cast<ViewPlan>().Any(v => v.GenLevel?.Name == "RF-1"))
    ViewPlan.Create(document, new FilteredElementCollector(document).OfClass(typeof(ViewFamilyType)).Cast<ViewFamilyType>()
        .First(t => t.ViewFamily == ViewFamily.FloorPlan).Id, levels["RF-1"].Id);
return new { type = type.Name, walls };"""
NUMBERS = [dict(name=n, type="double", unit="mm") for n in ("x1", "y1", "x2", "y2")]
LEVEL_NAME = dict(name="levelName", type="string")
SLOPED = dict(
    OWN, name="create_sloped_floor", task="Create sloped floor slabs", uses=["TypeByName", "LevelByName", "Ft"],
    parameters=[LEVEL_NAME, dict(name="typeName", type="string"), *NUMBERS,
                dict(name="topZ1", type="double", unit="mm"), dict(name="topZ2", type="double", unit="mm")],
    description="Create one rectangular floor and tilt it along Y from topZ1 to topZ2. Returns the new floor.",
    code="""var ft = TypeByName<FloorType>(document, typeName);
var lvl = LevelByName(document, levelName);
var z = lvl.ProjectElevation;
XYZ p0 = new XYZ(Ft(x1), Ft(y1), z);
XYZ p1 = new XYZ(Ft(x2), Ft(y1), z);
XYZ p2 = new XYZ(Ft(x2), Ft(y2), z);
XYZ p3 = new XYZ(Ft(x1), Ft(y2), z);
CurveLoop loop = new CurveLoop();
loop.Append(Line.CreateBound(p0, p1));
loop.Append(Line.CreateBound(p1, p2));
loop.Append(Line.CreateBound(p2, p3));
loop.Append(Line.CreateBound(p3, p0));
Floor f = Floor.Create(document, new List<CurveLoop>{loop}, ft.Id, lvl.Id, true, Line.CreateBound(p0, p1), 0.0);
document.Regenerate();
var ed = f.GetSlabShapeEditor();
if (!ed.IsEnabled) ed.Enable();
document.Regenerate();
foreach (SlabShapeVertex v in ed.SlabShapeVertices)
{
    double ymm = v.Position.Y * 304.8;
    double target = topZ1 + (topZ2 - topZ1) * (ymm - y1) / (y2 - y1);
    double cur = v.Position.Z * 304.8;
    ed.ModifySubElement(v, (target - cur) / 304.8);
}
document.Regenerate();
return f;""")
OPENING = dict(
    OWN, name="create_floor_opening", task="Cut stair openings", uses=["LevelByName", "Ft"], parameters=[LEVEL_NAME, *NUMBERS],
    code="""var lvl = LevelByName(document, levelName);
var floor = new FilteredElementCollector(document).OfClass(typeof(Floor)).Cast<Floor>().First(f => f.LevelId == lvl.Id);
double z = lvl.ProjectElevation;
CurveArray ca = new CurveArray();
ca.Append(Line.CreateBound(new XYZ(Ft(x1), Ft(y1), z), new XYZ(Ft(x2), Ft(y1), z)));
ca.Append(Line.CreateBound(new XYZ(Ft(x2), Ft(y1), z), new XYZ(Ft(x2), Ft(y2), z)));
ca.Append(Line.CreateBound(new XYZ(Ft(x2), Ft(y2), z), new XYZ(Ft(x1), Ft(y2), z)));
ca.Append(Line.CreateBound(new XYZ(Ft(x1), Ft(y2), z), new XYZ(Ft(x1), Ft(y1), z)));
return document.Create.NewOpening(floor, ca, false);""")
SEPARATION = dict(
    OWN, name="create_room_separation_line", task="Separate two rooms", uses=["LevelByName", "Ft"],
    parameters=[LEVEL_NAME, *NUMBERS],
    code="""var lvl = LevelByName(document, levelName);
ViewPlan vp = new FilteredElementCollector(document).OfClass(typeof(ViewPlan)).Cast<ViewPlan>().First(v => !v.IsTemplate && v.ViewType == ViewType.FloorPlan && v.GenLevel != null && v.GenLevel.Name == levelName);
double z = lvl.ProjectElevation;
SketchPlane sp = SketchPlane.Create(document, Plane.CreateByNormalAndOrigin(XYZ.BasisZ, new XYZ(0, 0, z)));
CurveArray ca = new CurveArray();
ca.Append(Line.CreateBound(new XYZ(Ft(x1), Ft(y1), z), new XYZ(Ft(x2), Ft(y2), z)));
return document.Create.NewRoomBoundaryLines(sp, ca, vp).get_Item(0);""")
ATTACH = dict(
    OWN, name="attach_wall_top", task="Attach wall tops to the sloped floor", uses=[],
    parameters=[dict(name="wallId", type="int"), dict(name="targetId", type="int")],
    code="""Wall wall = document.GetElement(new ElementId((long)wallId)) as Wall;
wall.AddAttachment(new ElementId((long)targetId), AttachmentLocation.Top);
document.Regenerate();
return wall;""")
LINE = """var level = new FilteredElementCollector(document).OfClass(typeof(Level)).Cast<Level>().First(l => l.Name == levelName);
{extra}return Wall.Create(document, Line.CreateBound(new XYZ(x, 0, level.ProjectElevation), new XYZ(x, 10, level.ProjectElevation)), level.Id, false);"""


def own_wall(name, extra=""):
    return dict(OWN, name=name, task="Place walls with an own function", code=LINE.replace("{extra}", extra),
                parameters=[LEVEL_NAME, dict(name="x", type="double")])


class Stub(BaseHTTPRequestHandler):
    """The monitor endpoint. Its verdict and delay belong to the server object."""
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(json.loads(body["messages"][-1]["content"].split("\n", 1)[0]))
        time.sleep(self.server.delay)
        rejected = self.server.verdict == "reject"
        verdict = dict(verdict=self.server.verdict, grounds="mismatch" if rejected else None, notes=[], question=None,
                       reason="The code does something else than the task." if rejected else "Creates what the task names.")
        call = dict(index=0, id="call_0", type="function", function=dict(name="monitor", arguments=json.dumps(verdict)))
        chunks = [dict(choices=[dict(delta=dict(role="assistant", tool_calls=[call]), finish_reason=None)]),
                  dict(choices=[dict(delta={}, finish_reason="tool_calls")])]
        data = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(data.encode())
        except OSError:
            pass  # the harness stopped first

    def log_message(self, *args):
        pass


class Run(Checks):
    def __init__(self, client, stub, data):
        super().__init__(client)
        self.stub, self.data = stub, data

    async def timed(self, label, form, /, **arguments):
        self.stub.requests.clear()
        start = time.monotonic()
        reply = await self.call(form, **arguments)
        seconds = time.monotonic() - start
        shown = {k: reply.get(k) for k in ("state", "code", "ok", "monitor", "review_state", "review_first_because", "tool",
                                           "monitor_reviewed", "notice", "row_checks", "text") if reply.get(k) is not None}
        print(f"     {label}: {seconds:.1f} s", json.dumps(shown, ensure_ascii=False)[:600], flush=True)
        return reply, seconds

    def saved(self, name):
        return any(self.data.rglob(name + ".y*ml"))

    async def settled(self, name):
        """The problems of a function's runs, once every pending review has its verdict."""
        end = await self.call("review_tools")
        return [row for row in end.get("ran_before_review") or () if row["tool"] == name]


def quick(run, reply, seconds, state="done"):
    if reply.get("state") != state or reply.get("review_state") != "pending" or seconds > run.stub.delay * 0.75:
        return dict(seconds=round(seconds, 1), reply={k: reply.get(k) for k in (
            "state", "code", "text", "failed", "review_state", "review_first_because", "row_checks", "notice")})


async def runs_first(run, function, rows, category, again=None):
    """The rows exist when the reply comes. The function is saved after the review and then needs none."""
    name = function["name"]
    before = await elements(category)
    reply, seconds = await run.timed(f"{name}, {len(rows)} rows", "code", **function, rows=rows)
    if problem := quick(run, reply, seconds):
        return problem
    if run.saved(name) or len(await elements(category) - before) != len(rows):
        return "saved before the verdict, or the rows are not in Revit"
    if again:
        reply, seconds = await run.timed("  the next call by name, review pending", "call", tool=name, rows=again[0])
        if problem := quick(run, reply, seconds):
            return problem
    problems = await run.settled(name)
    if problems or not run.saved(name):
        return dict(problems=problems, saved=run.saved(name))
    if again:
        reply, seconds = await run.timed("  a call after the approval", "call", tool=name, rows=again[1])
        if reply.get("monitor") != "tool_approved" or reply.get("state") != "done" or run.stub.requests:
            return {k: reply.get(k) for k in ("state", "text", "monitor")}


async def edits_only(run, walls, floor):
    """A function that creates nothing cannot pass the table's count check. It runs first but is not saved."""
    reply, seconds = await run.timed(f"attach_wall_top, {len(walls)} rows", "code", **ATTACH,
                                     rows=[dict(wallId=w, targetId=floor) for w in walls])
    if problem := quick(run, reply, seconds, "check"):
        return problem
    problems = await run.settled("attach_wall_top")
    if problems or run.saved("attach_wall_top"):
        return dict(problems=problems, saved=run.saved("attach_wall_top"))


async def rejected(run):
    function = own_wall("rejected_wall")
    before = await elements("OST_Walls")
    run.stub.verdict = "reject"
    try:
        reply, seconds = await run.timed("rejected_wall, 3 rows", "code", **function,
                                         rows=[dict(levelName="RF-3", x=200 + 10 * i) for i in range(3)])
        if problem := quick(run, reply, seconds):
            return problem
        problem, = await run.settled("rejected_wall") or [{}]
        made = await elements("OST_Walls") - before
        print("     problem:", json.dumps({k: problem.get(k) for k in ("review_state", "grounds", "ids", "next")}), flush=True)
        if problem.get("review_state") != "rejected" or len(made) != 3 or not made <= set(problem.get("ids") or ()):
            return dict(problem=problem, made=sorted(made))
        if run.saved("rejected_wall") or "was not saved" not in problem["next"]:
            return "the rejected function was saved"
        named, _ = await run.timed("  a call by its name", "call", tool="rejected_wall", rows=[dict(levelName="RF-3", x=300)])
        if named.get("state") != "error":
            return "a rejected function still ran by name"
        run.stub.verdict = "approve"
        reply, seconds = await run.timed("  the same code sent again", "code", **function, rows=[dict(levelName="RF-3", x=310)])
        if reply.get("review_first_because") != "prior_review" or seconds < run.stub.delay:
            return dict(seconds=seconds, because=reply.get("review_first_because"))
        shown = (await run.call("status")).get("run_first")
        if not shown["enabled"]:
            return shown
    finally:
        run.stub.verdict = "approve"


async def fails(run):
    before = await elements("OST_Walls")
    function = own_wall("failing_wall", 'if (x > 0) throw new InvalidOperationException("no place for this wall");\n')
    reply, seconds = await run.timed("failing_wall, 2 rows", "code", **function, rows=[dict(levelName="RF-3", x=x) for x in (400, 410)])
    problems = await run.settled("failing_wall")
    if (reply.get("ok") != 0 or reply.get("review_state") != "not_reviewed" or run.stub.requests or problems
            or run.saved("failing_wall") or await elements("OST_Walls") != before or seconds > run.stub.delay * 0.75):
        return dict(seconds=seconds, reviews=len(run.stub.requests), reply={k: reply.get(k) for k in ("state", "ok", "failed", "review_state")})
    corrected, seconds = await run.timed("  corrected under the same name", "code", **own_wall("failing_wall"), rows=[dict(levelName="RF-3", x=400)])
    problem = quick(run, corrected, seconds)
    await run.settled("failing_wall")
    return problem or (None if run.saved("failing_wall") else "the corrected function was not saved")


async def review_first(run):
    extra = "var old = new FilteredElementCollector(document).OfClass(typeof(Wall)).FirstOrDefault(w => w.Name == levelName);\nif (old != null) document.Delete(old.Id);\n"
    reply, seconds = await run.timed("deleting_wall, 1 row", "code", **own_wall("deleting_wall", extra), rows=[dict(levelName="RF-3", x=500)])
    if reply.get("state") != "done" or reply.get("review_state") or not reply.get("monitor_reviewed") or seconds < run.stub.delay:
        return dict(seconds=seconds, reply={k: reply.get(k) for k in ("state", "text", "review_state", "review_first_because")})


async def run_cases(run):
    status = await run.call("status")
    settled = await run.call("mode", mode_ticket=status["mode_ticket"], mode="unattended", shown=True,
                             policy='"Never ask the user for approval."')
    if settled.get("mode") != "unattended":
        raise RuntimeError(json.dumps(settled, ensure_ascii=False)[:600])
    card = await run.call("call", tool="create_level", rows=[
        dict(name=name, elevation=z) for name, z in zip(LEVELS, (60000, 64000, 68000))])
    if card.get("state") != "card":
        raise RuntimeError(json.dumps(card, ensure_ascii=False)[:900])
    built = await run.call("confirm", session_id=card["session_id"], card_id=card["card"]["card_id"], designer_decision="autonomy")
    if built.get("state") != "done":
        raise RuntimeError(json.dumps([card.get("text"), built], ensure_ascii=False)[:900])
    facts = await revit(SETUP)
    box = lambda x, y, dx, dy: dict(x1=x, y1=y, x2=x + dx, y2=y + dy)
    slab = lambda y, top1, top2: dict(box(-100, y, 30000, 7000), levelName="RF-3", typeName=facts["type"], topZ1=top1, topZ2=top2)
    await run.case("a: a sloped floor function runs first, serves the next call and is saved", runs_first(
        run, SLOPED, [slab(-100, 67800, 68200), slab(6900, 68200, 67800)], "OST_Floors",
        ([slab(20000, 67800, 68200)], [slab(30000, 67800, 68200)])))
    await run.case("a: openings, two in one floor, run first and are saved", runs_first(
        run, OPENING, [dict(box(x, 9000, 3000, 5000), levelName=level) for level in LEVELS[:2] for x in (1000, 20000)],
        "OST_FloorOpening"))
    await run.case("a: a room separation line runs first and is saved", runs_first(
        run, SEPARATION, [dict(x1=1000, y1=3000, x2=9000, y2=3000, levelName="RF-1")], "OST_RoomSeparationLines"))
    sloped = sorted(await elements("OST_Floors"))  # the two flat floors come first
    await run.case("a: a function that only edits runs first, is reviewed and is not saved", edits_only(run, facts["walls"], sloped[2]))
    await run.case("b: rejected afterwards: rows stay and are named, the function is not saved", rejected(run))
    await run.case("c: every row fails: no review, nothing saved, the corrected code runs first", fails(run))
    await run.case("d: code that can delete is still reviewed before it runs", review_first(run))
    shown = (await run.call("status")).get("run_first")
    print("     run_first:", json.dumps(shown), flush=True)
    run.report("run-first stayed on", shown["enabled"], shown)


async def main(options):
    facts = await revit(FACTS)
    active, wanted = (os.path.normcase(os.path.abspath(p)) if p else "" for p in (facts["path"], options.model))
    if active != wanted:
        print(f"STOP: the active document is {facts['path'] or 'unsaved'}, not {options.model}")
        return 2
    if set(LEVELS) & set(facts["levels"]):
        print("STOP: this document was used by an earlier run. Open a fresh copy.")
        return 2
    stub = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    stub.daemon_threads = True
    stub.delay, stub.verdict, stub.requests = options.delay, "approve", []
    Thread(target=stub.serve_forever, daemon=True).start()
    command = Path(sys.executable).with_name("revit-harness" + (".exe" if os.name == "nt" else ""))
    try:
        with tempfile.TemporaryDirectory(prefix="run-first-", ignore_cleanup_errors=True) as data:
            models = Path(data, "roles.yml")
            entry = f"{{base_url: http://127.0.0.1:{stub.server_port}/v1, model: stub, api_key_env: STUB_MONITOR_KEY}}"
            models.write_text(f"models:\n  stub: {entry}\nroles: {{planner: stub, monitor: stub}}\n", encoding="utf-8")
            env = {**os.environ, "REVIT_BRIDGE_DATA_DIR": data, "REVIT_HARNESS_ABLATION": "", "STUB_MONITOR_KEY": "stub-key",
                   "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
            server = StdioServerParameters(command=str(command), args=["mcp", "--models", str(models), *options.harness_args],
                                           env=env, cwd=data)
            async with stdio_client(server) as streams, ClientSession(*streams) as client:
                await client.initialize()
                run = Run(client, stub, Path(data))
                try:
                    await run_cases(run)
                except Exception as exc:
                    run.report("run to the end", False, f"{type(exc).__name__}: {exc}")
    finally:
        stub.shutdown()
    passed = sum(r is True for r in run.results)
    print(f"{passed} passed, {len(run.results) - passed} failed")
    return int(passed != len(run.results))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", required=True, help="the .rvt that must be the active document")
    parser.add_argument("--delay", type=float, default=8, help="seconds the stub monitor takes for a review")
    parser.add_argument("harness_args", nargs="*", help="more arguments for revit-harness mcp, after --")
    sys.exit(asyncio.run(main(parser.parse_args())))
