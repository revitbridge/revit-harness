"""The monitor sees verified writes after their replies, with no authority to execute a new tool."""
import asyncio
import json
import threading

import pytest

from revit_harness import discovery, generalize_checks as checks, mcp_server, monitor, run_history
from revit_harness.build import build_identity
from tests.fake_model import FAKE_KEY, tool_turn
from tests.test_after_review import CODE, EXPECT, walls
from tests.test_grants_and_review import accepting
from tests.test_late_forms import conversations
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, REJECT, brief, monitored, reply
from tests.test_probe import dry_runs as all_dry_runs
from tests.test_placement_offsets import placements, MESSAGE
from tests.test_write_code import ARGS, LEVEL_DELETED, LEVELS_UNCHANGED, call, compiling, level_counts

pytestmark = pytest.mark.anyio
NAME = "wall_with_length"
PARAM = dict(name="length", type="int", unit="feet", description="Length in feet.", default=2)
TEMPLATE = dict(name=NAME, description=CODE["description"], parameters=[PARAM],
                code=CODE["code"].replace("XYZ.BasisX", "XYZ.BasisX * {length}"))
NOTICE = "A tool now exists for work you ran as code. Call it with harness_call for the next unit."
UNVERIFIED = "It has not been run yet; give expect on its first call."


@pytest.fixture(autouse=True)
def enabled_discovery(monkeypatch):
    # Keep exercising the dormant implementation with its feature switch enabled.
    monkeypatch.setattr(discovery, "DISCOVER_REPEATS", True)


def dry_runs(revit):
    # Count extraction attempts separately from each example's pre-write size check.
    return [r for r in all_dry_runs(revit) if "harnessNonModel" not in r["code"]]


def wall(i):
    return dict(CODE, code=CODE["code"].replace("XYZ.BasisX", f"XYZ.BasisX * {i}"))


def extract(data=TEMPLATE):
    return tool_turn(("extract", data))


def writer_brief(request):
    assert request["model"] == "planner" and request["max_tokens"] == 32768
    tool, = request["tools"]
    assert tool["function"]["name"] == "extract"
    assert set(tool["function"]["parameters"]["properties"]) == {"name", "description", "parameters", "code"}
    assert "Do not restate either example in prose." in request["messages"][0]["content"]
    return json.loads(request["messages"][-1]["content"])


def history(host):
    return host.h.ports.revit.new_tools.file.path.with_name("run_history.jsonl")


def rows(host):
    return [json.loads(line) for line in history(host).read_text(encoding="utf-8").splitlines()]


async def idle(host):
    async with asyncio.timeout(8):
        while host.discovery.running or host.discovery.waiting:
            await asyncio.sleep(.01)


async def test_run_history_verified_redacted_bounded(server, level_counts, revit):
    revit.document_changes = True
    revit.path_hash = "a" * 64
    host = server()
    async with connect(host, accepting([])) as client:
        result = await call(client, "code", **ARGS, expect=LEVELS_UNCHANGED)
        receipt = result["execution"]
        row, = rows(host)
        assert row["id"] and row["time"] and row["evidence_id"] == receipt["evidence_id"]
        assert row["build"] == build_identity()["label"]
        assert row["document_id"] == revit.path_hash and row["label"] == ARGS["name"]
        assert all(row[k] == ARGS[k] for k in ("task", "description", "code"))
        assert [p["value"] for p in row["parameters"]] == ["L", 2] and row["uses"] == {}
        assert row["expect"] == LEVELS_UNCHANGED and row["checks"] == receipt["checks"]
        assert row["changes"]["added"] is not None
        failed = await call(client, "code", **ARGS, expect=LEVEL_DELETED)
        assert failed["code"] == "expect_mismatch" and rows(host) == [row]
        with history(host).open("ab") as stream:
            for i in range(259):
                stream.write((json.dumps(dict(row, id=str(i), task=FAKE_KEY)) + "\n").encode())
            stream.write(b'\xff\n{}\n[]\n{"id":"partial"}\n')
        assert (await call(client, "code", **ARGS))["execution"]["success"]
        kept = rows(host)
        assert len(kept) == 200 and kept[0]["id"] == "60" and kept[-2]["id"] == "258"
        assert FAKE_KEY not in history(host).read_text(encoding="utf-8")


