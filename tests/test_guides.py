"""Guide discovery and advice stay on the author's side of the review boundary."""
import json
import re

import pytest
import yaml

from revit_harness import cards, guides, helpers, mcp_server, rules
from revit_harness.start_pack import SHORT_GUIDES
from revit_harness.generalize_checks import messages
from tests.fake_model import tool_turn
from tests.test_coder import handoff, models_file
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import brief, monitored, reply
from tests.test_probe import TITLE, dry_runs
from tests.test_write_code import ARGS, LEVELS_UNCHANGED, call, checked, compiling

START_GUIDES = set(SHORT_GUIDES)


GUIDE = guides.catalogue["reference-geometry"]


def test_defaults_are_short_on_demand_and_never_injected():
    defaults = guides.catalogue["defaults"]
    edges, top, reuse, other, boxes, closing = defaults.rules
    for rule in (boxes, defaults.short[-2]):
        assert all(word in rule.lower() for word in ("parameters", "clash", "transform", "regenerate once", "hosted"))
    assert all(rule.count(".") == 1 and rule.endswith(".") for rule in defaults.rules)
    assert "walls' outer face" in edges and "shared walls at the centre line" in edges and "do not overlap" in edges
    assert "slab top at the level of the walls' base" in top
    assert "existing type or material" in reuse and "by name or meaning before creating" in reuse
    assert "simplest reading" in other and "say so" in other
    assert "without asking" in closing and "list each one used" in closing and "in ask mode" in closing
    assert not defaults.when and not defaults.helpers
    assert not guides.advice("defaults")
    advice = guides.advice("defaults offset wall line")
    assert advice.count("Guide ") == 1 and "Guide reference-geometry" in advice and edges not in advice
    for name in ("reference-geometry", "outer-boundary"):
        rules = " ".join(guides.catalogue[name].rules)
        assert "see guide defaults" in rules and "unattended" not in rules
    assert "see guide defaults" in helpers.catalogue.latest["UnionStatus"].body
    for item in [*guides.catalogue.values(), *helpers.catalogue.latest.values()]:
        assert not re.search(r"\bask (the |a )?(designer|user)|\bask (if|when|in)\b", item.model_dump_json(), re.I), item.name


@pytest.mark.anyio
async def test_defaults_available_through_the_catalogue(server):
    defaults = guides.catalogue["defaults"]
    async with connect(server()) as client:
        assert defaults.row() in (await call(client, "tools", kind="guides"))["tools"]
        result = await call(client, "tools", kind="guides", names=["defaults"])
        assert result["tools"] == [defaults.row(full=True)]
        # The mode answer's start already carries the short planning and defaults rules (task book 30 L1).
        assert (await call(client, "status"))["guides_read"] == sorted(START_GUIDES)


def test_outer_boundary_is_an_optional_separate_guide():
    outer = guides.catalogue["outer-boundary"]
    assert GUIDE.version == 11 and outer.version == 8
    assert any("inner ring" in r and "unread" in r for r in outer.rules)
    assert any("min_void_m2" in r and "Omit unit" in r for r in outer.rules)
    assert any("outerLoop false" in r and "toward the room" in r for r in GUIDE.rules)
    assert any("top footprint" in r and "full-height opening" in r for r in outer.rules)
    assert {"CircuitLoops", "FaceLoops", "RoomLoops"} <= set(GUIDE.helpers)
    assert {"OuterBoundary", "UnionStatus", "FaceLoops", "ElementSolids", "LinkedElements"} == set(outer.helpers)
    assert "OuterBoundary" not in GUIDE.helpers and sum("outer-boundary" in rule for rule in GUIDE.rules) == 1
    assert set(outer.helpers + GUIDE.helpers) <= helpers.catalogue.latest.keys()
    assert "Guide outer-boundary" in guides.advice("whole slab gaps linked columns solid union")


def test_outer_boundary_advice_requires_the_designers_request_and_length():
    guide = guides.catalogue["outer-boundary"]
    advice = guides.advice("whole slab gaps linked columns solid union")
    assert len(guide.rules) <= 12 and all(len(r) <= 240 for r in guide.rules)
    assert "600" not in advice
    for phrase in ("designer to fix", "Skip each open component and report its gaps",
                   "If no outline remains, failed is true", "explicitly asked to close gaps",
                   "gave the length in their own words", "Never pick a length", "Never list it in derived",
                   "Report every bridge made"):
        assert phrase in advice
    signatures = guide.row(full=True)["signatures"]
    for name in ("UnionStatus", "OuterBoundary"):
        assert "double? gapMm = null" in signatures[name]


