"""The model and conversation policy for each host role."""
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal

from revit_harness import handoffs
from revit_harness.names import ANALYST, CHAT_ROLES, INHERITS, LOOKER, OPTIMIZER, PLANNER, REVIEWER, SCOUT, SUPERVISOR


@dataclass(frozen=True)
class RoleSpec:
    name: str
    package_role: str | None
    tools: Mapping[str, tuple[str, ...]] | tuple[str, ...]
    output: Literal["text", "json"]
    parse: Callable | None
    max_rounds: int  # Tool rounds before the final answer, excluding any JSON repair.
    stream: bool
    keeps_history: bool
    inherits: str | None


REGISTRY = {spec.name: spec for spec in (
    RoleSpec(ANALYST, package_role=ANALYST,
             tools=(), output="json", parse=handoffs.parse_routing, max_rounds=0,
             stream=False, keeps_history=False, inherits=INHERITS.get(ANALYST)),
    RoleSpec(PLANNER, package_role=PLANNER,
             tools=handoffs.ROUTE_TOOLS, output="text", parse=None, max_rounds=8,
             stream=True, keeps_history=True, inherits=INHERITS.get(PLANNER)),
    RoleSpec(SUPERVISOR, package_role=SUPERVISOR,
             tools=handoffs.SUPERVISOR_TOOLS, output="json", parse=handoffs.parse_verdict,
             max_rounds=handoffs.SUPERVISOR_TOOL_ROUNDS, stream=False, keeps_history=False, inherits=INHERITS.get(SUPERVISOR)),
    # The optimizer is used outside chat.
    RoleSpec(OPTIMIZER, package_role=None, tools=(), output="json", parse=None,
             max_rounds=0, stream=False, keeps_history=False, inherits=INHERITS.get(OPTIMIZER)),
    RoleSpec(REVIEWER, package_role=REVIEWER, tools=(), output="json", parse=handoffs.parse_review,
             max_rounds=0, stream=False, keeps_history=False, inherits=INHERITS[REVIEWER]),
    RoleSpec(SCOUT, package_role=SCOUT, tools=handoffs.SCOUT_TOOLS, output="json",
             parse=handoffs.parse_scout, max_rounds=4, stream=False, keeps_history=False, inherits=INHERITS[SCOUT]),
    RoleSpec(LOOKER, package_role=LOOKER, tools=(), output="text", parse=None,
             max_rounds=0, stream=False, keeps_history=False, inherits=INHERITS[LOOKER]),
)}

ROLES = CHAT_ROLES
