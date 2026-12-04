"""OpenAI-compatible tool descriptions for the role registry."""
from revit_bridge import list_host_functions


PROPOSE_SPEC = "propose_spec"

# The workbench page, where a person tries code and saves it as a tool. The host's
# line in the system prompt (revit_harness.spec.WORKBENCH_LINE) and the code_not_offered
# verdict both name it.
WORKBENCH_PATH = "/capabilities/authoring"
WORKBENCH_LINK = f"[workbench]({WORKBENCH_PATH})"
CODE_NOT_OFFERED = "code_not_offered"
CODE_NOT_OFFERED_MESSAGE = (
    "This host runs only saved tools: it never runs code the model writes, so an execute_code "
    "spec is not shown to the designer. Propose a run_tool spec with a tool from list_tools. If "
    "no saved tool fits, write no code: tell the designer that no tool here does this, describe "
    f"in one sentence the tool they would need, and that a new one can be made in the {WORKBENCH_LINK}."
)

# OpenAI-compatible function definitions; the descriptions are the MCP tools' own.
TOOL_DEFINITIONS: list[dict] = [
    {"type": "function", "function": {
        "name": "get_project_snapshot",
        "description": "Read-only picture of the open Revit model: document, units, active view, "
                       "levels, grids, selection, links, phases and the family types of the given "
                       "categories (default: walls, structural columns/framing, floors, doors, "
                       "windows). Partial failures are listed in warnings; fingerprint identifies "
                       "the model state for reconcile.",
        "parameters": {"type": "object", "properties": {
            "categories": {"type": "array", "items": {"type": "string"},
                           "description": "OST_* category names whose family types to list"},
        }},
    }},
    {"type": "function", "function": {
        "name": "query",
        "description": "Read-only model query, no confirmation needed. kinds: levels, grids, "
                       "family_types (args.categories), elements (args.category, args.limit<=200), "
                       "selection, view_elements (args.limit<=200), units, counts (args.categories), "
                       "links (every linked model instance: id, name, loaded, document_title, "
                       "origin_mm, rotated), type_categories (the categories that have types, with "
                       "counts). args.link_id - the id of a loaded link from kind links - makes "
                       "levels, family_types, elements, counts and type_categories read that linked "
                       "model: the reply is in the link's own coordinates and carries the link's "
                       "origin and rotation; the element, level and type ids in it belong to the "
                       "linked file and must never be passed to a tool that acts on the open model.",
        "parameters": {"type": "object", "properties": {
            "kind": {"type": "string"},
            "args": {"type": "object", "description": "arguments of the kind, see the description"},
        }, "required": ["kind"]},
    }},
    {"type": "function", "function": {
        "name": "list_tools",
        "description": "The capability packs of this host, as a list of {name, description, version, "
                       "parameters: [{name, type, source, required, unit?}], preconditions, "
                       "validator, used}. Check here before drafting a spec.",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "get_tool_choices",
        "description": "Query Revit for the dynamic parameter choices of a capability pack: "
                       "{param_name: [{label, value}, ...]} for parameters that need selection "
                       "(levels, family types, elements).",
        "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
    }},
    {"type": "function", "function": {
        "name": "missing_params",
        "description": "The questions still open for a capability pack: one per required parameter "
                       "not in known ({name: value}), with the real options (levels, family types) "
                       "from the snapshot (pass the one from get_project_snapshot, or omit it and "
                       "the host takes one). Returns a list of {id, param, text, why, options, "
                       "allow_other}.",
        "parameters": {"type": "object", "properties": {
            "tool": {"type": "string"},
            "known": {"type": "object"},
            "snapshot": {"type": "object"},
            "language": {"type": "string", "description": "zh (default) or en"},
        }, "required": ["tool"]},
    }},
    {"type": "function", "function": {
        "name": "reconcile",
        "description": "Check a draft TaskSpec against the model: values that do not exist (levels, "
                       "family types), missing parameters as questions, readings the designer must "
                       "confirm (units, range words), a stale snapshot. Pass the snapshot from "
                       "get_project_snapshot, or omit it and the host takes one. Returns "
                       "{conflicts, questions, interpretations_required, ready}.",
        "parameters": {"type": "object", "properties": {
            "spec": {"type": "object"},
            "snapshot": {"type": "object"},
        }, "required": ["spec"]},
    }},
    {"type": "function", "function": {
        "name": PROPOSE_SPEC,
        "description": "Propose the TaskSpec to the designer: the host validates and reconciles it, "
                       "shows the spec card in its interface and answers {accepted, errors, "
                       "reconcile}. accepted is true only with no errors and reconcile.ready; "
                       "otherwise fix the spec or ask the designer, then propose again. "
                       "Ask the designer to click a write card. A declared built-in reader returns its result "
                       "here. Omit step_id for a supporting read and continue with its result.",
        "parameters": {"type": "object", "properties": {"spec": {"type": "object"},
                       "step_id": {"type": "string", "description": "Identify the first unfinished step. A reader completes it only when the step explicitly names that reader. Omit for supporting reads."}},
                       "required": ["spec"]},
    }},
    {"type": "function", "function": {
        "name": "ask_designer",
        "description": "End this turn with questions in this reply. Use choices grounded in facts "
                       "already read. Ask all outstanding questions together.",
        "parameters": {"type": "object", "required": ["questions"],
                       "properties": {"questions": {"type": "array", "minItems": 1, "maxItems": 4, "items": {
                           "type": "object", "required": ["id", "text", "options"],
                           "properties": {
                               "id": {"type": "string", "minLength": 1, "maxLength": 100},
                               "text": {"type": "string", "minLength": 1, "maxLength": 500},
                               "allow_other": {"type": "boolean"},
                               "multiple": {"type": "boolean"},
                               "options": {"type": "array", "minItems": 2, "maxItems": 6, "items": {
                                   "type": "object", "required": ["value", "label"],
                                   "properties": {
                                       "value": {"type": "string", "minLength": 1, "maxLength": 500},
                                       "label": {"type": "string", "minLength": 1, "maxLength": 500},
                                   },
                               }},
                           },
                       }}}},
    }},
    {"type": "function", "function": {
        "name": "set_plan",
        "description": "For a request requiring two or more executions, set the plan before the first card. "
                       "Continue this turn with the first unfinished step. Form answers and earlier step results "
                       "remain valid throughout the plan. Use created element ids in later specs. Revise unfinished "
                       "steps as requested, omitting unwanted unfinished steps to skip them. Preserve completed steps.",
        "parameters": {"type": "object", "required": ["steps"], "properties": {"steps": {
            "type": "array", "maxItems": 8, "items": {"type": "object", "required": ["id", "title"],
            "properties": {"id": {"type": "string"}, "title": {"type": "string"}, "tool": {"type": "string"}}}}}},
    }},
]

