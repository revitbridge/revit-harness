"""Only watch IDs added by the guarded write, in one follow-up document read."""
import pytest

from revit_harness import monitor
from tests.fake_revit import WALL
from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, monitored, reply
from tests.test_template_review import CALL, approve_code
from tests.test_write_code import ARGS, LEVELS_UNCHANGED, call, compiling, level_counts, publication


pytestmark = pytest.mark.anyio
MESSAGE = ("48 new structural columns have top offset 2500 mm (base offset 0). "
           "Set both offsets in the code if this is not intended.")


def placements(revit, top=2500, *, fail=False):
    revit.document_changes = True
    original = revit.handler
    reads = []

    def handle(request):
        code = request.get("params", {}).get("code", "")
        if request["method"] == "send_code_to_revit":
            if "FAMILY_TOP_LEVEL_OFFSET_PARAM" in code:
                reads.append(request["params"])
                if fail:
                    return revit.error(request["id"], -32000, "No offsets")
                return revit.code_result(request["id"], [["OST_StructuralColumns", 0, top]] * 48)
            if "LabelMarker" in code:
                revit.outside_edit(added=range(501, 549))
        return original(request)

    revit.handler = handle
    return reads


@pytest.mark.parametrize("top,literal,fail,expected", [
    (2500, "0", False, True), (2500, "2500", False, False), (2500, "8.2021", False, False),
    (2500, "2500.51", False, True), (2500, "2_500.4", False, False),
    (0, "1", False, False), (2500, "0", True, False),
])
async def test_new_columns_notice(monitored, revit, model, level_counts, top, literal, fail, expected):
    reads = placements(revit, top, fail=fail)
    model.turns.append(reply(**APPROVE))
    args = dict(ARGS, code=f"// LabelMarker 2500\nreturn {literal};", parameters=[], expect=LEVELS_UNCHANGED)
    async with connect(monitored()) as client:
        await unattended(client)
        ids = unattended_card(await call(client, "code", **args))
        done = await call(client, "confirm", **ids, **AUTO)
        assert done["execution"]["success"] and done["execution"]["checks"][0]["passed"]
        assert len(reads) == 1 and reads[0]["parameters"] == [48, *range(548, 500, -1), revit.document_id]
        assert "501" not in reads[0]["code"] and "548" not in reads[0]["code"]
        for row in (done, (await call(client, "status"))["unattended_report"]["runs"][0]):
            if expected:
                assert row["notices"] == [MESSAGE]
            else:
                assert "notices" not in row


async def test_user_tool_and_one_off_offsets(server, revit, level_counts):
    reads = placements(revit)
    async with connect(server(no_chat_approval=True), accepting([])) as client:
        await publication(client, await call(client, "code", **ARGS))
    async with connect(server(), accepting([])) as client:
        for params, expected in [({"factor": 2500}, []), ({"factor": 2}, [MESSAGE])]:
            done = await call(client, "call", tool=ARGS["name"], params=params)
            assert done.get("notices", []) == expected, done
        done = await call(client, "code", **dict(ARGS, name="once_here", single_use=True, parameters=[],
                          code="// LabelMarker\nreturn 1;", considered=[*ARGS["considered"],
                          ARGS["name"] + ": It cannot perform this unrelated action."]))
        assert done["notices"] == [MESSAGE] and len(reads) == 4


async def test_builtin_never_reads_offsets(server, revit):
    reads = placements(revit)
    async with connect(server(), accepting([])) as client:
        done = await call(client, "call", tool="create_wall", params=WALL)
        assert done["execution"]["success"] and not reads and "notices" not in done
    assert "matching offset" in monitor.REVIEW and "top constraint" in monitor.REVIEW


@pytest.mark.usefixtures("saving_cards")
@pytest.mark.usefixtures("individual_entries")
async def test_batch_checks_newest_additions_once_after_last_write(monitored, revit, level_counts, model):
    revit.document_changes = True
    host = monitored(review_first=True)
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        await publication(client, await approve_code(client, model))
        original = revit.handler
        events = []

        def handle(request):
            code = request.get("params", {}).get("code", "")
            if request["method"] == "send_code_to_revit":
                if "FAMILY_TOP_LEVEL_OFFSET_PARAM" in code:
                    events.append(request["params"]["parameters"])
                    return revit.code_result(request["id"], [["OST_Walls", 0, v] for v in (2500, 2600, 2700)])
                if "LabelMarker" in code:
                    events.append("write")
                    start = 1 if len(events) == 1 else 1101
                    revit.outside_edit(added=range(start, start + 1100))
            return original(request)

        revit.handler = handle
        result = await call(client, "call", calls=[dict(CALL, params={"factor": v}) for v in (2500, 2600)])
        assert result["results"] == [dict(index=i, ids=[4242], moved=[], removed=[],
                                         classes=dict(added=1100, touched=0, moved=0, removed=0)) for i in (1, 2)]
        assert len(events) == 3 and events[:2] == ["write", "write"]
        assert events[-1] == [2000, *range(2200, 200, -1), revit.document_id]
        notice, = result["notices"]
        assert "top offset 2700 mm" in notice
        runs = (await call(client, "status"))["unattended_report"]["runs"]
        assert "notices" not in runs[-2] and runs[-1]["notices"] == [notice]


@pytest.mark.usefixtures("saving_cards")
async def test_batch_suppresses_literals_from_entries_without_additions(monitored, revit, level_counts, model):
    reads = placements(revit)
    host = monitored(review_first=True)
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        await publication(client, await approve_code(client, model))
        port = host.h.ports.revit
        extra = dict(name="another_unit", code="return 2500;", description="Another unit.")
        port.store.solidify(**extra)
        port.new_tools.add(**extra, task="Build another unit")
        model.turns.append(reply(**APPROVE))
        done = await call(client, "call", calls=[CALL, dict(tool=extra["name"], params={}, expect=LEVELS_UNCHANGED)])
        assert done["results"] == [dict(index=i, ids=[4242], moved=[], removed=[],
                                       classes=dict(added=n, touched=0, moved=0, removed=0))
                                   for i, n in [(1, 48), (2, 0)]]
        assert len(reads) == 2 and "notices" not in done
        assert all("notices" not in r for r in (await call(client, "status"))["unattended_report"]["runs"][-2:])


def test_offset_groups_and_newest_ids():
    from revit_harness import placement_offsets
    rows = [["OST_Walls", -25, None], ["OST_Columns", 2, 10]] * 3
    rows += [["OST_StructuralColumns", 0, top] for top in range(10, 20)]
    rows += [["OST_Walls", 1, 0]] * 5
    lines = placement_offsets.notices(rows, "return 10;", [])
    assert len(lines) == 5 and lines[0].startswith("5 new walls")
    assert "base offset -25" in lines[1] and "architectural columns" in lines[2]
    assert not any("structural columns have top offset 10 " in line for line in lines)
    ids = placement_offsets.newest([range(1, 2001), [2001, 2002]])
    assert len(ids) == 2000 and ids[:2] == [2002, 2001] and min(ids) == 3


def test_explicit_negative_offset_and_fractional_mm():
    from revit_harness import placement_offsets
    rows = [["OST_Walls", -1250, None], ["OST_Columns", 0, 2500.125]]
    lines = placement_offsets.notices(rows, "double b = -1.25e3;", [])
    assert len(lines) == 1 and "2500.125 mm" in lines[0]
    assert not placement_offsets.notices(rows, "return 0;", [-1250, 2500.625])
