"""Generate a typed Revit callback. Only the host supplies the wrapper and row literals."""
from dataclasses import dataclass, field
import json
import re

from revit_bridge.capabilities.template import CODE, STRING, Lexer, PLACEHOLDER_RE
from revit_harness import ablation
from revit_harness import code_literals, helpers


HOSTED = {"create_door", "create_window", "create_door_on_wall", "create_window_on_wall"}
MULTIPLE = {"create_walls_by_points", "create_pipes_by_points", "create_grids_array"}
HEADER = "// revit-harness element "
# Fields a row may omit because the generated code derives them. Single calls keep the pack's rule.
ROW_OPTIONAL = {"create_beam": {"elevation": "level.ProjectElevation * 304.8"}}
BOUNDARY = "\n}\nsealed class "
ENTRY = "return new ElementRun().Run(document, parameters);"


def pascal(name):
    return "".join(part[:1].upper() + part[1:] for part in name.split("_"))


def camel(name):
    word = pascal(name)
    return word[:1].lower() + word[1:]


def kind(param):
    t = param["type"]
    if param["name"] in ("wall_id", "reference_id") and t in ("int", "integer"):
        return "long"
    t = {"integer": "int", "number": "double", "float": "double", "boolean": "bool"}.get(t, t)
    if t not in ("int", "double", "bool", "string"):
        raise ValueError(f"Unsupported parameter type {t}.")
    return t + ("?" if t != "string" and param.get("default") == "" else "")


def literal(param, value):
    t = kind(param)
    if value is None or t.endswith("?") and value == "":
        return "null"
    if t == "string":
        # JSON also escapes quotes, backslashes and controls. Escape C# line terminators too.
        text = json.dumps(value, ensure_ascii=False)
        for c in ("\x85", "\u2028", "\u2029"):
            text = text.replace(c, f"\\u{ord(c):04x}")
        return text
    return json.dumps(value, allow_nan=False) + ("L" if t == "long" else "")


@dataclass
class Method:
    name: str
    parameters: list
    body: str
    verify: str = ""
    builtin: bool = False
    category: str = ""
    pins: dict = field(default_factory=dict)
    returns: str = "object"
    # A harness row tool reports a row whose target already exists as existing, not failed.
    existing: bool = False

    @property
    def title(self):
        return pascal(self.name)

    @property
    def hosted(self):
        return self.builtin and self.name in HOSTED

    @property
    def fields(self):
        if self.hosted and self.name.endswith("_on_wall"):
            return self.parameters + [dict(name=k, type="double", default=0) for k in ("x", "y")]
        return self.parameters

    def declaration(self):
        parts = []
        for index, p in enumerate(self.parameters):
            part = f"{kind(p)} {camel(p['name'])}"
            if all("default" in item for item in self.parameters[index:]):
                part += " = " + literal(p, p["default"])
            parts.append(part)
        params = ", ".join(parts)
        return f"{self.returns} {self.title}({params})\n{{\n{self.body}\n}}"


def _rename(body, names):
    # Avoid shadowing a method argument by a local in the original template.
    parts, end, previous = [], 0, ""
    for token in code_literals.tokens(body):
        if token.context != CODE:
            continue
        word = body[token.start:token.end]
        if word in names and previous not in (".", "?."):
            parts.extend((body[end:token.start], "local" + pascal(word)))
            end = token.end
        previous = word
    return "".join(parts) + body[end:]


def substitute(body, parameters):
    """Preserve original C# escapes. Never rescan a substituted identifier or value."""
    names = {p["name"]: camel(p["name"]) for p in parameters}
    parts, end = [], 0
    for token in Lexer(body).tokens():
        text = body[token.start:token.end]
        slots = [m for m in PLACEHOLDER_RE.finditer(text) if m[1] in names]
        if not slots:
            continue
        if token.context == STRING:
            if len(slots) == 1 and text[1:-1] == slots[0][0]:
                text = names[slots[0][1]]
            else:
                chunks, start = ["$"], 0
                for m in slots:
                    chunks += [text[start:m.start()].replace("{", "{{").replace("}", "}}"),
                               "{" + names[m[1]] + "}"]
                    start = m.end()
                text = "".join(chunks) + text[start:].replace("{", "{{").replace("}", "}}")
        elif token.context == CODE:
            for m in reversed(slots):
                if (re.search(r"[\w.]\s*$", text[:m.start()]) and not re.search(r"\breturn\s+$", text[:m.start()])
                        or re.match(r"\w", text[m.end():])):
                    return None
                text = text[:m.start()] + names[m[1]] + text[m.end():]
        else:
            return None
        parts += [body[end:token.start], text]
        end = token.end
    return "".join(parts) + body[end:]


def row_parameters(pack):
    """A built-in's fields as rows take them."""
    optional = ROW_OPTIONAL.get(pack.name, {})
    return [dict(p, default="", required=False) if p["name"] in optional else p for p in pack.parameters]


# Task book 31 M2: the start pack line and the row check both read these, so they cannot differ.
def placements(name):
    """The field sets that can place a hosted built-in's row, or ()."""
    if name not in HOSTED:
        return ()
    if name.endswith("_on_wall"):
        return (("wall_id", "offset_along_wall"), ("wall_id", "x", "y"), ("x", "y", "level_name"))
    return (("wall_id", "x", "y"), ("x", "y", "level_name"))


