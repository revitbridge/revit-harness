"""The fixed view read and its turn-local projection for the planner."""
from collections import Counter

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.alias_generators import to_pascal

from revit_harness.cards import compact, escaped_prefix


LIST_VIEWS_CODE = """long idOf(ElementId id) => long.Parse(id.ToString(), System.Globalization.CultureInfo.InvariantCulture);
var views = new FilteredElementCollector(document).OfClass(typeof(View)).Cast<View>()
    .Select(view =>
    {
        try
        {
            var type = view.ViewType;
            if (view.IsTemplate || type == ViewType.Internal || type == ViewType.ProjectBrowser ||
                type == ViewType.SystemBrowser || type == ViewType.Undefined)
                return null;
            return new { Id = idOf(view.Id), Name = view.Name, Type = type.ToString(), Level = view.GenLevel?.Name };
        }
        catch (Exception) { return null; }
    })
    .Where(view => view != null)
    .OrderBy(view => view.Type, StringComparer.Ordinal)
    .ThenBy(view => view.Name, StringComparer.Ordinal)
    .ThenBy(view => view.Id)
    .ToList();
return new { Views = views.Take(300).ToArray(), Total = views.Count, Truncated = views.Count > 300,
    ActiveViewId = idOf(document.ActiveView.Id) };"""


class ViewRow(BaseModel):
    model_config = ConfigDict(alias_generator=to_pascal, strict=True)
    name: str
    type: str
    level: str | None
    id: int


def _name_key(name):
    # OrdinalIgnoreCase compares characters without expansions (e.g. German sharp s to SS).
    if name.isascii():
        return name.upper()
    parts = []
    for ch in name:
        upper = ch.upper()
        parts.append(upper if len(upper) == 1 and ch.isascii() == upper.isascii() else ch)
    return "".join(parts)


class ViewList(BaseModel):
    model_config = ConfigDict(alias_generator=to_pascal, strict=True)
    views: list[ViewRow] = Field(max_length=300)
    total: int = Field(ge=0)
    truncated: bool
    active_view_id: int

    @model_validator(mode="after")
    def check_counts(self):
        if self.total < len(self.views) or self.truncated != (self.total > len(self.views)):
            raise ValueError("inconsistent view count or truncation flag")
        return self

    def query(self, view_type, name_contains, evidence_id, *, limit):
        counts = Counter(_name_key(view.name) for view in self.views)
        result = {"kind": "views", "total": self.total, "active_view_id": self.active_view_id,
                  "truncated": self.truncated, "shared_names": [], "items": [], "evidence_id": evidence_id}
        remaining = limit - len(compact(result))
        shared = set()
        for view in self.views:
            if (view_type and view_type != view.type.casefold()) or name_contains not in view.name.casefold():
                continue
            name = _name_key(view.name)
            row = view.model_dump()
            new_shared = counts[name] > 1 and name not in shared
            cost = len(compact(row)) + bool(result["items"])
            if new_shared:
                cost += len(compact(view.name)) + bool(shared)
            if cost > remaining:
                result["truncated"] = True
                continue  # Never offer a partial name, including for a single oversized row.
            result["items"].append(row)
            if new_shared:
                shared.add(name)
                result["shared_names"].append(view.name)
            remaining -= cost
        return result

    def name_error(self, name):
        key = _name_key(name)
        matches = [v for v in self.views if _name_key(v.name) == key]
        if len(matches) > 1:
            label, candidates = "Matching views:", matches
        elif not matches and not self.truncated:
            label, candidates = "Available views:", self.views
        else:
            return None
        choices = ", ".join(f"{v.name} ({v.type}, id {v.id})" for v in candidates)
        return view_error_text(f"{label} {choices}")


def view_error_text(text):
    """Keep native suggestions even after a long diagnostic or an echoed view name."""
    for label in ("Available views:", "Matching views:"):
        before, found, after = text.partition(label)
        if found:
            prefix, complete = escaped_prefix(before, 240)
            tail, all_choices = escaped_prefix(after, 1500)
            return prefix + ("" if complete else "... ") + label + tail + ("" if all_choices else "...")
    return None
