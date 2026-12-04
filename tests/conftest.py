import asyncio
from contextvars import copy_context

import pytest
from revit_bridge.revit import RevitClient, RevitSettings

from revit_harness import llm, ports, tools
from revit_harness.local import LocalRevit
from revit_harness.session import Session
from tests.fake_revit import FakeRevit, model_handler
from revit_harness.handoffs import FROM_HOST


@pytest.fixture(autouse=True)
def _fresh_usage_option_memory():
    """Which endpoints refused ``stream_options`` is process state: no test inherits it."""
    llm.reset_usage_option_memory()
    yield
    llm.reset_usage_option_memory()


@pytest.fixture(params=[" ", "\t", "\n", "\r", "\u00a0", "\u200b", "\u2060"],
                ids=["space", "tab", "lf", "cr", "nbsp", "zero-width-space", "word-joiner"])
def marked_host_text(request):
    return FROM_HOST.replace("; ", ";" + request.param)


@pytest.fixture
def revit(tmp_path, monkeypatch):
    """A fake add-in with private package directories for tools, tokens and evidence."""
    monkeypatch.setenv("REVIT_BRIDGE_DATA_DIR", str(tmp_path / "data"))
    for var in ("REVIT_BRIDGE_CAPABILITIES_DIR", "REVIT_BRIDGE_EVIDENCE_DIR", "REVIT_BRIDGE_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    with FakeRevit(model_handler()) as fake:
        monkeypatch.setenv("REVIT_BRIDGE_HOST", "127.0.0.1")
        monkeypatch.setenv("REVIT_BRIDGE_PORT", str(fake.port))
        monkeypatch.setenv("REVIT_BRIDGE_TIMEOUT", "2")
        yield fake


@pytest.fixture
def runner():
    with asyncio.Runner() as loop:
        yield loop


@pytest.fixture
def local(revit, runner):
    client = RevitClient(settings=RevitSettings(host="127.0.0.1", port=revit.port, timeout=2))
    try:
        yield LocalRevit(client=client)
    finally:
        runner.run(client.disconnect())


@pytest.fixture
def session():
    return Session("test-session")


@pytest.fixture
def call(local, session, runner):
    def invoke(name, args):
        with ports.use(ports.Ports(revit=local)):
            return runner.run(tools.call_tool(name, args, session), context=copy_context())
    return invoke
