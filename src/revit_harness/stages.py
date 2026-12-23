"""Unattended building advice from the existing report and model observations."""
from collections import Counter, OrderedDict
import csv
from io import StringIO
from dataclasses import dataclass, field

from pydantic import BaseModel, Field, model_validator

from revit_harness import built, builtin_rows, element_source, guides, repeat_builds, row_sources, start_pack
from revit_harness.cards import compact

MAP = {s.id: s for s in guides.stage_map.stages}
KINDS = {c: s.id for s in MAP.values() for c in s.categories}
ALIASES = {name.removesuffix("s"): name for name in MAP}
ALIASES.update({c.removeprefix("OST_").lower(): name for c, name in KINDS.items()})


class Target(BaseModel, extra="forbid"):
    stage: str | None = None
    kind: str | None = None
    count: int | None = Field(None, ge=0, strict=True)

    @model_validator(mode="after")
    def known(self):
        if bool(self.stage) == bool(self.kind) or self.name not in MAP:
            raise ValueError("Give one stage or kind from the stage map.")
        return self

    @property
    def name(self):
        key = self.stage or self.kind or ""
        return KINDS.get(key, ALIASES.get(key.lower(), key.lower()))


def creators(tools):
    """Take categories, required fields and placement alternatives from the live creating table."""
    return {t.name: (builtin_rows.creates(t), builtin_rows.row_fields(t)) for t in tools}


def preferred(catalogue, stage, category=None):
    categories = [category] if category else MAP[stage].categories
    for cat in categories:
        names = [name for name, (kind, _) in catalogue.items() if kind == cat]
        if names:
            return next((name for name in names if name.endswith(("_on_wall", "_by_points"))
                         and stage in ("doors", "windows", "floors")), names[0])


def default_call(catalogue, tool):
    category, fields = catalogue[tool]
    stage = MAP[KINDS[category]]
    source = stage.source
    if not source:
        text = {"levels": "name,elevation\nL1,0\nL2,3500", "grids": "name,start_x,start_y,end_x,end_y\nA,0,0,0,6000",
                "materials": "name\nConcrete", "types": "category,name\nOST_Doors,D900"}[stage.id]
        form = dict(source="table", text=text, map={key: key for key in text.splitlines()[0].split(",")})
    elif stage.id == "columns":
        form = start_pack.EXAMPLES[0]["harness_call"]["rows_from"]
    else:
        _, _, _, _, args, mapping = row_sources.SOURCES[source]
        form = dict(source=source, **args, map=dict(mapping))
        if stage.id == "beams":
            form["map"]["type_name"] = {"value": "B300"}
        if stage.id == "windows":
            form["map"]["type_name"] = {"value": "W1200"}
    required = {name for name in fields if not name.endswith("?")}
    if required <= form["map"].keys():
        return dict(tool=tool, rows_from=form)


def example(catalogue, tool, winners):
    """Construct a fresh example, never the winning caller's coordinates, names or text."""
    category, fields = catalogue[tool]
    default = default_call(catalogue, tool)
    winner = winners.get(category)
    if not default or not winner or winner["tool"] not in (tool, "own function"):
        return default, "default"
    style = winner["form"]
    spec = default["rows_from"]
    if style == spec["source"]:
        return default, "experience"
    if style in row_sources.SOURCES and style != "table":
        _, _, _, name, args, mapping = row_sources.SOURCES[style]
        if name == tool and set(mapping) <= {f.rstrip("?") for f in fields}:
            return dict(tool=tool, rows_from=dict(source=style, **args, map=mapping)), "experience"
        return default, "default"
    if spec["source"] == "table":
        values = next(csv.DictReader(StringIO(spec["text"])))
        for k in ("start_x", "start_y", "end_x", "end_y", "elevation"):
            if k in values:
                values[k] = int(values[k])
    else:
        sample = dict(x=1000, y=2000, wall_x=3000, wall_y=0, start_x=0, start_y=0, end_x=6000,
                      end_y=0, level="L1", next_level="L2", points="0,0;6000,0;6000,4500;0,4500")
        values = {k: v["value"] if isinstance(v, dict) else sample[v] for k, v in spec["map"].items()}
    if style == "typed":
        return dict(tool=tool, rows=[values]), "experience"
    if style == "single" and tool not in builtin_rows.HARNESS and tool not in element_source.HOSTED:
        return dict(tool=tool, params=values), "experience"
    if style == "generated":
        return dict(tool=tool, rows_from={"with": values}), "experience"
    if style in ("table", "table crossed"):
        mapping = {}
        cross = {}
        if style == "table crossed" and "level_name" in values:
            cross["cross"] = {"source": "levels"}
            del values["level_name"]
            mapping["level_name"] = "level"
            if "top_level_name" in values:
                del values["top_level_name"]
                cross["cross"]["pairs"] = True
                mapping["top_level_name"] = "next_level"
        text = StringIO()
        csv.writer(text, lineterminator="\n").writerows([values.keys(), values.values()])
        mapping.update({k: k for k in values})
        return dict(tool=tool, rows_from=dict(source="table", text=text.getvalue(), map=mapping, **cross)), "experience"
    return default, "default"