def placement_text(name):
    return " | ".join(" ".join(choice) for choice in placements(name))


def accepted_fields(pack):
    """Every field a built-in's row takes. A field that some placements leave out is optional."""
    params = row_parameters(pack)
    choices = [set(choice) for choice in placements(pack.name)]
    if choices:
        optional = set.union(*choices) - set.intersection(*choices)
        params = [dict(p, required=False) if p["name"] in optional else p for p in params]
        names = {p["name"] for p in params}
        params += [dict(name=k, type="double", unit="mm", required=False) for k in ("x", "y") if k not in names]
    return params


def placement(name, row):
    """The placement a hosted row uses: the one whose fields other than level_name are exactly the
    placement fields the row gives. A level_name in the placement must not be empty."""
    choices = placements(name)
    named = set().union(*choices) - {"level_name"}
    given = {k for k in named if k in row}
    for choice in choices:
        if set(choice) - {"level_name"} == given and ("level_name" not in choice or row.get("level_name")):
            return choice
    raise ValueError(f"Place each row with one of: {placement_text(name)}.")


def _typed_builtin(body, params, name=""):
    # Bridge 0.15.1 templates accept text even for typed dimensions. Fold conversions
    # at generation time and retain the pack's own constraints and failure messages.
    body = _rename(body, {camel(p["name"]) for p in params})
    body = re.sub(r'bool\.Parse\("(\{\w+\})"\)', r'\1', body)
    body = re.sub(r'(?:feet|mm|toFeet)\((?:"[^"]+", )?"(\{\w+\})"\)', r'(\1 / 304.8)', body)
    body = re.sub(r'(?:number|Number)\("(\{\w+\})"\)|double\.Parse\("(\{\w+\})", invariant\)', r'\1\2', body)
    body = body.replace('string elevationText = "{elevation}";', "").replace(" + elevationText + ", " + elevation + ")
    body = re.sub(r'double elevationMm;.*?double localElevation =', 'double elevationMm = {elevation};\ndouble localElevation =',
                  body, flags=re.S)
    if "feet(heightText)" in body:
        body = body.replace('heightText = "{height}", ', '').replace('feet(heightText)', '({height} / 304.8)')
    if 'string baseText = "{base_offset}"' in body:
        body = body.replace('string baseText = "{base_offset}", topText = "{top_offset}";',
                            'double? baseText = {base_offset} ?? 0, topText = {top_offset} ?? 0;')
        body = body.replace('topText = "0"', 'topText = 0')
        body = re.sub(r'((?:base|top)Text [!=]=) ""', r'\1 null', body)
        body = re.sub(r'feet\(((?:base|top)Text)\)', r'(\1.Value / 304.8)', body)
    body = body.replace('feet("3000")', '(3000 / 304.8)')
    body = re.sub(r"(?:int|long) wallNumber;\s*if \(!(?:int|long)\.TryParse\(wallText,[^\n]+?out wallNumber\) \|\|",
                  "long wallNumber = {wall_id};\nif (", body)
    for key in ("wall_id", "reference_id", "diameter_mm", "width_mm", "height_mm", "height"):
        body = body.replace('"{' + key + '}"', 'Convert.ToString({' + key + '}, System.Globalization.CultureInfo.InvariantCulture)')
    for label in ("feet", "mm", "toFeet", "number"):
        pattern = rf"Func<string, (?:string, )?double> {label} = .*?(?:\n\}};|=> [^\n;]+;)"
        rest = re.sub(pattern, "", body, flags=re.S)
        if not re.search(rf"\b{label}\(", rest):
            body = rest
    # The shipped collectors use exact matches (including family-qualified names).
    for key, fallback in ROW_OPTIONAL.get(name, {}).items():
        # An omitted beam elevation places the beam at its level, as the level's own elevation.
        body = body.replace("({%s} / 304.8)" % key, "(({%s} ?? %s) / 304.8)" % (key, fallback))
    body = re.sub(r"new FilteredElementCollector\(document\)\s*\.OfClass\(typeof\((\w+)\)\)"
                  r"(?:\s*\.OfCategory\(BuiltInCategory\.(\w+)\))?\s*\.Cast<\1>\(\)",
                  lambda m: (f"TypesIn<{m[1]}>(BuiltInCategory.{m[2]})" if m[2] else
                             f"ElementsOf<{m[1]}>()"), body)
    return substitute(body, params)


def array_method(pack):
    """The three pinned array tools return several ids per invocation."""
    body = _rename(pack.code_template, {camel(p["name"]) for p in pack.parameters})
    # Keep the built-ins' own text parsers and limits on array dimensions.
    for p in pack.parameters:
        if kind(p) != "string":
            slot = "{" + p["name"] + "}"
            body = body.replace('"' + slot + '"', "Convert.ToString(" + slot + ", System.Globalization.CultureInfo.InvariantCulture)")
    body, _, _ = body.rpartition("return new { Status =")
    ids = "pipes.Where(p => p != null).Cast<Element>()" if pack.name == "create_pipes_by_points" else (
        "ids.Select(i => document.GetElement(new ElementId(i)))")
    method = substitute(body, pack.parameters)
    if not method:
        raise ValueError("Cannot locate the array tool's result.")
    return Method(pack.name, pack.parameters, method + "return " + ids + ".ToList();", builtin=True,
                  returns="List<Element>", category=(pack.validator or {}).get("category", ""))