def test_outer_boundary_guide_limits_match_the_catalogue():
    guide = guides.catalogue["outer-boundary"]
    advice = " ".join(guide.rules)
    assert "Never present an undetermined outline as the building's outline without a check" in advice
    assert "exact touch or overlap" in advice and "never measures or bridges" in advice
    assert "room or circuit loops" in advice and "see guide defaults" in advice
    for name in ("UnionStatus", "OuterBoundary"):
        helper = helpers.catalogue.latest[name]
        for summary in (guide.summary, helper.summary, *helper.applies_when[:1]):
            assert "plain ring" in summary and "confidence: simple" in summary
        for text in (advice.lower(), " ".join(helper.not_for).lower()):
            for term in ("interior partitions", "u-shaped", "courtyard", "wall-to-column gaps",
                         "unloaded or nested links", "inside an open perimeter is not the building"):
                assert term in text
        assert "unpaired ends" in helper.returns and "never measured or bridged" in helper.returns
        assert "undetermined" in helper.returns and "complete is false" in helper.returns
        for claim in ("all perimeter gaps", "1 mm contact tolerance"):
            assert claim not in advice + helper.summary + helper.units


def test_geometry_guide_distinguishes_circuits_from_wall_figures():
    assert len(GUIDE.rules) <= 12 and all(len(r) <= 240 for r in GUIDE.rules)
    note = "Plan topology and room boundaries do not see elements created earlier in the same code until the change is committed."
    assert any(note in rule for rule in GUIDE.rules)
    for name in ("CircuitLoops", "RoomLoops"):
        assert note in helpers.catalogue.latest[name].not_for
    assert {"OffsetLoopOn", "OffsetLoopEachOn", "BoundaryOffsetsMm"} <= set(GUIDE.helpers)
    for phrase in ("room separation lines", "segment's source", "mergeAcrossSeparation", "inner face",
                   "centre line", "outer face", "BoundaryOffsetsMm", "OffsetLoopEach", "wall's width",
                   "winding", "plane normal", "8 circuits", "7 wall figures", "boundary location", "areas",
                   "split shared walls at the centre line", "see guide defaults",
                   'all CircuitLoops at Center', 'to="exterior"', "0 on shared edges", "collinear offsets",
                   "SlabRegions", "fixed order", "subtracting earlier parts", "TilingCheck(parts, outline).tiles",
                   "positive areas summing to the outline", "zero pairwise overlap"):
        assert phrase in " ".join(GUIDE.rules)


def test_geometry_guide_starts_with_helper_search_and_names_the_combinations():
    from scripts import check_geometry_helpers

    first = GUIDE.rules[0]
    assert all(s in first for s in ("Before writing a geometry algorithm", "query by group", "kind helpers",
                                    "only if no helper, tool or API example", "considered", "why it did not fit"))
    assert {*check_geometry_helpers.CHECKS, "SlabRegions"} <= set(GUIDE.row(full=True)["signatures"])
    combinations = " ".join(GUIDE.rules[1:3])
    for text in ("basic, loops, regions, 3d and view", "AlignCurves before a boolean or offset",
                 "RegionBoolean", "TilingCheck", "section or elevation", "ViewFrame", "FrameBox",
                 "clearances with RayHits"):
        assert text in combinations
    for record in [*guides.catalogue.values(), *helpers.catalogue.versions.values()]:
        assert "benchmark" not in record.model_dump_json().lower()


def test_rule_levels_decide_what_each_mode_refuses():
    levels = {rule.id: (rule.level["ask"], rule.level["unattended"]) for rule in rules.RULES.values() if rule.level}
    assert levels == dict(use_source=("refuse", "hint"), use_levels=("refuse", "hint"), use_rows=("refuse", "refuse"),
                          use_builtin=("reason", "reason"))
    for name, (ask, unattended) in levels.items():
        assert (rules.refuses(name, False), rules.refuses(name, True)) == (ask != "hint", unattended != "hint")
        assert ("keep_reason" in rules.text(name)) == (name != "use_rows")  # use_rows takes no reason


