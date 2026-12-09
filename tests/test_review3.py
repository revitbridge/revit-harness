"""Third review: subscriptions by shape, repeated redaction, logging and trace writes that never fail a call."""
import io
import json
import logging
import threading
import time
from types import SimpleNamespace

import pytest

from revit_harness import cards, cli, console, mcp_server
from revit_harness.trace import REDACTION_PASSES, CallTrace, Redactor, readings
from tests.fake_model import text_turn
from tests.test_grants_and_review import seed, stored
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_write_code import CODE, HIDDEN, accepting, call, compiling

B = chr(92)  # a backslash, so that no escape sequence is typed into this file


# -- R3-1 ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("code,lingers", [
    ("document.Application.FamilyLoadedIntoDocument += (s, e) => { };", True),
    ("new UIApplication(document.Application).SelectionChanged += OnChanged;", True),
    ("app.SomethingNew += this.OnChanged;", True), ("app.SomethingNew += Handlers.OnChanged ;", True),
    ("app.SomethingNew += delegate { };", True), ("app.SomethingNew += delegate(object s, EventArgs e) { };", True),
    ("app.SomethingNew += new Handler(OnChanged);", True), ("app.SomethingNew += async (s, e) => { };", True),
    ("app . SomethingNew\n  +=\n  (s, e) => { };", True), ("app.SomethingNew /* later */ += /* x */ (s, e) => { };", True),
    ("app.Something" + B + "u004eew += (s, e) => { };", True),
    ("void On(object s, ProgressChangedEventArgs e) { }", True),
    ("app.RegisterFailuresProcessor(p);", True), ("ui.RegisterDockablePane(id, title, pane);", True),
    ("class P : IFailuresPreprocessor { }", True), ("class P : IFailuresProcessor { }", True),
    ("var t = new System . Threading . Timer(cb);", True), ("var t = new Timer(1000);", True),
    ("task.ContinueWith(t => 1);", True), ("ThreadPool.QueueUserWorkItem(w);", True),
    ("new Thread(Work).Start();", True),
    ("app.Unlisted // comment\n += x => Log(x);", True),
    ("app.Unlisted\n  #pragma warning disable\n += Handle;", True),
    ("app.Unlisted += x => Log(x);", True),
    ("ui.BeginInvoke(action);", True), ("System . Threading . Tasks;", True),
    ("new Progress <int>(Report);", True), ("IProgress<int> p;", True),
    ("work.GetAwaiter();", True), ("awaiter.OnCompleted(work);", True),
    ("SynchronizationContext.Current;", True), ("new PeriodicTimer(span);", True),
    ("Task . Run(work);", True), ("Task\n . Factory.StartNew(work);", True), ("await work;", True),
    ("var timer = thread + 1;", False), ("class P : ifailuresprocessor { }", True),
    ("count.Value += 1;", False), ("total += n;", False), ("box.Total += n * 2;", False),
    ("text += name;", False), ('row.Name += "-copy";', False), ("p.Value += step.Size * 2;", False),
    ("var registered = 1; var timers = 2; var threads = 3; var preprocessor = 4;", False),
    (CODE, False),
])
def test_a_subscription_is_recognised_by_its_shape_not_by_the_events_name(code, lingers):
    """Mutations: recognise only the named events, miss a method group, a delegate, a new handler,
    a Register call, a timer, a continuation, async dispatch or a thread, fail to strip a line
    comment or directive between tokens, or flag an ordinary lowercase variable."""
    assert cards.code_lingers(code) is lingers


@pytest.mark.anyio
async def test_an_unlisted_event_never_runs_unseen_under_the_wide_grant(server, revit):
    """Mutation: let a subscription to an event the list does not name run under the grant for
    every change without the agent's review."""
    host = server("ask")
    host.grants = {mcp_server.ALL_TOOLS}
    body = "document.Application.FamilyLoadedIntoDocument += (s, e) => { };\nreturn 1;"
    prompts = []
    async with connect(host, accepting(prompts, {"yes": True, "everything": True})) as client:
        held = await call(client, "code", **{**HIDDEN, "code": body})
        assert not prompts
        assert held["state"] == "card" and held["confirm"]["reason"] == "agent_review_required", held
        assert held["review"]["why"] == "code that keeps running after this run"
        assert cards.CODE_LINGERS in held["card"]["card"].splitlines()
        assert not [r for r in revit.requests if r.get("method") == "send_code_to_revit" and "FamilyLoaded" in str(r)]


# -- R3-2 and R3-5: redaction --------------------------------------------------------------------------

def spelled_keys(redactor, text):
    return [key for key in redactor.keys for reading in readings(text) if key in reading]