def from_pack(pack, builtin):
    body = pack.code_template
    params = row_parameters(pack) if builtin else pack.parameters
    if not body:
        return None
    if not builtin and body.startswith(HEADER):
        header, _, body = body.partition("\n")
        meta = json.loads(header[len(HEADER):])
        return Method(meta["name"], params, body.split("// Element body\n", 1)[1],
                      meta["verify"], False, meta["category"], getattr(pack, "uses", {}))
    if builtin and pack.name in MULTIPLE:
        return None
    returns = "object"
    if builtin:
        receipt = re.search(r"\breturn new\s*\{[^{}]*\}\s*;", body)
        target = receipt and re.search(r"\bElementId\s*=\s*(?:idOf\(|long\.Parse\()?(\w+)\.Id\b", receipt.group())
        if not target:
            return None
        body = body[:receipt.start()] + f"return {target[1]};" + body[receipt.end():]
        returns = "Element"
    body = _typed_builtin(body, params, pack.name) if builtin else substitute(body, params)
    if body is None:
        return None
    category = (pack.validator or {}).get("category", "") if builtin else ""
    return Method(pack.name, params, body, verifier(pack.name) if builtin else "", builtin,
                  category, getattr(pack, "uses", {}), returns)


TYPE = """var type = document.GetElement(element.GetTypeId()) as ElementType;
if (row.TypeName != "" && (type == null || (type.Name != row.TypeName &&
    type.FamilyName + ": " + type.Name != row.TypeName))) return false;
"""
LEVEL = """bool AtLevel(ElementId id, string name) => (document.GetElement(id) as Level)?.Name == name;
bool Offset(BuiltInParameter key, double mm) {
    var p = element.get_Parameter(key);
    return p != null && p.HasValue && Math.Abs(p.AsDouble() * 304.8 - mm) <= 1;
}
"""
POINT = """var point = (element.Location as LocationPoint)?.Point;
if (point == null || point.DistanceTo(new XYZ(row.X / 304.8, row.Y / 304.8, point.Z)) > 1.0 / 304.8) return false;
"""
ENDS = """if (curve == null || !curve.IsBound) return false;
bool Near(XYZ p, double x, double y, double? z) =>
    p.DistanceTo(new XYZ(x / 304.8, y / 304.8, z.HasValue ? z.Value / 304.8 : p.Z)) <= 1.0 / 304.8;
if (!Near(curve.GetEndPoint(0), row.StartX, row.StartY, startZ) ||
    !Near(curve.GetEndPoint(1), row.EndX, row.EndY, endZ)) return false;
"""


def verifier(name):
    if name in HOSTED:
        return """var instance = element as FamilyInstance;
var p = (element.Location as LocationPoint)?.Point;
if (instance == null || p == null || !(instance.Host?.Location is LocationCurve location)) return false;
var curve = location.Curve;
return curve.Distance(new XYZ(p.X, p.Y, curve.GetEndPoint(0).Z)) <= 1.0 / 304.8;"""
    if name == "create_level":
        return "return element is Level level && level.Name == row.Name && Math.Abs(level.ProjectElevation * 304.8 - row.Elevation) <= 1;"
    if name == "create_room":
        return POINT + LEVEL + "return AtLevel(element.LevelId, row.LevelName);"
    if name in ("create_column", "create_structural_column"):
        return TYPE + POINT + LEVEL + """return AtLevel(element.get_Parameter(BuiltInParameter.FAMILY_BASE_LEVEL_PARAM)?.AsElementId(), row.LevelName)
    && (row.TopLevelName == "" || AtLevel(element.get_Parameter(BuiltInParameter.FAMILY_TOP_LEVEL_PARAM)?.AsElementId(), row.TopLevelName))
    && Offset(BuiltInParameter.FAMILY_BASE_LEVEL_OFFSET_PARAM, BASE)
    && Offset(BuiltInParameter.FAMILY_TOP_LEVEL_OFFSET_PARAM, TOP);""".replace(
            ", BASE", ", row.BaseOffset ?? 0" if name == "create_structural_column" else ", 0").replace(
            ", TOP", ", row.TopOffset ?? 0" if name == "create_structural_column" else ", 0")
    curve = "var curve = (element.Location as LocationCurve)?.Curve;\n"
    flat = "double? startZ = null, endZ = null;\n"
    if name == "create_wall":
        return TYPE + curve + flat + ENDS + LEVEL + """return AtLevel(element.LevelId, row.LevelName)
    && Offset(BuiltInParameter.WALL_BASE_OFFSET, row.BaseOffset)
    && (row.TopLevelName == "" || (AtLevel(element.get_Parameter(BuiltInParameter.WALL_HEIGHT_TYPE)?.AsElementId(), row.TopLevelName)
    && Offset(BuiltInParameter.WALL_TOP_OFFSET, row.TopOffset)));"""
    if name == "create_grid":
        # Grid.Curve is derived and stays null until the document regenerates, and the
        # template does not regenerate. Check the ends only when Revit reports a curve.
        return ("if (!(element is Grid grid) || element.Name != row.Name) return false;\n"
                "var curve = grid.Curve;\nif (curve == null) return true;\n" + flat + ENDS + "return true;")
    if name == "create_beam":
        return (TYPE + curve + "double? startZ = row.Elevation + row.StartOffset, endZ = row.Elevation + row.EndOffset;\n"
                + ENDS + LEVEL + "return AtLevel(element.get_Parameter(BuiltInParameter.INSTANCE_REFERENCE_LEVEL_PARAM)?.AsElementId(), row.LevelName);")
    if name in ("create_floor", "create_floor_by_points"):
        return TYPE + LEVEL + """return AtLevel(element.LevelId, row.LevelName) &&
    Offset(BuiltInParameter.FLOOR_HEIGHTABOVELEVEL_PARAM, row.Offset);"""
    if name.startswith(("create_ceiling", "create_roof")):
        return TYPE + LEVEL + "return AtLevel(element.LevelId, row.LevelName);"
    return ""


