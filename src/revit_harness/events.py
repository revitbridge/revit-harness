"""Structured turn events and their wire representation."""
import json
from dataclasses import dataclass
from typing import Any

from revit_harness.llm import SSE_DONE, clean_surrogates, format_sse, format_sse_event


@dataclass(frozen=True)
class Event:
    name: str
    data: Any


def to_json(event: Event) -> str:
    return json.dumps(clean_surrogates({"event": event.name, "data": event.data}),
                      ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def from_json(line: str) -> Event:
    obj = clean_surrogates(json.loads(line))
    if not isinstance(obj, dict) or set(obj) != {"event", "data"} or not isinstance(obj["event"], str):
        raise ValueError("Expected a JSON object with event and data fields")
    return Event(obj["event"], obj["data"])


def to_sse(event: Event) -> str:
    if event.name == "token":
        return format_sse(event.data)
    if event.name == "done":
        return SSE_DONE
    return format_sse_event(event.name, event.data)