async def test_history_io_failure_keeps_receipt(server, compiling):
    host = server()
    history(host).mkdir(parents=True)
    async with connect(host, accepting([])) as client:
        receipt = (await call(client, "code", **ARGS))["execution"]
        assert receipt["success"] and "saved_tool" not in receipt


async def test_history_append_until_261_and_candidate_reads_off_lock(monitored, walls, monkeypatch):
    host = monitored()
    registry = host.h.ports.revit.new_tools
    main = threading.get_ident()
    reads = []
    read = run_history.read

    def observe(*args, **kwargs):
        reads.append((threading.get_ident() == main, registry.file.lock_path.exists()))
        return read(*args, **kwargs)

    monkeypatch.setattr(run_history, "read", observe)
    async with connect(host, accepting([])) as client:
        await call(client, "code", **wall(1))
        await idle(host)
        assert reads == [(False, False)]
        row, = rows(host)
        path = history(host)
        with path.open("ab") as stream:
            for i in range(258):
                stream.write((json.dumps(dict(row, id=str(i))) + "\n").encode())
        old = path.read_bytes()
        await asyncio.to_thread(run_history.append, registry, dict(row, id="258"), ())
        assert path.read_bytes().startswith(old) and len(rows(host)) == 260
        assert reads == [(False, False)]
        await asyncio.to_thread(run_history.append, registry, dict(row, id="259"), ())
        assert [r["id"] for r in rows(host)] == [str(i) for i in range(60, 260)]


async def test_pending_verdict_survives_compaction(server, compiling):
    host = server()
    registry = host.h.ports.revit.new_tools
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
    row, = rows(host)
    with history(host).open("ab") as stream:
        for i in range(258):
            stream.write((json.dumps(dict(row, id=str(i))) + "\n").encode())
    for ident in ("accepted", "refused"):
        await asyncio.to_thread(run_history.append, registry, dict(row, id=ident, rejected=None), ())
    pending = rows(host)
    assert len(pending) == 200 and not any(map(run_history.eligible, pending[-2:]))
    for ident, approved in (("accepted", True), ("refused", False)):
        assert await asyncio.to_thread(run_history.reviewed, registry, ident, approved)
    assert not await asyncio.to_thread(run_history.reviewed, registry, "refused", True)
    settled = rows(host)
    assert settled[:-2] == pending[:-2]
    assert run_history.eligible(settled[-2]) and settled[-1]["rejected"] is True


@pytest.mark.parametrize("size", [80000, 80001])
async def test_history_size_limit_keeps_write(monitored, walls, monkeypatch, size):
    host = monitored()
    example = run_history.example

    def padded(*args):
        row = example(*args)
        stored = dict(row, build=build_identity()["label"])
        row["code"] += "x" * (size - len(json.dumps(stored, separators=(",", ":"))))
        return row

    monkeypatch.setattr(run_history, "example", padded)
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **wall(1))
        assert done["execution"]["success"]
        await idle(host)
        if size == 80000:
            assert len(history(host).read_text().strip()) == size
        else:
            assert not history(host).exists() or not rows(host)
            assert (await call(client, "status"))["tool_changes"] == [dict(event="history_skipped", reason="too_large")]