# Task book 30 L5: fixed checks by kind after a user function's verifier. They read stored instance
# parameters only, never a bounding box, and never regenerate. Beam end elevations are derived from the
# curve and stay stale until regeneration, so beams are left out.
KINDS = {"OST_StructuralColumns": "column", "OST_Columns": "column", "OST_Walls": "wall",
         "OST_Doors": "opening", "OST_Windows": "opening"}
TOP_OF = {"column": ("FAMILY_TOP_LEVEL_PARAM", "FAMILY_TOP_LEVEL_OFFSET_PARAM", "FAMILY_BASE_LEVEL_OFFSET_PARAM"),
          "wall": ("WALL_HEIGHT_TYPE", "WALL_TOP_OFFSET", "WALL_BASE_OFFSET")}
TOP_LEVEL = {"top", "toplevel", "nextlevel", "tolevel", "endlevel", "level2"}  # typed_sources.TOP
TOP_OFFSET, BASE_OFFSET, SILL = {"topoffset"}, {"baseoffset", "bottomoffset"}, {"sillheight", "sill"}
TO_MM = {None: 1.0, "mm": 1.0, "m": 1000.0, "feet": 304.8}
NUMBERS = ("double", "number", "float", "int", "integer")
VERIFY_CALL = "!Verify(row, element)"
CREATED_CALL = re.compile(r"!IsCreated\(element\)|!group\.All\(IsCreated\)")  # CREATE_ONE and CREATE_GROUP
SILL_KEY = "INSTANCE_SILL_HEIGHT_PARAM"
KIND_CHECK = """int kindCompared;  // values compared on the current row
void KindCheck(Element element, Dictionary<string, object> set, BuiltInParameter key, double expectedMm) {
    if (set != null && set.ContainsKey(key.ToString())) return;  // the row's set gives it and reads it back
    var p = element.get_Parameter(key);
    if (p == null || !p.HasValue || p.StorageType != StorageType.Double) return;
    kindCompared++;
    double actual = p.AsDouble() * 304.8;
    if (Math.Abs(actual - expectedMm) > 0.01)
        throw new InvalidOperationException(key + " is " + Math.Round(actual, 2).ToString(System.Globalization.CultureInfo.InvariantCulture)
            + " mm, expected " + Math.Round(expectedMm, 2).ToString(System.Globalization.CultureInfo.InvariantCulture) + " mm.");
}
bool HasTop(Element element, BuiltInParameter key) {
    var p = element.get_Parameter(key);
    var id = p != null && p.HasValue && p.StorageType == StorageType.ElementId ? p.AsElementId() : null;
    return id != null && id.Value > 0;
}"""


def normal(name):
    """The typed matcher's field normalisation: no underscores, lower case, no trailing mm."""
    return name.replace("_", "").lower().removesuffix("mm")


def _field(method, names):
    return next((p for p in method.parameters if normal(p["name"]) in names and p["type"] in NUMBERS), None)


def _expected(param):
    if param is None:
        return "0"
    value = "row." + pascal(param["name"])
    if kind(param).endswith("?"):
        value = f"({value} ?? 0)"
    factor = TO_MM.get(param.get("unit"), 1.0)
    return value if factor == 1.0 else f"{value} * {factor!r}"


def fixed_checks(program):
    """The checks that the program of a table holds for each element: ``created`` (IsCreated), ``verify`` (a
    built-in's verifier or the caller's verify body), ``offsets`` and ``sill`` (the check of its kind, KINDS).
    element_rows.fixed_checks leaves out those that skipped a row."""
    kind = program if KIND_CHECK in program else ""
    offsets = [_kind_call(key) for _, *keys in TOP_OF.values() for key in keys]
    ran = {"created": CREATED_CALL.search(program), "verify": VERIFY_CALL in program,
           "offsets": any(call in kind for call in offsets), "sill": _kind_call(SILL_KEY) in kind}
    return [name for name, found in ran.items() if found]


def _kind_call(key):
    return f"KindCheck(element, row.Set, BuiltInParameter.{key}, "


