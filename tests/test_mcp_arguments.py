"""T72 wire conveniences, schema guidance and refusal diagnostics."""
import json

import pytest

from revit_harness import helpers, mcp_server as m, start_pack, written_code
from tests.fake_model import FAKE_KEY, text_turn, tool_turn
from tests.test_evolution import install
from tests.test_mcp_server import LEVEL_FORM, anyio_backend, connect, server
from tests.test_probe import TITLE
from tests.test_write_batch import card_ids
from tests.test_write_code import ARGS, LEVELS_UNCHANGED, call, checked, compiling, ran


@pytest.mark.anyio
async def test_carry_over_fields_are_inert_and_reported(server, compiling, revit):
    client_host = server()
    async with connect(client_host) as client:
        listed = await call(client, "tools", session_id="unknown", on_generalizing="proceed")
        assert listed["ignored"] == ["session_id", "on_generalizing"]
        read = await call(client, "call", tool="query_levels", params={}, session_id="unknown", expect=LEVELS_UNCHANGED)
        assert read["ignored"] == ["session_id", "expect"] and read["execution"]["success"]
        assert "checks" not in read and read["session_id"] != "unknown"
        for value in ("101", 101.0):
            args = m.normalize_arguments(m.Call, {"tool": "get_element_geometry", "params": {"element_id": value}},
                                         client_host.h.ports.revit, [])
            assert type(args["params"]["element_id"]) is int and args["params"]["element_id"] == 101
        probe = await call(client, "code", **TITLE, uses=["mM"], derived=["x"])
        assert probe["ignored"] == ["derived"] and probe["rolled_back"]
        assert probe["execution"]["uses"] == {"Mm": 1}
        held = await call(client, "code", **ARGS, derived=["factor"])
        assert held["ignored"] == ["derived"] and "derived" not in held["card"]["spec"]
        ids = card_ids(held)
        redirected = await call(client, "confirm", **ids, designer_decision="decline")
        assert redirected["code"] == "invalid_args" and "harness_decline" in redirected["text"]
        mismatch = await call(client, "decline", **dict(ids, card_id="stale"), reason="wrong card")
        assert mismatch["code"] == "card_changed" and not ran(revit)
        status = await call(client, "status", session_id=ids["session_id"])
        assert status["card"]["card_id"] == ids["card_id"] and "declines" not in status
        declined = await call(client, "decline", **ids, reason="Outside the brief", designer_reply="No " + FAKE_KEY)
        assert declined["reason"] == "Outside the brief" and declined["designer_reply"] == "No [redacted]"
        status = await call(client, "status", session_id=ids["session_id"])
        assert "card" not in status and not ran(revit)
        assert status["declines"] == [dict(ids, reason="Outside the brief", designer_reply="No [redacted]")]


@pytest.mark.anyio
async def test_context_text_and_option_numbers(server, model):
    model.turns.extend([tool_turn(LEVEL_FORM), text_turn("Done.")])
    async with connect(server()) as client:
        form = await call(client, "request", message="Pick a level", context="Use the east wing")
        assert "Use the east wing" in json.dumps(model.requests)
        for answers in ([], ["absent"]):
            bad = await call(client, "answer", session_id=form["session_id"], answers=answers)
            assert bad["code"] == "invalid_answers"
            assert all(s in bad["text"] for s in ("Which level?", "1 total", "L1", "L2"))
        result = await call(client, "answer", session_id=form["session_id"], answers=[2], designer_reply="ignored")
        assert result["ignored"] == ["designer_reply"] and result["state"] == "answered"
        assert "L2" in json.dumps(model.requests[-1])


@pytest.mark.anyio
async def test_advisory_cuts_exact_mixed_lookups_and_limits(server, model, revit):
    host = server()
    install(host)
    async with connect(host) as client:
        listed = await call(client, "tools", names=["query_levels", "ft", "reference-geometry", ARGS["name"]])
        builtin, helper, guide, user = listed["tools"]
        assert (builtin["origin"], user["origin"]) == ("builtin", "user")
        assert helper == helpers.catalogue.latest["Ft"].row(True) and guide["rules"]
        for kind, row in (("guide", guide), ("helper", helper), ("tool", builtin)):
            found = await call(client, "tools", kind=kind, query=row["name"].upper(), detail="brief")
            assert found["tools"] == [row]
        for limit in ("20", 20.0):
            assert len((await call(client, "tools", limit=limit))["tools"]) == 20
        both = await call(client, "tools", kind="all", limit=70)
        assert len(both["tools"]) == 70
        large = await call(client, "tools", kind="all", limit=200)
        assert len(large["tools"]) == min(large["matched"], 100)
        assert f"{len(large['tools'])} of {large['matched']} shown" in large["text"]
        for name, limit in (("query", 200), ("task", 600)):
            prefix = "query_levels".ljust(limit)
            good = await call(client, "tools", **{name: prefix})
            cut = await call(client, "tools", **{name: prefix + "more"})
            assert cut.pop("cut") is True and cut == good
        assert not model.requests and not revit.requests
        # The mode answer's start carries the short planning and defaults rules (task book 30 L1).
        assert (await call(client, "status"))["guides_read"] == sorted(start_pack.SHORT_GUIDES + ("reference-geometry",))


