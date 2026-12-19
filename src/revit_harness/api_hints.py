"""Known compiler diagnostics. Edits are restricted to caller tokens at Roslyn locations."""
from dataclasses import dataclass, field
import re

from revit_bridge.capabilities.template import CODE
from revit_harness import code_literals


@dataclass(frozen=True)
class Replace:
    token: str
    replacement: str
    hint: str = ""


STRUCTURAL = Replace("StructuralType", "Autodesk.Revit.DB.Structure.StructuralType")
CAST = "FloorType and WallType are not FamilySymbol. Use TypeByName<FloorType>(document, name)."
RULES = [
    ("CS0122", r"\bStructuralType\b", STRUCTURAL),
    ("CS0246", r"\bStructuralType\b", STRUCTURAL),
    ("CS0246", r"\bRoom\b", Replace("Room", "Autodesk.Revit.DB.Architecture.Room")),
    ("CS0246", r"\bRoomTag\b", Replace("RoomTag", "Autodesk.Revit.DB.Architecture.RoomTag")),
    ("CS0246", r"\bApplication\b", Replace("Application", "Autodesk.Revit.ApplicationServices.Application")),
    ("CS1061", r"\bElementId\b.*?\bIntegerValue\b", Replace("IntegerValue", "Value")),
    *[("CS0117", rf"\bBuiltInParameter\b.*?\bROOM_{part}_FINISH\b",
       Replace(f"ROOM_{part}_FINISH", f"ROOM_FINISH_{part}"))
      for part in ("FLOOR", "WALL", "CEILING", "BASE")],
    ("CS1061", r"\bFamily\b.*?\bFamilyManager\b",
     "Use Document.FamilyManager in a family document. In a project use FamilySymbol parameters or duplicate a type."),
    ("CS1061", r"\bDocument\b.*?\bNewOpening\b",
     Replace("NewOpening", "Create.NewOpening", "Use document.Create.NewOpening(...).")),
    ("CS0246", r"\bWarning\b", "Document warnings are FailureMessage objects from document.GetWarnings()."),
    ("CS1061", r"\bFailureMessage\b.*?\bDescriptionText\b", Replace("DescriptionText", "GetDescriptionText()")),
    ("CS1503", r"\bstring\b.*?\bBuiltInParameter\b",
     'get_Parameter takes a BuiltInParameter. For a name use LookupParameter("name").'),
    ("CS1061", r"\bParameter\b.*?\bAsValueId\b", "Use AsElementId()."),
    ("CS1061", r"\bDefinition\b.*?\bParameterType\b", "Removed. Use GetDataType() and compare with SpecTypeId members."),
    ("CS0039", r"\bFamilySymbol\b.*?\b(?:FloorType|WallType)\b", CAST),
    ("CS0030", r"\bFamilySymbol\b.*?\b(?:FloorType|WallType)\b", CAST),
    ("CS1061", r"\bElementType\b.*?\bGetCompoundStructure\b", "Cast to HostObjAttributes (WallType, FloorType) first."),
    ("CS1061", r"\bDefinitionBindingMapIterator\b.*?\bValue\b",
     "Use iterator.Current after MoveNext(), and iterator.Key for the definition."),
    ("CS1061", r"\bModelCurve\b.*?\bLevel\b", "Use LevelId, or SketchPlane for the plane."),
    ("CS1061", r"\bWall\b.*?\bLevel\b", "Use LevelId."),
    ("CS0117", r"\bBuiltInParameter\b.*?\bWALL_BASE_LEVEL_PARAM\b", "Use WALL_BASE_CONSTRAINT."),
    ("CS1061", r"\bPlanarFace\b.*?\bNormal\b", "Use FaceNormal."),
]


def action(row):
    for code, pattern, result in RULES:
        if row.get("id") == code and re.search(pattern, str(row.get("message", ""))):
            return result


def position(source, starts, row):
    line, column = row.get("line"), row.get("column")
    if (row.get("in_helper") or row.get("in_wrapper") or row.get("file")
            or type(line) is not int or type(column) is not int or not 1 <= line <= len(starts) or column < 1):
        return None
    # Roslyn columns count UTF-16 code units, including a second unit for astral characters.
    start = starts[line - 1]
    end = starts[line] if line < len(starts) else len(source)
    for index in range(start, end):
        if column == 1:
            return index
        column -= 2 if ord(source[index]) > 65535 else 1


def sites(body, word):
    """Rendering defaults and wrapping lines preserve the order of named code tokens."""
    previous = [None] * 3
    for token in code_literals.tokens(body):
        if token.context != CODE:
            continue
        text = body[token.start:token.end]
        if text == word:
            member = previous[-1] in (".", "?.")
            if word == "NewOpening":
                if previous[0] not in (".", "?.", "::") and previous[1:] == ["document", "."]:
                    yield token.start
            elif word.startswith("ROOM_") or member == (word in ("IntegerValue", "DescriptionText")):
                yield token.start
        previous = [*previous[1:], text]


@dataclass
class Repair:
    original: dict
    changes: list = field(default_factory=list)
    corrected: dict = field(default_factory=dict)
    diagnostics: list = field(default_factory=list)

    def locate(self, source, rows, regions=None):
        """Map a rendered token back to its template. Never edit a helper, stub or installed overload."""
        if self.changes or not any(isinstance(action(row), Replace) for row in rows):
            return
        regions = regions or {"code": (0, source)}
        starts = [0, *(m.end() for m in re.finditer(r"\r\n|[\r\n\x85\u2028\u2029]", source))]
        edits = {}
        for row in rows:
            fix = action(row)
            if not isinstance(fix, Replace) or (offset := position(source, starts, row)) is None:
                continue
            for key, (start, body) in regions.items():
                if not start <= offset < start + len(body):
                    continue
                try:
                    rendered = list(sites(body, fix.token))
                    original = list(sites(self.original[key], fix.token))
                except (ValueError, RecursionError):
                    continue
                if offset - start in rendered and len(original) == len(rendered):
                    index = original[rendered.index(offset - start)]
                    edits[key, index] = fix
        for (key, start), fix in sorted(edits.items(), reverse=True):
            text = self.corrected.get(key, self.original[key])
            self.corrected[key] = text[:start] + fix.replacement + text[start + len(fix.token):]
            self.changes.append(f"{key}: {fix.token} -> {fix.replacement}")

    def retry(self, request, failure):
        if not self.changes or not failure:
            return False
        if self.diagnostics:
            failure.result.update(original_code=self.original["code"], original_diagnostics=self.diagnostics)
            if "verify" in self.corrected:
                failure.result["original_verify"] = self.original["verify"]
            return False
        self.diagnostics = failure.result["diagnostics"]
        request.update(self.corrected)
        return True
