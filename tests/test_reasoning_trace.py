"""How much of a model reply was thinking: the usage row, the request file and the usage event.
Also the bounded flush of the MCP server's diagnostics at exit."""
import asyncio
import io
import json
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from revit_harness import app_server, cli as cli_module, console, llm, mcp_server
from revit_harness.build import build_identity
from revit_harness.trace import CallTrace, Redactor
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
    model.usage_delivery = "every_chunk"  # the stalled stream delivers reasoning_tokens before cancellation
    async with connect(host) as client:
        model.script("planner", {"content": "Still working", "reasoning": THOUGHT, "hang": True, "usage": USAGE})
        result = await call(client, "request", message="Add a floor along the exterior walls.")
        assert result["planner_budget"] is True
    row, = rows(tmp_path)
    assert row["failed"] is True and row["reasoning"] is None and row["finish"] is None and row["ms"] >= 300
    dump, = files(tmp_path)
    assert dump["ended"] == "cancelled" and dump["finish"] is None
    assert dump["usage"]["reasoning"] == 30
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
    monkeypatch.setattr(console, "_write_diagnostic", lambda fd, text: stderr.write(text + "\n"))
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
    sink = Blocked()
    monkeypatch.setattr(console, "_write_diagnostic", lambda fd, text: sink.write(text + "\n"))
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


@pytest.mark.parametrize("entry", ["mcp", "app-server"])
def test_process_exits_with_an_unread_diagnostic_pipe(entry):
    """Mutations: write app-server diagnostics inline or let shutdown flush the blocked writer's stream."""
    program = """
import sys
from revit_harness import cli, mcp_server

def fail(*args, **kwargs):
    output = kwargs.get('output') or args[-1]
    for i in range(3000):
        output.diagnostic('x' * 2048)
    raise ValueError('host failed')

mcp_server.MCPHost = cli.build = fail
print('ready', flush=True)
raise SystemExit(cli.main([sys.argv[1]]))
"""
    with subprocess.Popen([sys.executable, "-c", program, entry], stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, stdin=subprocess.DEVNULL) as child:
        try:
            assert child.stdout.readline().strip() == b"ready"
            assert child.wait(timeout=5) == 2  # communicate() would drain stderr and hide the bug
        finally:
            child.kill()


@pytest.mark.anyio
async def test_mcp_initializes_and_exits_with_stderr_already_full(server):
    """Mutation: let the writer hold fd 2 while the Windows MCP SDK tries to duplicate it at startup."""
    program = """
from revit_harness import cli, mcp_server
serve = mcp_server._serve
async def noisy(options, output):
    for i in range(3000):
        output.diagnostic('x' * 2048)
    return await serve(options, output)
mcp_server._serve = noisy
raise SystemExit(cli.main(['mcp']))
"""
    child = subprocess.Popen([sys.executable, "-c", program], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "pipe-test", "version": "1"}}}
        child.stdin.write(json.dumps(request).encode("ascii") + b"\n")
        child.stdin.flush()
        reply = json.loads(await asyncio.wait_for(asyncio.to_thread(child.stdout.readline), 12))
        assert reply["id"] == 1 and reply["result"]["serverInfo"]["name"] == "revit-harness"
        child.stdin.close()
        assert await asyncio.to_thread(child.wait, 6) == 0
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()
        child.stdin.close()
        child.stdout.close()
        child.stderr.close()


def test_diagnostic_writer_drops_one_bad_write_and_continues(monkeypatch):
    """Mutation: stop the background writer after its first write error."""
    written = io.StringIO()
    class FailsOnce:
        def write(self, text):
            if text == "first\n":
                raise OSError("write failed")
            return written.write(text)
        def flush(self):
            pass
    sink = FailsOnce()
    monkeypatch.setattr(console, "_write_diagnostic", lambda fd, text: sink.write(text + "\n"))
    output = console.Output(SimpleNamespace(json=False, debug=False), Redactor()).background()
    for message in ("first", "second"):
        output.diagnostic(message)
    output.flush()
    assert written.getvalue() == "second\n"


