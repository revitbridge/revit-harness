"""Check against real Revit that harness_status built names the row checks that ran for each tool.

usage: python scripts/check_built_coverage.py --model <path of the open .rvt>

Open a fresh copy of a template first. The script writes levels, columns, walls, beams, floors, doors and a grid
into the active document. It stops when the active document is not the file named by --model. It never saves or
closes a document. It starts this environment's "revit-harness mcp" over stdio with its own data folder, in ask
mode, answers each approval form with "once" and needs no model. It prints one PASS, FAIL or SKIP line per tool and
a table of the expected and the reported checks. A kind without a loaded type is a SKIP. The exit code is 0 when
nothing failed.
"""
import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from check_written_elements import FACTS, TYPES, Checks, approve, revit

LEVELS = ["BC-1", "BC-2", "BC-3"]
ELEVATIONS = (60000, 64000, 68000)
VERIFIED = ["created", "verify"]
# No verify body, and a beam has no check of its kind: only IsCreated runs.
BEAM = dict(
    name="own_beam", task="Place beams with an own function", uses=["TypeByName", "LevelByName", "Ft"],
    description="Places one level beam along X at the given position. Returns the new beam.",
    keep_reason="This check needs a row function that brings no verify body of its own.",
    parameters=[dict(name="typeName", type="string"), dict(name="levelName", type="string"),
                dict(name="x", type="double", unit="mm"), dict(name="y", type="double", unit="mm")],
    code="""var symbol = TypeByName<FamilySymbol>(document, typeName);
if (!symbol.IsActive) symbol.Activate();
var level = LevelByName(document, levelName);
double z = level.ProjectElevation;
return document.Create.NewFamilyInstance(Line.CreateBound(new XYZ(Ft(x), Ft(y), z), new XYZ(Ft(x + 6000), Ft(y), z)),
    symbol, level, StructuralType.Beam);""")


async def write(checks, form, arguments, count):
    reply = await checks.finished(form, **arguments)
    if reply["ok"] != count:
        return {k: reply.get(k) for k in ("state", "text", "ok", "failed")}


async def run(checks):
    types = await revit(TYPES)
    base, top, _ = LEVELS
    height = ELEVATIONS[1]
    wall = dict(level_name=base, top_level_name=top, start_x=0, start_y=0, end_x=12000, end_y=0)
    # tool, category of its type or None, form, rows, expected checks
    tables = [
        ("create_level", None, "call", [dict(name=n, elevation=z) for n, z in zip(LEVELS, ELEVATIONS)], VERIFIED),
        ("create_structural_column", "OST_StructuralColumns", "call",
         [dict(level_name=base, top_level_name=top, x=x, y=20000) for x in (0, 6000)], VERIFIED),
        ("create_wall", "OST_Walls", "call", [wall, dict(wall, start_y=8000, end_y=8000)], VERIFIED),
        ("create_beam", "OST_StructuralFraming", "call",
         [dict(level_name=top, start_x=0, start_y=y, end_x=6000, end_y=y, elevation=height) for y in (20000, 26000)], VERIFIED),
        ("create_floor", "OST_Floors", "call", [dict(level_name=base, x=x, y=30000, width=5000, length=4000) for x in (0, 10000)], VERIFIED),
        ("create_door", "OST_Doors", "call", [dict(level_name=base, x=x, y=0) for x in (3000, 9000)], VERIFIED),
        ("own_beam", "OST_StructuralFraming", "code", [dict(levelName=top, x=0, y=y) for y in (40000, 46000)], ["created"]),
    ]
    expected = {}
    for tool, category, form, rows, wanted in tables:
        if category:
            if not types.get(category):
                checks.report(f"{tool}: written", None, "no loaded type with a unique name")
                print("      no loaded type with a unique name in", category, flush=True)
                continue
            field = "typeName" if form == "code" else "type_name"
            rows = [{**row, field: types[category][0]} for row in rows]
        arguments = dict(BEAM, rows=rows) if form == "code" else dict(tool=tool, rows=rows)
        await checks.case(f"{tool}: {len(rows)} rows written", write(checks, form, arguments, len(rows)))
        expected[tool] = wanted
    # A single call runs outside the row loop.
    single = await checks.call("call", tool="create_grid", params=dict(name="BC-A", start_x=-9000, start_y=0, end_x=-9000, end_y=9000))
    done = (single.get("execution") or {}).get("success") is True
    checks.report("create_grid: single call written", done, single.get("text"))
    expected["create_grid"] = []

    for view, options in (("brief", {}), ("full", dict(report="full")), ("section", dict(section="built", limit=100))):
        status = await checks.call("status", **options)
        built = status["entries"] if view == "section" else status["built"]["rows"]
        rows = {row["name"]: row for row in built}
        print(f"      {view}: {'tool':28}{'rows':>5}{'ok':>4}  {'expected':22}reported", flush=True)
        for tool, wanted in expected.items():
            row = rows.get(tool, {})
            print(f"      {'':{len(view) + 2}}{tool:28}{row.get('rows', '-'):>5}{row.get('ok', '-'):>4}  "
                  f"{json.dumps(wanted):22}{json.dumps(row.get('checks'))}", flush=True)
            checks.report(f"{view}: {tool}", row.get("checks") == wanted, dict(expected=wanted, row=row))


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
    with tempfile.TemporaryDirectory(prefix="built-coverage-", ignore_cleanup_errors=True) as data:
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
    return int(bool(failed))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", required=True, help="the .rvt that must be the active document")
    parser.add_argument("harness_args", nargs="*", help="more arguments for revit-harness mcp, after --")
    sys.exit(asyncio.run(main(parser.parse_args())))
