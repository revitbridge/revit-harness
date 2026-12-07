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


MAX_IMAGE_BYTES = 4 * 1024 * 1024
PNG = b"\x89PNG\r\n\x1a\n"


@with_config(ConfigDict(extra="forbid", strict=True))
class Item(TypedDict):
    note: NotRequired[str]


class Elements(Item):
    type: Literal["elements"]
    ids: Annotated[list[int], Field(max_length=200)]


class Image(Item):
    type: Literal["image"]
    media_type: Literal["image/png", "image/jpeg"]
    data: str


Point = Annotated[list[int | FiniteFloat], Field(min_length=2, max_length=3)]


class Points(Item):
    type: Literal["points"]
    points: Annotated[list[Point], Field(max_length=200)]
    unit: Literal["mm"]
    view: NotRequired[str]


class Text(Item):
    type: Literal["text"]
    text: Annotated[str, Field(max_length=4000)]


RawContext = list[Annotated[Elements | Image | Points | Text, Field(discriminator="type")]]
_SCHEMA = TypeAdapter(RawContext)


def image_header(raw):
    if raw.startswith(PNG) and len(raw) >= 33 and raw[8:16] == b"\0\0\0\rIHDR":
        width, height = struct.unpack_from(">II", raw, 16)
        if width and height:
            return "image/png", width, height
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
                        return "image/jpeg", width, height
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
    coordinates: set = field(default_factory=set)
    counts: Counter = field(default_factory=Counter)

    def marker(self):
        labels = {"elements": "element", "image": "image", "points": "point", "text": "note"}
        return "[" + ", ".join(f"{n} {labels[k]}{'s' if n != 1 else ''}" for k, n in self.counts.items()) + " attached]"


def parse_context(raw):
    try:
        items = _SCHEMA.validate_python(raw, strict=True)
    except ValidationError as exc:
        # Diagnostics must never contain the input (including invalid image bytes).
        issue = exc.errors(include_input=False, include_url=False)[0]
        raise ValueError("Invalid context item (" + issue["type"] + ").") from None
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
            result.coordinates.update(n for point in item["points"] for n in point)
        elif kind == "image":
            if result.counts[kind] > 4:
                raise ValueError("At most four images per turn.")
            result.images.append(item)
            item = {k: v for k, v in item.items() if k != "data"} | image_metadata(item)
        elif kind == "text":
            item = {"client note": item["text"], **({"note": item["note"]} if "note" in item else {})}
        result.items.append(item)
    return result
