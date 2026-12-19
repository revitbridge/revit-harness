"""Diagnostics from a compiler stand-in at real, one-based C# positions."""
import pytest

from tests.test_element_rows import LEVEL, Rows
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import monitored, reply, APPROVE, brief
from tests.test_write_code import call, compiling


pytestmark = pytest.mark.anyio
REPAIRS = [
    ("CS0122", "StructuralType", "Autodesk.Revit.DB.Structure.StructuralType"),
    ("CS0246", "StructuralType", "Autodesk.Revit.DB.Structure.StructuralType"),
    ("CS0246", "Room", "Autodesk.Revit.DB.Architecture.Room"),
    ("CS0246", "RoomTag", "Autodesk.Revit.DB.Architecture.RoomTag"),
    ("CS0246", "Application", "Autodesk.Revit.ApplicationServices.Application"),
    ("CS1061", "IntegerValue", "Value"),
]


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
    *[("BuiltInParameter", f"ROOM_{part}_FINISH", f"BuiltInParameter.ROOM_{part}_FINISH",
       f"ROOM_FINISH_{part}") for part in ("FLOOR", "WALL", "CEILING", "BASE")],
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


@pytest.mark.parametrize("code,token,body,message,hint", [
    ("CS1061", "FamilyManager", "return family.FamilyManager;",
     "'Family' does not contain a definition for 'FamilyManager'", "Document.FamilyManager"),
    ("CS0246", "Warning", "return typeof(Warning);",
     "The type or namespace name 'Warning' could not be found (are you missing a using directive or an assembly reference?)",
     "document.GetWarnings()"),
    ("CS1061", "NewOpening", "return other.document.NewOpening(w, a, b);",
     "'Document' does not contain a definition for 'NewOpening'", "document.Create.NewOpening"),
])
async def test_family_warning_and_nonwrapper_hints(server, revit, code, token, body, message, hint):
    calls = compiler(revit, lambda src: [diagnostic(src, token, code, message)])
    async with connect(server()) as client:
        result = await call(client, "code", probe=True, task="Inspect", code=body)
        assert calls == [body] and hint in result["errors"][0]["diagnostics"][0]["hint"]


@pytest.mark.parametrize("probe", [False, True])
@pytest.mark.parametrize("code,token,new", REPAIRS)
async def test_repair_reported_token(server, revit, code, token, new, probe):
    prefix = f'// LabelMarker {token}\nvar text = "{token}\\U0001F600"; /* {token} */ '
    expression = "document.ActiveView.Id.IntegerValue" if code == "CS1061" else f"typeof({token})"
    body = prefix + "return " + expression + ";"
    fixed = prefix + "return " + expression.replace(token, new) + ";"
    calls = compiler(revit, lambda src: [] if src.endswith(fixed) else [diagnostic(src, token, code)])
    async with connect(server(), accepting([])) as client:
        result = await call(client, "code", task="Read the level", code=body, probe=probe, uses=["Ft"])
        assert "execution" in result and token in str(result["auto_fixed"]) and new in str(result["auto_fixed"]), result
        assert len(calls) == 2 and calls[0].endswith(body) and calls[1].endswith(fixed)
        if not probe:
            assert result["card"]["spec"]["action"]["code"] == fixed


@pytest.mark.parametrize("text", ['return "Room";', 'return @"Room";', 'return null; // Room',
                                  'return null; /* Room */', 'return typeof(MyRoom);'])
async def test_no_repair_in_literal_comment_or_substring(server, revit, text):
    calls = compiler(revit, lambda src: [diagnostic(src, "Room", "CS0246")])
    async with connect(server()) as client:
        error = await call(client, "code", task="Read", code=text, probe=True)
        assert error["code"] == "compile_failed" and len(calls) == 1 and "auto_fixed" not in error


async def test_recompile_failure_preserves_both_diagnostics(server, revit):
    body = "return typeof(Room);"
    calls = compiler(revit, lambda src: [diagnostic(src, "Room", "CS0246" if src == body else "CS0122")])
    async with connect(server()) as client:
        result = await call(client, "code", task="Check", code=body)
        assert len(calls) == 2 and result["code"] == "compile_failed"
        failure = result["errors"][0]
        assert failure["original_code"] == body
        assert "CS0246" in str(failure["original_diagnostics"]) and "CS0122" in str(failure["diagnostics"])