@pytest.mark.anyio
async def test_bad_fields_give_the_specific_remedy(server):
    async with connect(server()) as client:
        for tool, args, hint in (
            ("tools", {"limit": 0}, "greater than or equal to 1"),
            ("tools", {"limit": "many"}, "integer"),
            ("tools", {"wait_s": 31}, "less than or equal to 30"),
            ("tools", {"kind": "floor"}, "'guides'"),
            ("tools", {"detail": "more"}, "'brief'"),
            ("tools", {"names": ["a"] * 21}, "20"),
            ("request", {"task": "private"}, "message"),
            ("code", dict(ARGS, params={}), "Use parameters"),
            ("call", {"uses": []}, "harness_code"),
            ("call", {"considered": []}, "harness_code"),
            ("call", {"repeat": True}, "harness_call"),
            ("review_tools", {"names": []}, "keep, discard"),
            ("confirm", {"session_id": "x", "reason": "short"}, "20 to 500"),
            ("confirm", {"session_id": "x", "review_reason": "a " * 10}, "20 to 500"),
        ):
            bad = await call(client, tool, **args)
            assert hint in bad["text"] and "private" not in bad["text"], bad
            assert "maximum limit" not in bad["text"]
        for key in ("task", "context"):
            bad = await call(client, "call", calls=[{"tool": "query_levels", "params": {}, key: "private"}])
            assert "tool, params, derived, expect" in bad["text"] and "top level" in bad["text"]
            assert "private" not in bad["text"]


@pytest.mark.anyio
async def test_written_schema_and_errors_before_duplication(server, compiling, revit):
    host = server()
    install(host)
    async with connect(host) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        fields = tools["harness_code"].input_schema["properties"]
        params = fields["parameters"]["items"]
        assert params["additionalProperties"] is False and set(params["required"]) == {"name"}
        assert set(params["properties"]) == {"name", "type", "description", "default", "unit"}
        assert params["properties"]["unit"]["enum"] == ["mm", "m", "feet"]
        assert "90%" in params["properties"]["description"]["description"]
        assert all(s in fields["parameters"]["description"] for s in ("area_m2", "angle_deg", "one string"))
        assert "counts_measured" in fields["expect"]["description"] and fields["expect"]["maxItems"] == 12
        assert tools["harness_call"].input_schema["properties"]["expect"]["maxItems"] == 5
        assert "Changing it" not in fields["context"]["description"]
        assert "Changing it" not in tools["harness_call"].input_schema["properties"]["context"]["description"]
        assert "ById" in fields["code"]["description"] and "deletion" in fields["probe"]["description"]
        bad = dict(ARGS, parameters=[dict(ARGS["parameters"][0], unit="mm"), ARGS["parameters"][1]])
        for args in (bad, dict(bad, considered=["short"], description="楼层")):
            refusal = await call(client, "code", **args)
            assert "unit on a non-numeric parameter" in refusal["text"] and refusal["code"] != "name_taken"
        assert "considered entry" not in refusal["text"] and "90%" in refusal["text"]
        incomplete = dict(ARGS, parameters=[dict(name="depth", type="int64", default=2, unit="mm", min=1)])
        del incomplete["description"]
        detail = (await call(client, "code", **incomplete))["text"]
        assert "missing field: description" not in detail and "omit unsupported key min" in detail
        assert "unknown type" not in detail and "non-numeric" not in detail
        for key in ("choices_from", "required", "min", "max", "enum"):
            bad = dict(ARGS, parameters=[dict(ARGS["parameters"][0], **{key: 1})])
            result = await call(client, "code", **bad)
            assert f"omit unsupported key {key}" in result["text"]
        for args, bound in (({"parameters": [{}] * 21}, "20"), ({"considered": ["x"] * 21}, "20"),
                            ({"considered": ["x" * 401]}, "400")):
            assert bound in (await call(client, "code", **(ARGS | args)))["text"]
        taken = await call(client, "code", **ARGS)
        assert taken["code"] == "name_taken" and "Omit name or use another" in taken["text"]
        duplicate = await call(client, "code", **dict(ARGS, name="another_counter"))
        assert "harness_call" in duplicate["text"] and "Use run" not in duplicate["text"]
        helper = await call(client, "code", **dict(TITLE, code="int Ft(int x) => x; return Ft(1);"))
        assert "list it in uses instead of declaring it" in helper["text"]
        assert not checked(revit)
        failed = await call(client, "code", **dict(TITLE, code="return undefined_name;"))
        assert "harness_code" in failed["text"] and "write_code" not in failed["text"]


def test_default_types_and_aliases_are_normalized_without_changing_the_input():
    rows = [dict(name="p" + str(i), default=v) for i, v in enumerate(("hi", 2, 1.5, False))]
    for kind in ("long", "int64", "str", "float", "integer", "boolean", "number"):
        rows.append(dict(name=kind, type=kind, default={"str": "ok", "boolean": True}.get(kind, 1)))
    request = written_code.arguments(dict(ARGS, parameters=rows), client=True)
    assert [p["type"] for p in request["parameters"]] == [
        "string", "int", "double", "bool", "int", "int", "string", "float", "integer", "boolean", "number"]
    assert "type" not in rows[0] and rows[4]["type"] == "long"
    assert m.normalize_arguments(m.Dialog, {"choice": "1"}, None, [])["choice"] == 1
    counts = m.normalize_arguments(m.Code, {"expect": [{"added": "2"}, {"deleted": 1.0}]}, None, [])
    assert [type(next(iter(x.values()))) for x in counts["expect"]] == [int, int]
    assert type(written_code.integer_value(True)) is bool
