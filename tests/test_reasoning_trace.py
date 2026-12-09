"""How much of a model reply was thinking: the usage row, the request file and the usage event.
Also the bounded flush of the MCP server's diagnostics at exit."""
import io
import json
import threading
import time

import pytest

from revit_harness import cli as cli_module, console, mcp_server
from tests.fake_model import FAKE_KEY, text_turn, tool_turn
from tests.test_command_line import cli
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_provider_compat import provider
from tests.test_write_code import call

THOUGHT = "The exterior walls form one loop. Use their location curves."
USAGE = {"prompt_tokens": 100, "completion_tokens": 50, "completion_tokens_details": {"reasoning_tokens": 30}}
RESPONSES = ("models: {main: {base_url: https://fake.example/v1, model: response-model, api_key_env: LLM_API_KEY, "
             "api: responses}}\nroles: {planner: main}\n")


def rows(tmp_path):
    return [json.loads(line) for line in (tmp_path / "calls").read_text(encoding="utf-8").splitlines()]


def files(tmp_path):
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted((tmp_path / "requests").glob("*.json"))]


def run(cli, *extra):
    return cli("run", "Add a floor along the exterior walls.", "--json", "--trace", "calls",
               "--trace-requests", "requests", *extra)


@pytest.mark.parametrize("key", ["reasoning_content", "reasoning"])
def test_a_chat_reply_records_its_thinking_apart_from_its_text(key, cli, model, tmp_path):
    """Mutations: leave the reasoning count, the finish reason or the reasoning text out of the
    trace, add the reasoning count to output or take it off, or read only one of the two delta
    names providers use."""
    model.pieces = 3
    model.script("planner", {"content": "Done.", "reasoning": THOUGHT, "reasoning_key": key, "usage": USAGE})
    result = run(cli)
    assert result.code == 0
    row, = rows(tmp_path)
    assert (row["input"], row["output"], row["reasoning"], row["finish"]) == (100, 50, 30, "stop")
    assert "cut" not in row and "failed" not in row
    dump, = files(tmp_path)
    assert dump["reply"] == "Done." and dump["reasoning_text"] == THOUGHT
    assert (dump["reasoning_chars"], dump["text_chars"]) == (len(THOUGHT), 5)
    assert (dump["finish"], dump["ended"]) == ("stop", "completed")
    assert dump["usage"] == {"input": 100, "output": 50, "cache_read": None, "cache_write": None, "reasoning": 30}
    usage, = [event.data for event in result.events if event.name == "usage"]
    assert usage["reasoning"] == 30 and usage["output"] == 50
    assert THOUGHT not in result.out  # thinking is recorded, never shown as the reply


def test_a_provider_that_reports_no_thinking_gives_nulls(cli, model, tmp_path):
    """Mutation: write 0 or an empty string where the provider said nothing."""
    model.script("planner", tool_turn(("query", {"kind": "levels", "args": {}}), usage={"prompt_tokens": 9, "completion_tokens": 4}),
                 text_turn("Two levels."))
    result = run(cli)
    assert result.code == 0
    first, second = rows(tmp_path)
    assert (first["reasoning"], first["finish"]) == (None, "tool_calls")
    assert (second["reasoning"], second["finish"], second["output"]) == (None, "stop", None)
    one, two = files(tmp_path)
    assert one["reasoning_text"] is None and one["reasoning_chars"] == 0 and one["usage"]["reasoning"] is None
    assert one["finish"] == "tool_calls" and one["tool_calls"] and one["text_chars"] == 0
    assert two["reply"] == "Two levels." and two["text_chars"] == 11 and two["ended"] == "completed"
    assert [event.data["reasoning"] for event in result.events if event.name == "usage"] == [None, None]


def test_a_cut_reply_is_written_with_what_arrived_and_why_it_ended(cli, model, tmp_path):
    """Mutations: drop the file or the row of a reply cut at its output limit, or leave out that
    it was cut."""
    model.script("planner", {"content": "The floor needs", "reasoning": THOUGHT, "finish": "length",
                             "usage": {**USAGE, "completion_tokens": 16384,
                                       "completion_tokens_details": {"reasoning_tokens": 16000}}})
    result = run(cli)
    assert [event.data["error"] for event in result.events if event.name == "error"] == ["planner_output_cut"]
    row, = rows(tmp_path)
    assert (row["output"], row["reasoning"], row["finish"], row["cut"]) == (16384, 16000, "length", True)
    dump, = files(tmp_path)
    assert (dump["reply"], dump["reasoning_text"], dump["finish"], dump["ended"]) == ("The floor needs", THOUGHT, "length", "cut")
    assert dump["usage"]["reasoning"] == 16000


def test_a_key_in_the_thinking_is_redacted(cli, model, tmp_path):
    """Mutation: write reasoning text to the request file without the redaction of the rest of it."""
    model.pieces = 4
    model.script("planner", {"content": "Done.", "reasoning": "The key is " + FAKE_KEY + " and more."})
    assert run(cli).code == 0
    dump, = files(tmp_path)
    assert dump["reasoning_text"] == "The key is [redacted] and more."
    assert all(FAKE_KEY not in path.read_text(encoding="utf-8") for path in tmp_path.rglob("*") if path.is_file())


