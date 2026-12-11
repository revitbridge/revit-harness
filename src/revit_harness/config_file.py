"""Read the optional deployment YAML files and diagnose errors without quoting values."""
import re
from pathlib import Path

import yaml


class ConfigError(RuntimeError):
    """The deployment cannot run with these settings."""


def is_secret_key(value: object) -> bool:
    """Short placeholders may be ordinary text or IDs. Only longer keys are redaction patterns."""
    return isinstance(value, str) and len(value) >= 8


SHOWN_ENTRY_MAX = 16
MAX_FILE_BYTES = 64 * 1024
ENTRY_NAME = re.compile(r"[A-Za-z0-9_.-]{1,32}")
SHOWN_NAME = re.compile(r"[a-z_]{1,32}")


class ConfigYamlLoader(yaml.SafeLoader):
    """``yaml.SafeLoader`` without aliases (as ``bridge.PackYamlLoader``: ``*name`` lets a
    few bytes stand for a large or self-containing structure) and without a key given
    twice in one mapping, where the second would silently win."""

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            event = self.peek_event()
            raise yaml.composer.ComposerError(None, None, "aliases (*name) are not allowed", event.start_mark)
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        seen: set[str] = set()
        for key_node, _ in node.value:
            if isinstance(key_node, yaml.ScalarNode):
                if key_node.value in seen:
                    raise yaml.constructor.ConstructorError(
                        None, None, "a key is given twice in one mapping", key_node.start_mark)
                seen.add(key_node.value)
        return super().construct_mapping(node, deep=deep)


def _yaml_problem(exc: Exception) -> str:
    """What PyYAML found and where, without the line itself (``str(exc)`` quotes it, and
    the line may hold a key): the problem with anything quoted in it blanked out."""
    if isinstance(exc, RecursionError):
        return "not valid YAML (nested too deep)"
    problem = getattr(exc, "problem", None) or getattr(exc, "context", None) or type(exc).__name__
    problem = re.sub(r"'[^']*'|\"[^\"]*\"|`[^`]*`", "...", str(problem)).strip()[:120]
    mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
    where = f"line {mark.line + 1}, column {mark.column + 1}: " if mark is not None else ""
    return f"not valid YAML ({where}{problem})"


def shown_field(name) -> str:
    """A key of the file as a message may show it: quoted when it cannot be a key value."""
    return f"'{name}'" if isinstance(name, str) and SHOWN_NAME.fullmatch(name) else "a field (name not shown)"


def entry_label(name: str, position: int) -> str:
    """An entry as messages and logs name it: its name when it is at most
    ``SHOWN_ENTRY_MAX`` characters, else ``<entry #N>`` (N counts from 1 in the file)."""
    return name if len(name) <= SHOWN_ENTRY_MAX else f"<entry #{position}>"


def read_config_file(path: Path, kind: str, explicit: bool, parse, *, missing_hint: str):
    where = f"{kind} file {path}"
    try:
        if not path.exists():
            if explicit:
                raise ConfigError(f"{where} does not exist: {missing_hint}")
            return None
        if not path.is_file():
            raise ConfigError(f"{where}: not a file")
        if path.stat().st_size > MAX_FILE_BYTES:
            raise ConfigError(f"{where}: larger than {MAX_FILE_BYTES // 1024} KB")
        raw = path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"{where}: cannot be read ({type(exc).__name__})") from None
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ConfigError(f"{where}: not UTF-8 text") from None
    try:
        data = yaml.load(text, Loader=ConfigYamlLoader)  # noqa: S506 - a SafeLoader subclass
    except (yaml.YAMLError, RecursionError) as exc:
        raise ConfigError(f"{where}: {_yaml_problem(exc)}") from None
    except Exception as exc:  # noqa: BLE001
        # PyYAML's constructors raise plain ValueError, KeyError, AttributeError... for a
        # scalar of the wrong form (!!int text, !!bool x, 2024-02-30, a 5000-digit int), and
        # their text quotes the value: the exception's type only.
        raise ConfigError(f"{where}: not valid YAML (a value YAML cannot read: {type(exc).__name__})") from None
    try:
        return parse(data, path)
    except ConfigError:
        raise
    except Exception as exc:  # Never show data in a constructor or validation error.
        raise ConfigError(f"{where}: cannot be checked ({type(exc).__name__})") from None
