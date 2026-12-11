"""Structured turn events and their wire representation."""
import json
from dataclasses import dataclass
from typing import Any

from revit_harness.cards import line_json
from revit_harness.llm import clean_surrogates


TOOL_ERROR_TEXT = 500  # characters in a closing tool event and its delegate result


@dataclass(frozen=True)
class Event:
    name: str
    data: Any


def to_json(event: Event) -> str:
    return line_json(clean_surrogates({"event": event.name, "data": event.data}),
                     separators=(",", ":"), allow_nan=False)


def from_json(line: str) -> Event:
    obj = clean_surrogates(json.loads(line))
    if not isinstance(obj, dict) or set(obj) != {"event", "data"} or not isinstance(obj["event"], str):
        raise ValueError("Expected a JSON object with event and data fields")
    return Event(obj["event"], obj["data"])