def test_duplicate_guide_is_rejected(tmp_path):
    for name in (GUIDE.name, "second"):
        (tmp_path / f"{name}.yaml").write_text(yaml.safe_dump(GUIDE.model_dump()), encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate guide reference-geometry"):
        guides.load(tmp_path)


def test_rules_from_takes_both_forms_from_the_rule_table(tmp_path):
    record = dict(name="planning", version=1, summary="Plan.", when=[], helpers=[], rules_from="planning")
    path = tmp_path / "planning.yaml"
    path.write_text(yaml.safe_dump(record), encoding="utf-8")
    loaded = guides.load(tmp_path)["planning"]
    assert (loaded.rules, loaded.short) == (rules.lines("planning"), rules.lines("planning", short=True))
    assert loaded.model_dump().keys() == GUIDE.model_dump().keys()  # the reply's shape has no new field
    for change, message in ((dict(rules_from="nowhere"), "Unknown rule group nowhere"),
                            (dict(rules=["Text."]), "not both"), (dict(short=["Text."]), "not both")):
        path.write_text(yaml.safe_dump(record | change), encoding="utf-8")
        with pytest.raises(ValueError, match=f"(?s)Invalid guide planning.yaml.*{message}"):
            guides.load(tmp_path)


@pytest.mark.anyio
async def test_guides_are_local_and_status_tracks_full_reads(monitored, model, revit):
    host = monitored()
    async with connect(host) as client:
        listed = await call(client, "tools", kind="guides")
        assert listed["tools"] == [g.row() for g in guides.catalogue.values()]
        assert listed["text"].splitlines()[:-1] == [f"{g.name} - {g.summary}" for g in guides.catalogue.values()]
        assert 'names: ["reference-geometry"]' in listed["text"]
        assert GUIDE.row() in (await call(client, "tools", kind="all"))["tools"]
        for kind in ("all", "guides"):
            hits = await call(client, "tools", kind=kind, query="offset wall line")
            assert GUIDE.row() in hits["tools"]
        for kind in ("tools", "helpers"):
            assert not (await call(client, "tools", kind=kind, names=[GUIDE.name]))["tools"]
        assert not model.requests and not revit.requests
        assert (await call(client, "status"))["guides_read"] == sorted(START_GUIDES)
        match = await call(client, "tools", kind="guides", task="offset wall line")
        assert match["picked_by"] == "lexical" and match["tools"] == [GUIDE.row()]
        assert not any(guides.advice(task) for task in ("list all rooms", "tag 20 rooms", "create a level at 3000"))
        full = await call(client, "tools", kind="guides", names=[GUIDE.name], detail="full")
        row, = full["tools"]
        assert row["rules"] == GUIDE.rules and row["when"] == GUIDE.when
        assert row["signatures"] == {n: helpers.catalogue.latest[n].signature for n in GUIDE.helpers}
        assert (await call(client, "tools", kind="all", names=[GUIDE.name]))["tools"] == [row]
        assert not model.requests
    async with connect(host) as client:
        assert (await call(client, "status"))["guides_read"] == sorted(START_GUIDES | {GUIDE.name})
        model.turns.append(reply(picks=[], none_fit=True))
        assert GUIDE.row() in (await call(client, "tools", kind="all", task="offset wall line"))["tools"]
        assert GUIDE.name not in json.dumps(brief(model.requests[-1]))


@pytest.mark.anyio
@pytest.mark.parametrize("task,match", [("offset wall line", True), ("rename the sheet", False),
                                        ("rename the sheet with offset notes and numbers", False)])
async def test_only_matching_writers_receive_rules(server, models_file, model, compiling, task, match):
    host = server(models=models_file(coder=True), route="delegate")
    model.turns.extend([handoff(), tool_turn(("write_code", dict(ARGS, task=task, expect=LEVELS_UNCHANGED)))])
    async with connect(host) as client:
        result = await call(client, "request", message=task)
        spec = cards.CodeSpec.model_validate(result["card"]["spec"])
    planner, coder = [req["messages"] for req in model.requests]
    writer = messages(spec, {}, [])
    assert len(writer) == 2
    assert "Condense only" in writer[0]["content"] and "Compute every flagged" not in writer[0]["content"]
    for request in (planner, coder):
        for rule in GUIDE.rules:
            assert (rule in request[0]["content"]) == match
    assert GUIDE.name not in spec.execution_projection()["code"]


@pytest.mark.anyio
@pytest.mark.parametrize("probe,literal", [
    (True, "new XYZ(7100, 3100, 1500)"),
    (False, "new XYZ(1, 2, 3)"),
    (False, "new ElementId(7001L)"),
])
async def test_coordinate_hint_only_for_flagged_template(server, compiling, revit, probe, literal):
    code = f"// LabelMarker\nreturn {literal};"
    args = dict(TITLE if probe else ARGS, code=code, parameters=[])
    async with connect(server()) as client:
        result = await call(client, "code", **args)
        if not probe and "1, 2, 3" not in literal:
            assert result["card"]["spec"]["run_once"]
        assert result["state"] == ("answered" if probe else "card"), result
        if "7100" in literal:
            assert result["hint"] == mcp_server.COORDINATE_HINT and GUIDE.name in result["hint"]
        else:
            assert "hint" not in result
        assert checked(revit)[0]["params"]["code"] == code
        if probe:
            assert result["rolled_back"] and dry_runs(revit)[0]["code"] == code
        else:
            assert result["card"]["spec"]["action"]["code"] == code
