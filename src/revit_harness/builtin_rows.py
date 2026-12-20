"""Prefer a built-in creating tool to a row function the calling agent wrote. Fixed rules on code
tokens decide which kind the function creates and whether a built-in takes what it does. No model."""
from dataclasses import dataclass, field
import hashlib
import re
from types import SimpleNamespace

from revit_bridge.capabilities.store import normalize_pack

from revit_harness import code_literals, element_source as cs
from revit_harness.errors import ApiError
from revit_harness.packs import HARNESS_TABLE_NAMES, declared_parameters


REASON_MIN = 30
COMMON_LEAD = " Common set: "
TAKES = "takes rows, rows_from and set"
SAME_ROWS = "this built-in takes the same rows"

# The three to five set parameters the functions in real runs used most, per creating tool.
COMMON_SET = {
    "create_structural_column": "STRUCTURAL_MATERIAL_PARAM {material: name}, FAMILY_TOP_LEVEL_OFFSET_PARAM mm, "
                                "FAMILY_BASE_LEVEL_OFFSET_PARAM mm, ALL_MODEL_MARK. top_level_name covers FAMILY_TOP_LEVEL_PARAM.",
    "create_column": "FAMILY_TOP_LEVEL_OFFSET_PARAM mm, FAMILY_BASE_LEVEL_OFFSET_PARAM mm, ALL_MODEL_MARK.",
    "create_beam": "STRUCTURAL_MATERIAL_PARAM {material: name}, Z_JUSTIFICATION (0 top, 1 center, 2 origin, 3 bottom), "
                   "Z_OFFSET_VALUE mm, ALL_MODEL_MARK. In rows, elevation defaults to the level.",
    "create_wall": "WALL_KEY_REF_PARAM (0 centerline to 5 core interior), WALL_ATTR_ROOM_BOUNDING 0/1, "
                   "ALL_MODEL_INSTANCE_COMMENTS. top_level_name covers WALL_HEIGHT_TYPE.",
    "create_floor": "ALL_MODEL_MARK, ALL_MODEL_INSTANCE_COMMENTS. offset covers FLOOR_HEIGHTABOVELEVEL_PARAM.",
    "create_floor_by_points": "ALL_MODEL_MARK, ALL_MODEL_INSTANCE_COMMENTS. offset covers FLOOR_HEIGHTABOVELEVEL_PARAM.",
    "create_room": "ROOM_NUMBER, ROOM_FINISH_FLOOR, ROOM_FINISH_WALL, ROOM_FINISH_CEILING, ROOM_FINISH_BASE (text).",
    "create_door_on_wall": "INSTANCE_HEAD_HEIGHT_PARAM mm, ALL_MODEL_MARK, ALL_MODEL_INSTANCE_COMMENTS. "
                           "sill_height covers INSTANCE_SILL_HEIGHT_PARAM.",
    "create_window_on_wall": "INSTANCE_HEAD_HEIGHT_PARAM mm, ALL_MODEL_MARK, ALL_MODEL_INSTANCE_COMMENTS. "
                             "sill_height covers INSTANCE_SILL_HEIGHT_PARAM.",
    "ensure_material": "Material parameters by name, such as Description or Comments.",
    "ensure_family_type": "Type dimensions by name in mm, such as Width or Height, and materials {material: name}.",
    "ensure_layered_type": "Type parameters by name, such as Description or Fire Rating.",
}
for _name in ("create_door", "create_window"):
    COMMON_SET[_name] = COMMON_SET[_name + "_on_wall"]


# -- Harness row tools: one element per row, fixed code and verifier, no pack file -----------------

MATERIAL = """var materials = new FilteredElementCollector(document).OfClass(typeof(Material)).Cast<Material>().ToList();
if (materials.Any(m => string.Equals(m.Name, name, StringComparison.OrdinalIgnoreCase)))
    throw new InvalidOperationException("exists: Material " + name + " already exists.");
Material made;
if (copyFrom != "") {
    var source = materials.FirstOrDefault(m => m.Name == copyFrom);
    if (source == null) throw new InvalidOperationException("No material named " + copyFrom + ".");
    made = source.Duplicate(name);
} else {
    made = document.GetElement(Material.Create(document, name)) as Material;
}
if (made == null) throw new InvalidOperationException("Material was not created.");
if (color != "") {
    var text = color.Trim();
    byte[] rgb;
    if (text.StartsWith("#") && text.Length == 7)
        rgb = new[] { 1, 3, 5 }.Select(i => Convert.ToByte(text.Substring(i, 2), 16)).ToArray();
    else
        rgb = text.Split(',').Select(t => byte.Parse(t.Trim(), System.Globalization.CultureInfo.InvariantCulture)).ToArray();
    if (rgb.Length != 3) throw new InvalidOperationException("Give color as #RRGGBB or r,g,b.");
    made.Color = new Color(rgb[0], rgb[1], rgb[2]);
}
return made;"""
EXPECTED_NAME = """var expectedName = row.Name;
if (row.Set != null)
    foreach (var pair in row.Set)
        if (string.Equals(pair.Key.Trim(), "Name", StringComparison.OrdinalIgnoreCase)) expectedName = (string)pair.Value;
"""
MATERIAL_CHECK = EXPECTED_NAME + "return element is Material made && made.Name == expectedName;"