def test_a_responses_reply_records_its_reasoning_tokens_and_summary(cli, provider, tmp_path):
    """Mutations: miss output_tokens_details, write the encrypted reasoning, or take the status of
    an incomplete reply for its reason."""
    (tmp_path / "models.yml").write_text(RESPONSES, encoding="ascii")
    usage = {"input_tokens": 900, "output_tokens": 255, "output_tokens_details": {"reasoning_tokens": 40}}
    reasoning = {"type": "reasoning", "encrypted_content": "ENCRYPTED-BLOB-7",
                 "summary": [{"type": "summary_text", "text": "Counted the walls. "},
                             {"type": "summary_text", "text": "One loop."}]}
    message = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "OK"}]}
    provider.replies.append({"status": "completed", "output": [reasoning, message], "usage": usage})
    assert run(cli).code == 0
    row, = rows(tmp_path)
    assert (row["output"], row["reasoning"], row["finish"]) == (255, 40, "completed") and "cut" not in row
    dump, = files(tmp_path)
    assert dump["reasoning_text"] == "Counted the walls. One loop." and dump["reply"] == "OK"
    assert dump["usage"] == {"input": 900, "output": 255, "cache_read": None, "cache_write": None, "reasoning": 40}
    assert "ENCRYPTED-BLOB-7" not in json.dumps(dump)

    for path in (tmp_path / "requests").glob("*.json"):
        path.unlink()
    (tmp_path / "calls").unlink()
    provider.replies.append({"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
                             "output": [message], "usage": {"input_tokens": 9, "output_tokens": 16384}})
    run(cli)
    row, = rows(tmp_path)
    assert (row["finish"], row["cut"], row["reasoning"]) == ("max_output_tokens", True, None)
    dump, = files(tmp_path)
    assert (dump["finish"], dump["ended"], dump["reasoning_text"]) == ("max_output_tokens", "cut", None)


@pytest.mark.anyio
async def test_a_call_cancelled_at_the_budget_still_writes_what_arrived(server, model, tmp_path):
    """Mutations: lose the request file of a cancelled call, write it without the reason it ended,
    or give the cancelled call's row a reasoning count."""
    host = server("ask", planner_budget=0.4, trace=tmp_path / "calls", trace_requests=tmp_path / "requests")
    async with connect(host) as client:
        model.script("planner", {"content": "Still working", "reasoning": THOUGHT, "hang": True, "usage": USAGE})
        result = await call(client, "request", message="Add a floor along the exterior walls.")
        assert result["planner_budget"] is True
    row, = rows(tmp_path)
    assert row["failed"] is True and row["reasoning"] is None and row["finish"] is None and row["ms"] >= 300
    dump, = files(tmp_path)
    assert dump["ended"] == "cancelled" and dump["finish"] is None
    assert dump["reasoning_text"] == THOUGHT and dump["reply"] == "Still working"
    assert (dump["reasoning_chars"], dump["text_chars"]) == (len(THOUGHT), len("Still working"))
    assert "Still working" not in result["text"]


@pytest.mark.anyio
async def test_the_turn_result_sums_the_thinking_that_was_counted(server, model, tmp_path):
    """Mutation: report 0 thinking tokens for calls whose provider counted none."""
    async with connect(server("ask")) as client:
        model.script("planner", tool_turn(("query", {"kind": "levels", "args": {}}), usage=USAGE),
                     {"content": "Two levels.", "usage": USAGE})
        counted = await call(client, "request", message="Count the levels.")
        total, = counted["usage"]
        assert (total["calls"], total["output"], total["reasoning"]) == (2, 100, 60)
        model.script("planner", text_turn("Two levels."))
        plain, = (await call(client, "request", message="Count the levels again."))["usage"]
        assert plain["reasoning"] is None and plain["calls"] == 1


# -- T4-4: the diagnostics queue at exit ---------------------------------------------------------------

class Stop(Exception):
    pass


def failing_host(options, output):
    output.diagnostic("first line of the startup")
    raise Stop("the models file is broken")


def test_a_startup_error_is_written_before_the_mcp_process_exits(monkeypatch):
    """Mutation: return from serve while the error is still in the queue, so a daemon thread that
    dies with the process never writes it."""
    class Slow(io.StringIO):
        def write(self, text):
            time.sleep(0.05)  # the writer thread is behind when serve returns
            return super().write(text)

    stderr = Slow()
    monkeypatch.setattr(mcp_server, "MCPHost", failing_host)
    monkeypatch.setattr(console.sys, "stderr", stderr)
    assert cli_module.main(["mcp"]) == 2
    written = stderr.getvalue()  # read at once: nothing may still be on its way
    assert "first line of the startup" in written and "the models file is broken" in written


def test_a_blocked_reader_holds_the_exit_for_at_most_a_second(monkeypatch):
    """Mutations: wait for the queue without a bound, or skip the flush on an exception or on a
    normal return."""
    release = threading.Event()

    class Blocked(io.StringIO):
        def write(self, text):
            release.wait(30)
            return super().write(text)

    monkeypatch.setattr(mcp_server, "MCPHost", failing_host)
    monkeypatch.setattr(console.sys, "stderr", Blocked())
    try:
        started = time.monotonic()
        assert cli_module.main(["mcp"]) == 2
        assert 0.9 <= time.monotonic() - started < 3 and console.EXIT_FLUSH_SECONDS == 1.0
    finally:
        release.set()

    flushed = []

    class Recorded(console.Output):
        def flush(self, seconds=console.EXIT_FLUSH_SECONDS):
            flushed.append(seconds)

    async def raising(options, output):
        raise Stop("unexpected")

    async def returning(options, output):
        return 0

    import asyncio
    from types import SimpleNamespace
    monkeypatch.setattr(mcp_server, "Output", Recorded)
    options = SimpleNamespace(json=False, debug=False)
    monkeypatch.setattr(mcp_server, "_serve", raising)
    with pytest.raises(Stop):
        asyncio.run(mcp_server.serve(options))
    monkeypatch.setattr(mcp_server, "_serve", returning)
    assert asyncio.run(mcp_server.serve(options)) == 0 and flushed == [1.0, 1.0]