@dataclass
class Record:
    plan: list[Target] | None = None
    counts: Counter = field(default_factory=Counter)
    failed: set = field(default_factory=set)
    summary: bool = False
    repeats: repeat_builds.Memory = field(default_factory=repeat_builds.Memory)

    def observe(self, summary):
        if not summary:
            return
        self.summary = True
        for key, cat in (("levels", "OST_Levels"), ("grids", "OST_Grids")):
            if isinstance(summary.get(key), list):
                self.counts[cat] = len(summary[key])
        if isinstance(summary.get("categories"), list):
            if not summary.get("skipped", {}).get("categories"):
                for cat in KINDS:
                    if cat not in ("OST_Levels", "OST_Grids", "(types)", "OST_Materials"):
                        self.counts[cat] = 0
            for item in summary["categories"]:
                self.counts[item["category"]] = item["count"]
        for key, cat in (("types_created", "(types)"), ("materials_created", "OST_Materials")):
            self.counts[cat] = max(self.counts[cat], len(summary.get(key) or []))

    def record(self, item, category):
        self.summary = False
        counts = Counter(item["categories"].values())
        if category == "(types)":
            counts = Counter({category: sum(counts.values())})
        self.counts.update(counts)
        if item.get("table") and any(item[k] is False for k in built.CHECKS):
            self.failed.update(counts or [category])

    def targets(self, repairs=()):
        """The plan. Without one, the stages that this document's writes and observations show, and closing."""
        if self.plan is not None:
            return self.plan
        seen = {cat for cat, count in self.counts.items() if count > 0}.union(self.failed, repairs)
        return [Target(stage=name) for name, stage in MAP.items() if name == "closing" or seen.intersection(stage.categories)]

    def view(self, catalogue, repairs=(), winners=None):
        targets = self.targets(repairs)
        done, opened = [], []
        category = None
        for name, stage in MAP.items():
            checks = [t for t in targets if t.name == name]
            if not checks:
                continue
            ready = True
            for target in checks:
                cats = [target.kind] if target.kind in KINDS else stage.categories
                count = sum(self.counts[c] for c in cats)
                passed = count == target.count if target.count is not None else count > 0
                if stage.done == "summary":
                    passed = self.summary
                if not passed or self.failed.intersection(cats) or set(repairs).intersection(cats):
                    if not opened and not category and target.kind in KINDS:
                        category = target.kind
                    ready = False
            (done if ready else opened).append(name)
        nxt = opened[0] if opened else None
        result = dict(done=done, open=opened, next=nxt)
        if nxt == "closing":
            result["call"] = {"harness_status": {"report": "full"}}
        elif nxt and (tool := preferred(catalogue, nxt, category)):
            winners = winners or {}
            for cat in [category] if category else MAP[nxt].categories:
                selected = winners.get(cat, {}).get("tool")
                if selected in catalogue and catalogue[selected][0] == cat and default_call(catalogue, selected):
                    tool = selected
                    break
            call, _ = example(catalogue, tool, winners)
            if call and len(compact(dict(result, call=call))) <= 600:
                result["call"] = call
        return result


def check(state, rows, stamp, writes, source):
    """Only a complete observation of this exact revision can establish absence."""
    cached = state.summary
    if (not rows["builtin"] or not stamp or not cached or not cached[2]
            or cached[0] != (stamp.watch_id, stamp.document_id, stamp.change_seq)
            or cached[1] != writes.read_version() or not stamp.same_project(writes.history.latest)):
        return
    summary = cached[2]
    needs = list(MAP[KINDS[rows["category"]]].needs) if rows["category"] in KINDS else []
    if isinstance(source, str):
        needs.extend(guides.stage_map.source_needs.get(source, ()))
    missing = [key for key in dict.fromkeys(needs) if summary.get(key) == [] and not summary.get("skipped", {}).get(key)]
    if "walls" in missing:
        if (summary.get("skipped", {}).get("categories") or summary.get("categories") is None
                or any(r["category"] == "OST_Walls" and r["count"] for r in summary["categories"])):
            missing.remove("walls")
    if missing:
        return "Missing " + ", ".join(missing) + "."


class Documents(OrderedDict):
    """Same keys, generation changes and retention as the host's report documents."""

    def get_record(self, doc, limit):
        if doc not in self:
            self[doc] = Record()
        self.move_to_end(doc)
        if len(self) > limit:
            self.popitem(last=False)
        return self[doc]

    def move(self, old, new):
        if record := self.pop(old, None):
            self[new] = record
