"""Owner-scoped table input. Keep the original spelling until a numeric binding is known."""
import csv
from io import StringIO
import json
import math
import os
from pathlib import Path
import re
import stat


class Cell(str):
    """Only a table cell permits string-to-number conversion."""


DECIMAL = r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)"
RANGE = re.compile(rf"\s*({DECIMAL})\s*(?:到|-)\s*({DECIMAL})\s*")
NUMBER = re.compile(rf"\s*{DECIMAL}(?:[eE][+-]?[0-9]+)?\s*")
MAX_BYTES = 16 * 1024 * 1024


def numeric(value):
    if isinstance(value, Cell) and NUMBER.fullmatch(value):
        if re.fullmatch(r"[+-]?[0-9]+", value.strip()):
            return int(value)
        number = float(value)
        if math.isfinite(number):
            return number
    return value


def file_text(name, roots):
    denied = "table.path must be a regular CSV, TSV or JSON file inside an allowed --data-dir."
    if not roots or not isinstance(name, str) or not name:
        raise ValueError(denied)
    path = Path(os.path.abspath(name))
    if (not any(path.is_relative_to(root) for root in roots)
            or os.name == "nt" and any(":" in part for part in path.parts[1:])):
        raise ValueError(denied)
    try:
        path = path.resolve(strict=True)
        suffix = path.suffix.lower()
        if (not any(path.is_relative_to(root) for root in roots) or suffix not in (".csv", ".tsv", ".json")
                or not path.is_file()):
            raise ValueError(denied)
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            final = path.resolve(strict=True)
            if (not stat.S_ISREG(info.st_mode) or not any(final.is_relative_to(root) for root in roots)
                    or not os.path.samestat(info, final.stat())):
                raise ValueError(denied)
            data = stream.read(MAX_BYTES + 1)
    except (OSError, RuntimeError):
        raise ValueError(denied) from None
    if len(data) > MAX_BYTES:
        raise ValueError("table.path exceeds 16 MiB.")
    return suffix, data.decode("utf-8-sig")


def markdown(line):
    cells = re.split(r"(?<!\\)\|", line.strip())
    if cells and not cells[0]:
        cells.pop(0)
    if cells and not cells[-1]:
        cells.pop()
    return [value.strip().replace(r"\|", "|") for value in cells]


def unique_object(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("Duplicate JSON table field.")
    return dict(pairs)


def records(kind, text):
    if kind == ".json":
        data = json.loads(text, object_pairs_hook=unique_object, parse_int=str, parse_float=str)
        if not isinstance(data, list):
            raise ValueError("A JSON table needs an array of objects or a header and arrays.")
        if data and isinstance(data[0], dict):
            header = list(data[0])
            for row in data:
                if not isinstance(row, dict) or row.keys() != data[0].keys():
                    raise ValueError("JSON table objects must have the same fields.")
                yield header, [row[k] for k in header]
            return
        lines = iter(data)
    else:
        plain = text.strip().splitlines() if not kind else []
        if (len(plain) >= 2 and "|" in plain[0] and "|" in plain[1] and markdown(plain[1])
                and all(re.fullmatch(":?-{3,}:?", v) for v in markdown(plain[1]))):
            if len(markdown(plain[0])) != len(markdown(plain[1])):
                raise ValueError("Markdown table header and separator differ in width.")
            lines = (markdown(line) for i, line in enumerate(plain) if i != 1 and line.strip())
        else:
            reader = csv.reader(StringIO(text, newline=""), delimiter="\t" if kind == ".tsv" else ",", strict=True)
            lines = (line for line in reader if line)
    header = next(lines, [])
    for line in lines:
        yield header, line


def parse(args, roots):
    if ("path" in args) == ("text" in args):
        raise ValueError("Give exactly one of table.path and table.text.")
    kind, text = file_text(args["path"], roots) if "path" in args else ("", args["text"])
    if not isinstance(text, str):
        raise ValueError("table.text must be a string.")
    result = []
    try:
        for header, values in records(kind, text.removeprefix("\ufeff")):
            if (not isinstance(header, list) or not header or not all(isinstance(k, str) and k.strip() for k in header)
                    or len(set(header)) != len(header) or not isinstance(values, list) or len(values) != len(header)):
                raise ValueError("Give distinct table headers and one cell per header.")
            if len(result) >= 5000:
                raise ValueError("table exceeds 5000 rows.")
            row = {}
            for key, raw in zip(header, values):
                if isinstance(raw, (list, dict)):
                    raise ValueError(f"Table field {key} must be a scalar.")
                value = Cell(raw if isinstance(raw, str) else "" if raw is None else json.dumps(raw))
                row[key] = value
                if match := RANGE.fullmatch(value):
                    for suffix, end in zip(("_from", "_to"), match.groups()):
                        if key + suffix in header:
                            raise ValueError(f"Duplicate range field {key + suffix}.")
                        row[key + suffix] = Cell(end)
            result.append(row)
    except csv.Error as exc:
        raise ValueError(f"Invalid table: {exc}") from None
    return result