FAMILY_TYPE = """var key = category.StartsWith("OST_") ? category : "OST_" + category;
BuiltInCategory bic;
if (!Enum.TryParse(key, out bic) || !Enum.IsDefined(typeof(BuiltInCategory), bic))
    throw new InvalidOperationException("Unknown category " + category + ".");
var symbols = new FilteredElementCollector(document).OfClass(typeof(FamilySymbol)).OfCategory(bic)
    .Cast<FamilySymbol>().Where(s => family == "" || s.FamilyName == family).ToList();
if (symbols.Any(s => string.Equals(s.Name, name, StringComparison.OrdinalIgnoreCase)))
    throw new InvalidOperationException("exists: Type " + name + " already exists.");
var seeds = symbols.Where(s => seedType == "" || s.Name == seedType).ToList();
if (seeds.Select(s => s.FamilyName).Distinct().Count() > 1)
    throw new InvalidOperationException("Several families have this seed; give family.");
var seed = seeds.OrderBy(s => s.Name, StringComparer.Ordinal).FirstOrDefault();
if (seed == null) throw new InvalidOperationException("No seed type in " + (family == "" ? key : family) + ".");
return seed.Duplicate(name);"""
FAMILY_TYPE_CHECK = EXPECTED_NAME + ("return element is FamilySymbol made && made.Name == expectedName\n"
                     "    && (row.Family == \"\" || made.FamilyName == row.Family);")

LAYERED_TYPE = """var wall = kind.Trim().ToLowerInvariant() == "wall";
if (!wall && kind.Trim().ToLowerInvariant() != "floor") throw new InvalidOperationException("kind must be wall or floor.");
var types = new FilteredElementCollector(document).OfClass(wall ? typeof(WallType) : typeof(FloorType))
    .Cast<HostObjAttributes>().ToList();
if (types.Any(t => string.Equals(t.Name, name, StringComparison.OrdinalIgnoreCase)))
    throw new InvalidOperationException("exists: Type " + name + " already exists.");
var seed = types.FirstOrDefault(t => t.Name == seedType);
if (seed == null) throw new InvalidOperationException("No " + (wall ? "wall" : "floor") + " type named " + seedType + ".");
var materials = new FilteredElementCollector(document).OfClass(typeof(Material)).Cast<Material>().ToList();
var list = new List<CompoundStructureLayer>();
foreach (var part in layers.Split(';')) {
    var item = part.Trim();
    if (item == "") continue;
    int first = item.IndexOf(','), last = item.LastIndexOf(',');
    MaterialFunctionAssignment function;
    if (first < 0 || last <= first || !Enum.TryParse(item.Substring(0, first).Trim(), true, out function)
        || !Enum.IsDefined(typeof(MaterialFunctionAssignment), function))
        throw new InvalidOperationException("Give each layer as function, material, width: " + item);
    var materialName = item.Substring(first + 1, last - first - 1).Trim();
    var material = materials.FirstOrDefault(m => m.Name == materialName);
    if (material == null) throw new InvalidOperationException("No material named " + materialName + ".");
    double width;
    if (!double.TryParse(item.Substring(last + 1).Trim(), System.Globalization.NumberStyles.Float,
            System.Globalization.CultureInfo.InvariantCulture, out width) || width < 0)
        throw new InvalidOperationException("Invalid layer width: " + item);
    list.Add(new CompoundStructureLayer(width / 304.8, function, material.Id));
}
if (list.Count == 0) throw new InvalidOperationException("Give at least one layer.");
var made = (HostObjAttributes)seed.Duplicate(name);
var structure = made.GetCompoundStructure();
if (structure == null) throw new InvalidOperationException("The seed type has no layers.");
structure.SetLayers(list);
structure.SetNumberOfShellLayers(ShellLayerType.Exterior, 0);
structure.SetNumberOfShellLayers(ShellLayerType.Interior, 0);
int core = list.FindIndex(layer => layer.Function == MaterialFunctionAssignment.Structure);
if (core >= 0) structure.StructuralMaterialIndex = core;
made.SetCompoundStructure(structure);
return made;"""
LAYERED_TYPE_CHECK = EXPECTED_NAME + """var count = row.Layers.Split(';').Count(part => part.Trim() != "");
var wall = row.Kind.Trim().ToLowerInvariant() == "wall";
return element is HostObjAttributes made && made.Name == expectedName && (wall ? element is WallType : element is FloorType)
    && made.GetCompoundStructure()?.LayerCount == count;"""


