"""Mode-specific source limits and background proposals through the MCP transport."""
import asyncio
import hashlib
import json

import pytest

from revit_harness import cards, generalize, helpers, monitor
from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_generalize import ARGS, NAME, NEW, pause, rewrite, wait
from tests.test_grants_and_review import relay
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, brief, monitored, reply
from tests.test_write_code import LEVELS_UNCHANGED, call, checked, compiling, level_counts, ran, publication


pytestmark = pytest.mark.anyio
BODY = "// LabelMarker\nreturn document.Title;\n" + "//" + "x" * 8500
LARGE = dict(ARGS, code=BODY)


async def save(client, model, args=LARGE, *, following=()):
    model.turns.extend([reply(**APPROVE), *following])
    card = await call(client, "code", **args)
    assert card["state"] == "card", card["text"][:400]
    if len(args["code"]) > 8000:
        assert card["oversize"] and "only unattended until condensed" in card["text"]
    ids = unattended_card(card)
    done = await call(client, "confirm", **ids, **AUTO)
    assert done.get("autonomous") and (await publication(client, done))["saved"], str({k:v for k,v in done.items() if k not in ("text","card","ask_in_chat")})[:700]
    assert "condens" not in str(done).lower() and "generalized version" not in done["text"]
    return done


@pytest.mark.usefixtures("saving_cards")
async def test_full_unattended_source_and_t68_library(monitored, model, level_counts, revit):
    host = monitored(no_generalize=True)
    pins = {name: item.version for name, item in helpers.catalogue.latest.items()}
    assert len(cards.compact(helpers.library(pins))) < 40_000
    assert cards.CODE_UNATTENDED_CHARS == monitor.MONITOR_BRIEF_CHARS * 3 // 4 - 40_000 - 16_000 == 64_000
    names = ["OuterBoundary", "SplitRegion", "CircuitLoops", "AlignCurves", "OffsetLoopEach", "SharedEdges",
             "SegmentCrossings", "RayHits", "MinAreaRect", "GeometryPoints", "CleanLoop", "FacesAlong"]
    body = ("// LabelMarker\n" + "//\n" * 130 + "return document.Title; //").ljust(63_996, "x") + "TAIL"
    source = helpers.Source(body, helpers.catalogue.resolve(names))
    assert len(source.code) > cards.COMBINED_CHARS
    async with connect(host) as client:
        await unattended(client)
        over = await call(client, "code", **dict(ARGS, code=body + "x"))
        assert over["code"] == "code_too_long" and "Unattended mode" in over["text"] and "64000" in over["text"]
        assert not checked(revit)
        await save(client, model, dict(ARGS, code=body, uses=names))
        request, = model.requests
        assert monitor._brief_chars(request["messages"]) <= 0.75 * monitor.MONITOR_BRIEF_CHARS
        facts = brief(request)
        assert facts["code"] == cards.numbered_code(body)
        assert facts["rendered_sha256"] == hashlib.sha256(source.code.encode()).hexdigest()
        assert all("body" not in item for item in facts["trusted library source"])
        assert checked(revit)[0]["params"]["code"] == source.code
        assert len(ran(revit)) == 1
        report = (await call(client, "status", report="full"))["unattended_report"]
        row, = report["tools_to_review"]
        assert row["oversize"] and row["size"]["characters"] == 64_000 and row["size"]["lines"] == 132
        run, = report["runs"]
        assert run["oversize"] and run["size"] == row["size"]
        model.turns.append(reply(**APPROVE))
        again = await call(client, "call", tool=NAME, params={}, expect=LEVELS_UNCHANGED)
        assert again["execution"]["success"] and len(ran(revit)) == 2
        assert source.code in ran(revit)[-1]["params"]["code"]
        assert brief(model.requests[-1])["rendered_sha256"] == facts["rendered_sha256"]


async def test_switching_to_ask_rechecks_pending_long_line(monitored, model, level_counts, revit):
    async with connect(monitored()) as client:
        mode = await unattended(client, None)
        body = "// LabelMarker\nreturn document.Title; //".ljust(470, "x")
        ids = unattended_card(await call(client, "code", **dict(ARGS, code=body)))
        await call(client, "mode", mode_ticket=mode["mode_ticket"], mode="ask", designer_reply="Ask again")
        refused = await call(client, "confirm", **ids)
        assert refused["code"] == "code_too_long" and "Ask mode" in refused["text"] and "400" in refused["text"]
        assert not model.requests and not ran(revit)


async def test_required_code_overflow_fails_closed(monitored, model, level_counts, revit):
    # Each tab expands to four spaces in the numbered source. Even after
    # discarding all optional history the complete brief cannot fit.
    body = "// LabelMarker\n" + "\t" * 42_000 + "return document.Title;"
    async with connect(monitored()) as client:
        await unattended(client)
        blocked = await call(client, "code", **dict(ARGS, code=body))
        assert blocked["code"] == "code_too_long" and "160000" in blocked["text"] and not checked(revit)
        assert not model.requests and not ran(revit)


