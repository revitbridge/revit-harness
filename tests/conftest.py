import asyncio
import copy
import json
import os
import sys

import pytest
import yaml
from revit_bridge.revit import RevitClient, RevitSettings

from revit_harness import llm
from revit_harness.local import LocalRevit
from revit_harness.session import Session
from tests.fake_revit import FakeRevit, model_handler
import httpx
from tests.fake_model import FakeModel

if sys.platform == "win32":
    # A compiled stand-in (Test.exe) ends a failed check with an unhandled exception. Without this, Windows
    # shows an application-error dialog on the desktop and the test waits for it. Child processes inherit the mode.
    import ctypes
    ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002 | 0x8000)  # no critical-error, fault or open-file boxes


@pytest.fixture
def saving_cards(monkeypatch):
    """Exercise named publication under grants and reviews independently of the MCP default.

    Older scenarios start with a save-capable card, including some combinations of
    chat approval and saving no longer selectable on the wire. Keep the real guard,
    review, write, publication and rewrite machinery under test.
    """
    from revit_harness.mcp_server import MCPHost
    monkeypatch.setattr(MCPHost, "runs_once", lambda self, replaces, prepare=False: False)


@pytest.fixture
def no_durable_approvals(monkeypatch):
    """Keep the connection-local template reuse and run-first paths under test (task book 29 K6).

    A durable approval of the same bytes now runs a user tool like a built-in. These scenarios test
    the paths kept for calls the durable record does not cover, so they record no durable approval.
    """
    from revit_harness.mcp_server import MCPHost
    monkeypatch.setattr(MCPHost, "approve_tool", lambda self, name, evidence, file_sha256=None: None)


def _saved_user_path():
    """The user's PATH as Windows keeps it for new processes; None where there is no such store."""
    if sys.platform != "win32":
        return None
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            return winreg.QueryValueEx(key, "Path")[0]
    except OSError:
        return ""


@pytest.fixture(scope="session", autouse=True)
def _saved_path_untouched():
    """No test may add an entry to the PATH the machine keeps after the run. A test changes PATH
    only for its own process, with ``monkeypatch.setenv``."""
    before = _saved_user_path()
    yield
    after = _saved_user_path()
    if before is None or after == before:
        return
    added = [p for p in after.split(os.pathsep) if p and p not in before.split(os.pathsep)]
    if added:
        pytest.fail(f"the test run added to the user's saved PATH: {added}", pytrace=False)


@pytest.fixture(scope="session", autouse=True)
def _parse_each_yaml_text_once():
    """The bridge reads every built-in pack from disk on each listing. Within one test process the
    same text parses once; a file a test rewrites has new text and parses again."""
    real, parsed = yaml.safe_load, {}

    def safe_load(stream):
        text = stream if isinstance(stream, (str, bytes)) else stream.read()
        if text not in parsed:
            parsed[text] = real(text)
        return copy.deepcopy(parsed[text])

    yaml.safe_load = safe_load
    yield
    yaml.safe_load = real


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


@pytest.fixture
def individual_entries(monkeypatch):
    """Exercise the per-entry gate when a template cannot become an element method."""
    from revit_harness import element_source
    monkeypatch.setattr(element_source, "from_pack", lambda pack, builtin: None)


@pytest.fixture(scope="session", autouse=True)
def _cache_schema_and_template_checks():
    """Cache pure checks by complete input. Validate every reply and reread each pack on every load."""
    from jsonschema import Draft202012Validator
    from revit_bridge.capabilities import store

    schemas, templates = set(), {}
    check = Draft202012Validator.check_schema
    slots = store.template_slots

    def check_schema(cls, schema, *args, **kwargs):
        if args or kwargs or cls is not Draft202012Validator:
            return check(schema, *args, **kwargs)
        key = json.dumps(schema)
        if key not in schemas:
            check(schema)
            schemas.add(key)

    def template_slots(code, declared):
        try:
            key = code, json.dumps(declared)
        except TypeError:
            return slots(code, declared)
        if key not in templates:
            templates[key] = slots(code, declared)
        return copy.deepcopy(templates[key])

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Draft202012Validator, "check_schema", classmethod(check_schema))
        patch.setattr(store, "template_slots", template_slots)
        yield
