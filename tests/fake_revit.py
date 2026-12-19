"""A minimal stand-in for the Revit add-in's TCP JSON-RPC listener.

Speaks the wire format of the add-in's SocketService: one raw UTF-8 JSON
request per message, one raw JSON response written back, no delimiters.
The server runs on its own event loop in a background thread so the
handler tests can point
``REVIT_BRIDGE_PORT`` at it. This is a cut-down copy of the helper the
package keeps for its own tests; nothing is imported across repositories.
"""
from __future__ import annotations

import asyncio
import json
import re
import threading
from collections import Counter, deque
from uuid import uuid4

from revit_bridge.execution import DOCUMENT_PROBE
from revit_bridge.mention_cache import DOCUMENT_STAMP
from revit_harness.views import LIST_VIEWS_CODE
from revit_harness.snapshots import SELECTION_CODE, VIEW_CODE


class FakeRevit:
    """``handler(request: dict) -> dict`` answers each JSON-RPC request."""

    def __init__(self, handler=None, *, document_changes=False, path_hash=""):
        self._model = handler or self.default_handler
        self.handler = self._watch
        self.document_changes = document_changes
        self.watch_id = uuid4().hex
        self.document_id = "doc-1"
        self.path_hash = path_hash  # Empty until saved. Reopening a file supplies its hash again.
        self.change_seq = self.selection_seq = 0
        self.active_view_id = 1
        self.selected = []
        self.events = deque(maxlen=500)
        self.requests: list[dict] = []
        self.port: int = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: asyncio.AbstractServer | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._writers: set[asyncio.StreamWriter] = set()
        # delay(request) -> seconds before the reply, like Revit busy on its main thread.
        # while_busy(request) -> reply for a request that arrives during a delayed one, or None to answer it.
        self.delay = None
        self.while_busy = None
        self.busy = 0
        self.connections = 0

    # -- lifecycle ---------------------------------------------------------------

    def __enter__(self) -> FakeRevit:
        self._thread = threading.Thread(target=self._run, name="fake-revit", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=5):
            raise RuntimeError("fake Revit did not start")
        return self

    def __exit__(self, *exc) -> None:
        loop = self._loop
        if loop is not None:
            loop.call_soon_threadsafe(loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=5)

    @property
    def request_counts(self):
        return Counter(r["method"] for r in self.requests)

    def outside_edit(self, *, added=(), modified=(), deleted=(), transactions=("Outside edit",), truncated=False):
        self.change_seq += 1
        self.events.append(dict(seq=self.change_seq, added=list(added), modified=list(modified),
                                deleted=list(deleted), transactions=list(transactions), truncated=truncated))

    def change_selection(self, *ids):
        self.selected = list(ids)
        if self.selection_seq is not None:
            self.selection_seq += 1

    def switch_document(self, *, path_hash=""):
        self.document_id = uuid4().hex
        self.path_hash = path_hash
        self.events.clear()
        self.change_seq = 0
        self.change_selection()

    def restart_bridge(self):
        self.watch_id = uuid4().hex
        self.events.clear()
        self.change_seq = 0

    def overflow(self):
        for _ in range(501):
            self.outside_edit(modified=[12])

    def truncate_event(self):
        self.outside_edit(added=range(1, 2001), truncated=True)

    def _watch(self, request):
        method, rid = request["method"], request["id"]
        if not self.document_changes:
            return self._model(request)
        if method == "get_bridge_capabilities":
            reply = self._model(request)
            info = dict(reply.get("result") or {})
            info["features"] = {**info.get("features", {}), "document_changes": True}
            info["methods"] = [*info.get("methods", []), "get_document_state", "get_document_changes"]
            return self.ok(rid, info)
        if method in ("get_document_state", "get_document_changes"):
            oldest = self.events[0]["seq"] if self.events else self.change_seq + 1
            header = dict(watch_id=self.watch_id, document_id=self.document_id, title="Project1",
                          path_hash=self.path_hash,
                          change_seq=self.change_seq, selection_seq=self.selection_seq, active_view_id=self.active_view_id,
                          is_modifiable=False, oldest_seq=oldest)
            if method == "get_document_changes":
                since = request["params"]["since_seq"]
                header.update(complete=oldest <= since + 1, changes=[e for e in self.events if e["seq"] > since])
            return self.ok(rid, header)
        if method in ("check_code_in_revit", "dry_run_code_in_revit"):
            return self._model(request)
        code = request.get("params", {}).get("code", "")
        items = [{"id": n, "category": "Walls", "name": "Wall"} for n in self.selected[:20]]
        if code == DOCUMENT_STAMP:
            return self.code_result(rid, {"document": self.document_id, "version": "v1", "modified": False})
        if code == SELECTION_CODE:
            return self.code_result(rid, {"count": len(self.selected), "items": items})
        if code == VIEW_CODE:
            return self.code_result(rid, {"id": self.active_view_id, "name": f"Level {self.active_view_id}",
                                          "view_type": "FloorPlan", "level": f"L{self.active_view_id}"})
        if "count = ids.Count," in code and "document_id = document.GetHashCode()" in code:
            return self.code_result(rid, {"document_id": self.document_id, "ids": self.selected, "count": len(self.selected)})
        if "CategoryNames" in code:
            return self.code_result(rid, {**SNAPSHOT_RESULT, "SelectionCount": len(self.selected),
                                          "Selection": [{k.title(): v for k, v in row.items()} for row in items],
                                          "ActiveView": {"Name": f"Level {self.active_view_id}", "ViewType": "FloorPlan",
                                                         "Level": f"L{self.active_view_id}"}})
        reply = self._model(request)
        if method == "activate_view_in_revit" and "result" in reply:
            self.active_view_id = reply["result"]["view_id"]
        if ("Floor.Create(" in code or "Wall.Create(" in code) and reply.get("result", {}).get("success"):
            self.outside_edit(added=[4242], transactions=["Create floor" if "Floor.Create(" in code else "Create wall"])
        return reply

    def _answer(self, request):
        code = request.get("params", {}).get("code", "")
        prefix = "// revit-harness: document read\nobject HarnessValue() {\n"
        if request.get("method") != "send_code_to_revit" or not code.startswith(prefix):
            return self.handler(request)

        def evaluate(snippet):
            reply = self.handler({**request, "params": {**request["params"], "code": snippet}})
            inner = reply.get("result", {})
            if not isinstance(inner, dict) or not inner.get("success"):
                return None, reply
            return json.loads(inner["result"]), None

        body, tail = code[len(prefix):].split("\n}\nvar harnessDoc = document.GetHashCode().ToString();\n", 1)
        stamp, failure = evaluate(DOCUMENT_STAMP)
        if failure:
            return failure
        doc = stamp["document"]
        expected = re.search(r'^if \(harnessDoc != (.+)\)$', tail, re.M)
        guard = expected and expected[1]
        if guard == "(string)parameters[parameters.Length - 1]":
            guard = json.dumps(request["params"]["parameters"][-1])
        if guard and json.loads(guard) != doc:
            return self.code_result(request["id"], {"HarnessDocument": doc, "Changed": True})
        for guard in re.findall(r"bool HarnessChoice\d+\(\) \{\n(.+?)\n\}", tail, re.S):
            number = int(re.search(r"new ElementId\((\d+)\)", guard)[1])
            entries, failure = evaluate(f"var ids = new ElementId[] {{ new ElementId({number}) }};")
            if failure:
                return failure
            category = re.search(r"BuiltInCategory\.(OST_\w+)", guard)
            if not any(int(row["id"]) == number and (not category or row.get("category") == category[1]
                       and not row.get("is_type")) for row in entries.get("items", [])):
                return self.code_result(request["id"], {"HarnessDocument": doc, "InvalidChoice": True})
        sample = re.search(r"int HarnessCount\(\) \{\n(.+?)\n\}\nvar before = HarnessCount", tail, re.S)
        result = {"HarnessDocument": doc}
        if sample:
            result["Before"], failure = evaluate(sample[1])
            if failure:
                return failure
        # Element methods and the row class are nested in the wrapper, outside HarnessValue.
        if body == "return new ElementRun().Run(document, parameters);":
            body = code
        result["Value"], failure = evaluate(body)
        if failure:
            return failure
        if sample:
            result["After"], failure = evaluate(sample[1])
            if failure:
                return failure
        return self.code_result(request["id"], result)

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)

        async def start():
            self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
            self.port = self._server.sockets[0].getsockname()[1]
            self._ready.set()

        loop.run_until_complete(start())
        try:
            loop.run_forever()
        finally:
            # Clients (the app's pooled connection) keep their sockets open;
            # wait_closed() would wait for them, so drop them first.
            for writer in list(self._writers):
                writer.close()
            self._server.close()
            loop.run_until_complete(asyncio.wait_for(self._server.wait_closed(), timeout=2))
            loop.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        self.connections += 1
        try:
            buf = b""
            while True:
                chunk = await reader.read(65536)
                if not chunk:
                    break
                buf += chunk
                try:
                    request = json.loads(buf.decode("utf-8"))
                except ValueError:
                    continue                      # incomplete: keep reading
                buf = b""
                self.requests.append(request)
                answer = self.while_busy(request) if self.busy and self.while_busy else None
                seconds = 0 if answer is not None or not self.delay else self.delay(request)
                if seconds:
                    self.busy += 1
                    try:
                        await asyncio.sleep(seconds)
                        answer = self._answer(request)
                    finally:
                        self.busy -= 1
                elif answer is None:
                    answer = self._answer(request)
                writer.write(json.dumps(answer).encode("utf-8"))
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self._writers.discard(writer)
            writer.close()

    # -- response helpers ---------------------------------------------------------

    @staticmethod
    def ok(request_id, result) -> dict:
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    @staticmethod
    def error(request_id, code: int, message: str) -> dict:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}

    @classmethod
    def code_result(cls, request_id, payload, success: bool = True, error: str = "") -> dict:
        """A send_code_to_revit reply: the inner result is a JSON string."""
        return cls.ok(request_id, {
            "success": success,
            "result": json.dumps(payload) if payload is not None else None,
            "errorMessage": error,
        })

    @classmethod
    def default_handler(cls, request: dict) -> dict:
        method, rid = request.get("method"), request.get("id")
        if method == "say_hello":
            return cls.ok(rid, {"message": "Hello from fake Revit"})
        if method == "send_code_to_revit":
            code = request.get("params", {}).get("code", "")
            if code == "return document.Title;":
                return cls.code_result(rid, "Project1")
            return cls.code_result(rid, {"Status": "Created", "ElementId": 4242})
        if method == "get_available_family_types":
            cats = request.get("params", {}).get("categoryList", [])
            return cls.ok(rid, [{"name": f"{c}-TypeA"} for c in cats])
        return cls.error(rid, -32601, f"Method '{method}' not found")


