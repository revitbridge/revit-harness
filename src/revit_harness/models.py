"""Validate models.yml and resolve the planner to an OpenAI-compatible target."""
from __future__ import annotations

import ipaddress
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import httpx

from revit_harness.config_file import (
    ConfigError, ENTRY_NAME, SHOWN_NAME, entry_label, is_secret_key, read_config_file, shown_field,
)
from revit_harness.llm import (
    APIS, MAX_TOKENS_PARAMS, REASONING_EFFORTS, RESPONSES_API, LLMSettings, ModelTarget, has_credential,
    is_loopback_host,
)


PLANNER = "planner"
LOOKER = "looker"
CODER = "coder"
MONITOR = "monitor"
MONITOR_SECONDS = 20
ROLES = (PLANNER, LOOKER, CODER, MONITOR)
_UNUSED_ROLES = {"supervisor", "analyst", "reviewer", "scout", "optimizer"}

ENV_ENTRY = "environment"
_HOST_LABEL = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?")
REQUIRED_FIELDS = ("base_url", "model", "api_key_env")
OPTIONAL_FIELDS = ("max_tokens", "temperature", "api", "max_tokens_param", "reasoning_effort", "timeout_s", "vision")
ENTRY_FIELDS = ", ".join(REQUIRED_FIELDS + OPTIONAL_FIELDS)
MAX_MODEL_NAME = 200
MAX_TOKENS_LIMIT = 2 ** 31 - 1
TEMPERATURE_RANGE = (0.0, 2.0)             # the OpenAI-compatible range
TIMEOUT_RANGE = (10, 900)                  # timeout_s, seconds
_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]{0,127}")
_SECRET_WORDS = ("key", "token", "secret", "password", "passwd", "auth", "bearer", "credential", "cookie")


@dataclass(frozen=True)
class ModelEntry:
    """One entry under ``models``; the key itself is never held, only its variable's name.
    ``label`` is the entry as messages and logs show it (``entry_label``)."""
    name: str
    base_url: str
    model: str
    api_key_env: str
    max_tokens: int | None = None
    temperature: float | None = None
    label: str = ""
    api: str | None = None
    max_tokens_param: str | None = None
    reasoning_effort: str | None = None
    timeout_s: int | None = None
    vision: bool = False

    def api_key(self) -> str:
        """Read the key at call time so rotations take effect immediately."""
        return os.environ.get(self.api_key_env, "").strip()


@dataclass(frozen=True)
class ModelsFile:
    path: Path
    entries: Mapping[str, ModelEntry]
    roles: Mapping[str, str]               # every role in ROLES -> the name of its entry

    def entry(self, role: str) -> ModelEntry:
        return self.entries[self.roles[role]]


def configured_keys(models: ModelsFile | None = None) -> dict[str, str]:
    """Current credentials by variable name, including entries outside the active profile."""
    keys = {name: os.environ.get(name, "").strip() for name in ("LLM_API_KEY", "REVIT_BRIDGE_TOKEN")}
    if models:
        keys.update((entry.api_key_env, entry.api_key()) for entry in models.entries.values())
    return keys


def short_key_notes(keys: Mapping[str, str]) -> list[str]:
    return [f"{name} is too short to be treated as a secret and will not be hidden in output."
            for name, key in keys.items() if key and not is_secret_key(key)]


def _looks_secret(name) -> bool:
    return isinstance(name, str) and any(word in name.lower() for word in _SECRET_WORDS)


def _text(value) -> str | None:
    return value.strip() if isinstance(value, str) else None


def _base_url(field: str, value, problems: list[str], allow_http: bool = False) -> str | None:
    text = _text(value)
    if not text:
        problems.append(f"{field}: must be a URL (text)")
        return None
    text = text.rstrip("/")
    try:
        parsed = httpx.URL(text)
        host = parsed.raw_host.decode("ascii")
        if ":" in host:
            ipaddress.IPv6Address(host)
        else:
            name = host.removesuffix(".")
            if not 0 < len(name) <= 253 or not all(_HOST_LABEL.fullmatch(p) for p in name.split(".")):
                raise ValueError()
        if parsed.port is not None and not 0 < parsed.port < 65536:
            raise ValueError()
    except (httpx.InvalidURL, ValueError, UnicodeError):
        problems.append(f"{field}: not a valid URL")
        return None
    if parsed.userinfo:
        problems.append(f"{field}: must not carry a user name or password (keys never go in this file)")
        return None
    if parsed.query or parsed.fragment:
        problems.append(f"{field}: must not have a query (?...) or a fragment (#...)")
        return None
    if parsed.scheme == "https" or (parsed.scheme == "http" and (allow_http or is_loopback_host(host))):
        return text
    problems.append(f"{field}: must be https:// (http:// only to a loopback address such as "
                    f"127.0.0.1 or localhost, or to any host with LLM_ALLOW_HTTP=1)")
    return None


