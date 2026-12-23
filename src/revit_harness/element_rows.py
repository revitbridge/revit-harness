"""Bind one element method to a typed table, without invoking a planner or a writer."""
import asyncio
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
import hashlib
from itertools import product
import json
import re
import secrets
from types import SimpleNamespace

from revit_bridge.capabilities.store import ToolStore, normalize_pack
from revit_bridge.revit import sandbox
from revit_bridge.spec.models import projection_hash

from revit_harness import ablation
from revit_harness import api_hints, builtin_rows, code_literals, element_source as cs, evolution, helpers, lean_spec, written_code
from revit_harness import row_mapping, row_sources, row_table, rules, source_reads, typed_sources, written_elements
from revit_harness.change_evidence import document_key
from revit_harness.cards import CodeSpec, SavedTool, code_too_long, single_card, unattended_code
from revit_harness.errors import ApiError, FieldError
from revit_harness.lean_context import Reads, choice_source
from revit_harness.new_tools import pack_lock
from revit_harness.packs import ApprovedPackStore, declared_parameters, name_taken
from revit_harness.write_batch import pack_hash
from revit_harness.ports import current
from revit_harness.snapshots import project_snapshot


# The Python client has no separate send_code character limit. Bound the generated
# body as for unattended code + helpers and also check the encoded socket request.
CODE_LIMIT = 176_000
EXISTING_SHOWN = 5
WIRE_LIMIT = 16 * 1024 * 1024
NOTICE = "Write the code for one element and pass what varies as rows."
SET_FIELD = dict(name="set", type="object", required=False, description="Any instance parameter of the created element.")
NOT_ROWABLE = frozenset({"OST_Levels", "OST_Grids", "OST_Views", "OST_Materials", "(types)"})
CREATING_BUILTINS = frozenset({
    "create_level", "create_grid", "create_grids_array", "create_wall", "create_walls_by_points",
    "create_wall_from_element", "create_floor", "create_floor_by_points", "create_ceiling",
    "create_ceiling_by_points", "create_roof_by_footprint", "create_roof_by_points", "create_column",
    "create_structural_column", "create_beam", "create_door", "create_door_on_wall", "create_window",
    "create_window_on_wall", "create_room", "place_family_instance", "create_pipe", "create_pipes_by_points",
    "create_duct",
})


def expand(data):
    if not isinstance(data, dict) or data.keys() - {"each", "pairs", "with", "skip", "plus"}:
        raise ValueError("rows_from accepts each, pairs, with, skip and plus.")
    each, constants = data.get("each", {}), data.get("with", {})
    skip, plus = data.get("skip", []), data.get("plus", [])
    if (not isinstance(each, dict) or not isinstance(constants, dict)
            or any(not isinstance(v, list) or not v for v in each.values())
            or any(not isinstance(v, list) or not all(isinstance(r, dict) for r in v) for v in (skip, plus))):
        raise ValueError("rows_from needs lists in each, constants in with and objects in skip and plus.")
    pairs = data.get("pairs", {})
    fields, along = [], [None, None]
    if "pairs" in data:
        if not isinstance(pairs, dict) or set(pairs) != {"fields", "along"}:
            raise ValueError("Give one pairs object with fields and along.")
        fields, along = pairs["fields"], pairs["along"]
        if (not isinstance(fields, list) or len(fields) != 2 or not all(isinstance(f, str) for f in fields)
                or not isinstance(along, list) or len(along) < 2):
            raise ValueError("pairs needs two field names and at least two values in along.")
    names = [*each, *fields, *constants]
    if len(names) != len(set(names)):
        raise ValueError("Duplicate rows_from field.")
    size = len(along) - 1
    for values in each.values():
        size *= len(values)
        if size > 5000:
            break
    if max(size, len(skip), len(plus)) > 5000:
        raise ValueError("rows_from exceeds 5000 rows.")
    for item in skip:
        if unknown := item.keys() - set(names):
            raise ValueError("Unknown skip field " + sorted(unknown)[0])
    rows = []
    for values in product(*each.values()):
        for a, b in zip(along, along[1:]):
            row = dict(zip(each, values)) | dict(zip(fields, (a, b))) | constants
            if not any(all(lean_spec.same_json(row[k], v) for k, v in match.items()) for match in skip):
                rows.append(row)
    if not 1 <= len(rows) + len(plus) <= 5000:
        raise ValueError("rows_from must produce 1 to 5000 rows.")
    return rows + plus


def signature(parameters):
    return frozenset((p["name"], cs.kind(p)) for p in parameters)


def public_name(pack):
    text = pack.code_template or ""
    if text.startswith(cs.HEADER):
        try:
            name = json.loads(text.splitlines()[0][len(cs.HEADER):])["name"]
            if re.fullmatch(re.escape(name) + r"__overload_[a-f0-9]{12}", pack.name):
                return name
        except (ValueError, KeyError, TypeError):
            pass
    return pack.name


def families(tools):
    groups = {}
    for tool in tools:
        groups.setdefault(public_name(tool), []).append(tool)
    for name, items in groups.items():
        items.sort(key=lambda p: (p.name != name, p.name))
    return groups


def creator(revit, category):
    """Prefer a single-element built-in and expose the public name of an overload."""
    tools = sorted(revit.store.list_tools(), key=lambda p: (p.name not in CREATING_BUILTINS, p.name))
    for pack in tools:
        if pack.validation_errors or getattr(pack, "helper_error", None):
            continue
        if pack.name in CREATING_BUILTINS and revit.pack_origin(pack.name)[0] == "builtin":
            if pack.name in cs.MULTIPLE or (pack.validator or {}).get("category") != category:
                continue
        elif (pack.code_template or "").startswith(cs.HEADER):
            try:
                if json.loads(pack.code_template.splitlines()[0][len(cs.HEADER):])["category"] != category:
                    continue
            except (KeyError, ValueError, TypeError):
                continue
        else:
            continue
        params = declared_parameters(pack)
        fields = [{k: field[k] for k in ("name", "type", "required")} for field in [*params, SET_FIELD]]
        sample = {"bool": False, "boolean": False, "string": "Example"}
        coordinates = {"start_x": 0, "start_y": 0, "end_x": 4000, "end_y": 0, "x1": 0, "x2": 4000}
        row = {}
        for p in params:
            key = p["name"]
            value = sample.get(p["type"], coordinates.get(key, 1000))
            if key == "level_name" and p["type"] == "string":
                value = "L1"
            row[key] = p.get("default", value)
        name = public_name(pack)
        return dict(tool=dict(name=name, fields=fields), call=dict(tool=name, rows=[row]))
    return {}