@pytest.mark.parametrize("outcome", ["approved", "rejected", "mismatch", "unavailable"])
async def test_discovery_waits_for_clean_after_review(monitored, walls, monkeypatch, conversations, outcome):
    host = monitored()
    entered, release = asyncio.Event(), asyncio.Event()
    comparisons = []

    async def ask(operation, data, **kwargs):
        if operation == "review":
            entered.set()
            await release.wait()
            if outcome == "unavailable":
                return None, "timeout"
            return monitor.Review(**(REJECT if outcome == "rejected" else APPROVE)), None
        assert operation == "compare"
        comparisons.append(data)
        return monitor.Comparison(match=None, why="Different operations."), None

    monkeypatch.setattr(monitor, "ask", ask)
    async with connect(host, accepting([])) as client:
        await call(client, "code", **wall(1))
        await idle(host)
        host.grants.add("*")
        if outcome == "mismatch":
            original = walls.outside_edit

            def changed(**event):
                original(**dict(event, modified=[4243]))

            monkeypatch.setattr(walls, "outside_edit", changed)
        try:
            done = await call(client, "code", **wall(2))
            assert done.get("monitor") == "after", done
            await asyncio.wait_for(entered.wait(), 3)
            await idle(host)
            first, second = rows(host)
            assert second["evidence_id"] == done["execution"]["evidence_id"]
            assert not comparisons
            assert not await asyncio.to_thread(discovery.candidates, host.h.ports.revit, second["id"], host.saves)
            host.grants.clear()
            await call(client, "code", **wall(3))
            await idle(host)
            assert [r["id"] for r in comparisons[0]["candidates"]] == [first["id"]]
        finally:
            release.set()
        await conversations[-1].after.wait(3)
        await idle(host)
        approved = outcome == "approved"
        assert len(comparisons) == 1 + int(approved)
        if approved:
            assert comparisons[1]["run"]["id"] == second["id"]
        else:
            assert rows(host)[1]["rejected"] is True
        await call(client, "code", **wall(4))
        await idle(host)
        assert (second["id"] in {r["id"] for r in comparisons[-1]["candidates"]}) == approved


@pytest.mark.parametrize("disabled", [False, True])
async def test_no_extraction_without_creations_or_owner_permission(monitored, level_counts, model, disabled):
    host = monitored(no_generalize=disabled)
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS, expect=LEVELS_UNCHANGED)
        await idle(host)
        model.turns.extend([reply(match=rows(host)[0]["id"], why="Same operation."), reply(**TEMPLATE)])
        await call(client, "code", **ARGS, expect=LEVELS_UNCHANGED)
        await idle(host)
        assert rows(host)[-1]["created_categories"] == []
        assert [brief(r)["operation"] for r in model.requests] == ([] if disabled else ["compare"])
        changes = [] if disabled else [dict(event="extract_skipped", reason="nothing_created")]
        assert (await call(client, "status"))["tool_changes"] == changes
        assert not host.h.ports.revit.new_tools.pending()