@dataclass
class HarnessTool:
    """Reads like an installed pack in listings and row binding."""
    name: str
    description: str
    parameters: list
    method: cs.Method
    category: str
    read_only: bool = False
    code_template: str = ""
    version: str = "1.0.0"
    execution_count: int = 0
    failure_count: int = 0
    validation_errors: list = field(default_factory=list)
    display_name: str = ""
    tags: list = field(default_factory=list)
    source_query: str = ""
    applies_when: list = field(default_factory=list)
    not_for: list = field(default_factory=list)
    uses: dict = field(default_factory=dict)
    helper_error: str | None = None

    @property
    def validator(self):
        return {"category": self.category}

    @property
    def fingerprint(self):
        return hashlib.sha256((self.method.body + "\n" + self.method.verify).encode("utf-8")).hexdigest()


def _tool(name, description, parameters, body, verify, category):
    params = normalize_pack({"parameters": parameters})["parameters"]
    method = cs.Method(name, params, body, verify, category=category, existing=True)
    return HarnessTool(name, description, params, method, category, display_name=name.replace("_", " ").title())


def _string(name, description, default=None):
    row = dict(name=name, type="string", description=description)
    if default is not None:
        row["default"] = default
    return row


HARNESS = {tool.name: tool for tool in (
    _tool("ensure_material", "Create a material by name, as a copy of another material or new, with an optional "
          "shading color. One material per row. A name that already exists is listed under existing.",
          [_string("name", "Name of the new material"),
           _string("copy_from", "Material to duplicate; empty creates a new material", ""),
           _string("color", "Shading color as #RRGGBB or r,g,b; empty keeps it", "")],
          MATERIAL, MATERIAL_CHECK, "OST_Materials"),
    _tool("ensure_family_type", "Duplicate a loadable family type (door, window, column, beam and so on) under a new "
          "name. Give dimensions and materials in set, for example {\"Width\": 900}. One type per row. A name that "
          "already exists is listed under existing.",
          [_string("category", "Category such as OST_Doors, Doors or OST_StructuralColumns"),
           _string("name", "Name of the new type"),
           _string("family", "Family that holds the seed; empty allows any family with it", ""),
           _string("seed_type", "Type to duplicate; empty takes the family's first type by name", "")],
          FAMILY_TYPE, FAMILY_TYPE_CHECK, "(types)"),
    _tool("ensure_layered_type", "Duplicate a wall or floor type under a new name with layers of function, material "
          "and width. One type per row. A name that already exists is listed under existing.",
          [_string("kind", "wall or floor"),
           _string("seed_type", "Existing wall or floor type to duplicate"),
           _string("name", "Name of the new type"),
           _string("layers", "Layers from exterior or top as function, material, width in mm, separated by ; for "
                   "example Finish1, Plaster, 15; Structure, Concrete, 200. Functions: Structure, Substrate, "
                   "Insulation, Finish1, Finish2, Membrane, StructuralDeck")],
          LAYERED_TYPE, LAYERED_TYPE_CHECK, "(types)"),
)}
assert set(HARNESS) == HARNESS_TABLE_NAMES


# Creating built-ins whose pack has no validator category.
CREATES_OTHERWISE = {"create_pipes_by_points": "OST_PipeCurves", "place_family_instance": "the type's category"}


def creates(tool):
    """The category a creating tool makes, from its validator."""
    found = (getattr(tool, "validator", None) or {}).get("category")
    return found if isinstance(found, str) and found else CREATES_OTHERWISE.get(tool.name, "elements")


def table_parameters(tool):
    """A creating tool's parameters as rows take them: the row check's own field table. Door and window
    rows choose one placement (cs.placements)."""
    if isinstance(tool, HarnessTool):
        return tool.parameters
    return cs.accepted_fields(tool)


def row_fields(tool):
    """The fields a row takes, optional ones marked with ?, ending with set."""
    names = [p["name"] + ("" if p.get("required", "default" not in p) else "?") for p in table_parameters(tool)]
    return [*names, "set?"]


def placed(tool):
    """The placement choices of a hosted tool's rows, as the row check applies them."""
    return f"; place by {cs.placement_text(tool.name)}" if cs.placements(tool.name) else ""


def one_line(tool):
    common = COMMON_LEAD + COMMON_SET[tool.name] if tool.name in COMMON_SET else ""
    return f"{tool.name}: creates {creates(tool)}; fields {', '.join(row_fields(tool))}{placed(tool)}; {TAKES}.{common}"


