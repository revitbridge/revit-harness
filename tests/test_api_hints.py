"""Diagnostics from a compiler stand-in at real, one-based C# positions."""
import pytest

from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_write_code import call, compiling


pytestmark = pytest.mark.anyio


def compiler(revit, report):
    original = revit.handler
    calls = []

    def handle(request):
        if request["method"] == "check_code_in_revit":
            body = request["params"]["code"]
            calls.append(body)
            errors = report(body)
            return revit.ok(request["id"], {"compiled": not errors, "diagnostics": errors, "fingerprint": "fake"})
        return original(request)

    revit.handler = handle
    return calls


def diagnostic(body, name, code, message=None):
    before = body[:body.rindex(name)]
    column = len(before.split("\n")[-1].encode("utf-16-le")) // 2 + 1
    if not message:
        message = {"CS1061": "'ElementId' does not contain a definition for 'IntegerValue'",
                   "CS0122": f"'{name}' is inaccessible due to its protection level",
                   "CS0246": f"The type or namespace name '{name}' could not be found"}[code]
    return dict(id=code, severity="error", message=message, line=before.count("\n") + 1, column=column)


@pytest.mark.parametrize("owner,token,expression,replacement", [
    ('BuiltInParameter', 'ROOM_FLOOR_FINISH', 'BuiltInParameter.ROOM_FLOOR_FINISH', 'ROOM_FINISH_FLOOR'),
    ("Document", "NewOpening", "document.NewOpening(w, a, b)", "Create.NewOpening"),
    ("FailureMessage", "DescriptionText", "warning.DescriptionText", "GetDescriptionText()"),
])
async def test_room_opening_warning_repairs(server, revit, owner, token, expression, replacement):
    code = "CS0117" if owner == "BuiltInParameter" else "CS1061"
    body = f'// {token}\nvar literal = "{token}"; return {expression};'
    fixed = body.replace(expression, expression.replace(token, replacement))
    message = f"'{owner}' does not contain a definition for '{token}'"
    calls = compiler(revit, lambda src: [] if src == fixed else [diagnostic(src, token, code, message)])
    async with connect(server()) as client:
        result = await call(client, "code", probe=True, task="Inspect", code=body)
        assert calls == [body, fixed] and replacement in str(result["auto_fixed"])


async def test_multiple_repairs_after_rendering_defaults(server, revit):
    body = 'var label = "{label}"; /* \U0001f600 */ var t = typeof(Room); return document.ActiveView.Id.IntegerValue;'
    expression = "Autodesk.Revit.DB.Architecture.Room"
    fixed = body.replace("Room", expression).replace("IntegerValue", "Value")

    def report(source):
        if expression in source and "IntegerValue" not in source:
            return []
        return [diagnostic(source, "Room", "CS0246"), diagnostic(source, "IntegerValue", "CS1061")]

    calls = compiler(revit, report)
    async with connect(server()) as client:
        result = await call(client, "code", task="Check the identifier", code=body,
                            parameters=[dict(name="label", type="string", default="test")])
        assert len(result["auto_fixed"]) == len(calls) == 2
        assert calls[-1] == fixed.replace("{label}", "test")