async def test_matching_writes_extract_after_reply(monitored, walls, model, monkeypatch, conversations):
    host = monitored(monitor_parallel=1)
    release, entered = asyncio.Event(), asyncio.Event()
    ask = monitor.ask

    async def block(operation, data, **options):
        if operation == "compare":
            assert not conversations[0].write_lock.locked() and not host.monitor_slots.free
            entered.set()
            await release.wait()
        return await ask(operation, data, **options)

    monkeypatch.setattr(monitor, "ask", block)
    async with connect(host, accepting([])) as client:
        first = await call(client, "code", **wall(1))
        one, = rows(host)
        assert not model.requests and first["execution"]["success"]
        # Keep a legacy example through comparison, publication and the extracted_as rewrite.
        await idle(host)
        del one["build"]
        history(host).write_text(json.dumps(one) + "\n", encoding="utf-8")
        model.turns.extend([reply(match=one["id"], why="Same wall operation."), extract(), reply(**APPROVE)])
        try:
            second = await asyncio.wait_for(call(client, "code", **wall(2), single_use=False), 3)
            assert second["execution"]["success"] and "saved_tool" not in second["execution"]
            await asyncio.wait_for(entered.wait(), 3)
            assert not host.h.ports.revit.new_tools.pending()
            before = await call(client, "state")
        finally:
            release.set()
        await idle(host)
        examples = rows(host)
        assert "build" not in examples[0] and examples[1]["build"] == build_identity()["label"]
        ids = [r["id"] for r in examples]
        assert all(r["extracted_as"] == NAME for r in examples)
        compare, writer, review = model.requests
        compare = brief(compare)
        assert compare["operation"] == "compare" and compare["candidates"][0]["code"] == wall(1)["code"]
        assert writer_brief(writer)["examples"] == brief(review)["examples"] == [
            {k: v for k, v in r.items() if k != "extracted_as"} for r in examples]
        assert brief(review)["operation"] == "review" and brief(review)["saving_as_tool"]
        assert "{length}" in " ".join(brief(review)["new_body"]) and brief(review)["new_result"]["rolled_back"]
        assert "no question round" in review["messages"][0]["content"]
        assert "question" not in review["tools"][0]["function"]["parameters"]["properties"]
        assert [r["operation"] for r in host.trace.rows if "operation" in r] == ["compare", "review"]
        assert [r["role"] for r in host.trace.rows if r.get("kind") == "extract"] == ["planner"]
        assert len(dry_runs(walls)) == 1
        stored, = host.h.ports.revit.new_tools.pending()
        assert stored["state"] == "stored" and stored["extracted_from"] == ids
        status = await call(client, "status", report="full")
        assert status["tools_to_review"][0]["extracted_from"] == ids
        change = {"event": "extracted", "tool": NAME, "from": ids}
        assert status["tool_changes"] == [change]
        state = await call(client, "state", since=before["seq"])
        assert state["tool_changes"] == [change] and state["tools"][0]["review"] == "unreviewed"
        tool, = state["next_tools"]
        assert tool["name"] == NAME and tool["parameters"][0]["default"] == 2 and NOTICE in str(state)
        assert "next_tools" not in await call(client, "state")
        host.grants.add("*")
        model.turns.append(reply(**APPROVE))
        done = await call(client, "call", tool=NAME, params={"length": 3}, expect=EXPECT)
        assert done["monitor_reviewed"] and brief(model.requests[-1])["operation"] == "review"
        probe = dict(probe=True, task="Read title", code="return document.Title;")
        advised = await call(client, "code", **probe)
        assert advised["next_tools"] == [tool] and NOTICE in str(advised)
        assert "next_tools" not in await call(client, "code", **probe)
        model.turns.extend([reply(**APPROVE), reply(match=NAME, why="Use this tool.")])
        done = await call(client, "code", **dict(wall(4), considered=[*CODE["considered"],
                          NAME + ": This uses a different wall length."]))
        await conversations[0].after.wait(3)
        await idle(host)
        assert done["execution"]["success"]
        assert [r.get("id") for r in brief(model.requests[-1])["candidates"]] == [None]
        assert "next_tools" not in await call(client, "state")


def test_compare_deadline_and_monitor_operations():
    assert monitor.deadline_seconds("compare", 10, 4) == 8
    assert "extract" not in monitor.REQUESTS


@pytest.mark.parametrize("failure", ["output_cut", "provider_error", "rejected"])
async def test_writer_or_review_failure_does_not_publish(monitored, walls, model, failure):
    host = monitored()

    def offline(request):
        raise TimeoutError

    bad = offline if failure == "provider_error" else dict(extract(), finish="length")
    async with connect(host, accepting([])) as client:
        await call(client, "code", **wall(1))
        model.turns.append(reply(match=rows(host)[0]["id"], why="Same wall."))
        model.turns.extend([extract(), reply(**REJECT)] if failure == "rejected" else [bad, bad])
        await call(client, "code", **wall(2))
        await idle(host)
        assert len(model.requests) == 3
        writer_brief(model.requests[1])
        if failure == "rejected":
            assert brief(model.requests[-1])["operation"] == "review" and len(dry_runs(walls)) == 1
        else:
            assert model.requests[1] == model.requests[2] and not dry_runs(walls)
        change, = (await call(client, "status"))["tool_changes"]
        assert change["event"] == "extract_failed"
        assert change["check"] == (REJECT["grounds"] if failure == "rejected" else failure)
        if failure == "rejected":
            assert change["grounds"] == REJECT["grounds"]
        else:
            assert change["cause"] == failure
        assert not host.h.ports.revit.new_tools.pending() and not host.h.ports.revit.store.path_of(NAME)
        assert not any("extracted_as" in r for r in rows(host))


