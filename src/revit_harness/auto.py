"""Exclusions and execution budget for unattended structured calls."""
import os
from collections.abc import Mapping
from dataclasses import dataclass, field

from revit_bridge.capabilities import ToolStore

from revit_harness.config_file import ConfigError


@dataclass(frozen=True)
class Policy:
    excluded: frozenset[str] = frozenset({"delete_elements", "delete_selected", "delete_elements_by_category"})
    max_steps: int = 8

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ, *, store=None):
        # Hidden packs were validated at startup. A call to one follows the unknown-name path.
        hidden = getattr(store, "hidden_names", frozenset())
        extra = {s.strip().casefold() for s in env.get("AUTO_RUN_EXCLUDE", "").split(",") if s.strip()}
        extra -= hidden
        if extra and extra - {tool.name.casefold() for tool in (store or ToolStore()).list_tools()}:
            raise ConfigError("AUTO_RUN_EXCLUDE contains an unknown tool")
        try:
            limit = int(env.get("AUTO_RUN_MAX_STEPS", "").strip() or 8)
        except ValueError:
            raise ConfigError("AUTO_RUN_MAX_STEPS must be an integer") from None
        if not 1 <= limit <= 20:
            raise ConfigError("AUTO_RUN_MAX_STEPS must be from 1 to 20")
        return cls((cls.excluded | extra) - hidden, limit)


@dataclass
class ExecutionBudget:
    limit: int
    used: int = 0
    reserved: int = field(default=0, init=False)

    @property
    def exhausted(self):
        return self.used >= self.limit

    def covers(self, count):
        return self.used + count <= self.limit

    def reserve(self, count=1):
        if not self.covers(count):
            return False
        self.used += count
        self.reserved += count
        return True

    def settle(self, count, spent):
        self.reserved -= count
        self.used -= count - spent

    def renew(self):
        self.used = self.reserved