# -- Which kind does a row function create -------------------------------------------------------

CREATE_CALLS = (
    (r"\bWall \. Create \(", "OST_Walls"), (r"\bFloor \. Create \(", "OST_Floors"),
    (r"\bCeiling \. Create \(", "OST_Ceilings"), (r"\bNewRoom \(", "OST_Rooms"),
    (r"\bGrid \. Create \(", "OST_Grids"), (r"\bLevel \. Create \(", "OST_Levels"),
    (r"\bNewFootPrintRoof \(", "OST_Roofs"), (r"\bMaterial \. Create \(", "OST_Materials"),
)
INSTANCES = (
    (r"\bStructuralType \. Column\b|\bOST_StructuralColumns\b", "OST_StructuralColumns"),
    (r"\bStructuralType \. Beam\b|\bOST_StructuralFraming\b", "OST_StructuralFraming"),
    (r"\bOST_Doors\b", "OST_Doors"), (r"\bOST_Windows\b", "OST_Windows"), (r"\bOST_Columns\b", "OST_Columns"),
)
TYPE_WORDS = r"\b(?:WallType|FloorType|RoofType|CeilingType|HostObjAttributes|FamilySymbol|ElementType)\b"
# Only kinds whose built-in was checked against what real functions did (task book 29). Levels, grids,
# ceilings, roofs and architectural columns are not answered with use_builtin.
BUILTIN_FOR = {
    "OST_StructuralColumns": ("create_structural_column",), "OST_StructuralFraming": ("create_beam",),
    "OST_Walls": ("create_wall",), "OST_Floors": ("create_floor_by_points", "create_floor"),
    "OST_Rooms": ("create_room",), "OST_Doors": ("create_door_on_wall",), "OST_Windows": ("create_window_on_wall",),
    "OST_Materials": ("ensure_material",), "(family types)": ("ensure_family_type",),
    "(layered types)": ("ensure_layered_type",),
}


def _words(body):
    return [body[t.start:t.end] for t in code_literals.tokens(body) if t.context not in code_literals._COMMENTS]


def _text(words):
    return " " + " ".join(w if not _is_string(w) else '""' for w in words) + " "


def _is_string(word):
    return word[:1] == '"' or word[:2] in ('@"', '$"')


def created_category(body, name=""):
    """One kind the body creates, or None when it creates several, none or one this table cannot tell."""
    text = _text(_words(body))
    found = {category for pattern, category in CREATE_CALLS if re.search(pattern, text)}
    if re.search(r"\bNewFamilyInstance \(", text):
        kinds = {category for pattern, category in INSTANCES if re.search(pattern, text)}
        if not kinds:
            words = name.lower()
            kinds = {"OST_Doors"} if "door" in words else {"OST_Windows"} if "window" in words else {"(instances)"}
        found |= kinds
    if re.search(r"\. Duplicate \(|\bDuplicateType \(", text):
        if re.search(r"\b(?:WallType|FloorType|HostObjAttributes)\b", text) and re.search(
                r"\b(?:SetCompoundStructure|SetSingleLayer|SetLayers)\b", text):
            found.add("(layered types)")
        elif re.search(r"\bFamilySymbol\b", text):
            found.add("(family types)")
        elif re.search(r"\bMaterial\b|\bMaterialByName\b", text) and not re.search(TYPE_WORDS, text):
            found.add("OST_Materials")
        else:
            found.add("(types)")
    return next(iter(found)) if len(found) == 1 else None


def cannot(category, body):
    """What the built-in cannot take from this body, or None. Conservative: any doubt keeps the function."""
    text = _text(_words(body))
    rules = [
        (r"\bArc \. Create\b|\bEllipse \. Create\b|\bNurbSpline\b|\bHermiteSpline\b", "curved geometry"),
        (r"\bMoveElements?\b|\bCopyElements?\b|\bMirrorElements?\b", "moving, copying or mirroring"),
        (r"\bJoinGeometryUtils\b|\bWallUtils\b|\bStructuralFramingUtils\b", "joins"),
    ]
    if category != "OST_StructuralColumns" and category != "OST_Columns":
        rules.append((r"\bRotateElements?\b", "rotation"))
    if category in ("OST_Doors", "OST_Windows"):
        rules.append((r"\bflipHand \(", "a hand flip"))
    if category == "OST_Walls":
        rules += [(r"\. Flip \(", "a flip"), (r"\bI?List < Curve >", "a profile")]
    if category in ("OST_StructuralColumns", "OST_Columns"):
        rules.append((r"\bLine \. Create(?:Bound|Unbound)\b", "a slanted column"))
    if category in ("OST_Floors", "OST_Ceilings", "OST_Roofs"):
        rules.append((r"\bSlabShapeEditor\b", "shape edits"))
        if len(re.findall(r"\bnew CurveLoop\b|\bCurveLoop \. Create\b", text)) > 1:
            return "inner loops (openings); the pinned pack takes one outline"
    for pattern, why in rules:
        if re.search(pattern, text):
            return why
    return None