def use_rows(revit, category, count):
    return ApiError(422, "use_rows", f"This code creates {count} {category}. Send them as one element table.",
                    next=rules.text("use_rows"), **creator(revit, category),
                    or_write="If no tool has the fields you need, send harness_code with name, parameters, "
                             "the code for ONE element, and rows. It becomes a tool.")


def pack_template(method, category):
    # A normal, directly renderable pack. One versioned C# comment travels with
    # the function through archive, restore, review and the ordinary file digest.
    meta = dict(name=method.name, verify=method.verify, category=category)
    # JSON delimiters are not placeholders. Escape braces only in the verifier.
    header = cs.HEADER + json.dumps(meta, ensure_ascii=True)
    header = re.sub(r"\{(\w+)\}", lambda m: r"\u007b" + m[1] + r"\u007d", header)
    lines = [header]
    for p in method.parameters:
        name = p["name"]
        slot = "{" + name + "}"
        if cs.kind(p) == "string":
            slot = '"' + slot + '"'
        lines.append(f"{cs.kind(p)} {name} = {slot};")
    body, problems = written_code.shielded(method.body, set())
    if problems:
        raise ValueError("; ".join(problems))
    return "\n".join([*lines, "// Element body", body])


def check_identifiers(body):
    words = list(helpers._code_words(body))
    for index, name in enumerate(words):
        if name == "#" or not name.isascii():
            raise ValueError(f"Invalid identifier or directive {name}.")
        if index == 0 or index + 1 == len(words) or not name.isidentifier():
            continue
        previous, following = words[index - 1], words[index + 1]
        if previous in ("return", "throw", "new", "case", "yield", "else", "await", "is", "as"):
            continue
        if previous.isidentifier() and following in ("=", ";", "in") and name not in code_literals.KEYWORDS:
            if not re.fullmatch("[a-z][a-zA-Z0-9]*", name):
                raise ValueError(f"Invalid camelCase local {name}.")


def new_method(args, revit, installed):
    name = args.get("name", "")
    if not written_code.TOOL_NAME.fullmatch(name) or not re.fullmatch("[a-z][a-z0-9]*(?:_[a-z0-9]+)*", name):
        raise ValueError(f"Invalid snake_case name {name}.")
    revit.require_tool_name(name)
    if "parameters" not in args:
        raise ValueError("parameters are required with rows.")
    problems = []
    params = written_code._parameters(args["parameters"], problems, client=True, extending=True)
    names = set()
    for p in params:
        key = p.get("name", "")
        if (not isinstance(key, str) or not re.fullmatch("[a-z][a-zA-Z0-9]{0,63}", key)
                or key in names or key in code_literals.KEYWORDS or key in ("document", "parameters")):
            raise ValueError(f"Invalid or duplicate camelCase parameter {key}.")
        if not p.get("type") or p.get("default", 1) is None:
            problems.append(f"Give a type and a non-null default if optional for {key}.")
        names.add(key)
    if problems:
        raise ValueError(" ".join(problems))
    code, verify = args["code"], args.get("verify", "")
    if not code.strip() or "verify" in args and (not isinstance(verify, str) or not verify.strip()):
        raise ValueError("Provide a method body for code and verify.")
    if issue := code_too_long(code + ("\n" + verify if verify else ""), unattended=unattended_code.get()):
        raise ApiError(422, "code_too_long", issue)
    code = cs.substitute(code, params)
    if code is None:
        raise ValueError("Use parameter identifiers in expressions or ordinary strings.")
    for body in (code, verify):
        check_identifiers(body)
        if not helpers._function_body("{\n" + body + "\n}"):
            raise ValueError("Expected a single method body.")
    calls, declared = helpers.identifiers(code + "\n" + verify)
    if declared:
        raise ValueError("Reserved helper name " + sorted(declared)[0])
    written_code._complete_uses(args, args.get("uses", []), calls)
    params = normalize_pack({"parameters": params})["parameters"]
    method = cs.Method(name, params, code, verify, pins=args["uses"])
    shape = signature(params)
    matches = []
    for pack in installed:
        if revit.pack_origin(pack.name)[0] != "user":
            raise ValueError(f"{name} is a built-in tool.")
        old = signature(pack.parameters)
        if old <= shape and all("default" in p for p in params if p["name"] not in dict(old)):
            matches.append((len(old), pack))
    if args.get("replaces") and (args["replaces"] != name or not matches):
        raise ValueError("replaces must identify an existing version of this function.")
    if matches:
        _, pack = max(matches, key=lambda pair: pair[0])
        if signature(pack.parameters) == shape and not args.get("replaces"):
            original = cs.from_pack(pack, False)
            if not original or (original.body, original.verify, original.pins) != (code, verify, method.pins):
                raise ValueError(f"{name} already has these parameters. Supply replaces to change its code.")
            return original, pack.name, None, False
        stamp, _, _ = evolution.extension_target(revit, pack.name, pack.name, params)
        return method, pack.name, stamp, True
    physical = name if not installed else name + "__overload_" + projection_hash(sorted(shape))[:12]
    if name_taken(revit.store, physical):
        raise ValueError(f"Name already taken: {physical}.")
    return method, physical, None, True


