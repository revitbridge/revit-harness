"""Task book 31 M1: an optional read never cancels a Revit request in flight, a cancelled exchange leaves the
next request its own reply, and one unverified document is read again before a write is refused."""
import pytest
from revit_bridge.execution import DOCUMENT_PROBE

from revit_harness.errors import ApiError, ProjectCheckError
from tests.fake_revit import WALL
from tests.test_engine import harness
from tests.test_mcp_server import anyio_backend
def failing_probes(revit, count):
    original = revit.handler
    failed = []

    def answer(request):
        code = request.get("params", {}).get("code", "")
        if (code == DOCUMENT_PROBE or "CategoryNames" in code) and len(failed) < count:
            failed.append(request["id"])
            return revit.error(request["id"], -32000, "Revit is busy with another request.")
        return original(request)

    revit.handler = answer
    return failed


def test_two_unverified_documents_refuse_before_the_write(harness, runner, revit):
    h = harness()
    session = h.session()
    runner.run(h.collect(h.prepare_call, session, "create_wall", WALL))
    failed = failing_probes(revit, 2)
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.confirm, session))
    assert caught.value.payload == {"error": "revit_unreachable", "message": ProjectCheckError.FINGERPRINT}
    assert len(failed) == 2
    assert not any("Wall.Create(" in r["params"].get("code", "") for r in revit.requests)