TOOL_DEFINITIONS.append({"type": "function", "function": {
    "name": "ask_selection", "description": "Ask the designer to select elements. The host immediately observes their normal selection in Revit.",
    "parameters": {"type": "object", "additionalProperties": False, "required": ["prompt", "mode"],
                   "properties": {"prompt": {"type": "string"},
                                  "mode": {"type": "string", "enum": ["single", "multiple", "box"]},
                                  "category": {"type": "string", "description": "BuiltInCategory such as OST_Walls"}}},
}})
for descriptor in list_host_functions():
    params = descriptor["parameters"]
    TOOL_DEFINITIONS.append({"type": "function", "function": {
        "name": descriptor["name"], "description": descriptor["description"],
        "parameters": {"type": "object", "additionalProperties": False,
                       "properties": {p["name"]: {"type": p["type"]} for p in params},
                       "required": [p["name"] for p in params if p["required"]]},
    }})

TOOL_DEFINITIONS.append({"type": "function", "function": {
    "name": "use_workflow",
    "description": "Use a saved workflow from list_tools. Supply only inputs the designer gave. "
                   "The host asks for missing inputs and builds each card from the saved steps.",
    "parameters": {"type": "object", "additionalProperties": False, "required": ["name", "inputs"],
                   "properties": {"name": {"type": "string"}, "inputs": {"type": "object"}}},
}})
TOOL_NAMES = frozenset(t["function"]["name"] for t in TOOL_DEFINITIONS)
