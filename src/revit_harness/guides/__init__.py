"""Static advice for code authors. Guides never contribute executable source."""
from pathlib import Path
from typing import Annotated

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from revit_harness import helpers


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

    @model_validator(mode="after")
    def check_helpers(self):
        if self.name in ("defaults", "planning"):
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


def load(directory: Path):
    items = {}
    for path in sorted(directory.glob("*.yaml")):
        try:
            guide = Guide.model_validate(yaml.load(path.read_text(encoding="utf-8"), Loader=helpers._Loader))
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


def advice(task):
    from revit_harness.packs import ranked_tools

    hits = ranked_tools((g for g in catalogue.values() if g.when), task, triggers_only=True).matches
    if not hits:
        return ""
    guide = hits[0]
    return (f"\nGuide {guide.name}\n" + "\n".join(guide.rules)
            + "\nBase helpers: " + ", ".join(guide.helpers) + "."
            + ("\n" + guide.example if guide.example else ""))
