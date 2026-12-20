"""How much of a model reply was thinking: the usage row, the request file and the usage event.
Also the bounded flush of the MCP server's diagnostics at exit."""
import io
import json
import logging
import time
from types import SimpleNamespace

import pytest

from revit_harness import app_server, cli as cli_module, console, llm, mcp_server
from revit_harness.trace import REDACTION_PASSES, Redactor, readings
from tests.fake_model import FAKE_KEY
from tests.test_command_line import cli
from tests.test_mcp_server import anyio_backend

B = chr(92)


def files(tmp_path):
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted((tmp_path / "requests").glob("*.json"))]


def run(cli, *extra):
    return cli("run", "Add a floor along the exterior walls.", "--json", "--trace", "calls",
               "--trace-requests", "requests", *extra)


def test_a_key_in_the_thinking_is_redacted(cli, model, tmp_path):
    """Mutation: write reasoning text to the request file without the redaction of the rest of it."""
    model.pieces = 4
    model.script("planner", {"content": "Done.", "reasoning": "The key is " + FAKE_KEY + " and more."})
    assert run(cli).code == 0
    dump, = files(tmp_path)
    assert dump["reasoning_text"] == "The key is [redacted] and more."
    assert all(FAKE_KEY not in path.read_text(encoding="utf-8") for path in tmp_path.rglob("*") if path.is_file())


# -- T4-4: the diagnostics queue at exit ---------------------------------------------------------------

class Stop(Exception):
    pass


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


@pytest.mark.parametrize("spelling", [FAKE_KEY.replace("-", r"\u002d")])
def test_traced_reasoning_cut_inside_a_key(cli, model, tmp_path, spelling):
    """Mutation: truncate before redaction and write all but the final character of the key."""
    padding = "." * (llm.REASONING_TEXT_CHARS - len(spelling) + 1)
    model.script("planner", {"reasoning": padding + spelling, "content": "OK"})
    assert run(cli).code == 0
    dump, = files(tmp_path)
    assert dump["reasoning_text"] == padding and dump["reasoning_chars"] == len(padding + spelling)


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
    redactor = Redactor("sk-test-AB_9z", "k-test-A")
    for text in ("a sk-test-AB_9z b", "a k-test-A b sk-test-AB_9z", "sk-test-AB_9zk-test-A"):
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
    monkeypatch.setattr(cli_module.sys, "stderr", Piped())
    assert cli_module.main(["app-server"], reader=io.BytesIO()) == 0
    assert seen["stderr"] == {"encoding": "utf-8", "errors": "backslashreplace"}
    monkeypatch.setattr(mcp_server, "MCPHost", host)
    assert cli_module.main(["mcp"]) == 2 and seen["queued"] is True
