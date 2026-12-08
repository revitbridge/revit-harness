"""Raw turn attachments and their bounded, byte-free projections."""
import base64
import hashlib
import struct
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

from pydantic import ConfigDict, Field, FiniteFloat, TypeAdapter, ValidationError, with_config
from typing_extensions import NotRequired, TypedDict

from revit_harness.errors import ApiError


MAX_IMAGE_BYTES = 4 * 1024 * 1024
PNG = b"\x89PNG\r\n\x1a\n"


@with_config(ConfigDict(extra="forbid", strict=True))
class Item(TypedDict):
    note: NotRequired[Annotated[str, Field(max_length=500)]]


ElementId = Annotated[int, Field(ge=1, le=2**63 - 1)]


class Elements(Item):
    type: Literal["elements"]
    ids: Annotated[list[ElementId], Field(max_length=200)]


class Image(Item):
    type: Literal["image"]
    media_type: Literal["image/png", "image/jpeg"]
    data: str


_COORDINATE_RANGE = Field(ge=-10**9, le=10**9)
Coordinate = Annotated[int, _COORDINATE_RANGE] | Annotated[FiniteFloat, _COORDINATE_RANGE]
Point = Annotated[list[Coordinate], Field(min_length=2, max_length=3)]


class Points(Item):
    type: Literal["points"]
    points: Annotated[list[Point], Field(max_length=200)]
    unit: Literal["mm"]
    view: NotRequired[Annotated[str, Field(max_length=200)]]


class Text(Item):
    type: Literal["text"]
    text: Annotated[str, Field(max_length=4000)]


RawContext = Annotated[list[Annotated[Elements | Image | Points | Text, Field(discriminator="type")]],
                       Field(max_length=16)]
_SCHEMA = TypeAdapter(RawContext)


def context_error(exc, fallback=None):
    issue = exc.errors(include_input=False, include_url=False)[0]
    location = issue["loc"]
    field = location[-1] if location else "context"
    if issue["type"] == "string_too_long" and field in ("text", "view", "note"):
        return f"{field} may have at most {issue['ctx']['max_length']} characters."
    if issue["type"] == "too_long" and field in ("context", "ids", "points"):
        return f"{field} may have at most {issue['ctx']['max_length']} items."
    if "ids" in location and issue["type"] in ("greater_than_equal", "less_than_equal"):
        return "Element IDs must be in 1..2^63-1."
    if "points" in location and field in ("int", "constrained-int", "constrained-float"):
        return "Coordinates must be finite and have absolute value at most 1e9."
    return fallback or f"Invalid context item ({issue['type']})."


def image_dimensions(media, width, height):
    if max(width, height) > 16384:
        raise ValueError("Image width and height may each be at most 16384 pixels.")
    return media, width, height


def image_header(raw):
    if raw.startswith(PNG) and len(raw) >= 33 and raw[8:16] == b"\0\0\0\rIHDR":
        width, height = struct.unpack_from(">II", raw, 16)
        if width and height:
            return image_dimensions("image/png", width, height)
    if raw.startswith(b"\xff\xd8"):
        pos = 2
        while pos + 4 <= len(raw) and raw[pos] == 0xff:
            pos += 1
            marker = raw[pos]
            if marker == 0xff:
                continue
            if marker == 0x01 or 0xd0 <= marker <= 0xd7:
                pos += 1
                continue
            if marker in (0xda, 0xd9):
                break
            size = int.from_bytes(raw[pos + 1:pos + 3], "big")
            if size < 2 or pos + 1 + size > len(raw):
                break
            if marker in (0xc0, 0xc1, 0xc2, 0xc3, 0xc5, 0xc6, 0xc7, 0xc9, 0xca, 0xcb, 0xcd, 0xce, 0xcf):
                if size >= 11:
                    height, width, components = struct.unpack_from(">HHB", raw, pos + 4)
                    if width and height and components and size == 8 + 3 * components:
                        return image_dimensions("image/jpeg", width, height)
                break
            pos += 1 + size
    raise ValueError("Expected a PNG IHDR or JPEG SOF image header.")


def file_image(path: Path):
    with path.open("rb") as source:
        raw = source.read(MAX_IMAGE_BYTES + 1)
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("Each image may be at most 4 MiB.")
    return {"type": "image", "media_type": image_header(raw)[0], "data": base64.b64encode(raw).decode("ascii")}


def image_metadata(item, limit=MAX_IMAGE_BYTES):
    data = item["data"]
    if not isinstance(data, str) or len(data) > 4 * ((limit + 2) // 3):
        raise ValueError("Image is too large or missing base64 data.")
    try:
        raw = base64.b64decode(data, validate=True)
    except ValueError:
        raise ValueError("Invalid base64 image data.") from None
    if len(raw) > limit:
        raise ValueError("Image exceeds the decoded size limit.")
    media, width, height = image_header(raw)
    if media != item["media_type"]:
        raise ValueError("Image header does not match media_type.")
    return {"media_type": media, "width": width, "height": height, "bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest()}


def image_message(text, images):
    parts = [{"type": "text", "text": text}]
    for item in images:
        url = "data:" + item["media_type"] + ";base64," + item["data"]
        parts.append({"type": "image_url", "image_url": {"url": url}})
    return {"role": "user", "content": parts if images else text}


@dataclass
class Attachments:
    # Only the image parts carry pixels. The text block receives their metadata.
    images: list = field(default_factory=list, repr=False)
    items: list = field(default_factory=list)
    ids: list = field(default_factory=list)
    sketch_points: set[tuple] = field(default_factory=set)
    counts: Counter = field(default_factory=Counter)

    def marker(self):
        labels = {"elements": "element", "image": "image", "points": "point", "text": "note"}
        return "[" + ", ".join(f"{n} {labels[k]}{'s' if n != 1 else ''}" for k, n in self.counts.items()) + " attached]"


def parse_context(raw, *, images=True):
    if not images and isinstance(raw, list) and any(isinstance(i, dict) and i.get("type") == "image" for i in raw):
        raise ApiError(422, "images_disabled", "Image attachments are disabled for this harness.")
    try:
        items = _SCHEMA.validate_python(raw, strict=True)
    except ValidationError as exc:
        # Diagnostics must never contain the input (including invalid image bytes).
        raise ValueError(context_error(exc)) from None
    if sum(len(item.get("note", "")) + len(item.get("text", "")) for item in items) > 8000:
        raise ValueError("Notes and text may total at most 8000 characters per turn.")
    result = Attachments()
    for item in items:
        kind = item["type"]
        field_name = {"elements": "ids", "points": "points"}.get(kind)
        count = len(item[field_name]) if field_name else 1
        result.counts[kind] += count
        if kind in ("elements", "points") and result.counts[kind] > 200:
            raise ValueError(f"At most 200 {kind} per turn.")
        if kind == "elements":
            result.ids.extend(item["ids"])
        elif kind == "points":
            result.sketch_points.update(tuple(point) for point in item["points"])
        elif kind == "image":
            if result.counts[kind] > 4:
                raise ValueError("At most four images per turn.")
            result.images.append(item)
            item = {k: v for k, v in item.items() if k != "data"} | image_metadata(item)
        elif kind == "text":
            item = {"client note": item["text"], **({"note": item["note"]} if "note" in item else {})}
        result.items.append(item)
    return result