async def test_no_writer_skips_once_per_connection(monitored, walls, model, monkeypatch):
    host = monitored()
    roles = type(host.h.ports.models)
    resolve = roles.resolve

    async def unavailable(self, role):
        if role == "monitor":
            return await resolve(self, role)
        return None

    monkeypatch.setattr(roles, "resolve", unavailable)
    for count in (1, 2):
        async with connect(host, accepting([])) as client:
            for i in range(3):
                await call(client, "code", **wall(i + 1))
                await idle(host)
            assert not model.requests
            assert (await call(client, "status"))["tool_changes"] == [
                dict(event="extract_skipped", reason="no_writer")] * count


async def test_extract_uses_sampling_when_allowed(monitored, walls, model, monkeypatch):
    calls = []

    async def sample(messages):
        calls.append(messages)
        return json.dumps(TEMPLATE)

    monkeypatch.setattr(mcp_server, "sampling_writer", lambda ctx: sample)
    host = monitored()
    async with connect(host, accepting([])) as client:
        await call(client, "code", **wall(1))
        model.turns.extend([reply(match=rows(host)[0]["id"], why="Same wall."), reply(**APPROVE)])
        await call(client, "code", **wall(2))
        await idle(host)
        assert len(calls) == 1 and json.loads(calls[0][-1]["content"])["examples"][1]["code"] == wall(2)["code"]
        assert [brief(r)["operation"] for r in model.requests] == ["compare", "review"]
        assert host.h.ports.revit.new_tools.pending()[0]["name"] == NAME


async def test_extract_coder_limits_and_pending_without_monitor(server, walls, model, tmp_path, monkeypatch):
    path = tmp_path / "models.yml"
    path.write_text("""
models:
  main: {base_url: https://fake.example/v1, model: planner, api_key_env: LLM_API_KEY}
  writer: {base_url: https://fake.example/v1, model: writer, api_key_env: LLM_API_KEY, reasoning_effort: high}
  flash: {base_url: https://fake.example/v1, model: deepseek-flash, api_key_env: LLM_API_KEY}
roles: {planner: main, coder: writer, monitor: flash}
""", encoding="utf-8")
    host = server(models=path, trace=tmp_path / "usage.jsonl")

    def disable_monitor(request):
        monkeypatch.setattr(type(host.h.ports.models), "monitor_configured", False)
        return extract()

    async with connect(host, accepting([])) as client:
        await call(client, "code", **wall(1))
        model.turns.extend([reply(match=rows(host)[0]["id"], why="Same wall."), disable_monitor])
        await call(client, "code", **wall(2))
        await idle(host)
        compare, writer = model.requests
        assert brief(compare)["operation"] == "compare" and writer["model"] == "writer"
        assert writer["max_tokens"] == 32768 and writer["reasoning_effort"] == "low"
        assert host.h.ports.revit.new_tools.pending()[0]["name"] == NAME
        trace = [json.loads(line) for line in host.trace.path.read_text(encoding="utf-8").splitlines()]
        timed, = [r for r in trace if r.get("event") == "timing" and r.get("kind") == "extract"]
        assert timed["role"] == "coder"


@pytest.mark.parametrize("outcome", ["none", "tool", "timeout"])
async def test_compare_without_extract(monitored, walls, model, outcome):
    host = monitored()
    port = host.h.ports.revit
    port.store.solidify(name=NAME, description=CODE["description"], code="return 32;")
    if outcome == "timeout":
        def timeout(request):
            raise TimeoutError
        model.turns.append(timeout)
    else:
        model.turns.append(reply(match=NAME if outcome == "tool" else None, why="Compare the methods."))
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **dict(CODE, considered=[*CODE["considered"],
                          NAME + ": This tool only returns a number."]))
        assert done.get("execution", {}).get("success"), done
        await idle(host)
        assert [brief(r)["operation"] for r in model.requests] == ["compare"]
        state = await call(client, "state")
        changes = (await call(client, "status"))["tool_changes"]
        if outcome == "tool":
            assert changes == [dict(event="repeat_seen", tool=NAME, run=rows(host)[0]["id"])]
            assert state["next_tools"][0]["name"] == NAME and NOTICE in str(state)
        elif outcome == "none":
            assert not changes and "next_tools" not in state
        else:
            assert changes[0]["event"] == "compare_failed" and "next_tools" not in state
            assert changes[0]["check"] == "timeout"
        assert not port.new_tools.pending() and not dry_runs(walls)


