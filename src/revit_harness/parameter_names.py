"""Task book 32 N1: set_parameter by a common English name on a Revit in another language.

The set_parameter pack finds a parameter by its BuiltInParameter member, its GUID or the name Revit shows,
so "Name" fails where Revit shows another word. Before the call is bound, one guarded read gives the
categories of its explicit element ids. When `element_source.COMMON_NAMES` maps the name to the same member
for every element, the call sends that member. The pack is not edited."""
from collections import OrderedDict
import asyncio
import re

from revit_harness.element_source import COMMON_NAMES
from revit_harness.read_client import StampedClient


EXPLICIT_IDS = 50
ELEMENT_ID = re.compile(r"[1-9][0-9]{0,18}")
MEMBER = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+|[A-Z][A-Z0-9]+")
GUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
CACHED = 64
CATEGORIES = """var harnessCategories = new List<string>();
var deadline = DateTime.UtcNow.AddMilliseconds(180);
for (int i = 0; i < parameters.Length - 1; ++i) {
    if (DateTime.UtcNow >= deadline) return null;
    var element = document.GetElement(new ElementId(Convert.ToInt64(parameters[i])));
    harnessCategories.Add(element == null ? null : element is ElementType ? "(types)"
        : element.Category == null ? "" : ((BuiltInCategory)element.Category.Id.Value).ToString());
}
return harnessCategories;"""


def explicit_ids(params):
    """The element ids a call names in element_ids: 1 to 50 distinct positive whole numbers given as
    comma-separated ASCII digits (or one whole number), else None. An empty value means the Revit
    selection and is never explicit."""
    value = (params or {}).get("element_ids")
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str) or not value.strip():
        return None
    parts = [part.strip() for part in value.split(",")]
    if (not 1 <= len(parts) <= EXPLICIT_IDS or not all(ELEMENT_ID.fullmatch(part) for part in parts)
            or len(set(parts)) != len(parts)):
        return None
    return parts


def candidates(name):
    """{category: member} for a common name, or None. A member name or a GUID is never read for."""
    if not isinstance(name, str) or MEMBER.fullmatch(name.strip()) or GUID.fullmatch(name.strip()):
        return None
    key = name.strip().lower()
    found = {category: members[0] for category, names in COMMON_NAMES.items()
             for common, members in names.items() if common.lower() == key}
    return found or None


async def read_categories(client, document, ids):
    """The category of each id ("(types)" for an element type, None when missing), or None when unknown."""
    try:
        reader = StampedClient(client, expected=document)
        async with asyncio.timeout(1):
            reply = await reader.send_code(CATEGORIES, parameters=[int(i) for i in ids], guard_parameter=True)
        if (reply.success and not reader.changed and isinstance(reply.result, list) and len(reply.result) == len(ids)
                and all(item is None or isinstance(item, str) for item in reply.result)):
            return reply.result
    except Exception:
        pass  # Unknown: the call is sent as it was asked.
    return None


class Cache(OrderedDict):
    """Category reads per connection, watcher, document and change sequence."""

    def keep(self, key, value):
        self[key] = value
        while len(self) > CACHED:
            self.popitem(last=False)


async def resolve(params, client, document, stamp, cache):
    """The member to send as parameter_name, or None to send the call unchanged."""
    found = candidates(params.get("parameter_name"))
    ids = explicit_ids(params)
    if not found or not ids or not document:
        return None
    key = (stamp.watch_id, stamp.document_id, stamp.change_seq, tuple(ids)) if stamp else None
    categories = cache.get(key) if key and cache is not None else None
    if categories is None:
        categories = await read_categories(client, document, ids)
        if categories is None:
            return None
        if key and cache is not None:
            cache.keep(key, categories)
    members = {found.get(category) for category in categories}
    return members.pop() if len(members) == 1 and None not in members else None
