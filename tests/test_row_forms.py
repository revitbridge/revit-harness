"""Task book 30 L2 and L4: accepted spellings, refusals with a filled example, and one call for every storey."""
import pytest

from revit_harness import row_forms
from tests.test_mcp_server import anyio_backend
from tests.test_write_code import compiling

pytestmark = pytest.mark.anyio
WALL_MAP = dict(start_x="start_x", start_y="start_y", end_x="end_x", end_y="end_y")


GRID_WALLS = dict(source="grid_segments", grids=["1", "2", "A", "B"], map=dict(WALL_MAP, level_name="level"),
                  cross=dict(source="levels", pairs=True))


def test_storey_key_ignores_only_level_values():
    one = dict(tool="create_wall", rows_from=dict(source="grid_segments", map=dict(WALL_MAP, level_name={"value": "L1"})))
    two = dict(tool="create_wall", rows_from=dict(source="grid_segments", map=dict(WALL_MAP, level_name={"value": "L2"})))
    other = dict(tool="create_wall", rows_from=dict(source="grid_segments", where={"grid": {"eq": "A"}},
                                                    map=dict(WALL_MAP, level_name={"value": "L2"})))
    assert row_forms.storey(one)[0] == row_forms.storey(two)[0] != row_forms.storey(other)[0]
    crossed = dict(tool="create_wall", rows_from=dict(GRID_WALLS))
    assert row_forms.storey(crossed) is None
    seen, advised = {}, set()
    assert row_forms.per_level_advice(seen, advised, one) is None
    assert row_forms.per_level_advice(seen, advised, other) is None  # a different table
    assert row_forms.PER_STOREY in row_forms.per_level_advice(seen, advised, two)
