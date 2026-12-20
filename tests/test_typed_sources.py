"""Large tables through both MCP entry points, using only the fake drawing."""
import pytest

from revit_harness import row_mapping
from revit_harness.document_changes import document_state
from tests.fake_revit import WALL
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_row_sources import COLUMN_CODE, Drawing
from tests.test_write_code import call, compiling

pytestmark = pytest.mark.anyio
COLUMNS = [dict(x=i*6096, y=j*6096, baseLevel=f"L{k}", top=f"L{k+1}", label="KZ")
           for i in range(6) for j in range(4) for k in range(1, 4)]
async def expand(host, result):
    assert result.get("code") == "use_source" and result["status"] == 422, result
    async with host.h.bound():
        ports = host.h.ports
        stamp = await document_state(await ports.revit.client(), ports.writes)
        rows, _ = await row_mapping.generate(result["rows_from"], stamp, ())
    assert result["rows"] == len(rows)
    return rows


async def test_grid_payload_exceptions_and_sparse_selection(server, revit):
    Drawing(revit)
    host = server()
    rows = [dict(r, set={"Mark": "A", "Target": r["top"]}) for r in COLUMNS[:30]]
    rows[7]["set"]["Mark"] = "B"
    async with connect(host, accepting([])) as client:
        result = await call(client, "code", **COLUMN_CODE, rows=rows)
        assert await expand(host, result) == rows[:7] + rows[8:] + [rows[7]]
        assert result["rows_from"]["plus"] == [rows[7]]
        assert "where" in result["rows_from"]


async def test_matched_typed_preview(server, revit):
    doc = Drawing(revit)
    rows = [dict(WALL, start_x=0, end_x=6096, start_y=0, end_y=0)]*21
    async with connect(server(), accepting([])) as client:
        assert (await call(client, "code", **COLUMN_CODE, rows=COLUMNS[:1]))["ok"] == 1
        result = await call(client, "call", tool=COLUMN_CODE["name"], rows=COLUMNS, preview=True)
        assert result.get("code") == "use_source" and len(doc.writes) == 1
        assert "rows_typed" in await call(client, "call", tool="create_wall", rows=rows, preview=True)
