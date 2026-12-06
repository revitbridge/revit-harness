"""Startup configuration for named chat harnesses."""
import re
from dataclasses import dataclass, field
from pathlib import Path

from revit_harness.config_file import ConfigError, ENTRY_NAME, entry_label, read_config_file, shown_field
from revit_harness.names import (
    ALL_ROLES, CHAT_ROLES, EXTRA_ROLES, IMPLEMENTED_EXTRA_ROLES, PLANNER, REVIEWER, SCOUT, SUPERVISOR,
)

SINGLE, ROLES, ROLES_ANALYST, LEAN = "single", "roles", "roles_analyst", "lean"
LEAN_MAX_CALLS = 4
BASE_ROLES = {SINGLE: (), ROLES: (PLANNER, SUPERVISOR), ROLES_ANALYST: CHAT_ROLES, LEAN: (PLANNER,)}
CHAT_MODES = tuple(BASE_ROLES)
AUTO = "auto"
REQUEST_MODES = (AUTO, *CHAT_MODES)
RESERVED_PROFILE_NAMES = (*REQUEST_MODES, "mixed")
PROFILE_NAME = re.compile(r"[a-z0-9_]{1,32}")


@dataclass(frozen=True)
class Budget:
    model_calls: int | None = None
    seconds: int | None = None


@dataclass(frozen=True)
class HarnessProfile:
    name: str
    base: str
    roles: tuple[str, ...] = ()
    escalate: dict[str, str] = field(default_factory=dict)
    budget: Budget = Budget()

    @property
    def model_roles(self):
        return (PLANNER,) if self.base == LEAN else ALL_ROLES


BUILTINS = {name: HarnessProfile(name, name) for name in CHAT_MODES}
BUILTINS[LEAN] = HarnessProfile(LEAN, LEAN, budget=Budget(model_calls=LEAN_MAX_CALLS))


@dataclass(frozen=True)
class Harness:
    profiles: dict[str, HarnessProfile] = field(default_factory=dict)
    default: str | None = None

    def profile(self, name: str) -> HarnessProfile:
        return self.profiles[name] if name in self.profiles else BUILTINS[name]

    def features(self) -> dict:
        return {"profiles": [{"name": p.name, "base": p.base, "roles": list(p.roles)}
                             for p in self.profiles.values()], "roles": list(ALL_ROLES)}


def _mapping(value, prefix: str, fields: tuple[str, ...], problems: list[str], *, allowed: str = "only") -> dict:
    if not isinstance(value, dict):
        problems.append(f"{prefix}: must be a mapping")
        return {}
    for key in value:
        if key not in fields:
            problems.append(f"{prefix}: {shown_field(key)} is not a field here ({allowed} {', '.join(fields)})")
    return value


def _profile(name: str, prefix: str, raw, problems: list[str]) -> HarnessProfile:
    data = _mapping(raw, prefix, ("base", "roles", "escalate", "budget"), problems)
    base = data.get("base")
    if "base" not in data:
        problems.append(f"{prefix}.base: missing")
    elif base not in CHAT_MODES:
        problems.append(f"{prefix}.base: must be one of {', '.join(CHAT_MODES)}")

    enabled = []
    switches = _mapping(data.get("roles", {}), f"{prefix}.roles", EXTRA_ROLES, problems)
    for role in EXTRA_ROLES:
        value = switches.get(role, False)
        path = f"{prefix}.roles.{role}"
        if type(value) is not bool and value not in ("on", "off"):
            problems.append(f"{path}: must be on or off")
        elif value is True or value == "on":
            enabled.append(role)
            if role == SCOUT and base != ROLES_ANALYST:
                problems.append(f"{path}: requires base roles_analyst")
            elif base in (SINGLE, LEAN):
                problems.append(f"{path}: requires a base with roles")
            if role not in IMPLEMENTED_EXTRA_ROLES:
                problems.append(f"{path}: this version does not run that role yet")

    escalation_roles = (*CHAT_ROLES, REVIEWER, SCOUT)  # Roles with a retry or JSON repair.
    entries = _mapping(data.get("escalate", {}), f"{prefix}.escalate", escalation_roles, problems,
                       allowed="only roles with a repair or retry:")
    if "escalate" in data and base in (SINGLE, LEAN):
        problems.append(f"{prefix}.escalate: not allowed with base {base}")
    escalate = {}
    for role in escalation_roles:
        if role not in entries:
            continue
        entry = entries[role]
        if isinstance(entry, str) and ENTRY_NAME.fullmatch(entry):
            escalate[role] = entry
        else:
            problems.append(f"{prefix}.escalate.{role}: must name a library entry (1-32 letters, digits, '.', '_' or '-')")

    budget = _mapping(data.get("budget", {}), f"{prefix}.budget", ("model_calls", "seconds"), problems)
    for key, low, high in (("model_calls", 1, LEAN_MAX_CALLS if base == LEAN else 200), ("seconds", 10, 1800)):
        if key in budget and (type(budget[key]) is not int or not low <= budget[key] <= high):
            problems.append(f"{prefix}.budget.{key}: must be a whole number from {low} to {high}")
    return HarnessProfile(name, base, tuple(enabled), escalate, Budget(budget.get("model_calls"), budget.get("seconds")))


def parse_harness(data, path: Path) -> Harness:
    problems: list[str] = []
    root = _mapping(data, "top level", ("profiles", "default"), problems)
    profiles = {}
    if "profiles" not in root:
        problems.append("profiles: missing")
    elif not isinstance(root["profiles"], dict):
        problems.append("profiles: must be a mapping of names to profiles")
    else:
        for i, (name, raw) in enumerate(root["profiles"].items(), 1):
            if not isinstance(name, str) or not PROFILE_NAME.fullmatch(name):
                problems.append(f"profiles: the name of profile {i} must be 1-32 lowercase ASCII letters, digits or '_'")
            elif name in RESERVED_PROFILE_NAMES and not (name == LEAN and isinstance(raw, dict) and raw.get("base") == LEAN):
                problems.append(f"profiles: the name of profile {i} is reserved")
            else:
                profiles[name] = _profile(name, f"profiles.{entry_label(name, i)}", raw, problems)
    default = root.get("default")
    if "default" in root and not (isinstance(default, str) and (default in profiles or default == LEAN)):
        problems.append("default: must name a profile under profiles")
    if problems:
        shown = problems[:20] + ([f"... and {len(problems) - 20} more"] if len(problems) > 20 else [])
        raise ConfigError(f"harness file {path}: " + "; ".join(shown))
    return Harness(profiles, default)


def load_harness(path: Path, *, explicit: bool = False) -> Harness:
    return read_config_file(path, "harness", explicit, parse_harness,
                            missing_hint="create it (see harness.example.yml) or omit --harness") or Harness()