@pytest.mark.parametrize("single", [False, True])
@pytest.mark.parametrize("every", [False, True])
@pytest.mark.usefixtures("saving_cards")
async def test_only_review_describes_unattended_rewrite(monitored, model, level_counts, monkeypatch, single, every):
    host = monitored(review_every_call=every)
    port = host.h.ports.revit
    entered, release = pause(monkeypatch)
    args = ARGS if single else LARGE
    async with connect(host) as client:
        mode = await unattended(client, None)
        if single:
            model.turns.extend([reply(**APPROVE)])
            ids = unattended_card(await call(client, "code", **args))
            done = await call(client, "confirm", **ids, **AUTO)
            assert (await publication(client, done))["single_use"]
        else:
            done = await save(client, model)
        try:
            await asyncio.wait_for(entered.wait(), 3)
            assert "condens" not in done["next"] and "generalized version" not in done["text"]
            assert generalize.QUEUE.running.name == NAME
            row, = port.new_tools.pending()
            assert row["rewrite"]["state"] == "pending"
            if not single:
                assert row["oversize"] and row["size"] == {"characters": len(BODY), "lines": 3, "longest_line": 8502}
            status = await call(client, "status", report="full")
            assert "rewrite" not in status["tools_to_review"][0]
            assert status["tools_to_review"] == status["unattended_report"]["tools_to_review"]
            review = await call(client, "review_tools")
            assert "condensed version is pending" in review["text"]
            if every:
                model.turns.append(reply(**APPROVE))
            again = await call(client, "call", tool=NAME, params={}, expect=LEVELS_UNCHANGED)
            assert again["execution"]["success"] and again["autonomous"]
            if every:
                assert again["monitor_reviewed"] and len(model.requests) == 2
            else:
                # Task book 29 K6: a recorded approval covers the saved tool, never a single-use one.
                assert again["monitor"] == ("template_approved" if single else "tool_approved")
                assert len(model.requests) == 1
                assert again["monitor_evidence_id"] == done["execution"]["evidence_id"]
            assert brief(model.requests[-1])["code"] == cards.numbered_code(args["code"])
            model.turns.extend([rewrite(), reply(**APPROVE)])
        finally:
            release.set()
        await wait(client)
        assert port.store.load(NAME).code_template == args["code"]
        review = await call(client, "review_tools")
        assert review["tools_to_review"][0]["proposal"]["status"] == "needs_designer"
        assert "awaits designer acceptance" in review["text"]
        assert "Condense" in model.requests[-2]["messages"][0]["content"]
        assert "Condense" not in model.requests[-1]["messages"][0]["content"]
        assert "Condense" not in model.requests[0]["messages"][0]["content"]
        await call(client, "mode", mode_ticket=mode["mode_ticket"], mode="ask", designer_reply="Ask again")
        if not single:
            refused = await call(client, "call", tool=NAME, params={})
            assert refused["code"] == "code_too_long" and "Ask mode" in refused["text"] and "8000" in refused["text"]
        accepted = await relay(client, accept_generalized=[NAME])
        assert accepted["generalized"] == accepted["still_pending"] == [NAME]
        assert port.store.load(NAME).code_template == NEW
        assert "oversize" not in port.new_tools.pending()[0]
        assert (await call(client, "call", tool=NAME, params={}))["code"] == "ask_in_chat"


@pytest.mark.parametrize("why", ["writer_not_configured", "queue", "invalid_tool"])
@pytest.mark.usefixtures("saving_cards")
async def test_unavailable_or_failed_rewrite_survives_reconnect(monitored, model, level_counts, monkeypatch, why):
    host = monitored()
    missing = why == "writer_not_configured"
    if missing:
        async def absent(*args):
            return None
        monkeypatch.setattr(generalize, "choose_writer", absent)
    elif why == "queue":
        def unavailable(job):
            raise OSError("Cannot create marker")
        monkeypatch.setattr(generalize.disk, "claim", unavailable)
    async with connect(host) as client:
        await unattended(client)
        await save(client, model, dict(ARGS, code="// LabelMarker\n" + "//\n" * 120 + "return document.Title;"),
                   following=[rewrite(code=BODY + "x" * cards.CODE_UNATTENDED_CHARS)] if why == "invalid_tool" else [])
        await wait(client)
    async with connect(host) as client:
        status = await call(client, "status", report="full")
        row, = status["tools_to_review"]
        assert row["oversize"] and row["size"]["lines"] == 122 and "rewrite" not in row
        assert "condensed" not in json.dumps(status).lower() and "generalize_failed" not in str(status)
        review = await call(client, "review_tools")
        info = review["tools_to_review"][0]["rewrite"]
        assert info["state"] == "failed" and info["reason"] == ("io" if why == "queue" else why)
        assert ("not configured" if missing else "permissions" if why == "queue" else "invalid tool") in review["text"]
        assert (await relay(client, keep=[NAME]))["kept"] == [NAME]
        refused = await call(client, "call", tool=NAME, params={})
        assert refused["code"] == "code_too_long" and "120" in refused["text"]
        assert all(s in refused["text"] for s in ("harness_code", f"replaces: {NAME}", "expect"))
