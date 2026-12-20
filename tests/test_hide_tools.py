"""The owner's benchmark catalogue applies to a single MCP host and all its connections."""
import pytest

from tests.test_grants_and_review import seed
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_write_code import ARGS, call, compiling


pytestmark = pytest.mark.anyio


async def test_hidden_user_review_and_name_reservation(server, compiling):
    normal = server()
    seed(normal, "private_tool", "public_tool")
    port = normal.h.ports.revit
    original = port.new_tools.pending()[0]
    host = server(hide_tools=["PRIVATE_TOOL", "create_wall"])
    async with connect(host) as client:
        assert "private_tool" not in str(await call(client, "status"))
        visible = await call(client, "review_tools")
        assert visible["still_pending"] == ["public_tool"] and "private_tool" not in str(visible)
        kept = await call(client, "review_tools", keep=["public_tool"], review_ticket=visible["review_ticket"],
                          designer_reply="Keep the public tool.")
        assert kept["kept"] == ["public_tool"] and not kept["still_pending"]
        assert port.new_tools.pending() == [original]
        for name in ("private_tool", "create_wall"):
            result = await call(client, "code", **dict(ARGS, name=name))
            assert result["code"] == "name_taken"
            assert result["text"] == f"The name {name} is not available. Call harness_code with another name."
            assert "harness_call" not in result.get("next", "")
        replaced = await call(client, "code", **dict(ARGS, name="private_tool", replaces="private_tool"))
        assert replaced["code"] == "not_an_extension" and "installed user tool" in replaced["text"]
        assert not (await call(client, "state"))["tools"]
        assert port.store.load("private_tool").code_template == "return 1;"