def match(pack, row, hosted=False):
    if "set" in row:
        values = row["set"]
        if not isinstance(values, dict):
            raise ValueError("set must be an object of parameter names and values.")
        for key, value in values.items():
            if not key.strip() or not (isinstance(value, (str, int, float)) or
                    isinstance(value, dict) and len(value) == 1 and value.keys() <= {"type", "level", "material"}
                    and all(isinstance(name, str) and name.strip() for name in value.values())):
                raise ValueError(f"Invalid set value for {key}.")
        row = {k: v for k, v in row.items() if k != "set"}
    fields = {p["name"]: p for p in pack.parameters}
    if hosted:
        # Task book 31 M2: the placements are the same data the start pack line shows.
        chosen = cs.placement(pack.name, row)
        if "wall_id" in chosen and row["wall_id"] == 0:
            raise ValueError("wall_id must be positive.")
        for choice in cs.placements(pack.name):
            for key in set(choice) - set(chosen) - {"level_name"}:
                fields.pop(key, None)
        fields.update({key: dict(fields[key], required=True) for key in chosen})
    params = [dict(p, name=k) for k, p in fields.items()]
    target = SimpleNamespace(parameters=params)
    lean_spec.check_params(target, row)
    for p in params:
        key = p["name"]
        if key in row and cs.kind(p).rstrip("?") == "int" and type(row[key]) is int and not -2**31 <= row[key] < 2**31:
            raise ValueError(f"{key} is outside the C# int range.")
    valid, problems, _ = ToolStore._fill_params(target, row)
    if not valid:
        raise ValueError(", ".join(problems))
    return len(params) - len(row)


TABLE_BOOLEANS = {"true": True, "1": True, "yes": True, "false": False, "0": False, "no": False}


def typed_cells(pack, row, hosted, source):
    """Test each overload independently. Only numeric destinations parse table text."""
    if not source and not any(isinstance(v, row_table.Cell) for v in row.values()):
        return row
    numeric = {p["name"]: p["type"] for p in pack.parameters if p["type"] in lean_spec.NUMERIC_TYPES}
    booleans = {p["name"] for p in pack.parameters if p["type"] in lean_spec.BOOLEAN_TYPES}
    if hosted:
        numeric.update(x="double", y="double")
    typed = row.copy()
    for key, raw in row.items():
        if isinstance(raw, row_table.Cell):
            if key in booleans:
                # Task book 31 M2: table cells are text. Other text stays text and is refused by type.
                value = TABLE_BOOLEANS.get(str(raw).strip().casefold(), str(raw))
            else:
                value = row_table.numeric(raw) if key in numeric else str(raw)
        elif source and isinstance(raw, float):
            value = raw
        else:
            continue
        if numeric.get(key) in ("int", "integer") and isinstance(value, float) and value.is_integer():
            value = int(value)
        typed[key] = value
    return typed


def resolve(packs, rows, builtin, source=False):
    chosen = None
    for index, row in enumerate(rows):
        valid, errors = [], []
        for pack in packs:
            try:
                hosted = builtin and pack.name in cs.HOSTED
                fields = SimpleNamespace(name=pack.name, parameters=cs.accepted_fields(pack)) if builtin else pack
                candidate = typed_cells(fields, row, hosted, source)
                score = match(fields, candidate, hosted)
                valid.append((score, pack, candidate))
            except ValueError as exc:
                errors.append(str(exc))
        best = min((score for score, _, _ in valid), default=None)
        found = [(pack, candidate) for score, pack, candidate in valid if score == best]
        if len(found) != 1 or chosen and chosen != found[0][0]:
            shapes = [[(p["name"], p["type"]) for p in (cs.accepted_fields(pack) if builtin else pack.parameters)]
                      for pack in packs]
            why = errors[0] if not found else "ambiguous or mixed overloads"
            raise ValueError(f"Row {index}: {why}. Fields {list(row)}. Overloads: {shapes}")
        chosen, rows[index] = found[0]
    return chosen


def references(method, groups, revit, physical):
    """Resolve unqualified tool calls by arity. Keep declarations out of literal and comment text."""
    included, visiting = {}, set()
    methods = {cs.pascal(k): v for k, v in groups.items()}
    methods.setdefault(method.title, [])

    def visit(item, key):
        if key in visiting:
            raise ValueError(f"Recursive call to {item.title} is not allowed.")
        if key in included or item.builtin:
            return
        visiting.add(key)
        words = list(helpers._code_words(item.body + "\n" + item.verify))
        ends, parents = code_literals.groups(words)
        types = {cs.camel(p["name"]): cs.kind(p) for p in item.parameters}
        for left, right in zip(words, words[1:]):
            if left in ("int", "double", "string", "bool", "long") and right.isidentifier():
                types[right] = left
        for i, word in enumerate(words):
            if word not in methods or i and words[i - 1] in (".", "?.", "new") or words[i + 1:i + 2] != ["("]:
                continue
            end = ends.get(i + 1, i + 2)
            bounds = [i + 1, *(j for j in range(i + 2, end) if words[j] == "," and parents.get(j) == i + 1), end]
            arguments = [words[a+1:b] for a, b in zip(bounds, bounds[1:]) if b > a + 1]

            def accepts(params):
                if len(arguments) > len(params) or any("default" not in p for p in params[len(arguments):]):
                    return False
                for arg, p in zip(arguments, params):
                    if len(arg) == 1 and (t := types.get(arg[0])):
                        expected = cs.kind(p).rstrip("?")
                        if t != expected and not (t == "int" and expected in ("double", "long")):
                            return False
                return True

            if word == method.title and accepts(method.parameters):
                raise ValueError(f"Recursive call to {word} is not allowed.")
            for pack in methods[word]:
                if pack.name == physical or not accepts(pack.parameters):
                    continue
                builtin = revit.pack_origin(pack.name)[0] == "builtin"
                if builtin and pack.name not in CREATING_BUILTINS:
                    continue
                other = cs.from_pack(pack, builtin)
                if not other:
                    raise ValueError(f"Cannot call {word} as an element method.")
                visit(other, pack.name)
                included[pack.name] = other
        visiting.remove(key)

    visit(method, physical)
    return included


def chunks(method, rows, dependencies, document, *, paged=False):
    from revit_harness.read_client import callback
    head, tail = cs.frame(method, dependencies, settings=any(r.get("set") for r in rows))
    overhead = len(callback(head + tail, expected=document, elements=True))
    size, lines = overhead, []
    for row in rows:
        line = cs.initializer(method, row)
        if size + len(line) > CODE_LIMIT or paged and len(lines) >= 128:
            if not lines or overhead + len(line) > CODE_LIMIT:
                raise ValueError("One element exceeds the generated code limit.")
            yield head + "".join(lines) + tail, len(lines)
            size, lines = overhead, []
        size += len(line)
        lines.append(line)
    if lines:
        yield head + "".join(lines) + tail, len(lines)


