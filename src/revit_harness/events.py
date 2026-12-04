"""Structured turn events and their wire representation."""
from dataclasses import dataclass
from typing import Any

from revit_harness.llm import SSE_DONE, format_sse, format_sse_event


@dataclass(frozen=True)
class Event:
    name: str
    data: Any


def to_sse(event: Event) -> str:
    if event.name == "token":
        return format_sse(event.data)
    if event.name == "done":
        return SSE_DONE
    return format_sse_event(event.name, event.data)