# -- Map the function's parameters to the built-in's fields -------------------------------------

BASE_LEVEL = {"level", "base", "baselevel", "bottomlevel", "fromlevel", "startlevel", "level1", "hostlevel"}
TOP_LEVEL = {"top", "toplevel", "nextlevel", "tolevel", "endlevel", "level2"}
POINT = ("target", "point", "center", "centre", "location", "insert", "insertion", "position", "pos", "place")
ALIASES = {
    "ensure_material": {"newname": "name", "materialname": "name", "targetname": "name", "newmaterial": "name",
                        "source": "copy_from", "sourcename": "copy_from", "sourcematerial": "copy_from",
                        "basename": "copy_from", "basematerial": "copy_from", "frommaterial": "copy_from",
                        "colour": "color", "rgb": "color"},
    "ensure_family_type": {"newname": "name", "newtypename": "name", "targetname": "name",
                           "sourcefamily": "family", "familyname": "family", "sourcetype": "seed_type",
                           "sourcetypename": "seed_type", "seedtype": "seed_type", "basetype": "seed_type",
                           "seedtypename": "seed_type"},
    "ensure_layered_type": {"newname": "name", "newtypename": "name", "targetname": "name", "hostkind": "kind",
                            "typekind": "kind", "sourcename": "seed_type", "sourcetype": "seed_type",
                            "sourcetypename": "seed_type", "seedtype": "seed_type", "basetype": "seed_type"},
    "create_room": {"name": "room_name"},
    "create_floor_by_points": {"outline": "points", "boundary": "points", "polygon": "points"},
}
# Parameters a function sets after creation that a built-in field already covers.
COVERED = {
    "create_structural_column": {"FAMILY_BASE_LEVEL_PARAM": "level_name", "FAMILY_TOP_LEVEL_PARAM": "top_level_name",
                                 "FAMILY_BASE_LEVEL_OFFSET_PARAM": "base_offset", "FAMILY_TOP_LEVEL_OFFSET_PARAM": "top_offset"},
    "create_column": {"FAMILY_BASE_LEVEL_PARAM": "level_name", "FAMILY_TOP_LEVEL_PARAM": "top_level_name"},
    "create_beam": {"INSTANCE_REFERENCE_LEVEL_PARAM": "level_name"},
    "create_wall": {"WALL_BASE_CONSTRAINT": "level_name", "WALL_HEIGHT_TYPE": "top_level_name",
                    "WALL_BASE_OFFSET": "base_offset", "WALL_TOP_OFFSET": "top_offset", "WALL_USER_HEIGHT_PARAM": "height",
                    "WALL_STRUCTURAL_SIGNIFICANT": "structural"},
    "create_floor": {"FLOOR_HEIGHTABOVELEVEL_PARAM": "offset", "FLOOR_PARAM_IS_STRUCTURAL": "structural"},
    "create_room": {"ROOM_NAME": "room_name"},
    "create_door_on_wall": {"INSTANCE_SILL_HEIGHT_PARAM": "sill_height"},
    "create_roof_by_points": {"ROOF_LEVEL_OFFSET_PARAM": "offset"},
    "create_ceiling_by_points": {"CEILING_HEIGHTABOVELEVEL_PARAM": "height"},
}
COVERED["create_floor_by_points"] = COVERED["create_floor"]
COVERED["create_window_on_wall"] = COVERED["create_door_on_wall"]


def normalized(name):
    key = name.replace("_", "").lower()
    return key[:-2] if key.endswith("mm") and len(key) > 2 else key


def field_for(param, fields, tool, numbered):
    key = normalized(param)
    by_key = {normalized(f): f for f in fields}
    if key in by_key:
        return by_key[key]
    if (alias := ALIASES.get(tool, {}).get(key)) in fields:
        return alias
    stem = key[:-4] if key.endswith("name") else key
    if stem in BASE_LEVEL and "level_name" in fields:
        return "level_name"
    if stem in TOP_LEVEL and "top_level_name" in fields:
        return "top_level_name"
    for axis in "xy":
        if key.endswith(axis) and key[:-1] in POINT and axis in fields:
            return axis
        if f"start_{axis}" in fields and key in (axis + numbered[0], "start" + axis):
            return f"start_{axis}"
        if f"end_{axis}" in fields and key in (axis + numbered[1], "end" + axis):
            return f"end_{axis}"
    return None