def bind(args, revit, parsed=None):
    generated = "rows_from" in args
    source = generated and "source" in args["rows_from"]
    if generated == ("rows" in args):
        raise ValueError("Give exactly one of rows and rows_from.")
    rows = parsed.rows if parsed else expand(args["rows_from"]) if generated else args["rows"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= (5000 if generated else 500):
        raise ValueError("Give 1 to 500 rows.")
    if written_code.secret_in((args, rows), current().known_secrets()):
        raise ApiError(422, "secret_in_code", "The request contains a configured key value.")
    groups = families(revit.store.list_tools())
    name = args.get("tool") or args.get("name")
    installed = groups.get(name, [])
    stamp = None
    builtin = publish = False
    looped = True
    harness = "code" not in args and name in builtin_rows.HARNESS
    if harness:
        tool = builtin_rows.HARNESS[name]
        resolve([tool], rows, False, source)
        method, physical, builtin = tool.method, name, True
    elif held := args.get("held"):
        method, physical, publish = cs.from_pack(SavedTool(**held["save"]), False), name, True
        resolve([method], rows, False, source)
    elif "code" in args:
        method, physical, stamp, publish = new_method(args, revit, installed)
        resolve([method], rows, False, source)
        errors = written_code.pack_problems(pack_template(method, ""), method.parameters)
        if errors:
            raise ValueError("; ".join(errors))
    else:
        revit.require_tool_name(name)
        if not installed:
            raise ValueError(f"Unknown tool {name}.")
        builtin = revit.pack_origin(installed[0].name)[0] == "builtin"
        if builtin and name not in CREATING_BUILTINS and not args.get("sibling"):
            raise ValueError(f"{name} is not a creating tool.")
        selected = resolve(installed, rows, builtin, source)
        physical = selected.name
        if selected.validation_errors:
            raise ValueError(", ".join(selected.validation_errors))
        method = cs.from_pack(selected, builtin)
        if builtin and name in cs.MULTIPLE and any(row.get("set") for row in rows):
            method = cs.array_method(selected)
        if not method or builtin and name not in CREATING_BUILTINS:
            if any(row.get("set") for row in rows):
                raise ValueError("set requires a creating function returning the created element or its id.")
            looped = False
            method = cs.Method(name, selected.parameters, selected.code_template, builtin=builtin,
                               category=(selected.validator or {}).get("category", ""),
                               pins=getattr(selected, "uses", {}))
    if not (args.get("batch_entries") or args.get("sibling")):
        lean_spec.check_derived_rows(rows, args.get("derived", []))
    dependencies = references(method, groups, revit, physical) if looped and not harness else {}
    fingerprints = {}
    for key in [*dependencies, *([] if publish else [physical])]:
        if harness and key == physical:
            fingerprints[key] = ["harness", builtin_rows.HARNESS[key].fingerprint]
            continue
        origin, path = revit.pack_origin(key)
        if not path:
            raise ValueError(f"Missing installed tool {key}.")
        fingerprints[key] = [origin, hashlib.sha256(path.read_bytes()).hexdigest()]
    methods = list(dependencies.values())
    identity = projection_hash([method.declaration(), method.verify, [m.declaration() for m in methods],
                                [(h.name, h.version) for h in cs.library(method, methods)]])
    return method, methods, rows, stamp, dict(
        name=name, physical=physical, publish=publish, builtin=builtin, identity=identity, files=fingerprints,
        generated=generated, looped=looped, verifier=bool(method.verify), category=method.category, derived=args.get("derived", []),
        harness=harness, existing=method.existing, **({"run_again": True} if args.get("run_again") else {}),
        notice="code" in args and (not method.parameters or len(rows) == 1 and len(method.body) > 1500))


def recheck(revit, spec):
    plan = spec.elements
    for name, expected in plan["files"].items():
        if expected[0] == "harness":
            if name not in builtin_rows.HARNESS or builtin_rows.HARNESS[name].fingerprint != expected[1]:
                raise ApiError(409, "tool_changed", f"The approved tool {name} changed.")
            continue
        origin, path = revit.pack_origin(name)
        if not path or [origin, hashlib.sha256(path.read_bytes()).hexdigest()] != expected:
            raise ApiError(409, "tool_changed", f"The approved tool {name} changed.")
    if (plan["publish"] and not spec.replacement and name_taken(revit.store, plan["physical"])
            and not same_function(revit, spec.save)):
        raise ApiError(409, "tool_changed", "The name was taken while the card was pending.")
    if spec.replacement:
        evolution.recheck(revit, spec)


async def per_entry(session, reads, plan, rows):
    """Use the original approved pack, preconditions, renderer and validator for a non-method template."""
    revit = current().revit
    name = plan["physical"]
    pack = lean_spec.load_pack(name)
    store = ApprovedPackStore(revit.store, pack)
    plan["entries"] = []
    programs = []
    for index, row in enumerate(rows):
        row = {k: v for k, v in row.items() if k != "set"}
        prepared = await lean_spec.prepare_pack(name, row, name, session, reads=reads, direct=True,
                                                derived=plan["derived"], expect=plan.get("expect"))
        if not prepared.spec_event or prepared.read_tool:
            raise ValueError(f"Row {index}: {prepared.result}")
        code, problems = store.render(name, row)
        if not code or problems:
            raise ValueError(f"Row {index}: {problems}")
        programs.append((code, 1))
        plan["entries"].append((prepared.spec_event["spec"], pack_hash(pack)))
    return programs


async def resolve_choices(method, rows, reads):
    choices = {}
    for index, row in enumerate(rows):
        for p in method.parameters:
            key = p["name"]
            if key not in row or not choice_source(p):
                continue
            try:
                cache = (key, row[key])
                if cache not in choices:
                    choices[cache], _ = lean_spec._match(row[key], await reads.choices(p, supplied=row[key]), key)
                row[key] = choices[cache]
            except (ApiError, ValueError) as exc:
                raise ValueError(f"Row {index}, {key}: {exc}") from None


@dataclass
class ParsedRows:
    rows: list
    skipped: dict
    count_by: list
    reads: Reads
    source: row_mapping.CountSource
    guard: str = ""

    def summary(self):
        return row_mapping.summary(self.rows, self.count_by, self.skipped, self.source)


async def recount(query, directories, payload):
    """A card can wait for approval after its ticket was checked. Never run it on a later revision."""
    try:
        if "rows" in query:
            payload.update(rows=len(query["rows"]), skipped={})
            return
        stamp = Reads(await project_snapshot(fresh=True)).stamp
        if stamp:
            rows, skipped = await row_mapping.generate(query["rows_from"], stamp, directories)
            await source_reads.check_stamp(stamp)
            payload.update(rows=len(rows), skipped=skipped)
    except ApiError as exc:
        if exc.payload["error"] == "no_rows":
            payload.update(rows=0, skipped=exc.payload["skipped"])
    except (ValueError, OverflowError, RecursionError):
        # Preserve the stale-card refusal even if the source has since disappeared.
        return


async def check_typed(cache, method, rows, stamp):
    """Propose a source or one storey in place of the caller's table, where rules.py refuses it in this mode.
    A mode that only hints never reads the model for a proposal."""
    source, levels = (rules.refuses(rule, unattended_code.get()) for rule in ("use_source", "use_levels"))
    if not (cache and (source or levels)):
        return
    integers = {p["name"] for p in method.parameters if p["type"] in ("int", "integer")}
    kind = method.category or builtin_rows.created_category(method.body, method.name) or ""
    params = [p["name"] for p in method.parameters]
    clock = current().clock.monotonic
    start = clock()
    if source and (suggestion := await cache.match(rows, stamp, integers, kind, params)):
        raise ApiError(422, "use_source", "A document source matches these rows. Nothing was written.",
                       rows=len(rows), rows_from=suggestion)
    # Task book 32 N3: storeys that repeat, in what is left of the same 500 ms.
    if levels and (storeys := await cache.storeys(rows, stamp, typed_sources.MATCH_SECONDS - (clock() - start))):
        suggestion, count = storeys
        raise ApiError(422, "use_levels", "These storeys repeat the same rows. Nothing was written.",
                       rows=count, rows_from=suggestion)


async def prepare_rows(args, tickets, queries, directories, cache=None):
    """Return a read-only response or hand a frozen input to the normal approval path."""
    generated = "rows_from" in args
    if generated == ("rows" in args):
        raise ValueError("Give exactly one of rows and rows_from.")
    if generated and "typed_rows_reason" in args:
        raise ValueError("Use typed_rows_reason only with rows.")
    preview, ticket = args.get("preview"), args.get("rows_ticket")
    if preview and ticket or not generated and "code" in args and (preview or ticket):
        raise ValueError("Preview without rows_ticket. For harness_code use rows_from.")
    if not generated and isinstance(args["rows"], list) and not preview:
        ablation.check_size(len(args["rows"]))
    if not (generated or preview or ticket or "count_by" in args):
        return
    if written_code.secret_in(args, current().known_secrets()):
        raise ApiError(422, "secret_in_code", "The request contains a configured key value.")
    keys = args.get("count_by", [])
    inputs = {k: args[k] for k in ("tool", "name", "code", "parameters", "verify", "rows_from", "rows") if k in args}
    # projection_hash sorts object keys, but each's insertion order determines the product order.
    source = args.get("rows_from")
    if isinstance(source, dict):
        for key, group in (("each_order", source), ("cross_order", source.get("cross"))):
            if isinstance(group, dict) and isinstance(group.get("each"), dict):
                inputs[key] = list(group["each"])
    identity = projection_hash(inputs)
    cached = tickets.get(ticket)
    if ticket and (not cached or cached[0] != identity):
        raise ValueError("Invalid rows_ticket for this source, mapping or tool. Preview again.")
    if not directories and not cached and isinstance(source, dict):
        join = source.get("join")
        sources = (source, source.get("cross"), join.get("source") if isinstance(join, dict) else None)
        if any(isinstance(item, dict) and "path" in item for item in sources):
            raise FieldError(row_table.NO_FOLDER, row_table.PATH)
    reads = Reads(await project_snapshot(fresh=True))
    stamp = reads.stamp
    if not stamp and (preview or ticket or generated and isinstance(args["rows_from"], dict)
                      and "source" in args["rows_from"]):
        raise ApiError(503, "unsupported_addin", "Row sources and previews require the document change sequence.")
    changed = bool(cached and not stamp.same_project(cached[1]))
    if cached and not changed:
        _, _, rows, skipped, previous, counts = cached
        rows = deepcopy(rows)
        keys = args.get("count_by", previous)
    else:
        counts = row_mapping.CountSource()
        try:
            rows, skipped = (await row_mapping.generate(args["rows_from"], stamp, directories, cache,
                                                       counts if preview or keys else None)
                             if generated else (args["rows"], {}))
        except ApiError as exc:
            if changed:
                exc.payload["rows_changed"] = True
            raise
    parsed = ParsedRows(rows, skipped, keys, reads, counts)
    if changed:
        tickets.pop(ticket, None)
        await source_reads.check_stamp(stamp)
        return dict(rows=len(parsed.rows), skipped=parsed.skipped, rows_changed=True,
                    text="The document changed. Preview again before executing.")
    if preview:
        method, *_, plan = await asyncio.to_thread(bind, dict(args), current().revit, parsed)
        await resolve_choices(method, parsed.rows, reads)
        await source_reads.check_stamp(stamp)
        summary = parsed.summary()
        document = reads.snapshot.document.get("document_id")
        if not generated and (len(parsed.rows) > 20
                              or cache and cache.typed_total(document, method.name, parsed.rows) > 20):
            if not args.get("typed_rows_reason"):
                await check_typed(cache, method, parsed.rows, stamp)
            if not ablation.skipped("no-context", "rows_typed"):
                summary["rows_typed"] = row_sources.typed_notice(parsed.rows, method.name, brief=unattended_code.get())
        key = secrets.token_urlsafe(24)
        tickets[key] = (identity, stamp, deepcopy(parsed.rows), skipped, keys, counts)
        while len(tickets) > 16:
            tickets.pop(next(iter(tickets)))
        text = f"Previewed {len(parsed.rows)} rows. Nothing written."
        existing, again = await written_earlier(method, plan, parsed.rows, document_key(stamp))
        if again:
            text += " " + again
        if existing:
            shown = written_elements.skipped(dict(list(existing.items())[:EXISTING_SHOWN]))
            summary["existing"] = [{k: v for k, v in item.items() if k != "error"} for item in shown]
            text += (f" This session wrote {len(existing)} of them earlier. They would be left as they are, "
                     "unless run_again: true builds a second copy.")
        return dict(summary, rows_ticket=key, text=text)
    # Previews and counts above write nothing. Every path that writes passes here.
    ablation.check_size(len(parsed.rows))
    if stamp and ("source" in args.get("rows_from", {}) or ticket):
        parsed.guard = identity
        queries[identity] = {k: args[k] for k in ("rows", "rows_from") if k in args}
        while len(queries) > 64:
            queries.pop(next(iter(queries)))
    args["_parsed"] = parsed


async def written_earlier(method, plan, rows, document):
    """Position -> ids of the previewed rows that a write would leave out, and what to say of a row that it would
    write a second time."""
    work = written_code.generalization.get()
    if not work or not document or not written_elements.guarded(plan):
        return {}, None
    client = await current().revit.client()
    tool, table = written_elements.tool_key(plan), work.state.elements
    found, = await table.existing(client, current().writes, document, [(tool, method.parameters, rows)])
    return found, table.again(current().writes.history, document, tool, method.parameters,
                              {i: row for i, row in enumerate(rows) if i not in found}, written_elements.WOULD)


async def propose(args, session, reads=None, *, repair=None):
    revit = current().revit
    if repair is None and "code" in args:
        repair = api_hints.Repair(args)
    args = dict(args)
    parsed = args.pop("_parsed", None)
    bound = await asyncio.to_thread(bind, args, revit, parsed)
    method, dependencies, rows, stamp, plan = bound
    if "code" in args and not (args.get("batch_entries") or args.get("sibling")):
        if reason := args.get("own_function_reason"):
            plan["own_function_reason"] = reason
        elif rules.refuses("use_builtin", unattended_code.get()) and (
                refusal := await asyncio.to_thread(builtin_rows.suggest, method, args, rows, revit)):
            raise refusal
    elif (held := args.get("held")) and held["reason"]:
        plan["own_function_reason"] = held["reason"]
    reads = reads or (parsed.reads if parsed else Reads(await project_snapshot(fresh=True)))
    if not reads.snapshot.fingerprint or not reads.snapshot.document.get("document_id"):
        raise ApiError(503, "revit_unreachable", "Could not identify the active document.")
    document = reads.snapshot.document["document_id"]
    await resolve_choices(method, rows, reads)
    if parsed:
        summary = parsed.summary()
        if "source" not in args.get("rows_from", {}) and not args.get("rows_ticket"):
            # Preserve the original each/pairs single-object fields.
            summary["first_two"], summary["last_two"] = summary.pop("first"), summary.pop("last")
        plan["summary"] = summary
        if parsed.guard:
            await source_reads.check_stamp(reads.stamp)
            plan["rows_guard"] = parsed.guard
    typed = not plan["generated"] and not (args.get("batch_entries") or args.get("sibling"))
    work = written_code.generalization.get()
    if work and not ablation.on("no-context"):
        # Reuse this request's level order for advice. Never read the project just for a hint.
        work.row_snapshot = reads.snapshot
    cache = work.state.source_cache if work else None
    # Task book 31 M5: tables of 12, 16 and 16 rows add up for the same tool on this connection and document.
    if typed and (len(rows) > 20 or cache and cache.typed_total(document, method.name, rows) > 20):
        if reason := args.get("typed_rows_reason"):
            plan["typed_rows_reason"] = reason
        elif work:
            await check_typed(cache, method, rows, reads.stamp)
        if not ablation.skipped("no-context", "rows_typed"):
            plan.setdefault("summary", {})["rows_typed"] = row_sources.typed_notice(
                rows, method.name, brief=unattended_code.get())
    if plan["looped"]:
        programs = await asyncio.to_thread(lambda: list(chunks(method, rows, dependencies, document,
                                                              paged=bool(plan.get("rows_guard")))))
    else:
        plan["expect"] = args.get("expect")
        programs = await per_entry(session, reads, plan, rows)
    for code, size in programs:
        if len(json.dumps(code, ensure_ascii=False).encode()) + 4096 > WIRE_LIMIT:
            raise ValueError("Generated code exceeds the socket request limit.")
        safe, warnings = await asyncio.to_thread(sandbox.review, code)
        if not safe:
            raise ApiError(422, "blocked_code", "; ".join(warnings))
        if not method.builtin and plan["looped"]:
            check = written_code.RenderedCode(helpers.Source(code, ()), [], [])
            regions = {}
            if repair:
                declaration = method.declaration()
                start = code.index(declaration)
                regions["code"] = (start + declaration.index("{\n") + 2, method.body)
                if method.verify:
                    regions["verify"] = (start + len(declaration) + 1 + len(
                        f"bool Verify({method.title}Row row, Element element) {{\n"), method.verify)
            if failure := await written_code._compile(check, client=True, repair=repair, regions=regions):
                if repair and repair.retry(args, failure):
                    return await propose({**repair.original, **repair.corrected}, session, reads, repair=repair)
                return failure
    plan.update(rows=rows, programs=programs, calls=args.get("batch_entries", []))
    shown = "Use installed " + method.name if method.builtin else method.declaration()
    if plan.get("harness"):
        shown = "Use harness row tool " + method.name
    elif method.verify and not method.builtin:
        shown += "\n" + f"bool Verify({method.title}Row row, Element element) {{\n{method.verify}\n}}"
    for other in dependencies:
        shown += "\n" + ("Use installed " + other.name if other.builtin else other.declaration())
    if calls := plan["calls"]:
        plan["siblings"] = {}
        for name in dict.fromkeys(e["tool"] for e in calls):
            entries = [e for e in calls if e["tool"] == name]
            for entry in entries:
                lean_spec.check_derived(entry["params"], entry.get("derived", []))
            if name == method.name:
                continue
            if name in args["readers"]:
                for entry in entries:
                    lean_spec.check_batch_entry(name, entry["params"], entry.get("derived", []))
                continue
            sibling = dict(tool=name, rows=[e["params"] for e in entries], sibling=True,
                           derived=list(dict.fromkeys(k for e in entries for k in e.get("derived", []))),
                           run_again=bool(args.get("run_again")))
            if len(entries) == 1 and entries[0].get("expect"):
                sibling["expect"] = entries[0]["expect"]
            outcome = await propose(sibling, session, reads)
            if not outcome.spec_event:
                return outcome
            other = outcome.spec_event["spec"]
            plan["siblings"][name] = other
            fields = other["elements"]
            plan["builtin"] &= fields["builtin"] and name in CREATING_BUILTINS
            plan["files"].update(fields["files"])
            plan.setdefault("own_identity", plan["identity"])
            plan["identity"] = projection_hash([plan["identity"], fields["identity"]])
            shown += "\n" + other["action"]["code"]
    session.author_template = shown
    description = args["held"]["save"]["description"] if "held" in args else args.get("description")
    saved = SavedTool(name=plan["physical"], description=description or method.title,
                      parameters=method.parameters, uses=method.pins,
                      code_template=pack_template(method, "") if plan["publish"] else shown)
    spec = CodeSpec(task=args.get("task") or method.name, parameters=[], replacement=stamp, save=saved,
                    auto_fixed=repair.changes if repair else [],
                    elements=plan, action=dict(kind="execute_code", code=shown), uses_added=args.get("uses_added", []),
                    snapshot_fingerprint=reads.snapshot.fingerprint, snapshot_document_id=document,
                    snapshot_document_state=reads.stamp, language=session.language or "en")
    if typed and cache is not None:
        cache.add_typed(document, method.name, rows)
    return lean_spec.ToolOutcome({"accepted": True}, spec_event=single_card(spec, {
        "errors": [], "reconcile": {"ready": True}, "run": "confirm", "run_reason": "lean_needs_person"}))


def same_function(revit, saved):
    """Whether the installed function is this one. An earlier run's approval can publish it while a card waits."""
    if revit.pack_origin(saved.name)[0] != "user":
        return False
    installed = revit.store.load(saved.name)
    if not installed or installed.validation_errors:
        return False
    mine, theirs = cs.from_pack(saved, False), cs.from_pack(installed, False)
    return bool(mine and theirs and (mine.declaration(), mine.verify, mine.pins or {})
                == (theirs.declaration(), theirs.verify, theirs.pins or {}))


def held_as(args, revit, saved):
    """Whether harness_code sends the function that is waiting for its review, unchanged."""
    try:
        method, *_ = new_method(dict(args), revit, [])
    except (ApiError, ValueError):
        return False
    held = cs.from_pack(saved, False)
    return not args.get("replaces") and (method.declaration(), method.verify, method.pins or {}) == (
        held.declaration(), held.verify, held.pins or {})


def publishable(summary):
    return bool(summary["ok"]) and summary["state"] != "check"


def finish(revit, spec, summary, document):
    plan, name = spec.elements, spec.save.name
    if plan.get("harness") or not plan["publish"] and revit.pack_origin(name)[0] == "builtin":
        return
    published = None
    if plan["publish"]:
        if not publishable(summary):
            return
        saved = spec.save
        meta, _, rest = saved.code_template.partition("\n")
        facts = json.loads(meta[len(cs.HEADER):])
        facts["category"] = summary["category"]
        saved = saved.model_copy(update={"code_template": cs.HEADER + json.dumps(facts, ensure_ascii=True) + "\n" + rest})
        result = {}
        if spec.replacement:
            stamp = evolution.replace_tool(revit, spec.model_copy(update={"save": saved}), result,
                                           single_use=False, document_id=document)
            published = stamp.file_sha256
        else:
            registry = revit.new_tools
            with registry.file.locked(required=True), pack_lock(revit.store, name):
                if name_taken(revit.store, name) and same_function(revit, spec.save):
                    result["saved"] = True
                else:
                    written_code.install(revit.store, registry, saved, spec.task, result, fixed=False, offsets=None,
                                         size=None, defaults=[], units=[], document_id=document)
                if result.get("saved"):
                    published = hashlib.sha256(revit.store.path_of(name).read_bytes()).hexdigest()
    summary["tool"] = plan["name"]
    if plan["looped"]:
        revit.store.record_usage(name, success=bool(summary["ok"]))
    return published if summary["state"] == "done" else None


def fixed_checks(plan, parts, ok):
    """The row checks that ran on every one of the ``ok`` rows. Entries that run one by one pass through no row
    loop, and a function that returns something else than its element leaves nothing to check."""
    receipts = [part["result"] for part, size in parts if valid_receipt(part.get("result"), size)]
    if not plan["looped"] or not ok or sum(len(data["created"]) for data in receipts) < ok:
        return []
    compared = sum(n for data in receipts if type(n := data.get("compared")) is int)
    return [name for name in cs.fixed_checks(plan["programs"][0][0])
            if name not in ("offsets", "sill") or compared == ok]


def row_records(plan, outcome):
    """Private row outcomes for closing repairs. An array row makes several elements and has no identity.
    A row left out was not written by this call, so it closes nothing."""
    failed = {item["index"] for item in outcome["failed"]}
    existing = {item["index"]: "id" in item for item in outcome.get("existing", ())}
    single = plan["name"] not in cs.MULTIPLE
    ids = iter(outcome["ids"])
    items = []
    for position, row in enumerate(plan["rows"]):
        if existing.get(position):
            continue
        ok = position not in failed
        category = outcome["category"]
        if ok and single and position not in existing:
            category = outcome["categories"].get(next(ids, None)) or category
        items.append(dict(index=position, ok=ok, category=category or None, row=row if single else None))
    return items


def combine(summaries, calls):
    if len(summaries) == 1:
        return summaries[0]
    merged = dict(rows=0, ok=0, failed=[], ids=[], counts={}, seconds=summaries[-1]["seconds"])
    counts = Counter()
    for item in summaries:
        merged["rows"] += item["rows"]
        merged["ok"] += item["ok"]
        counts.update(item["counts"])
        indices = [i for i, e in enumerate(calls) if e["tool"] == item["name"]]
        merged["failed"].extend(dict(row, index=indices[row["index"]]) for row in item["failed"])
        if item.get("existing"):
            merged.setdefault("existing", []).extend(dict(row, index=indices[row["index"]]) for row in item["existing"])
        merged["ids"].extend(item["ids"])
        if item.get("notices"):
            merged.setdefault("notices", []).extend(item["notices"])
        if "looped" in item:
            merged["looped"] = False
    merged["counts"] = dict(counts)
    if summaries[0].get("rows_sample") and summaries[-1].get("rows_sample"):
        merged["rows_sample"] = [summaries[0]["rows_sample"][0], summaries[-1]["rows_sample"][-1]]
    for key in ("rows_ok", "count_ok", "nothing_removed", "nothing_moved", "verified", "verifier"):
        if key in summaries[0]:
            merged[key] = all(item[key] for item in summaries)
    merged["state"] = max((item["state"] for item in summaries), key=("done", "partial", "check").index)
    return merged


def rows_ok(failed):
    return not failed


def count_ok(known, ids, observed, successes):
    # Only journal additions resolved in the guarded read qualify. Membership
    # proves the class lower bound even for mixed types and unnamed categories.
    return known and len(ids) == len(set(ids)) == successes and set(ids) <= observed.keys()


def nothing_removed(known, removed):
    return known and not removed


def nothing_moved(moved):
    return not moved


def verified(failed):
    return all(row["check"] != "verify" for row in failed)


def valid_receipt(data, size):
    if not isinstance(data, dict) or not isinstance(data.get("created"), list) or not isinstance(data.get("failed"), list):
        return False
    if not all(type(key) is int for key in data["created"]):
        return False
    indices = set()
    for item in data["failed"]:
        if (not isinstance(item, dict) or type(item.get("index")) is not int or not 0 <= item["index"] < size
                or not isinstance(item.get("check"), str) or not isinstance(item.get("error"), str)
                or item["index"] in indices):
            return False
        indices.add(item["index"])
    return isinstance(data.get("category") or "", str)


INSTANCE_DEFAULT = ("{key} is set on {types} as the default of new instances. Revit reads it back empty on the type. "
                    "To check it, read it on a placed instance; it needs no second write there.")


def judge(rows, parts, plan, elapsed):
    failed, ids, notices, observed = [], [], [], {}
    category = plan["category"]
    checking = not ablation.skipped("no-row-checks", "row_checks")
    removed = moved = unknown = False
    cursor = 0
    defaults = {}
    for part, size in parts:
        data = part.get("result")
        if not valid_receipt(data, size):
            message = "The row receipt is incomplete. Inspect the changes before retrying."
            notices.append(message)
            data = dict(created=[], failed=[dict(index=i, error=message, check="receipt") for i in range(size)])
            unknown = True
        category = category or data.get("category") or part.get("first_category")
        if isinstance(found := data.get("instanceDefaults"), dict):
            for key, kept in found.items():
                defaults.setdefault(key, []).extend(kept)
        # A row this session wrote earlier is named by its id, without its values.
        failed.extend(dict(item, index=cursor + item["index"], **(
            {} if "id" in item else {"row": rows[cursor + item["index"]]})) for item in data["failed"])
        if not checking:
            ids.extend(data["created"])
            notices.extend(part.get("notices", []))
            cursor += size
            continue
        additions = part.get("addition_ids", {})
        # Historical functions returning an opaque success object have no explicit ID.
        ids.extend(data["created"] or [key for key, value in additions.items() if value == category])
        observed.update(additions)
        for removed_id in part.get("deleted_ids", ()):
            observed.pop(removed_id, None)
        unknown |= "additions" not in part
        removed |= bool(part.get("classes", {}).get("removed"))
        moved |= bool(part.get("moved"))
        notices.extend(part.get("notices", []))
        cursor += size
    for key, kept in defaults.items():
        if kept := [i for i in kept if i in ids]:
            notices.append(INSTANCE_DEFAULT.format(key=key, types=written_elements.several("type", kept)))
    # Only a named kind that Revit already has, or a row this session wrote earlier, gives this check.
    existing = [{k: v for k, v in item.items() if k != "error"} if "id" in item else item
                for item in failed if item["check"] == "exists"]
    failed = [item for item in failed if item["check"] != "exists"]
    ok = len(rows) - len(failed) - len(existing)
    # An array row returns several ids, looped or run as its own pack. Each returned id must be a
    # live journal addition, and each successful row must have returned at least one.
    expected = max(len(ids), ok) if plan.get("builtin") and plan["name"] in cs.MULTIPLE else ok
    categories = {}
    for key in set(ids) & observed.keys():
        kind = observed[key]
        categories[key] = kind if kind.startswith("OST_") else category or kind
    if checking:
        checks = dict(rows_ok=rows_ok(failed), count_ok=count_ok(not unknown, ids, observed, expected),
                      nothing_removed=nothing_removed(not unknown, removed), nothing_moved=nothing_moved(moved),
                      verified=verified(failed))
        state = "done" if all(checks.values()) else "partial" if sum(checks.values()) == 4 and failed else "check"
    else:
        categories = dict.fromkeys(ids, category) if category else {}
        checks = {}
        state = "partial" if failed else "done"
    counts = Counter(categories.values())
    summary = dict(name=plan["name"], rows=len(rows), ok=ok, failed=failed, ids=ids, category=category, categories=categories,
                   counts=dict(counts) or ({category: 0} if category else {}), seconds=round(elapsed, 3),
                   verifier=checking and plan["verifier"], state=state, **checks)
    if not plan["looped"]:
        summary["looped"] = False
    if existing:
        summary["existing"] = existing
    if plan["generated"]:
        summary.update(first=rows[0], last=rows[-1])
    if rows and not (len(existing) == len(rows) and "id" in existing[0]):
        # Task book 30 L4: the first and last row as written, so no preview is needed to check them.
        summary["rows_sample"] = [rows[0], rows[-1]] if len(rows) > 1 else [rows[0]]
    summary.update(plan.get("summary", {}))
    if unknown and checking:
        notices.append("The document journal could not confirm this change.")
    if notices:
        summary.update(notices=notices)
    return summary
