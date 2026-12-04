import pytest
from revit_bridge.snapshot.selection import STATE_METHOD

from revit_harness.errors import ApiError
from revit_harness.selection import SelectionState
from tests.fake_revit import FakeRevit


# from tests/test_selection_attachment.py::test_mismatch_invalidates_cached_indicator_without_waiting
# from tests/test_selection_capture.py::test_selection_indicator_shares_a_light_read_and_send_verifies_document
def test_poll_shares_read_and_verify_invalidates_stale_stamp(revit, local, runner):
    state = {"document_id": "drawing", "stamp": "original", "count": 1}
    revit.handler = lambda req: FakeRevit.ok(req["id"], state)
    owner = local.device_selection

    async def check():
        client = await local.client()
        first = await owner.poll(client, lambda: False)
        assert first == {**state, "assistant_set": False}
        assert await owner.poll(client, lambda: False) == first
        assert [(r["method"], r["params"]) for r in revit.requests] == [(STATE_METHOD, {})]
        state["stamp"] = "new"
        with pytest.raises(ApiError) as exc:
            await owner.verify(client, SelectionState.model_validate(first))
        assert exc.value.payload == {"error": "selection_changed"}
        assert (await owner.poll(client, lambda: False))["stamp"] == "new"
    runner.run(check())


# from tests/test_selection_capture.py::test_tabs_share_backoff_after_a_failed_state_read
def test_unavailable_selection_backs_off(revit, local, runner):
    revit.handler = lambda req: FakeRevit.ok(req["id"], {"invalid": True})

    async def check():
        client = await local.client()
        for _ in range(2):
            with pytest.raises(ApiError) as exc:
                await local.device_selection.poll(client, lambda: False)
            assert exc.value.payload == {"error": "selection_unavailable"}
        assert [r["method"] for r in revit.requests] == [STATE_METHOD]
    runner.run(check())