def kind_checks(method):
    """C# that fails a row whose created element disagrees with the row's offsets or sill, or ""."""
    if method.builtin:
        return ""
    from revit_harness.builtin_rows import created_category
    kind = KINDS.get(method.category or created_category(method.body, method.name) or "")
    if kind == "opening":
        sill = _field(method, SILL)
        return f"{_kind_call(SILL_KEY)}{_expected(sill)});" if sill else ""
    if kind not in TOP_OF:
        return ""
    if not any(normal(p["name"]).removesuffix("name") in TOP_LEVEL for p in method.parameters):
        return ""  # offsets are checked only with a top level in the row
    top, base = _field(method, TOP_OFFSET), _field(method, BASE_OFFSET)
    has, top_key, base_key = TOP_OF[kind]
    return (f"if (HasTop(element, BuiltInParameter.{has})) {{\n"
            f"                {_kind_call(top_key)}{_expected(top)});\n"
            f"                {_kind_call(base_key)}{_expected(base)});\n"
            "            }")


# Each invocation makes one instance. Nothing here escapes the callback.
CACHE = """readonly Dictionary<object, object> lookups = new Dictionary<object, object>();
T Memo<T>(object key, Func<T> read) {
    if (!lookups.TryGetValue(key, out var value)) lookups.Add(key, value = read());
    return (T)value;
}"""
HELPER_KEYS = {"TypeByName": "d, typeof(T), name", "LevelByName": "d, name",
               "MaterialByName": "d, name", "TypeOfCategory": "d, typeof(T), c"}


def memoized(item):
    if item.name not in HELPER_KEYS:
        return item.body
    key = HELPER_KEYS[item.name]
    read = item.body.replace(item.name, "Read" + item.name, 1)
    args = "d, c" if item.name == "TypeOfCategory" else "d, name"
    method = item.name + ("<T>" if "typeof(T)" in key else "")
    return read + f'\n{item.signature} => Memo(("{item.name}", {key}), () => Read{method}({args}));'


HOST = """if (row.WallId == 0) {
    var level = LevelByName(document, row.LevelName);
    var point = new XYZ(row.X / 304.8, row.Y / 304.8, 0);
    var host = HostWallAt(walls, level?.Id.Value ?? -1, point, row.LevelName);
    row.WallId = host.Id.Value;
    // distance
}"""
DISTANCE = """var curve = ((LocationCurve)host.Location).Curve;
    var hit = curve.Project(new XYZ(point.X, point.Y, curve.GetEndPoint(0).Z));
    row.OffsetAlongWall = curve.ComputeNormalizedParameter(hit.Parameter) * curve.Length * 304.8;"""
# Task book 31 M2: a named wall and a point. The same projection, without the search; the point must lie
# within half the wall's width plus 1 mm of its location curve, as HostWallAt requires.
ON_WALL = """ else if (double.IsNaN(row.OffsetAlongWall)) {
    var wall = document.GetElement(new ElementId(row.WallId)) as Wall;
    var line = (wall?.Location as LocationCurve)?.Curve;
    if (line == null || !line.IsBound)
        throw new InvalidOperationException("no_host: Element " + row.WallId + " is not a wall with a location line.");
    var at = new XYZ(row.X / 304.8, row.Y / 304.8, line.GetEndPoint(0).Z);
    double away = line.Distance(at);
    if (away > wall.Width / 2 + 1.0 / 304.8 + 1e-9)
        throw new InvalidOperationException("no_host: The point is " + Math.Round(away * 304.8, 1) + " mm from wall "
            + row.WallId + ", more than half its width plus 1 mm.");
    var projected = line.Project(at);
    row.OffsetAlongWall = line.ComputeNormalizedParameter(projected.Parameter) * line.Length * 304.8;
}"""


# Task book 31 M4: the common English names an agent uses for set, by category, and the BuiltInParameter
# members tried in order when neither the exact name nor a member name finds a parameter.
OPENING_NAMES = {"Rough Width": ("FAMILY_ROUGH_WIDTH_PARAM",), "Rough Height": ("FAMILY_ROUGH_HEIGHT_PARAM",),
                 "Thickness": ("FAMILY_THICKNESS_PARAM",), "Sill Height": ("INSTANCE_SILL_HEIGHT_PARAM",),
                 "Head Height": ("INSTANCE_HEAD_HEIGHT_PARAM",)}
SECTION_NAMES = {"b": ("STRUCTURAL_SECTION_COMMON_WIDTH",), "h": ("STRUCTURAL_SECTION_COMMON_HEIGHT",)}
MARKS = {"Mark": ("ALL_MODEL_MARK", "ALL_MODEL_TYPE_MARK"),
         "Comments": ("ALL_MODEL_INSTANCE_COMMENTS", "ALL_MODEL_TYPE_COMMENTS")}
COMMON_NAMES = {
    "OST_Doors": {"Width": ("DOOR_WIDTH", "FAMILY_WIDTH_PARAM"), "Height": ("DOOR_HEIGHT", "FAMILY_HEIGHT_PARAM"),
                  **OPENING_NAMES, **MARKS},
    "OST_Windows": {"Width": ("WINDOW_WIDTH", "FAMILY_WIDTH_PARAM"), "Height": ("WINDOW_HEIGHT", "FAMILY_HEIGHT_PARAM"),
                    **OPENING_NAMES, **MARKS},
    "OST_StructuralColumns": {**SECTION_NAMES, **MARKS},
    "OST_Columns": {**SECTION_NAMES, **MARKS},
    "OST_StructuralFraming": {**SECTION_NAMES, **MARKS},
    # Task book 32 N1: the name of a datum, view or room. Task book 33 Q3: a type's or material's name members
    # (SYMBOL_NAME_PARAM, ALL_MODEL_TYPE_NAME, MATERIAL_NAME) are read-only on Revit 2026; a row set of Name on
    # an element type or a material sets Element.Name instead (SET_VALUES).
    "OST_Levels": {"Name": ("DATUM_TEXT",)},
    "OST_Grids": {"Name": ("DATUM_TEXT",)},
    "OST_Views": {"Name": ("VIEW_NAME",)},
    "OST_Rooms": {"Name": ("ROOM_NAME",), **MARKS},
}


