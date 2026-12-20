"""Expectations on submitted code, checked against the private TCP fake."""
import pytest
from revit_bridge.evidence.ledger import Ledger

from tests.fake_revit import FakeRevit
from tests.test_grants_and_review import relay
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_write_code import ARGS, DELETING, MARK, accepting, call, checked, compiling, ran, publication


EXPECT = [{"category": "OST_Walls", "added": 2}, {"category": "OST_Doors", "deleted": 1},
          {"category": "OST_Floors", "unchanged": True}]


def live_counts(revit, *, fail=None):
    counts = {"OST_Walls": (5, 7), "OST_Doors": (6, 5), "OST_Floors": (1, 1)}
    original, observations = revit.handler, []

    def handler(request):
        code = request.get("params", {}).get("code", "")
        if request["method"] == "send_code_to_revit":
            if MARK in code:
                observations.append("write")
            if "GetElementCount" in code and "Enum.Parse(typeof(BuiltInCategory)" in code:
                category, = [cat for cat in counts if cat in code]
                after = "write" in observations
                observations.append(category)
                if fail == ("after" if after else "before"):
                    return FakeRevit.code_result(request["id"], None, success=False, error="sample failed")
                return FakeRevit.code_result(request["id"], counts[category][after])
        return original(request)

    revit.handler = handler
    return observations


@pytest.mark.anyio
async def test_chat_once_optional_then_chat_grant_reviews_missing_expect(server, compiling, revit):
    async with connect(server()) as client:
        pending = await call(client, "code", **ARGS)
        assert pending["code"] == "ask_in_chat" and "expect" not in pending["card"]["spec"]
        done = await call(client, "confirm", session_id=pending["session_id"], card_id=pending["card"]["card_id"],
                          designer_reply="Approve this and future changes", designer_decision="conversation")
        assert done["execution"]["success"] and "no check was defined" not in done["text"]
        assert done["state"] == "check" and done["counts_measured"] is None
        assert (await call(client, "code", **DELETING))["code"] == "agent_review_required"
        assert len(checked(revit)) == 2 and len(ran(revit)) == 1


@pytest.mark.anyio
@pytest.mark.usefixtures("saving_cards")
async def test_single_use_review_inspection_keep_and_duplicate_guard(server, compiling, revit):
    host = server()
    args = dict(DELETING, name="aaa_fixed_target", task="Isolate a proprietary fixture",
                description="Isolates a proprietary fixture.", code="// LabelMarker\nreturn document.GetElement(new ElementId({id}));")
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **args)
        assert done["execution"]["success"] and (await publication(client, done))["single_use"] is True
    port = host.h.ports.revit
    row, = port.new_tools.pending()
    assert row["single_use"] is True and port.new_tools.single_use()[args["name"]] == row["code_sha256"]
    async with connect(server()) as client:
        assert (await call(client, "review_tools"))["tools_to_review"][0]["single_use"] is True
        assert (await relay(client, keep=[args["name"]]))["kept"] == [args["name"]]
        for query in ({}, {"query": "proprietary fixture"}):
            result = await call(client, "tools", **query)
            assert args["name"] not in [r["name"] for r in result["tools"] + result.get("nearest", [])]
        inspected = await call(client, "tools", names=[args["name"]])
        assert inspected["tools"][0]["single_use"] is True
        for code in (args["code"], args["code"] + " // second"):
            proposed = await call(client, "code", **dict(args, name="aaa_other_target", code=code))
            assert proposed["code"] == "ask_in_chat", proposed
        assert (await call(client, "code", **args))["code"] == "name_taken"
        port.store.solidify(name=args["name"], code="return 1;", description="A fresh template.")
        fresh = await call(client, "tools", names=[args["name"]])
        assert "single_use" not in fresh["tools"][0]


@pytest.mark.anyio
@pytest.mark.parametrize("scope", ["project"])
async def test_user_write_requires_expect_and_reports_actual_on_card_and_ledger(server, compiling, revit, scope):
    from tests.test_evolution import NAME, install
    from tests.test_project_grants import URI, choose, designer

    host = server()
    port, _, _ = install(host)
    port.new_tools.trust(port.store, NAME)
    samples = live_counts(revit)
    args = {"tool": NAME, "params": {}}
    if scope == "conversation":
        host.grants.add("*")
    else:
        from revit_harness.project_grants import project_from_roots
        host.project_grants.allow(project_from_roots([URI], str), "Fake designer")
    async with designer(host, choose([], 0), uris=[URI]) as client:
        assert (await call(client, "call", **args))["code"] == "expect_required"
        assert (await call(client, "code", **ARGS))["code"] == "name_taken"
        for invalid in (None, [], [{"category": "Walls", "added": 1}], [{"category": "OST_Walls", "deleted": -2}]):
            assert (await call(client, "call", **args, expect=invalid))["code"] == "invalid_arguments"
        assert not samples and not Ledger().recent()
        expect = [dict(EXPECT[0], added=1)]
        done = await call(client, "call", **args, expect=expect)
        assert done["code"] == "expect_mismatch", done
        assert done["card"]["spec"]["expect"] == expect and "Expect:" in done["card"]["card"]
        row, = Ledger().recent()
        assert row["error"] == "expect_mismatch" and row["validation"] == done["execution"]["validation"]
        assert done["checks"] == [{"category": "OST_Walls", "expected": 1, "actual": 2, "passed": False}]
        assert samples == ["OST_Walls", "write", "OST_Walls"] and len(ran(revit)) == 1
        assert (await call(client, "confirm", session_id=done["session_id"]))["code"] == "not_ready"