def test_writer_owns_and_closes_duplicate_and_finishes_partial_writes(monkeypatch):
    """Mutations: duplicate fd 2 in the worker, write to fd 2 itself, leak the copy, or lose short writes."""
    writes = bytearray()
    closed = threading.Event()
    owner = threading.current_thread()
    def duplicate(fd):
        assert fd == 2 and threading.current_thread() is owner
        return 17
    def write(fd, data):
        assert fd == 17 and threading.current_thread() is not owner
        writes.extend(data[:1])
        return 1
    def close(fd):
        assert fd == 17
        closed.set()
    monkeypatch.setattr(console, "os", SimpleNamespace(dup=duplicate, write=write, close=close))
    output = console.Output(SimpleNamespace(json=False, debug=False), Redactor()).background()
    output.diagnostic("line \u58c1")
    output.flush()
    assert closed.wait(2) and writes == "line \u58c1\n".encode("utf-8")


def test_app_server_flushes_startup_diagnostics(monkeypatch):
    """Mutation: queue app-server diagnostics but return before the writer flushes them."""
    class Slow(io.StringIO):
        def write(self, text):
            time.sleep(.05)
            return super().write(text)
    def broken(*args, **kwargs):
        assert kwargs["output"].queued is not None
        raise ValueError("broken app configuration")
    sink = Slow()
    monkeypatch.setattr(console, "_write_diagnostic", lambda fd, text: sink.write(text + "\n"))
    monkeypatch.setattr(app_server.cli, "build", broken)
    assert cli_module.main(["app-server"], reader=io.BytesIO()) == 2
    assert "broken app configuration" in sink.getvalue()


@pytest.mark.parametrize("capture", [False, True])
def test_counting_reasoning_deltas_takes_linear_time(capture):
    """Mutations: sum prior parts on each delta, or retain the text with capture off."""
    stats = llm.CallStats(request_bodies=[] if capture else None)
    started = time.monotonic()
    for _ in range(100_000):
        llm._keep_reasoning(stats, "hello")
    assert time.monotonic() - started < 1.5
    assert stats.reasoning_chars == 500_000
    assert sum(map(len, stats.reasoning_parts)) == (llm.REASONING_TEXT_CHARS if capture else 0)


@pytest.mark.parametrize("spelling", [FAKE_KEY, FAKE_KEY.replace("-", r"\u002d")])
def test_traced_reasoning_cut_inside_a_key(cli, model, tmp_path, spelling):
    """Mutation: truncate before redaction and write all but the final character of the key."""
    padding = "." * (llm.REASONING_TEXT_CHARS - len(spelling) + 1)
    model.script("planner", {"reasoning": padding + spelling, "content": "OK"})
    assert run(cli).code == 0
    dump, = files(tmp_path)
    assert dump["reasoning_text"] == padding and dump["reasoning_chars"] == len(padding + spelling)


@pytest.mark.parametrize("counts,total", [([None, 0, 5], 5), ([5, None], 5), ([None, None], None), ([0], 0)])
def test_reasoning_totals_preserve_null_and_zero(counts, total):
    """Mutations: turn missing counts into zero or let one missing count erase the sum."""
    trace = CallTrace(None, None, Redactor())
    for i, reasoning in enumerate(counts):
        trace.record_call(session_id="s", turn=1, round=i, role="planner", model="m", usage={}, ms=1,
                          reasoning=reasoning)
    assert trace.totals("s")[0]["reasoning"] == total


def test_only_the_accepted_retry_has_reply_details(cli, model, tmp_path):
    """Mutation: attach the final reply and reasoning details to the refused first request too."""
    model.refuse_usage_option = True
    model.script("planner", {"content": "OK", "reasoning": THOUGHT})
    assert run(cli).code == 0
    first, last = files(tmp_path)
    assert first == {"request": model.refused[0], "reply": "", "build": build_identity()["label"]}
    assert last["build"] == first["build"]
    assert "stream_options" not in last["request"] and last["request"] == model.requests[0]
    assert (last["reply"], last["reasoning_text"], last["ended"], last["finish"]) == ("OK", THOUGHT, "completed", "stop")
