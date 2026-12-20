"""Task book 32 N1: set_parameter by a common English name on a Revit in another language."""
from dataclasses import replace
import re

import pytest
from revit_bridge.evidence.ledger import Ledger

from revit_harness import start_pack
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_write_code import call

pytestmark = pytest.mark.anyio


class Categories:
    """Answers the guarded category read and records it and every set_parameter run."""
    def __init__(self, revit, categories):
        revit.document_changes = True
        self.revit, self.original = revit, revit.handler
        revit.handler = self.handle
        self.categories = categories
        self.reads, self.runs = [], []

    def handle(self, request):
        params = request.get("params", {})
        code = params.get("code", "")
        if "harnessCategories" in code:
            ids = params["parameters"][:-1]
            assert params["parameters"][-1] == self.revit.document_id
            self.reads.append(ids)
            return self.revit.code_result(request["id"], [self.categories.get(i) for i in ids])
        if "var ids = new ElementId[]" in code:
            items = [dict(id=int(n), category=self.categories.get(int(n)), is_type=False, name=f"E{n}")
                     for n in re.findall(r"new ElementId\((\d+)\)", code)]
            return self.revit.code_result(request["id"], {"document_id": self.revit.document_id, "items": items})
        if "string parameterName = " in code:
            self.runs.append(code)
            return self.revit.code_result(request["id"], {"Changed": [7], "AlreadySet": []})
        return self.original(request)


def sent(code):
    return code.split('string parameterName = "', 1)[1].split('"', 1)[0]


async def test_level_name_resolves_and_reports_normalized(server, revit):
    doc = Categories(revit, {7: "OST_Levels", 8: "OST_Grids"})
    prompts = []
    async with connect(server(), accepting(prompts)) as client:
        result = await call(client, "call", tool="set_parameter",
                            params={"element_ids": "7,8", "parameter_name": "Name", "value": "F2"})
        assert result["normalized"] == ["parameter_name: Name -> DATUM_TEXT"], result
        assert doc.reads == [[7, 8]] and [sent(code) for code in doc.runs] == ["DATUM_TEXT"]
        prompt = prompts[-1].message
        assert '"DATUM_TEXT"' in prompt and 'asked: "Name"' in prompt, prompt
        row = next(r for r in reversed(Ledger().recent()) if r.get("tool") == "set_parameter")
        assert row["params"]["parameter_name"] == "DATUM_TEXT" and row["asked"] == {"parameter_name": "Name"}
        # The same ids on the same document state are read once.
        await call(client, "call", tool="set_parameter",
                   params={"element_ids": "7,8", "parameter_name": "name", "value": "F3"})
        assert len(doc.reads) == 1 and sent(doc.runs[-1]) == "DATUM_TEXT"


async def test_pack_supporting_english_names_needs_no_category_read(server, revit, monkeypatch):
    doc = Categories(revit, {7: "OST_Levels"})
    host = server()
    store = host.h.ports.revit.store
    load = store.load

    def upgraded(name):
        pack = load(name)
        if name == "set_parameter":
            return replace(pack, description=pack.description + " Accepts English parameter names.")
        return pack

    monkeypatch.setattr(store, "load", upgraded)
    async with connect(host, accepting([])) as client:
        result = await call(client, "call", tool="set_parameter",
                            params={"element_ids": "7", "parameter_name": "Name", "value": "F2"})
        assert not doc.reads and [sent(code) for code in doc.runs] == ["Name"], result
        assert "normalized" not in result


async def test_two_categories_send_the_call_unchanged(server, revit):
    doc = Categories(revit, {7: "OST_Levels", 9: "OST_Rooms"})
    async with connect(server(), accepting([])) as client:
        result = await call(client, "call", tool="set_parameter",
                            params={"element_ids": "7,9", "parameter_name": "Name", "value": "A"})
        assert "normalized" not in result and doc.reads == [[7, 9]], result
        assert sent(doc.runs[-1]) == "Name"


async def test_a_member_name_or_the_selection_is_not_read_for(server, revit):
    doc = Categories(revit, {7: "OST_Levels"})
    async with connect(server(), accepting([])) as client:
        for params in ({"element_ids": "7", "parameter_name": "DATUM_TEXT", "value": "F2"},
                       {"element_ids": "7", "parameter_name": "Fire Rating", "value": "2h"}):
            result = await call(client, "call", tool="set_parameter", params=params)
            assert "normalized" not in result, result
        assert not doc.reads and [sent(code) for code in doc.runs] == ["DATUM_TEXT", "Fire Rating"]


async def test_a_batch_entry_resolves_too(server, revit):
    doc = Categories(revit, {7: "OST_Rooms", 8: "OST_Views"})
    async with connect(server(), accepting([])) as client:
        result = await call(client, "call", calls=[
            {"tool": "set_parameter", "params": {"element_ids": "7", "parameter_name": "Name", "value": "Office"}},
            {"tool": "set_parameter", "params": {"element_ids": "8", "parameter_name": "Name", "value": "Plan"}}])
        assert result.get("normalized") == ["parameter_name: Name -> ROOM_NAME", "parameter_name: Name -> VIEW_NAME"], result
        # The batch card keeps the supplied params and shows the sent member beside the name asked.
        entries = result["card"]["entries"]
        assert [e["params"]["parameter_name"] for e in entries] == ["Name", "Name"]
        for entry, member in zip(entries, ("ROOM_NAME", "VIEW_NAME")):
            assert any(line.startswith(f'  parameter_name = "{member}" (asked: "Name")') for line in entry["lines"])
        done = await call(client, "confirm", session_id=result["session_id"], card_id=result["card"]["card_id"])
        assert done.get("ok") == 2 or done.get("state") == "done" or "results" in done, done
        assert [sent(code) for code in doc.runs] == ["ROOM_NAME", "VIEW_NAME"], done


def test_start_pack_lists_editing_tools():
    from revit_harness.builtin_rows import HARNESS  # noqa: F401  (the pack builds from installed packs)
    assert "editing" in start_pack.TEXT
    line = start_pack.editing_line("set_parameter", ["parameter_name", "value", "element_ids"])
    assert line.startswith("set_parameter: parameter_name value element_ids")
    assert "member names always work" in line and "common English names" in line


async def test_type_and_material_names_are_sent_unchanged(server, revit):
    """Task book 33 Q3: type and material name members are read-only on Revit 2026, so no Name row for them."""
    from revit_harness import parameter_names
    assert set(parameter_names.candidates("Name")) == {"OST_Levels", "OST_Grids", "OST_Views", "OST_Rooms"}
    doc = Categories(revit, {7: "(types)", 8: "OST_Materials"})
    async with connect(server(), accepting([])) as client:
        for ids in ("7", "8"):
            result = await call(client, "call", tool="set_parameter",
                                params={"element_ids": ids, "parameter_name": "Name", "value": "New"})
            assert "normalized" not in result, result
    assert [sent(code) for code in doc.runs] == ["Name", "Name"]
