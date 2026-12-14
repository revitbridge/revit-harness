import asyncio

import pytest
from revit_bridge.revit import RevitClient, RevitSettings

from revit_harness import llm
from revit_harness.local import LocalRevit
from revit_harness.session import Session
from tests.fake_revit import FakeRevit, model_handler
import httpx
from tests.fake_model import FakeModel


@pytest.fixture(autouse=True)
def _no_approval_window(monkeypatch):
    """No test may open a real window on the machine that runs it."""
    monkeypatch.setenv("REVIT_HARNESS_WINDOW", "0")
    monkeypatch.setattr("revit_harness.revit_dialogs.Win32", _NoWindows)


class _NoWindows:
    def processes(self):
        return ()


@pytest.fixture(autouse=True)
def _scripted_designers_read_first(monkeypatch):
    """A scripted client declines a card at once, where a person would have read it first. Tests of
    the rule that such a fast decline is the client's own reply set the real threshold themselves."""
    monkeypatch.setattr("revit_harness.mcp_server.UNSHOWN_SECONDS", 0)


@pytest.fixture(autouse=True)
def _fresh_usage_option_memory():
    """Which endpoints refused ``stream_options`` is process state: no test inherits it."""
    llm.reset_usage_option_memory()
    yield
    llm.reset_usage_option_memory()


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
def selection(revit):
    state = {"document_id": "doc-1", "ids": ["42", "43"], "count": 2}
    original = revit.handler

    def selected(request):
        code = request.get("params", {}).get("code", "")
        if "Selection.GetElementIds()" in code and "document_id = document.GetHashCode()" in code:
            return revit.code_result(request["id"], state, success=not state.get("failed"))
        return original(request)

    revit.handler = selected
    return state



@pytest.fixture
def model(monkeypatch):
    fake = FakeModel([])
    real_client = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs["transport"] = fake.transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", patched)
    return fake
