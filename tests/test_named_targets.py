"""Task book 31 M7: set_parameter on element ids the call names is an ordinary built-in write and may be a batch
entry, reviewed once with its batch; the selection, more than 50 ids and the other careful built-ins stay careful."""
import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import mcp_server
from tests.test_autonomy import AUTO, unattended, unattended_card, wall_by_id
from tests.test_clients import GRID_CALL
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, monitored, reply
from tests.test_write_code import call

pytestmark = pytest.mark.anyio


def setting(name, value, ids="42"):
    params = dict(parameter_name=name, value=value)
    if ids is not None:
        params["element_ids"] = ids
    return dict(tool="set_parameter", params=params, derived=["element_ids"] if ids else [])


@pytest.mark.parametrize("ids,careful", [
    ("42", None),
    (",".join(str(n) for n in range(1, 51)), None),
    (311, None),
    ("", "many"),
    (",".join(str(n) for n in range(1, 52)), "many"),
    ("42,42", "many"),
    ("0", "many"),
    ("4.5", "many"),
    ("４２", "many"),
    (True, "many"),
])
def test_explicit_ids_decide(ids, careful):
    params = {} if ids is None else {"element_ids": ids}
    why = mcp_server.careful_builtin("set_parameter", params)
    assert (why is None) == (careful is None), why
    for other in ("change_type", "change_type_by_name", "load_family"):
        assert mcp_server.careful_builtin(other, params) == mcp_server.CAREFUL[other]


@pytest.mark.parametrize("entry", [setting("Comments", "Checked", ids=None),
                                   setting("Comments", "Checked", ids=",".join(str(n) for n in range(1, 52))),
                                   dict(tool="change_type", params={"category": "OST_Walls", "type_id": 42})])
async def test_selection_unbounded_and_other_careful_builtins_stay_out_of_batches(monitored, model, wall_by_id, entry):
    model.turns.append(reply(**APPROVE))
    async with connect(monitored()) as client:
        await unattended(client)
        first = unattended_card(await call(client, "call", **GRID_CALL))
        await call(client, "confirm", **first, **AUTO)
        result = await call(client, "call", calls=[setting("Comments", "Checked"), entry])
        assert result.get("code") == "invalid_args" and f"2 ({entry['tool']})" in result["text"], result
        assert "card" not in result and len(model.requests) == 1 and len(Ledger().recent()) == 1