@dataclass
class Value:
    kind: str           # "param" or "const"
    value: object       # the function parameter's name or the constant
    wrap: str = ""      # "material", "level" or "type" for a named reference
    unit: str = ""      # "mm" when the function converted millimetres, "?" when a double was set as is

    def template(self):
        shown = "<" + self.value + ">" if self.kind == "param" else self.value
        return {self.wrap: shown} if self.wrap else shown


def _decode(word):
    try:
        return code_literals._string_value(word)
    except (IndexError, ValueError):
        return None


def _number(word):
    try:
        return float(word.rstrip("dDfFmM"))
    except ValueError:
        return None


class Setters:
    """The parameter values a body sets after creation: get_Parameter(BuiltInParameter.X) or
    LookupParameter("x") then Set, chained or through a local, and room Number and Name."""

    def __init__(self, body, params, category):
        self.words = _words(body)
        self.params = params
        self.ends, _ = code_literals.groups(self.words)
        self.locals = self._locals()
        self.found = []     # (key Value, value Value or None)
        self._scan(category)

    def _locals(self):
        words, result = self.words, {}
        for i, word in enumerate(words):
            if word != "=" or i < 2 or not words[i - 1].isidentifier() or words[i - 1] in code_literals.KEYWORDS:
                continue
            if not (words[i - 2].isidentifier() or words[i - 2] in (">", "?", "]")):
                continue
            depth, j = 0, i + 1
            while j < len(words) and not (words[j] == ";" and depth == 0):
                depth += words[j] in ("(", "[", "{")
                depth -= words[j] in (")", "]", "}")
                j += 1
            result.setdefault(words[i - 1], words[i + 1:j])
        return result

    def value(self, tokens, depth=0):
        params = [w for w in tokens if w in self.params]
        if len(tokens) == 1 and _is_string(tokens[0]):
            text = _decode(tokens[0])
            return Value("const", text) if text is not None else None
        numbers = [_number(w) for w in tokens if _number(w) is not None and w != "304.8"]
        if not params and len(numbers) == 1 and all(_number(w) is not None or w in ("/", "(", ")") for w in tokens):
            decimal = any("." in w or w[-1:] in "dD" for w in tokens if w != "304.8" and _number(w) is not None)
            return Value("const", numbers[0], unit="mm" if "304.8" in tokens else "?" if decimal else "")
        if tokens[-2:] == [".", "Id"] and len(tokens) == 3 and tokens[0] in self.locals:
            source = self.locals[tokens[0]]
            joined = " ".join(source)
            wrap = ("material" if "Material" in joined else "level" if "Level" in joined else "type")
            names = {w for w in source if w in self.params}
            strings = [_decode(w) for w in source if _is_string(w)]
            if len(names) == 1:
                return Value("param", names.pop(), wrap)
            if not names and len(strings) == 1 and strings[0] is not None:
                return Value("const", strings[0], wrap)
            return None
        simple = {"/", "*", "304.8", "(", ")", ".", ",", "UnitUtils", "ConvertToInternalUnits", "UnitTypeId", "Millimeters"}
        if len(set(params)) == 1 and all(w in self.params or w in simple for w in tokens):
            mm = "304.8" in tokens or "Millimeters" in tokens
            return Value("param", params[0], unit="mm" if mm else "")
        if len(tokens) == 1 and tokens[0] in self.locals and depth < 2:
            return self.value(self.locals[tokens[0]], depth + 1)
        return None

    def _key(self, i):
        words = self.words
        close = self.ends.get(i + 1)
        if close is None:
            return None, None
        inner = words[i + 2:close]
        if words[i] == "get_Parameter" and len(inner) == 3 and inner[:2] == ["BuiltInParameter", "."]:
            return Value("const", inner[2]), close
        if words[i] == "LookupParameter" and len(inner) == 1:
            if _is_string(inner[0]) and (text := _decode(inner[0])):
                return Value("const", text), close
            if inner[0] in self.params:
                return Value("param", inner[0]), close
        return None, None

    def _call(self, j):
        words = self.words
        if words[j:j + 3] in ([".", "Set", "("], ["?.", "Set", "("]) and (end := self.ends.get(j + 2)):
            return words[j + 3:end]
        return None

    def _scan(self, category):
        words = self.words
        for i, word in enumerate(words[:-1]):
            if word in ("get_Parameter", "LookupParameter") and words[i + 1] == "(":
                key, close = self._key(i)
                if key is None:
                    continue
                args = self._call(close + 1)
                if args is None and i >= 4 and words[i - 3] == "=" and words[i - 4].isidentifier():
                    local = words[i - 4]
                    for j in range(close + 1, len(words) - 2):
                        if words[j] == local and (args := self._call(j + 1)) is not None:
                            break
                if args is not None:
                    self.found.append((key, self.value(args)))
            elif (category == "OST_Rooms" and word in ("Number", "Name") and i and words[i - 1] == "."
                  and words[i + 1] == "=" and words[i + 2:i + 3] != ["="]):
                j = i + 2
                while j < len(words) and words[j] != ";":
                    j += 1
                key = Value("const", "ROOM_NUMBER" if word == "Number" else "ROOM_NAME")
                self.found.append((key, self.value(words[i + 2:j])))


