"""The fixed view read and its turn-local projection for the planner."""
from collections import defaultdict

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.alias_generators import to_pascal
from revit_bridge import dry_run
from revit_bridge.mention_cache import DOCUMENT_STAMP
from revit_bridge.revit.capabilities import discover

from revit_harness.cards import compact, escape_controls, escaped_prefix, unattended_code
from revit_harness.errors import ApiError


LIST_VIEWS_CODE = """// revit-harness: list views (read only)
Func<ElementId, long> idOf = id => long.Parse(id.ToString(), System.Globalization.CultureInfo.InvariantCulture);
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
var activeId = document.ActiveView?.Id;
return new { DocumentId = document.GetHashCode().ToString(),
    Views = views.Take(10000).ToArray(), Total = views.Count, Truncated = views.Count > 10000,
    ActiveViewId = activeId == null ? (long?)null : idOf(activeId) };"""


async def view_id_supported(client) -> bool:
    """Use the bridge's per-connection discovery cache. Unknown replies are retryable."""
    return (await discover(client)).can_activate_view_by_id


async def active_document_id(client) -> str | None:
    """Read the bridge's fixed document stamp when the host exposes the code reader."""
    read = getattr(client, "send_code", None)
    if not callable(read):
        return None
    try:
        reply = await read(DOCUMENT_STAMP)
        stamp = reply.result if reply.success else None
        if isinstance(stamp, dict) and isinstance(doc := stamp.get("document"), str) and doc:
            return doc
    except (OSError, RuntimeError) as exc:
        raise ApiError(503, "revit_unreachable", "Could not verify the active Revit document.") from exc
    raise ApiError(503, "revit_unreachable", "Could not verify the active Revit document.")


async def list_views(client, *, ledger, host, scope) -> dict:
    """Read openable views through the bridge's ledgered, rolled-back dry run."""
    reply = await dry_run.dry_run_code(client, LIST_VIEWS_CODE, [], ledger=ledger, host=host, scope=scope)
    if isinstance(reply, dict):
        if reply.get("success") is True and reply.get("rolled_back") is True and isinstance(reply.get("result"), dict):
            return reply["result"]
        error = reply.get("error")
        if error == "no_dry_run":
            raise ApiError(422, "no_dry_run", "This add-in cannot list views because it lacks dry run support.")
        if isinstance(error, str) and error.partition(":")[0] == "unreachable":
            raise ApiError(503, "revit_unreachable", escape_controls(error, max_length=500))
        if diagnostic := error or reply.get("diagnostics"):
            message = "Could not list Revit views: " + escape_controls(str(diagnostic), max_length=500)
            # An unconfirmed rollback moves the original add-in error into the bridge warnings.
            detail = f"{error} {reply.get('diagnostics')} {reply.get('warnings')}".lower()
            detail = detail.replace("-", "").replace("_", "").replace(" ", "")
            if any(term in detail for term in ("readonly", "editmode", "transactiongroup", "startinganewtransaction")):
                message = ("Revit could not start the view read. The document may be read-only or in an edit mode. "
                           + ("Use an exact name from the request or skip and report the view. " if unattended_code.get()
                              else "Ask the designer for the exact view name. ") + message)
            raise ApiError(422, "views_read_failed", message)
    raise ApiError(502, "bad_reply", "The view dry run returned an invalid result.")


class ViewRow(BaseModel):
    model_config = ConfigDict(alias_generator=to_pascal, strict=True)
    name: str
    type: str
    level: str | None
    id: int

    def choice_label(self, *, include_id=True):
        detail = f"{self.type}, {self.level}" if self.level else self.type
        if include_id:
            detail += f", id {self.id}"
        return f"{self.name} ({detail})"


def _name_key(name):
    # OrdinalIgnoreCase compares characters without expansions (e.g. German sharp s to SS).
    if name.isascii():
        return name.upper()
    parts = []
    for ch in name:
        upper = ch.upper()
        parts.append(upper if len(upper) == 1 and ch.isascii() == upper.isascii() else ch)
    return "".join(parts)


def matching_views(views, name):
    key = _name_key(name)
    return [v for v in views if _name_key(v.name) == key]


def view_candidates(label, candidates):
    choices = ", ".join(f"{v.name} ({v.type}, id {v.id})" for v in candidates)
    return view_error_text(f"{label} {choices}")


class ViewList(BaseModel):
    model_config = ConfigDict(alias_generator=to_pascal, strict=True)
    document_id: str | None = None  # A pre-0.2.0 host can still validate names.
    views: list[ViewRow] = Field(max_length=10000)
    total: int = Field(ge=0)
    truncated: bool
    active_view_id: int | None = None

    @model_validator(mode="after")
    def check_counts(self):
        if self.total < len(self.views) or self.truncated != (self.total > len(self.views)):
            raise ValueError("inconsistent view count or truncation flag")
        return self

    def query(self, view_type, name_contains, evidence_id, *, limit, exposed=None):
        by_name = defaultdict(list)
        for view in self.views:
            by_name[_name_key(view.name)].append(view)
        matches = [v for v in self.views if (not view_type or view_type == v.type.casefold())
                   and name_contains in v.name.casefold()]
        result = {"kind": "views", "total": self.total, "active_view_id": self.active_view_id,
                  "matched": len(matches), "source_truncated": self.truncated, "truncated": self.truncated,
                  "shared_names": [], "shared_views": {}, "items": [], "evidence_id": evidence_id}
        remaining = limit - len(compact(result))
        reported = set()
        oversized = set()
        for view in matches:
            name = _name_key(view.name)
            if name in oversized:
                continue
            row = view.model_dump()
            cost = len(compact(row)) + bool(result["items"])
            details = None
            if len(by_name[name]) > 1 and name not in reported:
                details = [v.model_dump(include={"type", "level", "id"}) for v in by_name[name]]
                if exposed is not None:
                    for candidate, detail in zip(by_name[name], details):
                        if candidate.name != view.name:
                            detail["name"] = candidate.name
                # The name occurs in the list and as the key of its complete candidate group.
                group_cost = 2 * len(compact(view.name)) + 1 + len(compact(details)) + 2 * bool(reported)
                if group_cost > remaining:
                    oversized.add(name)
                cost += group_cost
            if cost > remaining:
                result["truncated"] = True
                continue
            result["items"].append(row)
            if exposed is not None:
                exposed[view.id] = view
            if details is not None:
                reported.add(name)
                result["shared_names"].append(view.name)
                result["shared_views"][view.name] = details
                if exposed is not None:
                    exposed.update((v.id, v) for v in by_name[name])
            remaining -= cost
        return result

    def validate_name(self, name: str) -> bool:
        """Raise for a known invalid choice. Return False for a name missing from a partial list."""
        matches = matching_views(self.views, name)
        if len(matches) > 1:
            label, candidates = "Matching views:", matches
        elif not matches and not self.truncated:
            label, candidates = "Available views:", self.views
        else:
            return bool(matches)
        raise ApiError(422, "invalid_choice", view_candidates(label, candidates))


def view_error_text(text):
    """Keep native suggestions even after a long diagnostic or an echoed view name."""
    for label in ("Available views:", "Matching views:"):
        before, found, after = text.partition(label)
        if found:
            prefix, complete = escaped_prefix(before, 240)
            tail, all_choices = escaped_prefix(after, 1500)
            return prefix + ("" if complete else "... ") + label + tail + ("" if all_choices else "...")
    return None