def _model(field: str, value, problems: list[str]) -> str | None:
    text = _text(value)
    if not text:
        problems.append(f"{field}: must be the model's name (text)")
    elif len(text) > MAX_MODEL_NAME or any(ord(c) < 32 or ord(c) == 127 for c in text):
        problems.append(f"{field}: must be at most {MAX_MODEL_NAME} characters, without control characters")
    else:
        return text
    return None


def _api_key_env(field: str, value, problems: list[str]) -> str | None:
    text = _text(value)
    if text and _ENV_NAME.fullmatch(text):
        return text
    problems.append(f"{field}: must be the NAME of an environment variable (capital letters, digits and _, "
                    f"not starting with a digit) - never the key itself")
    return None


def _max_tokens(field: str, value, problems: list[str]) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= MAX_TOKENS_LIMIT:
        return value
    problems.append(f"{field}: must be a whole number from 1 to {MAX_TOKENS_LIMIT}")
    return None


def _temperature(field: str, value, problems: list[str]) -> float | None:
    low, high = TEMPERATURE_RANGE
    # The range alone: it compares an int of any size exactly (no float conversion that
    # could overflow), and refuses NaN and the infinities.
    if isinstance(value, (int, float)) and not isinstance(value, bool) and low <= value <= high:
        return float(value)
    problems.append(f"{field}: must be a number from {low:g} to {high:g}")
    return None


def _one_of(field: str, value, choices: tuple[str, ...], problems: list[str]) -> str | None:
    """One of ``choices`` exactly (text, as written). The value itself is never shown: only the
    choices."""
    if isinstance(value, str) and value in choices:
        return value
    problems.append(f"{field}: must be one of {', '.join(choices)}")
    return None


def _timeout_s(field: str, value, problems: list[str]) -> int | None:
    low, high = TIMEOUT_RANGE
    if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high:
        return value
    problems.append(f"{field}: must be a whole number of seconds from {low} to {high}")
    return None


def _entry(name: str, position: int, raw, problems: list[str], allow_http: bool) -> ModelEntry | None:
    label = entry_label(name, position)
    prefix = f"models.{label}"
    if not isinstance(raw, dict):
        problems.append(f"{prefix}: must be a mapping with base_url, model and api_key_env")
        return None
    before = len(problems)
    for key in raw:
        if key in REQUIRED_FIELDS or key in OPTIONAL_FIELDS:
            continue
        if key == "extra_headers":
            problems.append(f"{prefix}.extra_headers: not allowed (headers could carry a key)")
        elif _looks_secret(key):
            where = f"{prefix}.{key}" if SHOWN_NAME.fullmatch(key) else f"{prefix}: a field (name not shown)"
            problems.append(f"{where}: not allowed - keys never go in this file: put the key in an "
                            f"environment variable and name that variable in api_key_env")
        else:
            problems.append(f"{prefix}: {shown_field(key)} is not a field of an entry ({ENTRY_FIELDS})")
    for key in REQUIRED_FIELDS:
        if key not in raw:
            problems.append(f"{prefix}.{key}: missing")
    base_url = (_base_url(f"{prefix}.base_url", raw["base_url"], problems, allow_http)
                if "base_url" in raw else None)
    model = _model(f"{prefix}.model", raw["model"], problems) if "model" in raw else None
    key_env = _api_key_env(f"{prefix}.api_key_env", raw["api_key_env"], problems) if "api_key_env" in raw else None
    max_tokens = _max_tokens(f"{prefix}.max_tokens", raw["max_tokens"], problems) if "max_tokens" in raw else None
    temperature = (_temperature(f"{prefix}.temperature", raw["temperature"], problems)
                   if "temperature" in raw else None)
    api = _one_of(f"{prefix}.api", raw["api"], APIS, problems) if "api" in raw else None
    tokens_param = (_one_of(f"{prefix}.max_tokens_param", raw["max_tokens_param"], MAX_TOKENS_PARAMS, problems)
                    if "max_tokens_param" in raw else None)
    if tokens_param is not None and api == RESPONSES_API:
        problems.append(f"{prefix}.max_tokens_param: chat api only (the responses api sends max_output_tokens); "
                        f"leave it out with api: responses")
    effort = (_one_of(f"{prefix}.reasoning_effort", raw["reasoning_effort"], REASONING_EFFORTS, problems)
              if "reasoning_effort" in raw else None)
    timeout_s = _timeout_s(f"{prefix}.timeout_s", raw["timeout_s"], problems) if "timeout_s" in raw else None
    if type(raw.get("vision", False)) is not bool:
        problems.append(f"{prefix}.vision: must be a boolean")
    if len(problems) > before:
        return None
    return ModelEntry(name=name, base_url=base_url, model=model, api_key_env=key_env,
                      max_tokens=max_tokens, temperature=temperature, label=label,
                      api=api, max_tokens_param=tokens_param, reasoning_effort=effort, timeout_s=timeout_s,
                      vision=raw.get("vision", False))