def test_redaction_repeats_until_no_key_is_left_in_any_reading():
    """Mutations: redact once (the second key is then spelled across the first one's place), or
    loop without a bound."""
    redactor = Redactor("zz-or-v1-0f", "bridge-tok")
    text = "zz-or-v" + B + "x0031-0" + B + "x66b" + B + "x72idge-tok"
    cleaned = redactor.clean_text(text)
    assert not spelled_keys(redactor, cleaned) and "[redacted]" in cleaned
    assert redactor.clean_text("no key here " + B + "x41") == "no key here " + B + "x41"
    # The work is bounded: a text built to need a pass per key still returns.
    many = Redactor(*(f"key-{n:02}-value" for n in range(30)))
    started = time.monotonic()
    many.clean_text((B + "x6bey-07-value ") * 2000)
    assert time.monotonic() - started < 5


def test_nested_keys_and_repeated_spelled_keys_are_all_redacted():
    """Mutations: redact the short key first and leave the rest of the long one, or stop after the
    first spelled occurrence."""
    redactor = Redactor("sk-test-AB_9z", "k-tes")
    for text in ("a sk-test-AB_9z b", "a k-tes b sk-test-AB_9z", "sk-test-AB_9zk-tes"):
        cleaned = redactor.clean_text(text)
        assert not spelled_keys(redactor, cleaned) and "AB_9z" not in cleaned and "k-tes" not in cleaned, text
    spelled = "sk" + B + "u002dtest-AB_9z"
    cleaned = redactor.clean_text("first " + " then ".join([spelled] * 6) + " end")
    assert cleaned == "first " + " then ".join(["[redacted]"] * 6) + " end"


def test_redaction_stops_while_the_text_is_still_changing(monkeypatch):
    """Mutation: repeat until stable without enforcing REDACTION_PASSES."""
    redactor = Redactor("redacted")  # each replacement contains another full match
    spelled = redactor.spelled
    calls = []
    def counted(text):
        calls.append(text)
        assert len(calls) <= REDACTION_PASSES  # fail immediately even if the bound was removed
        return spelled(text)
    monkeypatch.setattr(redactor, "spelled", counted)
    assert redactor.clean_text("redacted") == "[" * REDACTION_PASSES + "redacted" + "]" * REDACTION_PASSES


# -- R3-3: logging and trace writes --------------------------------------------------------------------

def test_a_bad_log_record_never_raises_into_the_code_that_logged_it(capsys):
    """Mutation: let a record whose message cannot be formatted, or a diagnostic that fails, raise
    from logger.warning into the turn."""
    class Unprintable:
        def __str__(self):
            raise RuntimeError("no text")

    for debug in (False, True):
        output = console.Output(SimpleNamespace(json=False, debug=debug), Redactor())
        with output.logs("r3-test"):
            log = logging.getLogger("r3-test")
            log.warning("%s and %s", "one")           # too few arguments
            log.warning(Unprintable())
            log.warning("fine %s", "line")
            output.diagnostic = lambda message: 1 / 0  # a diagnostic that itself fails
            log.warning("after")
    assert capsys.readouterr().err.count("fine line") == 2


def test_a_trace_that_cannot_be_written_does_not_fail_the_model_call(tmp_path):
    """Mutations: let an OSError from the usage file or the request dump reach the model call, or
    report every failed write."""
    said = []
    row = dict(session_id="s", turn=1, round=1, role="planner", model="m", usage={}, ms=5, mode="lean")
    trace = CallTrace(tmp_path / "calls", tmp_path / "requests", Redactor())
    trace.on_error = said.append
    trace.record_call(**row)
    (tmp_path / "calls").unlink()
    (tmp_path / "calls").mkdir()                      # appending to a directory fails
    for path in (tmp_path / "requests").glob("*"):
        path.unlink()
    (tmp_path / "requests").rmdir()
    (tmp_path / "requests").write_text("not a directory")
    trace.record_call(**{**row, "round": 2}, failed=True)
    trace.dump({"messages": []}, "reply", [])
    trace.record_call(**{**row, "round": 3})
    assert [r["round"] for r in trace.rows] == [1, 2, 3] and trace.failed_rounds("s") == {(1, 2)}
    assert len(said) == 1 and "The trace could not be written" in said[0] and "The model call goes on" in said[0]
    silent = CallTrace(None, None, Redactor())  # nobody to tell: still no exception
    silent.path = tmp_path / "calls"
    silent.record_call(**row)
    failing = CallTrace(None, None, Redactor())
    failing.path, failing.on_error = tmp_path / "calls", lambda message: 1 / 0
    failing.record_call(**row)


def test_the_cli_reports_a_trace_failure_as_a_diagnostic(monkeypatch, tmp_path):
    """Mutation: build the trace without the diagnostic channel, so a failed write is never said."""
    monkeypatch.chdir(tmp_path)
    said = []
    output = SimpleNamespace(redactor=Redactor(), diagnostic=said.append, state=lambda *a, **k: None)
    options = cli.BuildOptions.from_cli(SimpleNamespace(command="call", trace=tmp_path / "calls"))
    trace = cli.build(options, output=output)[2]
    (tmp_path / "calls").unlink()
    (tmp_path / "calls").mkdir()
    trace.record_call(session_id="s", turn=1, round=1, role="planner", model="m", usage={}, ms=5, mode="lean")
    assert len(said) == 1 and "The trace could not be written" in said[0]


# -- R3-4: a client that stops reading stderr ----------------------------------------------------------