async def test_delegate_gets_next_tool_once(monitored, walls, model):
    host = monitored(route="delegate")
    host.h.ports.revit.store.solidify(name=NAME, description=CODE["description"], code="return 32;")
    model.turns.append(reply(match=NAME, why="Same kind of work."))
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **dict(CODE, considered=[*CODE["considered"],
                          NAME + ": This tool only returns a number."]))
        assert done.get("execution", {}).get("success"), done
        await idle(host)
        probe = dict(probe=True, task="Read title", code="return document.Title;")
        advised = await call(client, "code", **probe)
        assert advised["next_tools"][0]["name"] == NAME and NOTICE in str(advised)
        assert "next_tools" not in await call(client, "code", **probe)


async def test_extracted_table_default_preserves_whitespace():
    table = "  North,3\n  South,5\n"
    data = dict(TEMPLATE, parameters=[dict(PARAM, type="string", unit="", default=table)])
    assert checks.Extraction.model_validate(data).parameters[0].default == table


async def test_history_measured_categories(server, compiling, monkeypatch):
    from revit_harness import run_history
    example = run_history.example

    def measured(spec, source, receipt, *args):
        changes = dict(added=3, added_by_category={"OST_Doors": 1, "OST_Walls": 2, "OST_Rooms": 0, "bad": 1})
        return example(spec, source, dict(receipt, changes=changes), *args)

    monkeypatch.setattr(run_history, "example", measured)
    host = server()
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        assert rows(host)[0]["created_categories"] == ["OST_Doors", "OST_Walls"]


async def test_bounded_suggestion_schema(server):
    host = server()
    async with connect(host) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        for name in ("harness_state", "harness_code"):
            schema = tools[name].output_schema["properties"]["next_tools"]
            assert schema["items"]["properties"]["parameters"]["items"]["required"] == ["name"]


@pytest.mark.parametrize("repair", [False, True])
async def test_literal_retried_once_before_publication(monitored, walls, model, repair):
    host = monitored()
    bad = dict(TEMPLATE, code="var p = new XYZ(1234, 2456, 7890);\n" + TEMPLATE["code"])
    async with connect(host, accepting([])) as client:
        await call(client, "code", **wall(1))
        model.turns.extend([reply(match=rows(host)[0]["id"], why="Same action."), extract(bad),
                            extract(TEMPLATE if repair else bad), reply(**APPROVE)])
        await call(client, "code", **wall(2))
        await idle(host)
        assert len(model.requests) == 3 + int(repair)
        assert "scene_literal" in writer_brief(model.requests[2])["failure"]
        port = host.h.ports.revit
        assert bool(port.store.path_of(NAME)) == repair and bool(port.new_tools.pending()) == repair
        assert port.new_tools.changes[-1]["event"] == ("extracted" if repair else "extract_failed")
        assert len(dry_runs(walls)) == int(repair)


