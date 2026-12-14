"""Geometry base helpers: catalogue rows, rollback-only real-machine checks and their runner."""
import pytest
from revit_bridge.revit import sandbox

from revit_harness import cards, helpers, written_code
from scripts import check_geometry_helpers as checks
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_probe import dry_runs
from tests.test_write_code import call, compiling


ITEMS = helpers.catalogue.latest
PLANAR = {"LoopAreaM2", "LoopContains", "LoopIslands", "CleanLoop", "CurveCarriers", "AlignCurves", "SolidLoops",
          "RegionBoolean", "TilingCheck", "SharedEdges", "SplitRegion"}
SPATIAL = {"FrameOf", "SegmentPair", "PlaneHit", "ProjectToPlane", "BendAround", "MergeSpans", "ConvexHull",
           "MinAreaRect", "FrameBox", "GeometryPoints", "CurveSamples", "SegmentCrossings", "RayHits", "ViewFrame",
           "SectionBox", "FacesAlong", "DimensionLine", "ScreenMap"}
NAMES = sorted(PLANAR | SPATIAL)


def test_each_geometry_helper_has_one_rollback_check():
    assert set(checks.CHECKS) == PLANAR | SPATIAL and PLANAR | SPATIAL <= set(ITEMS)
    for name in NAMES:
        item = ITEMS[name]
        assert item.version == 1 and item.status is None and item.revit == 2024


@pytest.mark.parametrize("name", NAMES)
def test_helper_fits_and_reads_clean(name):
    item = ITEMS[name]
    source = helpers.Source("", helpers.catalogue.resolve([name]))
    assert len(item.body) < 7000 and len(source.code) < 16000
    assert item.body.isascii() and not written_code.scene_literals(item.body)
    assert not cards.careful_code(source.code) and not cards.code_opaque(source.code)
    assert not cards.code_lingers(source.code)
    # A format specifier inside an interpolation hides the code from the probe's effect check.
    assert not written_code._probe_effect(source.code)


@pytest.mark.parametrize("name", NAMES)
def test_check_request_passes_probe_review(name):
    request = checks.request(name, "doc-1")
    source = helpers.Source(request["code"], helpers.catalogue.resolve(request["uses"]))
    calls, declared = helpers.identifiers(request["code"])
    assert request["probe"] and request["uses"][0] == name and calls <= set(request["uses"]) and not declared
    assert not written_code._too_long(source.body, probe=True) and len(source.code) <= cards.COMBINED_CHARS
    assert sandbox.review(source.code) == (True, [])
    assert not written_code.probe_careful(source) and not written_code._probe_effect(source.code)
    assert source.code.isascii() and checks.CHECKS[name][2] > 0
    # Only calls of Check count, not helpers ending in Check, such as TilingCheck.
    assert checks.CHECKS[name][2] <= request["code"].count("\nCheck(") + request["code"].count(" Check(")
    assert 'if (checkDoc != "doc-1") return new { changed = true };' in request["code"]


def test_fewest_checks_ignore_helper_names_ending_in_check():
    assert checks.CHECKS["TilingCheck"][2] == 5 and checks.probe("TilingCheck(x); Check(a); TilingCheck(y);")[2] == 1


@pytest.mark.anyio
async def test_check_requests_run_as_probes(server, compiling, revit):
    async with connect(server()) as client:
        for name in NAMES:
            result = await call(client, "code", **checks.request(name, None))
            assert result.get("rolled_back") is True, (name, result)
    runs = dry_runs(revit)
    assert len(runs) == len(NAMES)
    for name, run in zip(NAMES, runs):
        assert ITEMS[name].body in run["code"]


class Service:
    def __init__(self, *results):
        self.results, self.requests = list(results), []

    async def code(self, req):
        self.requests.append(req)
        value, rolled_back = self.results.pop(0)
        execution = dict(success=True, rolled_back=rolled_back, result=dict(checkDoc="doc", year="2026", value=value))
        yield dict(event="turn_completed", data=dict(state="answered", execution=execution))


def test_runner_prints_pass_fail_and_not_run(runner, capsys):
    service = Service((dict(failed=[], checks=9), True), (dict(skip="no straight basic wall in the project"), True),
                      (dict(failed=["union"], checks=14), True), (dict(failed=[], checks=1), True))
    names = ["LoopAreaM2", "FacesAlong", "RegionBoolean", "SolidLoops"]
    assert runner.run(checks.run(service, names)) == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "Revit 2026" and lines[1] == 'PASS LoopAreaM2 {"failed": [], "checks": 9}'
    assert lines[2] == "NOT RUN FacesAlong no straight basic wall in the project"
    # A failing line names what failed, also when every check that ran passed.
    assert lines[3] == 'FAIL RegionBoolean (value.failed expected [], actual ["union"]) {"failed": ["union"], "checks": 14}'
    assert lines[4] == 'FAIL SolidLoops (value.checks expected "at least 5", actual 1) {"failed": [], "checks": 1}'
    assert len(lines) == 5
    assert [r["uses"][0] for r in service.requests] == names
    assert "checkDoc !=" not in service.requests[0]["code"]
    assert all('if (checkDoc != "doc")' in r["code"] for r in service.requests[1:])


def test_runner_stops_when_a_probe_did_not_roll_back(runner, capsys):
    service = Service((dict(failed=[], checks=9), True), (dict(failed=[], checks=17), False),
                      (dict(failed=[], checks=6), True))
    assert runner.run(checks.run(service, ["LoopAreaM2", "LoopContains", "LoopIslands"])) == 1
    text = capsys.readouterr().out
    assert "FAIL LoopContains" in text and "execution.rolled_back expected true" in text
    assert "Stopping." in text and "LoopIslands" not in text and len(service.requests) == 2