def common_names():
    """Row fallback for aliases and shared labels. The pack still needs the full normalization table."""
    items = [f'{{"{category}|{name.lower()}", new[] {{ {", ".join(chr(34) + m + chr(34) for m in members)} }}}}'
             for category, names in COMMON_NAMES.items() for name, members in names.items()
             if name not in OPENING_NAMES]
    return "readonly Dictionary<string, string[]> CommonNames = new Dictionary<string, string[]> {\n    " + \
        ",\n    ".join(items) + "\n};"


FIND_PARAMETER = """readonly Dictionary<BuiltInParameter, string> englishLabels = new Dictionary<BuiltInParameter, string>();
Parameter ByEnglishLabel(Element target, string key) {
    // Task book 33 Q3: exactly one built-in parameter whose English label is the key, in any case.
    Parameter found = null;
    if (target == null) return null;
    foreach (Parameter item in target.Parameters) {
        try {
            var builtIn = (item?.Definition as InternalDefinition)?.BuiltInParameter ?? BuiltInParameter.INVALID;
            if (builtIn == BuiltInParameter.INVALID) continue;
            if (!englishLabels.TryGetValue(builtIn, out var label))
                englishLabels[builtIn] = label = LabelUtils.GetLabelFor(builtIn, Autodesk.Revit.ApplicationServices.LanguageType.English_USA);
            if (!string.Equals(label, key, StringComparison.OrdinalIgnoreCase)) continue;
        } catch (Exception) { continue; }
        if (found != null) return null;
        found = item;
    }
    return found;
}
Parameter FindParameter(Element target, string key) {
    // The exact name, then a BuiltInParameter member name, then the English label of one built-in parameter,
    // then the common name for the target's category.
    var p = target?.LookupParameter(key);
    if (p == null && Enum.TryParse(key, false, out BuiltInParameter member) &&
        Enum.IsDefined(typeof(BuiltInParameter), key))
        p = target?.get_Parameter(member);
    if (p == null) p = ByEnglishLabel(target, key.Trim());
    var category = target?.Category == null ? "" : ((BuiltInCategory)target.Category.Id.Value).ToString();
    if (p == null && CommonNames.TryGetValue(category + "|" + key.Trim().ToLowerInvariant(), out var members))
        foreach (var name in members)
            if (Enum.TryParse(name, false, out BuiltInParameter common) && Enum.IsDefined(typeof(BuiltInParameter), name)
                && (p = target.get_Parameter(common)) != null) break;
    return p;
}
string WritableNames(Element target) {
    var names = new List<string>();
    if (target != null)
        foreach (Parameter item in target.Parameters) {
            try {
                if (item == null || item.IsReadOnly) continue;
                var definition = item.Definition;
                if (definition == null) continue;
                var builtIn = (definition as InternalDefinition)?.BuiltInParameter ?? BuiltInParameter.INVALID;
                names.Add(definition.Name + (builtIn != BuiltInParameter.INVALID ? " (" + builtIn + ")" : ""));
            } catch (Exception) { continue; }
        }
    names.Sort(StringComparer.Ordinal);
    if (names.Count == 0) return "none";
    return string.Join(", ", names.Take(30)) + (names.Count > 30 ? ", and " + (names.Count - 30) + " more" : "");
}
"""


