"""Validation of the web host's task sets and run labels."""
import re
import string
import unicodedata
from pathlib import Path

import yaml

LABEL = re.compile(r"[A-Za-z0-9_.-]{1,64}")
REQUIRE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
# Names Windows reserves for devices, with or without an extension: a label is a file name.
DEVICE_NAMES = frozenset({"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                          *(f"lpt{i}" for i in range(1, 10))})


def normalize_text(text: str) -> str:
    return " ".join(text.casefold().split())


def load_tasks(source: Path | bytes) -> list[dict]:
    tasks = yaml.safe_load(source.read_bytes() if isinstance(source, Path) else source)
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("Tasks must be a nonempty YAML list")
    ids = set()
    for task in tasks:
        if not isinstance(task, dict):
            raise ValueError("Each task must be an object")
        task_id = task.get("id")
        if not isinstance(task_id, str) or not task_id or task_id in ids:
            raise ValueError("Task IDs must be nonempty unique strings")
        ids.add(task_id)
        if task.get("kind") not in ("chat", "query", "tool", "none", "ask"):
            raise ValueError(f"{task_id}: invalid kind")
        if not isinstance(task.get("message"), str) or not task["message"].strip():
            raise ValueError(f"{task_id}: message must be nonempty text")
        answers = task.get("answers", [])
        if not isinstance(answers, list) or any(not isinstance(answer, str) or not answer.strip() for answer in answers):
            raise ValueError(f"{task_id}: answers must be a list of nonempty strings")
        if "expect_text" in task:
            expected = task["expect_text"]
            if (task["kind"] != "query" or not isinstance(expected, list)
                    or any(not isinstance(s, str) or not s.strip() for s in expected)):
                raise ValueError(f"{task_id}: expect_text requires a query and a list of nonempty strings")
            message = normalize_text(task["message"])
            for value in expected:
                normalized = normalize_text(value)
                punctuation = "".join(c for c in normalized if unicodedata.category(c).startswith("P"))
                needle = normalized.strip(" " + string.punctuation + punctuation) or normalized
                if needle in message:
                    raise ValueError(f"{task_id}: expect_text value {value!r} occurs in the task message")
        mentions = task.get("mentions", [])
        if not isinstance(mentions, list) or len(mentions) > 20:
            raise ValueError(f"{task_id}: mentions must be a list of at most 20")
        for item in mentions:
            problem = mention_problem(item)
            if problem:
                raise ValueError(f"{task_id}: invalid mentions: {problem}")
        requires = task.get("requires", [])
        if not isinstance(requires, list) or any(
            not isinstance(name, str) or not REQUIRE.fullmatch(name) for name in requires
        ):
            raise ValueError(f"{task_id}: requires must be a list of names (a-z, 0-9, -)")
        if type(task.get("placeholder_ids", False)) is not bool:
            raise ValueError(f"{task_id}: placeholder_ids must be true or false")
        if "execution" in task and (not isinstance(task["execution"], dict)
                                    or type(task["execution"].get("success")) is not bool):
            raise ValueError(f"{task_id}: execution must be an object with success true or false")
        expect = task.get("expect", {})
        if not isinstance(expect, dict) or not isinstance(expect.get("params", {}), dict):
            raise ValueError(f"{task_id}: expect and params must be objects")
        pick_params = expect.get("pick_params", {})
        if not isinstance(pick_params, dict) or any(
            not isinstance(name, str) or not name or type(index) is not int or not 0 <= index < len(mentions)
            for name, index in pick_params.items()
        ):
            raise ValueError(f"{task_id}: expect.pick_params maps parameter names to valid mention indexes")
        maximum = expect.get("max_turns", 3)
        if type(maximum) is not int or maximum < 1:
            raise ValueError(f"{task_id}: max_turns must be a positive integer")
        if task["kind"] == "tool" or "tool" in expect:
            if not isinstance(expect.get("tool"), str) or not expect["tool"]:
                raise ValueError(f"{task_id}: expect.tool must name a tool")
    return tasks


OST_CATEGORY = re.compile(r"OST_[A-Za-z0-9_]+")


def mention_problem(item: object) -> str | None:
    """What is wrong with one task mention, or None: ``{kind, id}`` (an integer id) or
    ``{kind, pick: {name | first: true, category?}}`` (category: the OST_* name, for a type
    or selected element; required for types)."""
    if not isinstance(item, dict) or item.get("kind") not in ("level", "type", "link", "element"):
        return "kind is level, type, link or element"
    if "pick" not in item:
        return None if type(item.get("id")) is int else "an id is an integer"
    pick = item["pick"]
    if set(item) != {"kind", "pick"} or not isinstance(pick, dict) or not set(pick) <= {"name", "first", "category"}:
        return "a pick is {kind, pick: {name | first: true, category?}}"
    if ("name" in pick) == ("first" in pick):
        return "a pick has a name or first: true"
    if "name" in pick and (not isinstance(pick["name"], str) or not pick["name"].strip()):
        return "a pick's name is nonempty text"
    if "first" in pick and pick["first"] is not True:
        return "first is true"
    if item["kind"] == "type" or "category" in pick:
        if item["kind"] not in ("type", "element"):
            return "only type and element picks take a category"
        if not isinstance(pick.get("category"), str) or not OST_CATEGORY.fullmatch(pick["category"]):
            return "category must be an OST_* name"
    return None


def is_loopback_host(host: str) -> bool:
    import ipaddress

    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def check_label(label: str, repeat: int) -> None:
    if not LABEL.fullmatch(label) or label in (".", ".."):
        raise ValueError("--label must be 1-64 characters of A-Z a-z 0-9 _ . - (not . or ..)")
    if label.split(".")[0].lower() in DEVICE_NAMES:
        raise ValueError(f"--label {label!r} is a reserved device name on Windows")
    if len(f"{label}-{repeat}") > 64:
        raise ValueError(f"--label is too long for {repeat} repeats: <label>-<n> must stay within 64 characters")