# -- a model with one level and some walls -----------------------------------------

SNAPSHOT_RESULT = {
    "Document": {"Title": "Project1", "RevitVersion": "2026", "IsWorkshared": False},
    "Units": {"LengthUnit": "autodesk.unit.unit:millimeters-1.0.1", "DisplayName": "Millimeters"},
    "ActiveView": {"Name": "Level 1", "ViewType": "FloorPlan", "Level": "L1"},
    "Levels": [{"Id": 1, "Name": "L1", "ElevationMm": 0.0}, {"Id": 2, "Name": "L2", "ElevationMm": 3500.0}],
    "Grids": {"Count": 2, "Names": ["A", "1"]},
    "Selection": [], "SelectionCount": 0, "Links": [], "Phases": ["New Construction"],
    "CategoryNames": {"OST_Walls": "Walls", "OST_StructuralColumns": "Structural Columns",
                      "OST_StructuralFraming": "Structural Framing", "OST_Floors": "Floors",
                      "OST_Doors": "Doors", "OST_Windows": "Windows"},
    "Warnings": [],
}

LEVELS_RESULT = [{"Id": 1, "Name": "L1", "ElevationMm": 0.0}, {"Id": 2, "Name": "L2", "ElevationMm": 3500.0}]


def model_handler(walls_before: int = 1, walls_after: int = 2, result=None, *, views=None, view_rows=None,
                  activate_view_by_id=True, document_id="doc-1"):
    """A fake add-in behind a small model: answers the snapshot block, the level query,
    the count probe of a ``count_delta`` validator (``walls_before`` until code has run,
    ``walls_after`` after) and any other code with ``result``."""
    state = {"ran": False}
    active_view = dict(SNAPSHOT_RESULT["ActiveView"])
    rows = [{"Id": i, "Name": name, "Type": "FloorPlan", "Level": f"L{i}"}
            for i, name in enumerate(views if views is not None else ("Level 1", "Level 2"), 1)]
    if view_rows is not None:
        rows = list(view_rows)
    elif views is None:
        rows.extend([
            {"Id": 3, "Name": "Roof", "Type": "FloorPlan", "Level": "Roof"},
            {"Id": 4, "Name": "ROOF", "Type": "CeilingPlan", "Level": "Roof"},
            {"Id": 5, "Name": "Overview", "Type": "ThreeD", "Level": None},
        ])
    rows.sort(key=lambda v: (v["Type"], v["Name"], v["Id"]))
    active_id = 1

    def handler(request: dict) -> dict:
        nonlocal active_id
        method, rid = request.get("method"), request.get("id")
        if method == "get_bridge_capabilities":
            return FakeRevit.ok(rid, {"methods": ["activate_view_in_revit", "dry_run_code_in_revit"],
                                      "features": {"activate_view_by_id": activate_view_by_id}})
        if method == "dry_run_code_in_revit" and request["params"]["code"] == LIST_VIEWS_CODE:
            # Honor the sent snippet's Take so restoring its old cap also cuts the fake's response.
            limit = int(re.search(r"views\.Take\((\d+)\)", request["params"]["code"])[1])
            payload = {"Views": rows[:limit], "Total": len(rows), "Truncated": len(rows) > limit, "ActiveViewId": active_id}
            if "DocumentId = document.GetHashCode().ToString()" in request["params"]["code"]:
                payload["DocumentId"] = document_id
            return FakeRevit.ok(rid, {"success": True, "rolled_back": True, "result": json.dumps(payload)})
        if method == "dry_run_code_in_revit":
            # The transaction group rolls back even a creation. Neither state nor the watcher advances.
            code = request["params"]["code"]
            added = int("Wall.Create(" in code or "Floor.Create(" in code)
            value = "Project1" if code == "return document.Title;" else result
            if code.startswith("// revit-harness: document read\n"):
                expected = re.search(r'^if \(harnessDoc != (.+)\)$', code, re.M)
                if expected and json.loads(expected[1]) != document_id:
                    value, added = {"HarnessDocument": document_id, "Changed": True}, 0
                else:
                    samples = re.findall(r"int HarnessCount\d+\(\) \{", code)
                    count = walls_after if state["ran"] else walls_before
                    value = {"HarnessDocument": document_id, "Value": value, "Before": [count] * len(samples),
                             "After": [count + added] * len(samples)}
            changes = {"added": {"count": added}, "modified": {"count": 0}, "deleted": {"count": 0}}
            return FakeRevit.ok(rid, {"success": True, "rolled_back": True, "result": json.dumps(value),
                                      "changes": changes, "diagnostics": [], "failures": []})
        if method == "activate_view_in_revit":
            if "view_id" in request["params"]:
                view_id = request["params"]["view_id"]
                matches = [r for r in rows if r["Id"] == view_id]
                if not activate_view_by_id or len(matches) != 1:
                    return FakeRevit.error(rid, -32000, f"View id {view_id} was not found or cannot be opened.")
            else:
                name = request["params"]["name"]
                matches = [r for r in rows if r["Name"].lower() == name.lower()]
                if len(matches) != 1:
                    prefix = f"View '{name}' not found. Available views:" if not matches else "Matching views:"
                    choices = ", ".join(f"{r['Name']} ({r['Type']})" for r in matches or rows)
                    return FakeRevit.error(rid, -32000, f"{prefix} {choices}")
            view, = matches
            active_id = view["Id"]
            active_view.update(Name=view["Name"], ViewType=view["Type"], Level=view["Level"])
            return FakeRevit.ok(rid, {"view_id": active_id, "view_name": view["Name"], "view_type": view["Type"]})
        if method == "send_code_to_revit":
            code = request["params"]["code"]
            if "harnessBaseline" in code:
                return FakeRevit.code_result(rid, [])
            if "harnessPositions" in code:
                return FakeRevit.code_result(rid, {"positions": [], "offsets": []})
            if code == DOCUMENT_STAMP:
                return FakeRevit.code_result(rid, {"document": document_id, "version": "v1", "modified": False})
            if "CategoryNames" in code:                                    # the snapshot block
                return FakeRevit.code_result(rid, {**SNAPSHOT_RESULT, "ActiveView": active_view})
            if code == DOCUMENT_PROBE:
                return FakeRevit.code_result(rid, {"Title": "Project1", "RevitVersion": "2026"})
            if code == "return document.Title;":
                return FakeRevit.code_result(rid, "Project1")
            if "GetElementCount" in code and "Enum.Parse(typeof(BuiltInCategory)" in code:
                return FakeRevit.code_result(rid, walls_after if state["ran"] else walls_before)
            if "OfClass(typeof(Level))" in code and "return levels;" in code:
                return FakeRevit.code_result(rid, LEVELS_RESULT)
            state["ran"] = True
            return FakeRevit.code_result(rid, result if result is not None else {"Status": "Created", "ElementId": 4242})
        if method == "get_available_family_types":
            # The add-in labels each type with its category's display name; the
            # snapshot groups by that label (see CategoryNames above).
            cats = request.get("params", {}).get("categoryList", [])
            return FakeRevit.ok(rid, [
                {"FamilyName": "Basic", "TypeName": f"{c}-TypeA", "Category": SNAPSHOT_RESULT["CategoryNames"].get(c, "")}
                for c in cats
            ])
        return FakeRevit.default_handler(request)
    return handler