# -- The reply ----------------------------------------------------------------------------------

def candidates(revit, category):
    tools = []
    for name in BUILTIN_FOR.get(category, ()):
        if name in HARNESS:
            tools.append(HARNESS[name])
            continue
        try:
            if revit.pack_origin(name)[0] != "builtin":
                continue
            pack = revit.store.load(name)
        except (OSError, ValueError):
            continue
        if pack and not pack.validation_errors and not getattr(pack, "helper_error", None):
            tools.append(pack)
    return tools


class Plan:
    """How one function's rows become a built-in's rows."""

    def __init__(self, method, tool, setters):
        self.tool = tool
        self.params = [p["name"] for p in method.parameters]
        self.defaults = {p["name"]: p["default"] for p in method.parameters if "default" in p}
        self.fields = table_parameters(tool)
        names = [p["name"] for p in self.fields]
        keys = {normalized(p) for p in self.params}
        numbered = ("0", "1") if {"x0", "y0"} & keys else ("1", "2")
        self.rename, self.consts, self.sets, self.notes = {}, {}, {}, []
        for param in self.params:
            target = field_for(param, names, tool.name, numbered)
            if target and target not in self.rename.values():
                self.rename[param] = target
        covered = COVERED.get(tool.name, {})
        for key, value in setters.found:
            label = key.value if key.kind == "const" else "<" + key.value + ">"
            if value is None:
                self.notes.append(f"Set {label} by hand: its value is not a parameter or a constant.")
                continue
            if value.unit == "?" or value.kind == "param" and not value.unit and not value.wrap and \
                    any(p["name"] == value.value and p["type"] in ("double", "float", "number")
                        for p in method.parameters):
                self.notes.append(f"{label}: set takes millimetres for lengths. Check the unit.")
            if key.kind == "const" and (target := covered.get(key.value)):
                if target in self.rename.values() or target in self.consts:
                    continue
                if value.kind == "param" and value.value not in self.rename:
                    self.rename[value.value] = target
                elif value.kind == "const":
                    self.consts[target] = value.value
                continue
            self.sets[(key.kind, key.value)] = value
        if tool.name == "ensure_layered_type" and "layers" not in self.rename.values():
            thick = [p for p in self.params if normalized(p) in ("thickness", "width", "thick")]
            material = [p for p in self.params if "material" in normalized(p)]
            self.layers = (material[0], thick[0]) if len(thick) == 1 and len(material) == 1 else None
        else:
            self.layers = None
        used = set(self.rename) | {v.value for v in self.sets.values() if v.kind == "param"}
        used |= {k for kind, k in self.sets if kind == "param"} | set(self.layers or ())
        self.unmapped = [p for p in self.params if p not in used]
        given = set(self.rename.values()) | set(self.consts) | ({"layers"} if self.layers else set())
        required = [p["name"] for p in self.fields if p.get("required", "default" not in p)]
        self.missing = [f for f in required if f not in given]
        if tool.name in cs.HOSTED and "wall_id" not in given and not {"x", "y"} <= given:
            self.missing.append("wall_id or x and y")

    @property
    def score(self):
        return len(self.rename) - len(self.missing)

    def set_template(self):
        result = {}
        for (kind, key), value in self.sets.items():
            result[key if kind == "const" else "<" + key + ">"] = value.template()
        return result

    def row(self, row):
        def given(param):
            if param in row:
                return True, row[param]
            return (True, self.defaults[param]) if param in self.defaults else (False, None)

        defaults = {p["name"]: p.get("default") for p in self.fields}
        out = {}
        for param, target in self.rename.items():
            present, value = given(param)
            if present and (param in row or value != defaults.get(target)):
                out[target] = value
        for target, value in self.consts.items():
            out.setdefault(target, value)
        if self.layers:
            material, thick = (given(p)[1] for p in self.layers)
            if material not in (None, "") and thick not in (None, ""):
                out["layers"] = f"Structure, {material}, {thick}"
        values = {}
        for (kind, key), value in self.sets.items():
            name = key if kind == "const" else given(key)[1]
            item = given(value.value)[1] if value.kind == "param" else value.value
            if name in (None, "") or item in (None, ""):
                continue
            values[name] = {value.wrap: item} if value.wrap else item
        values.update(row.get("set") or {})
        if values:
            out["set"] = values
        return out

    def rows_from(self, data):
        """Rename the fields of each, pairs, with, map, skip and plus. Values the grammar cannot carry
        into set are left out with a note."""
        rename = self.rename
        result = {k: v for k, v in data.items()}
        sets = dict(data.get("set") or {}) if "source" in data else {}
        if "source" in data:
            mapping = data.get("map") or {}
            result["map"] = {rename[k]: v for k, v in mapping.items() if k in rename}
            result["map"].update({k: {"value": v} for k, v in self.consts.items() if k not in result["map"]})
            for (kind, key), value in self.sets.items():
                form = mapping.get(value.value) if value.kind == "param" else {"value": value.value}
                if kind != "const" or form is None:
                    self.notes.append(f"Add {key} to set by hand.")
                    continue
                wrapped = self._wrapped(form, value.wrap)
                if wrapped is None:
                    self.notes.append(f"Add {key} to set as a lookup that gives {{{value.wrap}: name}}.")
                    continue
                sets[key] = wrapped
            if sets:
                result["set"] = sets
        else:
            for part in ("each", "with"):
                if isinstance(data.get(part), dict):
                    result[part] = {rename[k]: v for k, v in data[part].items() if k in rename}
            constants = result.setdefault("with", {})
            constants.update({k: v for k, v in self.consts.items() if k not in constants})
            fixed = dict(constants.get("set") or {})
            for (kind, key), value in self.sets.items():
                if kind == "const" and value.kind == "const":
                    fixed[key] = {value.wrap: value.value} if value.wrap else value.value
                elif kind == "const" and value.value in (data.get("with") or {}):
                    item = data["with"][value.value]
                    fixed[key] = {value.wrap: item} if value.wrap else item
                else:
                    self.notes.append(f"{key} varies by row; send it from a source with set, or as typed rows.")
            if fixed:
                constants["set"] = fixed
            if not constants:
                result.pop("with")
            if isinstance(data.get("pairs"), dict) and isinstance(data["pairs"].get("fields"), list):
                result["pairs"] = dict(data["pairs"], fields=[rename.get(f, f) for f in data["pairs"]["fields"]])
        for part in ("skip",):
            if isinstance(data.get(part), list):
                result[part] = [{rename.get(k, k): v for k, v in item.items()} if isinstance(item, dict) else item
                                for item in data[part]]
        if isinstance(data.get("plus"), list):
            result["plus"] = [self.row(item) if isinstance(item, dict) else item for item in data["plus"]]
        return result

    @staticmethod
    def _wrapped(form, wrap):
        if not wrap:
            return form
        if isinstance(form, dict) and set(form) == {"value"}:
            return {"value": {wrap: form["value"]}}
        if isinstance(form, dict) and set(form) == {"lookup"} and isinstance(form["lookup"].get("table"), dict):
            table = {k: {wrap: v} for k, v in form["lookup"]["table"].items()}
            return {"lookup": dict(form["lookup"], table=table)}
        return None