SET_VALUES = """readonly Dictionary<string, List<long>> instanceDefaults = new Dictionary<string, List<long>>();
void ApplyValues(Element target, Dictionary<string, object> values, bool verify) {
    foreach (var pair in values) {
        var key = pair.Key;
        try {
            if ((target is ElementType || target is Material)
                && string.Equals(key.Trim(), "Name", StringComparison.OrdinalIgnoreCase)) {
                // Task book 33 Q3: a type's or material's name parameter is read-only; Element.Name is not.
                // Revit refuses a name in use, and that fails the row.
                if (!(pair.Value is string name)) throw new InvalidOperationException("Wrong value type.");
                if (!verify && target.Name != name) target.Name = name;
                if (target.Name != name) throw new InvalidOperationException(verify ? "Readback mismatch." : "Value refused.");
                continue;
            }
            var p = FindParameter(target, key);
            if (p == null) throw new InvalidOperationException("No such parameter. Writable: " + WritableNames(target) + ".");
            if (p.IsReadOnly) throw new InvalidOperationException("Read-only.");
            bool accepted;
            if (p.StorageType == StorageType.String && pair.Value is string text)
                accepted = verify ? p.AsString() == text : p.Set(text);
            else if (p.StorageType == StorageType.Integer && (pair.Value is bool || pair.Value is double)) {
                double n = Convert.ToDouble(pair.Value);
                if (n != Math.Truncate(n)) throw new InvalidOperationException("Expected an integer.");
                int value = checked((int)n);
                accepted = verify ? p.AsInteger() == value : p.Set(value);
            } else if (p.StorageType == StorageType.Double && pair.Value is double number) {
                double value = p.Definition.GetDataType() == SpecTypeId.Length
                    ? UnitUtils.ConvertToInternalUnits(number, UnitTypeId.Millimeters) : number;
                accepted = verify ? Math.Abs(p.AsDouble() - value) <= 1e-6 : p.Set(value);
            } else if (p.StorageType == StorageType.ElementId && pair.Value is KeyValuePair<string,string> reference) {
                // Revit can report the previous ID until the document regenerates. Set returning true proves it.
                if (verify) continue;
                Element found;
                if (reference.Key == "type") found = TypeByName<ElementType>(document, reference.Value);
                else if (reference.Key == "level") found = LevelByName(document, reference.Value);
                else found = MaterialByName(document, reference.Value);
                if (found == null) throw new InvalidOperationException("No such " + reference.Key + ": " + reference.Value);
                accepted = p.Set(found.Id);
                // Revit 2026: a type does not list a loadable family's instance parameter, takes a value for it as the
                // default of new instances and always reads it back empty.
                if (accepted && target is ElementType && !target.Parameters.Cast<Parameter>().Any(item => item.Id == p.Id)) {
                    if (!instanceDefaults.ContainsKey(key)) instanceDefaults[key] = new List<long>();
                    instanceDefaults[key].Add(target.Id.Value);
                }
            } else if (p.StorageType == StorageType.ElementId)
                throw new InvalidOperationException("Wrong value type. Give {\\"material\\": name}, {\\"type\\": name} or {\\"level\\": name}.");
            else throw new InvalidOperationException("Wrong value type.");
            if (!accepted) throw new InvalidOperationException(verify ? "Readback mismatch." : "Value refused.");
        } catch (Exception ex) {
            throw new InvalidOperationException(key + ": " + ex.Message, ex);
        }
    }
}"""


CREATE_ONE = """object value = MakeOne();
            element = value as Element;
            if (value is ElementId id) element = document.GetElement(id);
            if (value is long number) element = document.GetElement(new ElementId(number));
            if (value is int small) element = document.GetElement(new ElementId((long)small));
            if (value == null || value is Element || value is ElementId || value is long || value is int) {
                check = "not_created";
                if (!IsCreated(element)) throw new InvalidOperationException("Element was not created.");
            }"""
CREATE_GROUP = """group = MakeOne();
            check = "not_created";
            if (group.Count == 0 || !group.All(IsCreated)) throw new InvalidOperationException("Empty array.");
            element = group[0];"""
LOOP_HEAD = """for (int index = 0; index < rows.Count; index++) {
    var row = rows[index];
"""
LOOP = """var created = new List<long>();
var failed = new List<object>();
string category = null;
""" + LOOP_HEAD + """    // group
    using (var transaction = new SubTransaction(document)) {
        if (transaction.Start() != TransactionStatus.Started) throw new InvalidOperationException("Cannot start row.");
        string check = "exception";
        Element element = null;
        try {
            // host
            // create
            // set
            // verify
        } catch (Exception ex) {
            if (transaction.RollBack() != TransactionStatus.RolledBack) throw;
            string error = ex.Message;
            foreach (string reason in new[] { "no_host", "ambiguous_host" })
                if (check == "exception" && error.StartsWith(reason + ": ", StringComparison.Ordinal)) {
                    check = reason;
                    error = error.Substring(reason.Length + 2);
                }
            failed.Add(new { index, error, check });
            continue;
        }
        if (transaction.Commit() != TransactionStatus.Committed)
            throw new InvalidOperationException("Cannot commit row.");
        if (element != null) {
            // record
            if (category == null && element.Category != null)
                category = ((BuiltInCategory)element.Category.Id.Value).ToString();
        }
    }
}
return new { created, failed, category };"""


def initializer(method, row):
    values = []
    # A wall and a point: the callback projects the point onto that wall (NaN marks the offset as not given).
    at_point = method.hosted and method.name.endswith("_on_wall") and "wall_id" in row and "offset_along_wall" not in row
    for p in method.fields:
        key = p["name"]
        if at_point and key == "offset_along_wall":
            values.append("OffsetAlongWall = double.NaN")
            continue
        value = row.get(key, p.get("default", 0))
        values.append(pascal(key) + " = " + literal(p, value))
    if row.get("set"):
        values.append("Set = " + set_literal(row["set"]))
    return f"new {method.title}Row {{ " + ", ".join(values) + " },\n"


def set_literal(data):
    def string(text):
        return literal(dict(type="string", name="text"), text)

    def encode(value):
        if isinstance(value, str):
            return string(value)
        if isinstance(value, dict):
            key, name = next(iter(value.items()))
            return f"new KeyValuePair<string,string>({string(key)}, {string(name)})"
        return json.dumps(value, allow_nan=False) + ("" if isinstance(value, bool) else "d")

    items = ["{" + string(k) + ", " + encode(v) + "}" for k, v in data.items()]
    return "new Dictionary<string, object> { " + ", ".join(items) + " }"