WALL = {"level_name": "L1", "start_x": 0, "start_y": 0, "end_x": 5000, "end_y": 0, "height": 3000}


def spec_for(tool, **params):
    return {
        "task": f"run {tool}",
        "action": {"kind": "run_tool", "tool": tool},
        "parameters": [
            {"name": k, "value": v, "unit": "mm" if isinstance(v, (int, float)) else None,
             "source": "answer", "evidence": f"q_{k}"}
            for k, v in params.items()
        ],
    }


COMPILE_ERROR = {"id": "CS0103", "severity": "error", "line": 1, "column": 8,
                 "message": "The name 'undefined_name' does not exist in the current context",
                 "symbol": "undefined_name", "in_wrapper": False}


def with_check_code(handler):
    """Wrap a handler as an add-in that also compiles code without running it
    (``check_code_in_revit``): code that mentions ``undefined_name`` does not compile."""
    def checking(request: dict) -> dict:
        method, rid = request.get("method"), request.get("id")
        if method == "get_bridge_capabilities":
            reply = handler(request)
            info = reply.get("result")
            if isinstance(info, dict):
                info["methods"] = [*info.get("methods", []), "check_code_in_revit"]
                info["features"] = {**info.get("features", {}), "check_code": True}
            return reply
        if method == "check_code_in_revit":
            failed = "undefined_name" in request["params"]["code"]
            return FakeRevit.ok(rid, {"compiled": not failed, "diagnostics": [COMPILE_ERROR] if failed else [],
                                      "fingerprint": "fake"})
        return handler(request)
    return checking