async def test_discovery_drops_oldest_waiting(monitored, walls, monkeypatch):
    host = monitored()
    release, entered = asyncio.Event(), asyncio.Event()
    seen = []

    async def block(operation, data, **options):
        assert operation == "compare"
        seen.append(data["run"]["id"])
        assert len(data["candidates"]) <= 3
        entered.set()
        await release.wait()
        return monitor.Comparison(match=None, why="Different operations."), None

    monkeypatch.setattr(monitor, "ask", block)
    async with connect(host, accepting([])) as client:
        try:
            for i in range(8):
                result = await call(client, "code", **wall(i + 1))
                assert result.get("execution", {}).get("success"), result
                if i == 1:
                    await asyncio.wait_for(entered.wait(), 3)
            ids = [r["id"] for r in rows(host)]
            assert seen == ids[1:2] and len(host.discovery.waiting) == 5
            assert (await call(client, "status"))["tool_changes"] == [dict(event="compare_dropped", run=ids[2])]
        finally:
            release.set()
        await idle(host)
        assert seen == [ids[1], *ids[3:]]


@pytest.mark.parametrize("after,ok", [([5, 9], True), ([5, 7], False), (None, False)])
async def test_extract_checks_categories_not_exact_counts(after, ok):
    from revit_harness.generalize_checks import Failed, check_created

    reply = dict(success=True, rolled_back=True, result=dict(HarnessDocument="doc", Before=[4, 7], After=after))
    expected = [dict(category="OST_Walls", expected=18), dict(category="OST_Doors", expected=4)]
    if ok:
        assert check_created(reply, "doc", expected) is True
    else:
        with pytest.raises(Failed, match="OST_Doors|OST_Walls"):
            check_created(reply, "doc", expected)
    with pytest.raises(Failed, match="dry_run_not_rolled_back"):
        check_created(dict(reply, rolled_back=False), "doc", expected)


async def test_extract_guard_skips_template_only_on_confirmed_rollback():
    from revit_harness.generalize_checks import Failed, check_created

    reply = dict(success=True, rolled_back=True, result=dict(HarnessDocument="other", Changed=True))
    expected = [dict(category="OST_Walls", expected=1)]
    assert check_created(reply, "doc", expected) is False
    with pytest.raises(Failed, match="dry_run_not_rolled_back"):
        check_created(dict(reply, rolled_back=False), "doc", expected)
    with pytest.raises(Failed, match="nothing_created"):
        check_created(dict(reply, result=dict(HarnessDocument="doc")), "doc", [])


@pytest.mark.parametrize("prober", [True, False])
async def test_extract_skips_other_open_document(monitored, walls, model, monkeypatch, prober):
    host = monitored()

    def switch(request):
        walls.switch_document()
        if not prober:
            monkeypatch.setattr(host.h.ports.revit, "dry_run_code", None)
        return extract()

    async with connect(host, accepting([])) as client:
        await call(client, "code", **wall(1))
        model.turns.extend([reply(match=rows(host)[0]["id"], why="Same action."), switch, reply(**APPROVE)])
        await call(client, "code", **wall(2))
        await idle(host)
        assert not dry_runs(walls) and host.h.ports.revit.new_tools.pending()[0]["name"] == NAME
        assert host.h.ports.revit.new_tools.pending()[0]["verified"] is False
        status = await call(client, "status", report="full")
        assert status["tools_to_review"][0]["verified"] is False
        event, = status["tool_changes"]
        assert event["event"] == "extracted" and event["verified"] is False
        state = await call(client, "state")
        assert state["tool_changes"] == [event]
        advised = await call(client, "code", probe=True, task="Read title", code="return document.Title;")
        for response in (state, advised):
            assert response["next_tools"][0]["verified"] is False
            assert response["next"].endswith(UNVERIFIED)


async def test_history_only_valid_rows_count_toward_cap(server, compiling):
    host = server()
    async with connect(host, accepting([])) as client:
        await call(client, "code", **ARGS)
        row, = rows(host)
        with history(host).open("ab") as stream:
            for i in range(198):
                stream.write((json.dumps(dict(row, id=str(i))) + "\n").encode())
            stream.write((json.dumps(dict(row, id="not-json", changes={"added": float("nan")})) + "\n").encode())
        await call(client, "code", **ARGS)
        kept = await asyncio.to_thread(run_history.read, host.h.ports.revit.new_tools)
        assert len(kept) == 200 and kept[0] == row


