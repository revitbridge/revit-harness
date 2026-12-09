"""Startup configuration for named chat harnesses."""
import re
from dataclasses import dataclass, field
from pathlib import Path

from revit_harness.config_file import ConfigError, ENTRY_NAME, entry_label, read_config_file, shown_field


LEAN = "lean"
LEAN_MAX_CALLS = 4
PROFILE_NAME = re.compile(r"[a-z0-9_]{1,32}")


@dataclass(frozen=True)
class Budget:
    model_calls: int | None = None
    seconds: int | None = None


@dataclass(frozen=True)
class HarnessProfile:
    name: str
    base: str
    model: str | None = None
    budget: Budget = Budget()
    write_code: bool = True  # written code may run at all; the entry decides whether the planner writes it


BUILTINS = {LEAN: HarnessProfile(LEAN, LEAN, budget=Budget(model_calls=LEAN_MAX_CALLS))}


@dataclass(frozen=True)
class Harness:
    profiles: dict[str, HarnessProfile] = field(default_factory=dict)
    default: str | None = None

    def profile(self, name: str) -> HarnessProfile:
        return self.profiles[name] if name in self.profiles else BUILTINS[name]


def _mapping(value, prefix: str, fields: tuple[str, ...], problems: list[str]) -> dict:
    if not isinstance(value, dict):
        problems.append(f"{prefix}: must be a mapping")
        return {}
    for key in value:
        if key not in fields:
            problems.append(f"{prefix}: {shown_field(key)} is not a field here (only {', '.join(fields)})")
    return value


def _profile(name: str, prefix: str, raw, problems: list[str]) -> HarnessProfile:
    data = _mapping(raw, prefix, ("base", "model", "budget", "write_code"), problems)
    base = data.get("base")
    if "base" not in data:
        problems.append(f"{prefix}.base: missing")
    elif base != LEAN:
        problems.append(f"{prefix}.base: only lean exists")
    model = data.get("model")
    if "model" in data and not (isinstance(model, str) and ENTRY_NAME.fullmatch(model)):
        problems.append(f"{prefix}.model: must name a model entry")

    if "write_code" in data and type(data["write_code"]) is not bool:
        problems.append(f"{prefix}.write_code: must be true or false")
    budget = _mapping(data.get("budget", {}), f"{prefix}.budget", ("model_calls", "seconds"), problems)
    for key, low, high in (("model_calls", 1, LEAN_MAX_CALLS), ("seconds", 10, 1800)):
        if key in budget and (type(budget[key]) is not int or not low <= budget[key] <= high):
            problems.append(f"{prefix}.budget.{key}: must be a whole number from {low} to {high}")
    return HarnessProfile(name, base, model, Budget(budget.get("model_calls"), budget.get("seconds")),
                          data.get("write_code") is not False)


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
