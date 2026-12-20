"""Offset notices group new IDs and respect stated millimetre values."""


def test_offset_groups_and_newest_ids():
    from revit_harness import placement_offsets
    rows = [["OST_Walls", -25, None], ["OST_Columns", 2, 10]] * 3
    rows += [["OST_StructuralColumns", 0, top] for top in range(10, 20)]
    rows += [["OST_Walls", 1, 0]] * 5
    lines = placement_offsets.notices(rows, "return 10;", [])
    assert len(lines) == 5 and lines[0].startswith("5 new walls")
    assert "base offset -25" in lines[1] and "architectural columns" in lines[2]
    assert not any("structural columns have top offset 10 " in line for line in lines)
    ids = placement_offsets.newest([range(1, 2001), [2001, 2002]])
    assert len(ids) == 2000 and ids[:2] == [2002, 2001] and min(ids) == 3


def test_explicit_negative_offset_and_fractional_mm():
    from revit_harness import placement_offsets
    rows = [["OST_Walls", -1250, None], ["OST_Columns", 0, 2500.125]]
    lines = placement_offsets.notices(rows, "double b = -1.25e3;", [])
    assert len(lines) == 1 and "2500.125 mm" in lines[0]
    assert not placement_offsets.notices(rows, "return 0;", [-1250, 2500.625])
