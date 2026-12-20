"""Wire costs and freshness at the public structured-call and confirmation boundaries."""
import pytest
from revit_harness.errors import ApiError
from tests.fake_revit import model_handler
from tests.test_engine import data, harness
from tests.test_mcp_server import anyio_backend
def levels(h, runner):
    events = runner.run(h.collect(h.prepare_call, h.session(), "query_levels", {}))
    receipt, = data(events, "execution")
    assert receipt["success"], receipt
    return receipt


@pytest.mark.parametrize("tool,params,wrong_category", [("get_element_geometry", {"element_id": 42}, False)])
def test_inline_element_picker_validates_live_target_before_the_reader(tool, params, wrong_category,
                                                                      harness, runner, revit):
    """Mutations: skip the targeted ID/category check, execute on an invalid ID, or make a separate choice RPC."""
    h = harness()
    levels(h, runner)
    original = revit.handler
    targets = [{"id": 42, "category": "OST_RvtLinks"}]
    bodies = []

    def lookup(request):
        code = request.get("params", {}).get("code", "")
        if "var ids = new ElementId[]" in code:
            return revit.code_result(request["id"], {"document_id": "doc-1", "items": targets})
        if 'string idText =' in code or 'string linkText =' in code or 'element_id' in code.lower():
            bodies.append(code)
            return revit.code_result(request["id"], {"Id": 42})
        return original(request)

    revit.handler = lookup
    before = len(revit.requests)
    runner.run(h.collect(h.prepare_call, h.session(), tool, params))
    assert len(revit.requests) == before + 1
    targets[:] = [{"id": 42, "category": "OST_Walls"}] if wrong_category else []
    bodies.clear()
    with pytest.raises(ApiError) as caught:
        runner.run(h.collect(h.prepare_call, h.session(), tool, params))
    assert caught.value.payload["error"] == "invalid_choice" and not bodies
    assert len(revit.requests) == before + 2


def test_dispatch_reconciles_again_after_a_write_during_gate_issue(harness, runner, revit, local, monkeypatch):
    """R4: skip the dispatch reconcile and send a reader reconciled against the old document."""
    h = harness()
    levels(h, runner)
    original = local.gate.issue

    def issue(*args, **kwargs):
        token = original(*args, **kwargs)
        with h.ports.writes.attempt(False):
            revit.handler = model_handler(document_id="other")
        return token

    monkeypatch.setattr(local.gate, "issue", issue)
    revit.requests.clear()
    events = runner.run(h.collect(h.prepare_call, h.session(), "query_levels", {}))
    refusal, = data(events, "execution")
    assert refusal["error"] == "document_changed"
    assert len(revit.requests) == 1 and "CategoryNames" in revit.requests[0]["params"]["code"]
