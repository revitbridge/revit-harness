"""Task book 32 P2: the harness retries what is not the model's to fix, and marks a repeated failure."""
import pytest

from revit_harness import call_retries
from revit_harness.errors import revit_unreachable
from tests.test_built import Project
from tests.test_element_rows import ROWS
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_write_code import call

pytestmark = pytest.mark.anyio
TABLE = dict(tool="create_wall", rows=ROWS[:3])


def failing_client(host, monkeypatch, times):
    """The port's client() refuses the next `times` connections once armed, like Revit unreachable."""
    port = host.h.ports.revit
    original = port.client
    state = dict(left=0, failed=0)

    async def client():
        if state["left"]:
            state["left"] -= 1
            state["failed"] += 1
            raise revit_unreachable(ConnectionRefusedError("refused"))
        return await original()

    monkeypatch.setattr(port, "client", client)

    def arm(count=times):
        state["left"] = count
    return arm, state


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(call_retries, "PAUSES", (.01, .02))


async def test_unsent_write_is_retried_once(server, revit, monkeypatch, quick):
    doc = Project(revit)
    host = server()
    arm, state = failing_client(host, monkeypatch, 1)
    async with connect(host, accepting([])) as client:
        arm()
        result = await call(client, "call", **TABLE)
        assert state["failed"] == 1 and result["state"] == "done" and result["retried"] == 1, result
        assert len(doc.writes) == 1
        # Without a failure there is no retried field.
        assert "retried" not in await call(client, "call", tool="create_wall", rows=ROWS[3:5])
        # Twice unreachable: a write is retried once, then the error is returned.
        arm(2)
        failed = await call(client, "call", tool="create_wall", rows=ROWS[5:7])
        assert failed["code"] == "revit_unreachable" and failed["retried"] == 1 and len(doc.writes) == 2, failed


async def test_a_read_is_retried_twice(server, revit, monkeypatch, quick):
    Project(revit)
    host = server()
    arm, state = failing_client(host, monkeypatch, 2)
    async with connect(host, accepting([])) as client:
        arm()
        result = await call(client, "call", tool="query_levels", params={})
        assert state["failed"] == 2 and result.get("state") != "error" and result["retried"] == 2, result
        arm(3)
        failed = await call(client, "call", tool="query_levels", params={})
        assert failed["code"] == "revit_unreachable" and failed["retried"] == 2


class Dropping(Project):
    """The connection drops while the write is being sent."""
    def handle(self, request):
        if "var rows = new List<" in request.get("params", {}).get("code", ""):
            self.writes.append("dropped")
            raise ConnectionResetError("dropped")
        return super().handle(request)


async def test_a_sent_write_is_not_retried(server, revit, quick):
    doc = Dropping(revit)
    async with connect(server(), accepting([])) as client:
        result = await call(client, "call", **TABLE)
        assert result["execution"]["success"] is False and "retried" not in result, result
        assert "closed connection" in result["execution"]["error"] and doc.writes == ["dropped"]


def test_infrastructure_classes():
    assert call_retries.infrastructure(dict(state="error", code="revit_unreachable"), False)
    busy = dict(state="error", code="source_read_failed", text="Revit is busy.", errors=[{}])
    assert call_retries.infrastructure(busy, True)
    timed = dict(state="answered", execution=dict(success=False, error="The request timed out."))
    assert call_retries.infrastructure(timed, True) and not call_retries.infrastructure(timed, False)
    dropped = dict(state="answered", execution=dict(success=False, error="Revit add-in closed connection"))
    assert call_retries.infrastructure(dropped, True)
    assert call_retries.infrastructure(dict(state="error", code="source_read_failed", text="\u5fd9"), True)
    assert not call_retries.infrastructure(dict(state="error", code="source_read_failed", text="CS0103"), True)
    assert not call_retries.infrastructure(dict(state="error", code="invalid_args", text="busy"), True)


async def test_repeated_failure_carries_the_form_then_next(server, revit):
    Project(revit)
    bad = dict(tool="create_wall", rows_from={"source": "grid_segments", "map": "level"})
    async with connect(server(), accepting([])) as client:
        first = await call(client, "call", **bad)
        assert first["state"] == "error" and "repeat" not in first, first
        second = await call(client, "call", **bad, context="Trying again.")
        assert second["repeat"] == 2 and second["expected"] and second["example"], second
        assert second["code"] == first["code"] and "next" not in second or second["next"] != call_retries.REPEAT_NEXT
        third = await call(client, "call", **bad)
        assert third["repeat"] == 3 and third["next"] == call_retries.REPEAT_NEXT
        # Different arguments reset the count, and a refusal never stops a call.
        other = await call(client, "call", tool="create_wall", rows_from={"source": "grid_segments", "map": "x"})
        assert "repeat" not in other
        again = await call(client, "call", **bad)
        assert "repeat" not in again


async def test_repeated_failure_without_a_field_uses_the_tool(server, revit):
    Project(revit)
    async with connect(server(), accepting([])) as client:
        for count in (1, 2):
            result = await call(client, "call", tool="create_wall", params={"bogus": 1})
            assert result["state"] == "error", result
        assert result["repeat"] == 2 and "create_wall" in result["expected"], result
        assert result["example"]["tool"] == "create_wall" and "params" in result["example"]