class Blocked:
    """A stderr whose reader stopped: the first write waits until released."""

    def __init__(self):
        self.release, self.entered, self.lines = threading.Event(), threading.Event(), []

    def write(self, text):
        self.entered.set()
        self.release.wait(20)
        self.lines.append(text)
        return len(text)

    def flush(self):
        pass


def test_queued_diagnostics_are_dropped_when_the_writer_is_stuck(monkeypatch):
    """Mutations: write in the caller's thread, block when the queue is full, or lose the redaction."""
    stderr = Blocked()
    monkeypatch.setattr(console, "_write_diagnostic", lambda fd, text: stderr.write(text + "\n"))
    redactor = Redactor("zz-or-v1-0f")
    output = console.Output(SimpleNamespace(json=False, debug=False), redactor).background(size=5)
    assert output.background() is output
    started = time.monotonic()
    for number in range(200):
        output.diagnostic(f"line {number} zz-or-v1-0f")
    assert time.monotonic() - started < 2 and stderr.entered.wait(5) and not stderr.lines
    stderr.release.set()
    output.queued.join()
    output.flush()
    written = "".join(stderr.lines)
    assert "line 0 [redacted]" in written and "zz-or-v1-0f" not in written
    assert 1 <= written.count("line ") <= 7  # the one being written, the queue of five, and no more
    assert console.DIAGNOSTIC_QUEUE == 1000


@pytest.mark.anyio
async def test_a_turn_completes_while_stderr_is_not_being_read(server, model, monkeypatch):
    """Mutation: write a diagnostic to stderr from the event loop, so a full pipe freezes the server."""
    stderr = Blocked()
    host = server("ask")
    monkeypatch.setattr(console, "_write_diagnostic", lambda fd, text: stderr.write(text + "\n"))
    host.output.background()
    try:
        async with connect(host) as client:
            for number in range(1500):
                host.output.diagnostic(f"diagnostic {number}")
            model.script("planner", text_turn("Two levels."))
            result = await call(client, "request", message="Count the levels.")
            assert result["state"] == "answered" and result["text"] == "Two levels."
            assert (await call(client, "status"))["revit_reachable"] is True
            assert stderr.entered.wait(5) and not stderr.lines
    finally:
        stderr.release.set()
        host.output.flush()


def test_the_mcp_server_queues_its_diagnostics_and_the_app_server_writes_utf8(monkeypatch):
    """Mutations: serve mcp with diagnostics written in the loop's thread, or leave the app-server's
    stderr in the locale's encoding."""
    from revit_harness import app_server

    seen = {}

    class Piped(io.StringIO):
        encoding = "gbk"

        def isatty(self):
            return False

        def reconfigure(self, **options):
            if "encoding" in options:
                seen["stderr"] = options

    async def serve_app(args, reader):
        return 0

    class Stop(Exception):
        pass

    def host(options, output):
        seen["queued"] = output.queued is not None
        raise Stop("stop here")

    monkeypatch.setattr(app_server, "serve", serve_app)
    monkeypatch.setattr(cli.sys, "stderr", Piped())
    assert cli.main(["app-server"], reader=io.BytesIO()) == 0
    assert seen["stderr"] == {"encoding": "utf-8", "errors": "backslashreplace"}
    monkeypatch.setattr(mcp_server, "MCPHost", host)
    assert cli.main(["mcp"]) == 2 and seen["queued"] is True


# -- R3-5: pins ----------------------------------------------------------------------------------------

def test_a_diagnostic_on_a_closed_stream_is_dropped(monkeypatch):
    """Mutation: let the ValueError of a closed stderr fail the turn that only wanted to log."""
    closed = io.StringIO()
    closed.close()
    monkeypatch.setattr(console.sys, "stderr", closed)
    console.Output(SimpleNamespace(json=False, debug=False), Redactor()).diagnostic("run failed")


@pytest.mark.anyio
async def test_after_a_form_error_tools_to_review_is_what_is_left(server):
    """Mutation: list a tool as awaiting review after the relayed keep took it out, or drop one
    that is still pending."""
    host = server("ask")
    seed(host, "tool_a", "tool_b", "tool_c")

    async def broken(ctx, params):
        raise RuntimeError("the form cannot be shown")

    async with connect(host, broken) as client:
        done = await call(client, "review_tools", keep=["tool_a"], discard=["tool_b"])
        assert done["kept"] == ["tool_a"] and done["discarded"] == [] and "could not show the review form" in done["text"]
        assert host.careful(None, "tool_a") == "tool not built in" and not host.h.ports.revit.new_tools.kept()
        left = [row["name"] for row in done["tools_to_review"]]
        assert left == done["still_pending"] == ["tool_b", "tool_c"] and stored(host) == {"tool_a", "tool_b", "tool_c"}
        assert [row["name"] for row in (await call(client, "status"))["tools_to_review"]] == left
        only = await call(client, "review_tools", discard=["tool_b"])
        assert [row["name"] for row in only["tools_to_review"]] == only["still_pending"] == ["tool_b", "tool_c"]