def parse_models(data, path: Path, *, allow_http: bool = False, diagnostic=None) -> ModelsFile:
    """Validate the role mappings and provider options, collecting field diagnostics."""
    problems: list[str] = []
    entries: dict[str, ModelEntry] = {}
    roles: dict[str, str] = {}
    if not isinstance(data, dict):
        problems.append("the file must be a mapping with models and roles (roles.planner at least)"
                        if data is None else "the top level must be a mapping with models and roles")
    else:
        for key in data:
            if key not in ("models", "roles"):
                problems.append(f"{shown_field(key)}: not a field of the file (only models and roles)")
        models = data.get("models")
        if "models" not in data:
            problems.append("models: missing")
        elif not isinstance(models, dict) or not models:
            problems.append("models: must be a mapping of entry names to entries, with one entry at least")
        else:
            for position, (name, raw) in enumerate(models.items(), start=1):
                if not isinstance(name, str) or not ENTRY_NAME.fullmatch(name):
                    problems.append(f"models: the name of entry {position} must be 1-32 letters, digits, '.', "
                                    f"'_' or '-' (not shown)")
                    continue
                entry = _entry(name, position, raw, problems, allow_http)
                if entry is not None:
                    entries[name] = entry
        named = data.get("roles")
        if "roles" not in data:
            problems.append("roles: missing (roles.planner is required)")
        elif not isinstance(named, dict):
            problems.append(f"roles: must be a mapping of roles ({', '.join(ROLES)}) to entry names")
        else:
            unused = _UNUSED_ROLES.intersection(named)
            if unused:
                message = "Unused model roles: " + ", ".join(sorted(unused))
                if diagnostic is None:
                    print(message, file=sys.stderr)
                else:
                    diagnostic(message)
            for role, target in named.items():
                if role in unused:
                    continue
                if role not in ROLES:
                    problems.append(f"roles: {shown_field(role)} is not a role ({', '.join(ROLES)})")
                elif not isinstance(target, str) or not isinstance(models, dict) or target not in models:
                    problems.append(f"roles.{role}: must name an entry under models")
                else:
                    roles[role] = target
            if PLANNER not in named:
                problems.append("roles.planner: missing (required)")
    if problems:
        shown = problems[:20] + ([f"... and {len(problems) - 20} more"] if len(problems) > 20 else [])
        raise ConfigError(f"models file {path}: " + "; ".join(shown))
    return ModelsFile(path=path, entries=entries, roles=roles)


def load_models(path: Path, *, explicit: bool = False, allow_http: bool = False, diagnostic=None) -> ModelsFile | None:
    return read_config_file(path, "models", explicit, partial(parse_models, allow_http=allow_http, diagnostic=diagnostic),
                            missing_hint="create it (see models.example.yml) or omit --models to use LLM_*")


def _environment_entry(allow_http: bool) -> ModelEntry:
    problems: list[str] = []
    url = _base_url("LLM_BASE_URL", os.environ.get("LLM_BASE_URL"), problems, allow_http)
    model = _model("LLM_MODEL", os.environ.get("LLM_MODEL"), problems)
    if problems:
        raise ConfigError("; ".join(problems))
    return ModelEntry(ENV_ENTRY, url, model, "LLM_API_KEY", label=ENV_ENTRY)


def _target(entry: ModelEntry, models: ModelsFile | None) -> ModelTarget:
    key = entry.api_key()
    keys = (item.api_key() for item in models.entries.values()) if models else (key,)
    if any(has_credential(value, secret) for secret in keys
           for value in (entry.name, entry.model, entry.base_url)):
        raise ConfigError("Model entry names, models and endpoints must not contain an API key")
    return ModelTarget(llm=LLMSettings(entry.base_url, entry.model, key), entry=entry.name,
                       max_tokens=entry.max_tokens, temperature=entry.temperature, api=entry.api,
                       max_tokens_param=entry.max_tokens_param, reasoning_effort=entry.reasoning_effort,
                       timeout_s=entry.timeout_s, vision=entry.vision)


def resolve(role: str, models: ModelsFile | None = None, *, allow_http: bool = False) -> ModelTarget:
    """Read the role's current key. An absent models file uses the shared environment entry."""
    if role not in ROLES or role != PLANNER and models is None:
        raise ValueError(f"unknown role {role!r}")
    return _target(models.entry(role) if models else _environment_entry(allow_http), models)


def resolve_entry(name: str, models: ModelsFile | None = None, *, allow_http: bool = False) -> ModelTarget | None:
    """Look up a named target, for a lean profile."""
    if models is None:
        return _target(_environment_entry(allow_http), None) if name == ENV_ENTRY else None
    entry = models.entries.get(name)
    return _target(entry, models) if entry else None