def library(method, dependencies, settings=False):
    pins = {}
    for item in [method, *dependencies]:
        pins.update(item.pins)
    needed = ["IsCreated"]
    if settings:
        needed += ["TypeByName", "LevelByName", "MaterialByName"]
    if method.hosted:
        needed += ["HostWallAt", "LevelByName"]
    for item in [method, *dependencies]:
        if not item.builtin:
            calls, declared = helpers.identifiers(item.body + "\n" + item.verify)
            needed.extend(k for k in calls if k not in declared)
    resolved = {h.name: h for h in helpers.pinned(pins)}
    for name in dict.fromkeys(needed):
        if name not in resolved:
            for helper in helpers.catalogue.resolve([name]):
                resolved.setdefault(helper.name, helper)
    return tuple(resolved.values())


def frame(method, dependencies=(), *, settings=False):
    multiple = method.name in MULTIPLE and method.builtin
    settings = settings or multiple
    row = method.title + "Row"
    props = "\n".join(f"public {kind(p)} {pascal(p['name'])} {{ get; set; }}" for p in method.fields)
    args = ", ".join("row." + pascal(p["name"]) for p in method.parameters)
    props += "\npublic Dictionary<string, object> Set { get; set; }"
    functions = [memoized(h) for h in library(method, dependencies, settings)]
    methods = "\n".join(item.declaration() for item in [*dependencies, method])
    if "ElementsOf<" in methods:
        functions.append("""List<T> ElementsOf<T>() where T : Element =>
    Memo(typeof(T), () => new FilteredElementCollector(document).OfClass(typeof(T)).Cast<T>().ToList());""")
    if "TypesIn<" in methods:
        functions.append("""List<T> TypesIn<T>(BuiltInCategory category) where T : Element =>
    Memo((typeof(T), category), () => new FilteredElementCollector(document).OfClass(typeof(T)).OfCategory(category).Cast<T>().ToList());""")
    host = walls = verify = ""
    record = "created.Add(element.Id.Value);"
    if method.hosted:
        walls = """var walls = new Dictionary<long, List<Wall>>();
if (rows.Any(item => item.WallId == 0))
    walls = new FilteredElementCollector(document).OfClass(typeof(Wall)).Cast<Wall>()
        .GroupBy(w => w.LevelId.Value).ToDictionary(g => g.Key, g => g.ToList());"""
        host = HOST.replace("// distance", DISTANCE if method.name.endswith("_on_wall") else "")
        if method.name.endswith("_on_wall"):
            host += ON_WALL
    checking = not ablation.on("no-row-checks")
    if method.verify and (checking or not method.builtin):
        # Keep caller-supplied code in sandbox and compile checks even when the verifier is not run.
        methods += f"\nbool Verify({row} row, Element element) {{\n{method.verify}\n}}"
    if checking and method.verify:
        verify = """check = "verify";
            if (element == null || %s) throw new InvalidOperationException("Verification failed.");""" % VERIFY_CALL
    if checking and (checks := kind_checks(method)):
        functions.append(KIND_CHECK)
        verify += """
            check = "verify";
            kindCompared = 0;
            if (element != null) %s""" % checks
        # Every value of the check, or the row does not count as compared.
        record += f"\n            if (kindCompared == {checks.count('KindCheck(')}) compared++;"
    loop = LOOP.replace("// host", host).replace("// create", CREATE_GROUP if multiple else CREATE_ONE)
    if method.existing:
        loop = loop.replace('{ "no_host", "ambiguous_host" }', '{ "no_host", "ambiguous_host", "exists" }')
    loop = loop.replace("// group", "List<Element> group = null;" if multiple else "")
    if multiple:
        # How many of the ids belong to each row.
        loop = loop.replace("// record", "created.AddRange(group.Select(item => item.Id.Value));\n            sizes.Add(group.Count);")
        loop = "var sizes = new List<int>();\n" + loop.replace("failed, category };", "failed, category, sizes };")
    loop = loop.replace("// record", record)
    if "kindCompared" in record:
        loop = "int compared = 0;\n" + loop.replace("failed, category };", "failed, category, compared };")
    apply = ""
    if settings:
        functions += [common_names(), FIND_PARAMETER, SET_VALUES]
        setter = ("foreach (var item in group) ApplyValues(item, row.Set, false);" if multiple
                  else "ApplyValues(element, row.Set, false);")
        apply = """if (row.Set != null) {
                check = "set";
                %s
            }""" % setter
        if checking and method.verify:
            verify += "\n            if (row.Set != null) ApplyValues(element, row.Set, true);"
    loop = loop.replace("MakeOne()", method.title + "(" + args + ")").replace("// set", apply).replace("// verify", verify)
    if settings and method.existing and method.category == "(types)":
        loop = loop.replace("failed, category };", "failed, category, instanceDefaults };")
    # The add-in supplies the closing brace of Execute. Close it here and let that
    # brace close ElementRun instead. The guarded callback moves this fixed suffix
    # outside its own local function, so no type is ever declared inside a method.
    return (ENTRY + BOUNDARY + row + " {\n" + props + "\n}\nsealed class ElementRun {\n"
            "Document document;\nobject[] parameters;\n" + CACHE + "\n" + "\n".join(functions)
            + "\n" + methods + "\npublic object Run(Document doc, object[] args) {\n"
            "document = doc;\nparameters = args;\n" + f"var rows = new List<{row}> {{\n",
            "};\n" + walls + "\n" + loop + "\n}")


def program(method, rows, dependencies=()):
    head, tail = frame(method, dependencies, settings=any(r.get("set") for r in rows))
    return head + "".join(initializer(method, r) for r in rows) + tail
