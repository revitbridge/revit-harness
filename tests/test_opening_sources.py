"""Task book 31 M6: the source check for typed door and window rows reads only its own level's room edges, once,
so it fits the 500 ms budget; it never reads grid crossings or regions for openings."""
from collections import Counter

import pytest

from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_row_sources import Drawing
from tests.test_typed_matcher import DOOR, FT, corridor_edges
from tests.test_typed_sources import expand
from tests.test_write_code import call

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("shift", [600, 0])
@pytest.mark.parametrize("tool", ["create_door_on_wall", "create_window_on_wall"])
async def test_opening_rows_read_their_level_edges_once(server, revit, shift, tool):
    doc = Drawing(revit)
    corridor_edges(doc)
    typed = [dict(x=round((10 * r + 5) * FT + shift, 1), y=10 * FT, level_name="L1", type_name=DOOR) for r in range(22)]
    if tool == "create_window_on_wall":
        doc.category = "OST_Windows"
        typed = [dict(row, type_name="OST_Windows-TypeA") for row in typed]
    host = server()
    async with connect(host, accepting([])) as client:
        result = await call(client, "call", tool=tool, rows=typed)
        assert result.get("code") == "use_source", result
        await expand(host, result)
    assert result["rows_from"]["source"] == "room_edges" and result["rows_from"]["level"] == "L1"
    read = Counter(query[0] for query in doc.queries)
    assert set(read) == {"room_edges"}, read
    assert len({repr(query[1]) for query in doc.queries}) == 1, doc.queries