async def test_copied_columns_in_history_and_offset_notice(server, compiling, revit):
    host = server()
    placements(revit)
    code = ('// LabelMarker\nvar a = LevelByName(document, "Lower"); var b = LevelByName(document, "Upper");\n'
            'return CopyToLevel(document, LevelElements(document, a), a, b);')
    async with connect(host, accepting([])) as client:
        result = await call(client, "code", **dict(ARGS, code=code, parameters=[]))
        assert result["notices"] == [MESSAGE]
        row, = rows(host)
        assert row["created_categories"] == ["OST_StructuralColumns"]
        assert row["uses"] == {"CopyToLevel": 1, "LevelElements": 1, "LevelByName": 1}


@pytest.mark.parametrize("failure", ["invalid_name", "sandbox", "compile", "rollback", "registry"])
async def test_extraction_repair_and_cleanup(monitored, walls, model, monkeypatch, failure):
    from revit_harness import generalize

    host = monitored()
    port = host.h.ports.revit
    bad = TEMPLATE
    if failure == "invalid_name":
        bad = dict(TEMPLATE, name="../reserved")
    elif failure == "sandbox":
        bad = dict(TEMPLATE, code='Process.Start("x");\n' + TEMPLATE["code"])
    elif failure == "compile":
        bad = dict(TEMPLATE, code="return undefined_name;")
    elif failure == "rollback":
        monkeypatch.setattr(generalize, "QUEUE", generalize.Queue())
        run = port.dry_run_code

        async def lost(*args):
            if "harnessNonModel" in args[0]:
                return await run(*args)
            return {**await run(*args), "rolled_back": False}

        monkeypatch.setattr(port, "dry_run_code", lost)
    else:
        def fail(**kwargs):
            raise OSError("unwritable")

        monkeypatch.setattr(port.new_tools, "add", fail)
    async with connect(host, accepting([])) as client:
        await call(client, "code", **wall(1))
        model.turns.extend([reply(match=rows(host)[0]["id"], why="Same wall."), extract(bad)])
        if failure not in ("registry", "rollback"):
            model.turns.append(extract())
        model.turns.append(reply(**APPROVE))
        await call(client, "code", **wall(2))
        await idle(host)
        if failure in ("registry", "rollback"):
            assert not port.store.path_of(NAME) and not port.new_tools.pending()
            assert not any("extracted_as" in r for r in rows(host))
            assert len(model.requests) == 2 + (failure == "registry")
            assert port.new_tools.changes[-1]["event"] == "extract_failed"
            assert generalize.QUEUE.halted == (failure == "rollback")
        else:
            assert len(model.requests) == 4 and writer_brief(model.requests[2])["failure"]
            assert port.new_tools.pending()[0]["name"] == NAME and len(dry_runs(walls)) == 1


async def test_extracted_fixed_units_and_helper_pins(monitored, walls, model):
    host = monitored()
    params = [dict(PARAM, name=f"length{i}") for i in (1, 2, 3)]
    code = TEMPLATE["code"].replace("{length}", "({length1} + {length2} - {length3})")
    code = code.replace("XYZ.Zero", "Pt(0, 0)")
    async with connect(host, accepting([])) as client:
        await call(client, "code", **wall(1))
        model.turns.extend([reply(match=rows(host)[0]["id"], why="Same wall."),
                            extract(dict(TEMPLATE, code=code, parameters=params)), reply(**APPROVE)])
        await call(client, "code", **wall(2))
        await idle(host)
        status = await call(client, "status", report="full")
        change, = status["tool_changes"]
        assert change["fixed_units"] == "lengthN" and "lengthN" in change["note"]
        assert host.h.ports.revit.store.load(NAME).uses == {"Pt": 1, "Ft": 1}
        tools = {t.name: t for t in (await client.list_tools()).tools}
        for k in ("harness_status", "harness_review_tools"):
            properties = tools[k].output_schema["properties"]["tools_to_review"]["items"]["properties"]
            assert properties["extracted_from"]["minItems"] == properties["extracted_from"]["maxItems"] == 2
