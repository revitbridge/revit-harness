"""Static advice for code authors. Guides never contribute executable source."""
from pathlib import Path
from typing import Annotated

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from revit_harness import helpers, rules as rule_table


Line = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, pattern=r"^[^\r\n\x85\u2028\u2029]+$")]


class Guide(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    name: str = Field(pattern=r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
    summary: Line = Field(max_length=160)
    when: list[Line]
    rules: list[Annotated[Line, Field(max_length=240)]] = Field(min_length=1, max_length=12)
    # Task book 30 L1: one short form per rule for the start pack. Never sent with the full rules.
    short: list[Annotated[Line, Field(max_length=110)]] = Field(default_factory=list, max_length=12)
    helpers: list[Line]
    example: str | None = Field(None, min_length=1, max_length=1500)
    version: int = Field(ge=1)

    @model_validator(mode="before")
    @classmethod
    def from_table(cls, data):
        """``rules_from: <group>`` takes both forms of the rules from rules.py. The loaded record has the usual shape."""
        if not isinstance(data, dict) or "rules_from" not in data:
            return data
        data = dict(data)
        group = data.pop("rules_from")
        if data.keys() & {"rules", "short"}:
            raise ValueError("Give rules or rules_from, not both")
        if not isinstance(group, str) or group not in rule_table.GROUPS:
            raise ValueError(f"Unknown rule group {group}")
        return dict(data, rules=rule_table.lines(group), short=rule_table.lines(group, short=True))

    @model_validator(mode="after")
    def check_helpers(self):
        if self.name in ("defaults", "planning", "stages"):
            if self.when:
                raise ValueError(f"The {self.name} guide is only read on request")
        elif not self.when:
            raise ValueError("Missing guide trigger phrases")
        if self.short and len(self.short) != len(self.rules):
            raise ValueError("Give one short form per rule")
        if len(set(self.helpers)) != len(self.helpers):
            raise ValueError("Repeated helper name")
        for name in self.helpers:
            if name not in helpers.catalogue.latest:
                raise ValueError(f"Unknown helper {name}")
        return self

    def row(self, full=False):
        row = dict(kind="guide", name=self.name, summary=self.summary)
        if full:
            row.update(self.model_dump(exclude_none=True, exclude={"short"}))
            row["signatures"] = {n: helpers.catalogue.latest[n].signature for n in self.helpers}
        return row


class Stage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    id: Line
    categories: list[Line]
    needs: list[Line]
    source: Line | None = None
    done: Line = "checked"


class StageGuide(Guide):
    stages: list[Stage]
    source_needs: dict[Line, list[Line]]

    @model_validator(mode="after")
    def ordered(self):
        seen = set()
        for stage in self.stages:
            if stage.id in seen or not seen.issuperset(stage.needs) or stage.done not in ("checked", "summary"):
                raise ValueError(f"Invalid stage {stage.id}")
            seen.add(stage.id)
        if any(not seen.issuperset(needs) for needs in self.source_needs.values()):
            raise ValueError("Unknown source prerequisite")
        return self


def load(directory: Path):
    items = {}
    for path in sorted(directory.glob("*.yaml")):
        try:
            model = StageGuide if path.stem == "stages" else Guide
            guide = model.model_validate(yaml.load(path.read_text(encoding="utf-8"), Loader=helpers._Loader))
            if guide.name in items:
                raise ValueError(f"Duplicate guide {guide.name}")
            if path.stem != guide.name:
                raise ValueError(f"Filename does not match guide {guide.name}")
            items[guide.name] = guide
        except (ValueError, yaml.YAMLError) as exc:
            raise ValueError(f"Invalid guide {path.name}: {exc}") from exc
    if not items:
        raise ValueError("Empty guide catalogue")
    return items


catalogue = load(Path(__file__).parent)
# Only unattended chat uses the map. Keep the ordinary guide catalogue stable.
stage_map = catalogue.pop("stages")


def advice(task):
    from revit_harness.packs import ranked_tools

    hits = ranked_tools((g for g in catalogue.values() if g.when), task, triggers_only=True).matches
    if not hits:
        return ""
    guide = hits[0]
    return (f"\nGuide {guide.name}\n" + "\n".join(guide.rules)
            + "\nBase helpers: " + ", ".join(guide.helpers) + "."
            + ("\n" + guide.example if guide.example else ""))