async def test_repaired_element_is_reviewed_saved_and_reused(monitored, revit, model):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    host = monitored()
    host.grants.add("*")
    model.turns.append(reply(**APPROVE))
    code = "Room room = null;\n" + LEVEL["code"]
    fixed = "Autodesk.Revit.DB.Architecture." + code
    calls = compiler(revit, lambda src: [] if fixed in src else [diagnostic(src, "Room", "CS0246")])
    async with connect(host, accepting([])) as client:
        result = await call(client, "code", **dict(LEVEL, code=code))
        assert result["state"] == "done" and result["auto_fixed"] and len(calls) == 2, result
        assert "Autodesk.Revit.DB.Architecture.Room" in str(brief(model.requests[0]))
        assert fixed in host.h.ports.revit.store.load(LEVEL["name"]).code_template
        again = await call(client, "call", tool=LEVEL["name"], rows=LEVEL["rows"])
        assert again["state"] == "done" and fixed in doc.writes[-1] and len(model.requests) == 1


@pytest.mark.parametrize("code,owner,member,hint", [
    ("CS1503", "string", "Autodesk.Revit.DB.BuiltInParameter",
     'get_Parameter takes a BuiltInParameter. For a name use LookupParameter("name").'),
    ("CS1061", "Parameter", "AsValueId", "Use AsElementId()."),
    ("CS1061", "Definition", "ParameterType", "Removed. Use GetDataType() and compare with SpecTypeId members."),
    *[(code, "Autodesk.Revit.DB.FamilySymbol", target,
       "FloorType and WallType are not FamilySymbol. Use TypeByName<FloorType>(document, name).")
      for code in ("CS0039", "CS0030") for target in ("FloorType", "WallType")],
    ("CS1061", "ElementType", "GetCompoundStructure", "Cast to HostObjAttributes (WallType, FloorType) first."),
    ("CS1061", "DefinitionBindingMapIterator", "Value", "Use iterator.Current after MoveNext(), and iterator.Key for the definition."),
    ("CS1061", "ModelCurve", "Level", "Use LevelId, or SketchPlane for the plane."),
    ("CS1061", "Wall", "Level", "Use LevelId."),
    ("CS0117", "BuiltInParameter", "WALL_BASE_LEVEL_PARAM", "Use WALL_BASE_CONSTRAINT."),
    ("CS1061", "PlanarFace", "Normal", "Use FaceNormal."),
])
async def test_hint_only(server, revit, code, owner, member, hint):
    message = (f"'{owner}' does not contain a definition for '{member}'" if code in ("CS1061", "CS0117")
               else f"Cannot convert from '{owner}' to '{member}'")
    calls = compiler(revit, lambda src: [diagnostic(src, "return", code, message)])
    async with connect(server()) as client:
        failed = await call(client, "code", task="Check", code="return null;", probe=True)
        assert failed["code"] == "compile_failed" and len(calls) == 1
        assert failed["errors"][0]["diagnostics"][0]["hint"] == hint


async def test_unknown_diagnostic_unchanged(server, revit):
    calls = compiler(revit, lambda src: [diagnostic(src, "return", "CS1061", "'MyWall' has no member 'Level'")])
    async with connect(server()) as client:
        failed = await call(client, "code", task="Check", code="return null;")
        assert len(calls) == 1
        assert failed["errors"][0]["diagnostics"] == ["line 1, column 1: CS1061 'MyWall' has no member 'Level'"]


@pytest.mark.parametrize("probe", [True, False])
async def test_opt_out_keeps_original_compiler_reply(server, revit, probe):
    from tests.test_write_code import ARGS

    calls = compiler(revit, lambda src: [diagnostic(src, "Room", "CS0246")])
    async with connect(server(no_chat_approval=True)) as client:
        failed = await call(client, "code", **dict(ARGS, code="Room room = null;\n" + ARGS["code"], probe=probe))
        assert failed["code"] == "compile_failed" and len(calls) == 1
        assert "original_diagnostics" not in failed["errors"][0]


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


async def test_element_verify_repair_does_not_edit_other_scopes(server, revit):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    verify = "return element.Id.IntegerValue > 0;"
    fixed = "return element.Id.Value > 0;"
    calls = compiler(revit, lambda src: [] if fixed in src else [diagnostic(src, "IntegerValue", "CS1061")])
    async with connect(server(), accepting([])) as client:
        result = await call(client, "code", **dict(LEVEL, verify=verify, code="// IntegerValue\n" + LEVEL["code"]))
        assert result["state"] == "done" and len(calls) == 2 and fixed in doc.writes[0]
        assert "// IntegerValue" in doc.writes[0] and "verify" in result["auto_fixed"][0]