def suggest(method, args, rows, revit):
    """A 422 use_builtin when a built-in creates the function's kind and takes what it does; else None."""
    category = created_category(method.body, method.name)
    if category is None or cannot(category, method.body):
        return None
    tools = candidates(revit, category)
    if not tools:
        return None
    setters = Setters(method.body, {p["name"] for p in method.parameters}, category)
    plans = [Plan(method, tool, setters) for tool in tools]
    plan = max(plans, key=lambda item: item.score)
    tool = plan.tool
    if "rows_from" in args and isinstance(args["rows_from"], dict):
        call = dict(tool=tool.name, rows_from=plan.rows_from(args["rows_from"]))
    else:
        call = dict(tool=tool.name, rows=[plan.row(row) for row in rows])
    fields = declared_parameters(SimpleNamespace(parameters=plan.fields))
    for item in fields:
        item.pop("description", None)
    fields.append(dict(name="set", type="object", required=False,
                       description="Instance parameters by name or BuiltInParameter. Common: " + COMMON_SET.get(tool.name, "")))
    payload = dict(tool=dict(name=tool.name, creates=category, fields=fields), call=call,
                   next=(f"Send call with harness_call: one call for all rows, no review. Only if {tool.name} cannot do "
                         f"this work, send harness_code again with own_function_reason ({REASON_MIN}+ characters)."))
    if template := plan.set_template():
        payload["set"] = template
    if plan.unmapped:
        payload["unmapped"] = plan.unmapped
    if plan.missing:
        payload["missing"] = plan.missing
    if plan.notes:
        payload["notes"] = list(dict.fromkeys(plan.notes))
    return ApiError(422, "use_builtin", f"{tool.name} creates {category}, and {SAME_ROWS} through harness_call. "
                    "Nothing was run.", **payload)
