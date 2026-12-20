"""OpenAI-compatible chat and Responses transport."""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from urllib.parse import unquote

import httpx

from revit_harness.config_file import is_secret_key

_log = logging.getLogger(__name__)
DEFAULT_TITLE = "revit-harness"

# Seconds one read may wait (a models file entry's timeout_s replaces it for that entry):
# a thinking model may be silent for minutes before its first token, and a responses call
# sends nothing until it is done.
DEFAULT_TIMEOUT = 300.0
# One completion from request to last byte; the read timeout still bounds every single
# read. A read timeout above DEFAULT_TIMEOUT (timeout_s up to 900) extends it by as much
# (call_deadline).
MODEL_CALL_DEADLINE = 600.0
# The output limit of a call whose models file entry sets no max_tokens (and of every call
# without a models file). A thinking model spends it on thinking too, so it is well above
# what a reply needs (it was 4096). Read at call time.
DEFAULT_MAX_TOKENS = 16384

CHAT_API, RESPONSES_API = "chat", "responses"
APIS = (CHAT_API, RESPONSES_API)
MAX_TOKENS_PARAMS = ("max_tokens", "max_completion_tokens")
REASONING_EFFORTS = ("low", "medium", "high", "xhigh")

_SURROGATE = re.compile(r"[\ud800-\udfff]")


def clean_surrogates(value):
    """Replace lone surrogates in decoded JSON. A decoded valid pair is one astral character."""
    if isinstance(value, str):
        if value.isascii() or not _SURROGATE.search(value):
            return value
        return _SURROGATE.sub("\ufffd", value)
    if isinstance(value, list):
        return [clean_surrogates(item) for item in value]
    if isinstance(value, dict):
        return {clean_surrogates(key): clean_surrogates(item) for key, item in value.items()}
    return value


def has_credential(value: str, key: str) -> bool:
    """Detect credentials in model configuration and provider replies."""
    return is_secret_key(key) and key in value


class LLMError(Exception):
    """The model endpoint refused or failed; ``status`` is the HTTP status."""

    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


class TransportError(LLMError):
    """A transient endpoint or connection failure, distinct from a refused request or invalid reply."""


class TransportTimeout(TransportError):
    """A transport deadline expired before the caller's own deadline."""


@dataclass(frozen=True)
class LLMSettings:
    base_url: str
    model: str
    api_key: str = field(repr=False)

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.model and self.api_key)


@dataclass(frozen=True)
class ModelTarget:
    """The endpoint, credentials and provider options for one role call."""
    llm: LLMSettings
    entry: str | None = None
    max_tokens: int | None = None
    temperature: float | None = None
    api: str | None = None
    max_tokens_param: str | None = None
    reasoning_effort: str | None = None
    timeout_s: int | None = None
    title: str | None = None
    vision: bool = False

    @property
    def base_url(self) -> str:
        return self.llm.base_url

    @property
    def model(self) -> str:
        return self.llm.model

    @property
    def api_key(self) -> str:
        return self.llm.api_key

    @property
    def options(self) -> dict:
        """The keyword arguments for ``stream_completion`` beyond its defaults: only what
        the entry sets (nothing without the file, so the request is the same as before);
        ``timeout_s`` goes as ``timeout``."""
        return {name: value for name, value in (("max_tokens", self.max_tokens),
                                                ("temperature", self.temperature),
                                                ("title", self.title),
                                                ("api", self.api),
                                                ("max_tokens_param", self.max_tokens_param),
                                                ("reasoning_effort", self.reasoning_effort),
                                                ("timeout", None if self.timeout_s is None else float(self.timeout_s)))
                if value is not None}


def is_loopback_host(host: str) -> bool:
    """``localhost`` (or a name under it) or a literal loopback address, in any form the
    system resolver reads (``127.1``, ``::ffff:127.0.0.1``)."""
    if _is_localhost(host):
        return True
    ip = _literal_address(host)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip is not None and ip.is_loopback


_LEGACY_IPV4_PART = re.compile(r"0[xX][0-9a-fA-F]+|0[0-7]*|[1-9][0-9]*")


def _legacy_ipv4(host: str) -> ipaddress.IPv4Address | None:
    """The IPv4 address a numeric host means to the system resolver (inet_aton), which
    is what the connection would use: one to four parts, each decimal, octal (leading
    0) or hex (0x), the last filling the remaining bytes - ``127.1``, ``0x7f.1``,
    ``2130706433``. None for anything else."""
    parts = host.split(".")
    if not 1 <= len(parts) <= 4 or not all(_LEGACY_IPV4_PART.fullmatch(p) for p in parts):
        return None
    values = [int(p, 16) if p[:2] in ("0x", "0X") else int(p, 8) if p.startswith("0") else int(p)
              for p in parts]
    *head, last = values
    if any(v > 255 for v in head) or last >= 256 ** (4 - len(head)):
        return None
    return ipaddress.IPv4Address(sum(v << (24 - 8 * i) for i, v in enumerate(head)) + last)


def _literal_address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """``host`` as an IP address (an IPv6 zone id and a trailing dot dropped, inet_aton's
    short forms read as IPv4), or None for a name."""
    bare = host.split("%", 1)[0]
    if bare.endswith(".") and ":" not in bare:
        bare = bare[:-1]
    try:
        return ipaddress.ip_address(bare)
    except ValueError:
        return _legacy_ipv4(bare)


def _is_localhost(host: str) -> bool:
    """``localhost`` and every name under it are loopback by definition (RFC 6761)."""
    name = host.rstrip(".").lower()
    return name == "localhost" or name.endswith(".localhost")


def completions_url(base_url: str) -> str:
    """The address one completion is POSTed to."""
    return f"{base_url}/chat/completions"


def responses_url(base_url: str) -> str:
    """The address one call of the responses api is POSTed to."""
    return f"{base_url}/responses"


@dataclass
class ToolCall:
    """One function call the model asked for; ``arguments`` is the raw JSON text. ``extra``:
    the keys the provider sent on the call beyond ``index``, ``id``, ``type`` and ``function``
    (chat api; Gemini's ``extra_content``), to go back with the call (``ProviderMemory``) -
    never part of the session's message, never logged."""
    id: str
    name: str
    arguments: str
    extra: dict = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.id = clean_surrogates(self.id)
        self.name = clean_surrogates(self.name)
        self.arguments = clean_surrogates(self.arguments)

    def as_message_part(self) -> dict:
        """The entry of an assistant message's ``tool_calls`` list."""
        return {"id": self.id, "type": "function",
                "function": {"name": self.name, "arguments": self.arguments}}


# The keys of a streamed tool call every OpenAI-compatible provider sends; anything else on
# the call is the provider's own and goes back with it.
_TOOL_CALL_KEYS = frozenset({"index", "id", "type", "function"})
# Tool calls a ProviderMemory keeps (oldest forgotten first): of the order of the messages a
# session typically keeps.
MEMORY_CALLS = 64
# Bytes of one kept value's JSON at most; a larger one is not kept (its call goes back plain).
MEMORY_VALUE_MAX = 64 * 1024
# What a key holds when it cannot be told which reply it belongs to (two different values came
# for it) or its value cannot be replayed as bounded UTF-8 JSON: recalled as nothing.
_UNUSABLE = object()


def _fits_memory(value: object, limit: int) -> bool:
    try:
        return len(json.dumps(value, ensure_ascii=False).encode("utf-8")) <= limit
    except (TypeError, ValueError):
        # Includes UnicodeEncodeError. Provider state must be replayed verbatim.
        return False


def call_keys(messages: list[dict]) -> set[tuple[str, str, str]]:
    """``(id, name, arguments)`` of every tool call in ``messages``' assistant turns."""
    keys = set()
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        for part in message.get("tool_calls") or []:
            if isinstance(part, dict):
                function = part.get("function") if isinstance(part.get("function"), dict) else {}
                keys.add((str(part.get("id", "")), str(function.get("name", "")), str(function.get("arguments", ""))))
    return keys


class ProviderMemory:
    """What a provider returned with a tool call that must go back with that call in the
    following requests, kept by call for the endpoint and model that returned it:

    - chat api: the call's own extra keys (``ToolCall.extra``, e.g. Gemini's
      ``extra_content``), put back on that call's entry of the assistant message when the
      next request goes to the same completions URL and model;
    - responses api: the reply's whole output list (reasoning items with their encrypted
      content, function calls, a message), sent instead of the assistant message whose tool
      calls it produced (stateless: ``store`` is false).

    A call is known by its id, name and arguments. A provider that gives no ids (the host's
    ``call_<n>``) or numbers its calls from ``call_0`` in every reply can make two calls of
    the same tool with the same arguments share a key: when a second, different value comes
    for a key that holds one, the key is marked unusable and neither call gets anything back
    - it goes back plain (no ``extra_content``; ``function_call`` items without ids instead of
    the reply's output) rather than with the other reply's data. A value whose JSON is over
    ``MEMORY_VALUE_MAX`` bytes is not kept either (its call goes back plain). One per chat
    session (``Session.provider_memory``), in memory only, at most ``MEMORY_CALLS`` calls, and
    trimmed with the session's history (``retain``); it never goes to disk, a log or another
    endpoint."""

    def __init__(self, limit: int = MEMORY_CALLS, value_max: int = MEMORY_VALUE_MAX):
        self._limit = limit
        self._value_max = value_max
        self._items: dict[tuple[str, str, str, str], object] = {}

    def __len__(self) -> int:
        return len(self._items)

    def __repr__(self) -> str:                    # never the values
        return f"ProviderMemory({len(self._items)} calls)"

    @staticmethod
    def _key(origin: str, call_id: str, name: str, arguments: str) -> tuple[str, str, str, str]:
        return (origin, call_id, name, arguments)

    def remember(self, origin: str, call: ToolCall, value: object) -> None:
        """Keep ``value`` for ``call``; a key that already holds another value becomes unusable,
        and so does one whose value is too large or cannot be encoded verbatim."""
        key = self._key(origin, call.id, call.name, call.arguments)
        old = self._items.pop(key, None)
        if old is not None and (old is _UNUSABLE or old != value):
            value = _UNUSABLE                     # two replies for one key: which is which cannot be told
        elif not _fits_memory(value, self._value_max):
            value = _UNUSABLE
        self._items[key] = value
        while len(self._items) > self._limit:
            del self._items[next(iter(self._items))]

    def recall(self, origin: str, part: dict) -> object | None:
        """What was kept for the tool call ``part`` (an entry of a message's ``tool_calls``);
        None for a call with nothing kept, or an unusable key."""
        if not self._items or not isinstance(part, dict):
            return None
        function = part.get("function") if isinstance(part.get("function"), dict) else {}
        key = self._key(origin, str(part.get("id", "")), str(function.get("name", "")),
                        str(function.get("arguments", "")))
        value = self._items.get(key)
        return None if value is _UNUSABLE else value

    def retain(self, calls: set[tuple[str, str, str]]) -> None:
        """Forget every call that is not in ``calls`` (``call_keys`` of the session's history after
        it was trimmed): what the history no longer has is never sent again."""
        for key in [key for key in self._items if key[1:] not in calls]:
            del self._items[key]


def _origin(url: str, model: str) -> str:
    """Whose data a ``ProviderMemory`` entry is: the URL the call went to and the model."""
    return f"{url}\n{model}"


def with_call_extras(messages: list[dict], memory: ProviderMemory | None, origin: str) -> list[dict]:
    """``messages`` with each tool call's extra keys put back (chat api), for calls this endpoint
    and model returned; the same list when there is nothing to add."""
    if memory is None or not len(memory):
        return messages
    out: list[dict] | None = None
    for index, message in enumerate(messages):
        if not isinstance(message, dict) or message.get("role") != "assistant" or not message.get("tool_calls"):
            continue
        parts = message["tool_calls"]
        extras = [memory.recall(origin, part) for part in parts]
        if not any(extras):
            continue
        if out is None:
            out = list(messages)
        out[index] = {**message, "tool_calls": [
            {**part, **extra} if isinstance(extra, dict) and extra else part for part, extra in zip(parts, extras)]}
    return messages if out is None else out


def assistant_message(content: str, tool_calls: list[ToolCall] | None = None) -> dict:
    """The assistant turn to keep in the history: its text and/or the calls it made."""
    message: dict = {"role": "assistant", "content": content or None}
    if tool_calls:
        message["tool_calls"] = [c.as_message_part() for c in tool_calls]
    return message


def tool_message(call: ToolCall, result) -> dict:
    """A tool result for the next request; ``result`` is JSON-encoded unless it is text."""
    content = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
    return {"role": "tool", "tool_call_id": call.id, "content": clean_surrogates(content)}


async def _before(deadline: float, awaitable, limit: float = MODEL_CALL_DEADLINE):
    """``await awaitable``, but no later than ``deadline`` (event loop time); ``limit`` is the
    number of seconds the deadline was set to, for the message."""
    try:
        async with asyncio.timeout_at(deadline):
            return await awaitable
    except TimeoutError:
        raise TransportTimeout(f"Model endpoint did not finish within {limit:g}s", status=502) from None


def call_deadline(timeout: float) -> float:
    """Seconds one model call may take in all: ``MODEL_CALL_DEADLINE``, longer by as much as the
    read timeout is above ``DEFAULT_TIMEOUT`` (timeout_s up to 900: a responses call is one long
    read, and it must be able to use all of it)."""
    return MODEL_CALL_DEADLINE + max(0.0, timeout - DEFAULT_TIMEOUT)


class OutputLimitError(LLMError):
    """A reply that used up its output limit before it wrote a word or called a tool; ``param``
    and ``limit`` name the limit as it was sent (``max_tokens 16384``). Callers can use both fields in a notice."""

    def __init__(self, param: str, limit: int):
        super().__init__(f"The model used up its output limit ({param} {limit}) before it wrote a reply or "
                         f"called a tool - most likely on thinking. Raise max_tokens for this model in the "
                         f"models file, or lower its reasoning_effort.", status=502)
        self.param = param
        self.limit = limit


def output_limit_error(param: str, limit: int) -> OutputLimitError:
    """A reply that used up its output limit before it wrote a word or called a tool."""
    return OutputLimitError(param, limit)


# -- token usage -----------------------------------------------------------------

@dataclass
class Usage:
    """The token counts of one model call, normalised across providers; ``None`` is a
    number the provider did not report (never read as 0).

    ``input`` is every prompt token of the call, cached ones included; ``cache_read`` is
    the part of it served from the provider's prompt cache and ``cache_write`` the part
    written to it. Which provider field feeds which number: ``parse_usage``."""
    input: int | None = None
    output: int | None = None
    cache_read: int | None = None
    cache_write: int | None = None

    def as_dict(self) -> dict:
        return {"input": self.input, "output": self.output,
                "cache_read": self.cache_read, "cache_write": self.cache_write}

    def merged(self, later: Usage) -> Usage:
        """This usage updated by a later ``usage`` object of the same stream, field by field:
        a number in ``later`` replaces this one, a ``None`` there erases nothing. A provider
        that repeats a running total still ends with its last total."""
        return Usage(*(new if new is not None else old for old, new in zip(
            (self.input, self.output, self.cache_read, self.cache_write),
            (later.input, later.output, later.cache_read, later.cache_write))))


@dataclass
class CallStats:
    """What ``stream_completion`` learned about one call, filled in as the call goes.

    ``accepted``: the endpoint answered 2xx, so the call may have cost tokens even when
    the stream broke later. ``asked_usage``: the request that was answered carried
    ``stream_options.include_usage``. ``retried``: the first attempt was refused for that
    option and the call was sent again without it."""
    usage: Usage = field(default_factory=Usage)
    accepted: bool = False
    asked_usage: bool = False
    retried: bool = False
    allow_usage_retry: bool = True
    # The reply ended at its output limit: whatever it holds (text, a tool call) may be incomplete.
    cut: bool = False
    # Reasoning tokens as the provider counted them (already part of ``usage.output`` where the
    # provider includes them there); None when it reported none.
    reasoning: int | None = None
    # The reply's finish reason as sent: stop, length, tool_calls...; for the responses api the
    # status, or the reason a reply is incomplete. None when none arrived.
    finish: str | None = None
    # Reasoning the provider streamed in plain form, for the opt-in request trace only. Never
    # the encrypted content, and not kept for a call that carries an image.
    reasoning_parts: list[str] = field(default_factory=list, repr=False)
    reasoning_chars: int = 0
    # Opt-in body observer. It receives the exact JSON payload, never HTTP headers.
    request_bodies: list[dict] | None = field(default=None, repr=False)
    # Shared only by calls in one turn. Each image URL maps to its full base64 body.
    image_marker_cache: dict[str, str] | None = field(default=None, repr=False)
    argument_delta: Callable[[str], None] | None = field(default=None, repr=False)
    # A content-free signal for streamed thinking, which is never yielded as reply text.
    reasoning_delta: Callable[[], None] | None = field(default=None, repr=False)


FINISH_CHARS = 40             # a finish reason is a short word
REASONING_TEXT_CHARS = 400_000  # plain reasoning kept per call for the request trace


def _keep_reasoning(stats: CallStats, text: str) -> None:
    remaining = REASONING_TEXT_CHARS - stats.reasoning_chars
    stats.reasoning_chars += len(text)
    if stats.request_bodies is not None and remaining > 0 and text:
        stats.reasoning_parts.append(clean_surrogates(text[:remaining]))


# The largest count taken as a number: beyond it a value is not a token count (and could
# not be summed safely in SQLite or represented exactly in the browser).
MAX_COUNT = 2 ** 53


def _count(value) -> int | None:
    """A token count as the JSON gave it: an integer from 0 to ``MAX_COUNT`` (``12.0`` is
    12), else None - negatives, fractions, booleans, text and absurd sizes are unknown."""
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not value.is_integer():
            return None
        value = int(value)
    if isinstance(value, int) and 0 <= value <= MAX_COUNT:
        return value
    return None


def _first(*values: int | None) -> int | None:
    return next((v for v in values if v is not None), None)


def _sub(usage: dict, key: str) -> dict:
    value = usage.get(key)
    return value if isinstance(value, dict) else {}


def parse_usage(raw) -> Usage:
    """One provider ``usage`` object as ``Usage``; anything absent or not a count is None.

    - OpenAI-compatible (OpenAI, DeepSeek, Gemini's and Anthropic's compatibility
      endpoints, gateways such as OpenRouter or new-api): ``prompt_tokens`` is the whole
      prompt, cached tokens included (DeepSeek: hit + miss). Cache reads come from
      ``prompt_tokens_details.cached_tokens``, else DeepSeek's ``prompt_cache_hit_tokens``,
      else a relayed ``cache_read_input_tokens``; cache writes from
      ``prompt_tokens_details.cache_write_tokens``, else new-api's
      ``prompt_tokens_details.cached_creation_tokens``, else a relayed
      ``cache_creation_input_tokens``. Output is ``completion_tokens``.
    - Anthropic's own shape relayed as is (no ``prompt_tokens``; ``input_tokens`` next to
      ``cache_read_input_tokens`` / ``cache_creation_input_tokens``): ``input_tokens``
      counts only the uncached tail, so ``input`` is the sum of the three - unknown when
      either cache count is missing.
    - Responses-style (``input_tokens`` with ``input_tokens_details``): ``input_tokens`` is
      the whole prompt, reads and writes in its details. Output is ``output_tokens``.

    Output, every shape: ``completion_tokens`` (``output_tokens``), unless ``total_tokens``
    is a valid count larger than input + that - then ``total_tokens - input``. Gemini's
    compatibility endpoint leaves the thinking tokens out of ``completion_tokens`` and
    counts them only in ``total_tokens``; they are billed as output. Reasoning tokens a
    provider lists in ``completion_tokens_details.reasoning_tokens`` are never added on
    top: OpenAI's ``completion_tokens`` already includes them (and its total is input +
    completion, so the rule changes nothing there).
    """
    if not isinstance(raw, dict):
        return Usage()
    completion = _first(_count(raw.get("completion_tokens")), _count(raw.get("output_tokens")))
    prompt_details, input_details = _sub(raw, "prompt_tokens_details"), _sub(raw, "input_tokens_details")
    # The cache counts, whichever names this provider uses (a chunk may carry them alone).
    read = _first(_count(prompt_details.get("cached_tokens")), _count(raw.get("prompt_cache_hit_tokens")),
                  _count(raw.get("cache_read_input_tokens")), _count(input_details.get("cached_tokens")))
    write = _first(_count(prompt_details.get("cache_write_tokens")),
                   _count(prompt_details.get("cached_creation_tokens")),
                   _count(raw.get("cache_creation_input_tokens")), _count(input_details.get("cache_write_tokens")))
    prompt = _count(raw.get("prompt_tokens"))
    if prompt is not None:
        whole = prompt
    elif "cache_read_input_tokens" in raw or "cache_creation_input_tokens" in raw:
        # Anthropic's own shape: input_tokens is only the tail after the cached prefix.
        tail = _count(raw.get("input_tokens"))
        anthropic_read = _count(raw.get("cache_read_input_tokens"))
        anthropic_write = _count(raw.get("cache_creation_input_tokens"))
        parts = (tail, anthropic_read, anthropic_write)
        whole = _count(sum(parts)) if None not in parts else None
        read, write = anthropic_read, anthropic_write
    else:
        whole = _count(raw.get("input_tokens"))
    usage = Usage(input=whole, output=completion, cache_read=read, cache_write=write)
    total = _count(raw.get("total_tokens"))
    if None not in (total, usage.input, completion) and total > usage.input + completion:
        usage.output = total - usage.input              # thinking counted only in the total
    return usage


# (completion URL, model) pairs that refused ``stream_options``: a 4xx naming it, and the
# same call accepted without it. Later calls of that pair go out without the option. In
# memory for the life of the process, bounded (oldest forgotten first). Keyed by model
# too: one gateway may put several providers behind one address.
USAGE_OPTION = {"include_usage": True}
_REFUSES_USAGE_OPTION: dict[tuple[str, str], None] = {}
_REFUSES_USAGE_OPTION_MAX = 256


def _refuses_usage_option(url: str, model: str) -> bool:
    return (url, model) in _REFUSES_USAGE_OPTION


def _remember_refusal(url: str, model: str) -> None:
    _REFUSES_USAGE_OPTION[(url, model)] = None
    while len(_REFUSES_USAGE_OPTION) > _REFUSES_USAGE_OPTION_MAX:
        del _REFUSES_USAGE_OPTION[next(iter(_REFUSES_USAGE_OPTION))]


def reset_usage_option_memory() -> None:
    _REFUSES_USAGE_OPTION.clear()


def _names_usage_option(status: int, body: str) -> bool:
    """A 4xx whose body names the option may be the endpoint not taking it - worth one
    retry without it. Never 401 or 403: those are about the key, whatever the body says."""
    text = body.lower()
    return 400 <= status < 500 and status not in (401, 403) and (
        "stream_options" in text or "include_usage" in text)


def _merge_tool_call(calls: dict[int, dict], fragment: dict) -> None:
    """Fold one streamed ``tool_calls`` delta into the call it belongs to."""
    if not isinstance(fragment, dict):
        return
    try:
        index = int(fragment.get("index", len(calls)))
    except (TypeError, ValueError):
        index = len(calls)
    call = calls.setdefault(index, {"id": "", "name": "", "arguments": "", "extra": {}})
    if fragment.get("id"):
        call["id"] = str(fragment["id"])
    function = fragment.get("function") or {}
    if function.get("name"):
        call["name"] += str(function["name"])
    if function.get("arguments"):
        call["arguments"] += str(function["arguments"])
    for key, value in fragment.items():
        # The provider's own keys (Gemini: extra_content with the thought signature); a later
        # fragment's value replaces an earlier one, an empty one erases nothing.
        if key not in _TOOL_CALL_KEYS and isinstance(key, str) and value is not None:
            call["extra"][key] = value


def _not_configured() -> LLMError:
    return LLMError(
        "No model configured: set the model endpoint, name and key environment variable.",
        status=400,
    )


def _reply_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _reply_strings(item)
    elif isinstance(value, dict):
        for name, item in value.items():
            if isinstance(name, str):
                yield name
            yield from _reply_strings(item)


def _check_reply(value, key: str) -> None:
    """A provider can echo Authorization in content, errors or tool arguments."""
    if is_secret_key(key) and any(key in text for text in _reply_strings(value)):
        raise LLMError("Model endpoint included a credential in its reply")


def _safe_delta(pending: str, token: str, key: str) -> tuple[str, str]:
    text = pending + token
    if not is_secret_key(key):
        return text, ""
    _check_reply(text, key)
    # A credential may straddle SSE chunks. Hold only a possible prefix.
    index = text.find(key[0], max(0, len(text) - len(key)))
    while index >= 0:
        if key.startswith(text[index:]):
            return text[:index], text[index:]
        index = text.find(key[0], index + 1)
    return text, ""


_JSON_ESCAPE = re.compile(r'\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})')


def _error_echoes_key(body: str, key: str) -> bool:
    if not key:
        return False
    # A provider can quote only the middle of a credential. Decode JSON string
    # escapes even in a plain-text diagnostic or a malformed JSON envelope.
    width = min(12, len(key))
    pieces = {key[i:i + width] for i in range(len(key) - width + 1)}
    for text in {body, unquote(body)}:
        decoded = _JSON_ESCAPE.sub(lambda m: json.loads('"' + m[0] + '"'), text)
        for candidate in {text, decoded, unquote(decoded)}:
            if any(piece in candidate for piece in pieces):
                return True
    return False


_BASE64_CHAR = r"[A-Za-z0-9+/=]"
_BASE64_PREFIX = re.compile(_BASE64_CHAR + "{31}")
_BASE64_TAIL = re.compile(_BASE64_CHAR + "*")


def _image_bodies(messages, cache):
    if cache is None:
        cache = {}
    bodies = []
    for message in messages:
        content = message.get("content")
        if message.get("role") == "user" and isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    url = part["image_url"]["url"]
                    if url not in cache:
                        cache[url] = url.partition(",")[2]
                    if cache[url]:
                        bodies.append(cache[url])
    return bodies


def _check_image_echo(text, bodies, calls=()):
    # Share the probe budget across reply text and arguments. One extra character
    # in a qualifying run is enough to refuse an incompletely checked reply.
    remaining = 64_000
    for part in (text, *(call.arguments for call in calls)):
        pos = 0
        while match := _BASE64_PREFIX.search(part, pos):
            start = match.start()
            limit = start + remaining
            end = _BASE64_TAIL.match(part, start, limit + 1).end()
            # A 31-character probe every 16 positions catches a whole copied run
            # of 31+ characters or a copy of 46+ anywhere in a longer run.
            for offset in range(start, min(end, limit) - 30, 16):
                fragment = part[offset:offset + 31]
                if any(fragment in body for body in bodies):
                    raise LLMError("Model endpoint echoed the image attachment")
            if end > limit:
                raise LLMError("Model reply is too long to check against the image attachment")
            remaining -= end - start
            pos = end


def _provider_error(status: int, body: str, key: str) -> LLMError:
    # Authentication diagnostics commonly quote Authorization. Keep other
    # provider diagnostics (unsupported parameters, output limits) useful.
    message = f"Model endpoint returned HTTP {status}"
    if status not in (401, 403) and not _error_echoes_key(body, key):
        message += f": {body[:300]}"
    error = LLMError
    if status in (408, 504):
        error = TransportTimeout
    elif status == 429 or status >= 500:
        error = TransportError
    return error(message, status=502)


def _transport_error(exc):
    error = TransportTimeout if isinstance(exc, httpx.TimeoutException) else TransportError
    return error(f"Model endpoint unreachable: {type(exc).__name__}", status=502)


async def stream_completion(
    llm: LLMSettings,
    messages: list[dict],
    *,
    tools: list[dict] | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    stats: CallStats | None = None,
    api: str = CHAT_API,
    max_tokens_param: str = "max_tokens",
    reasoning_effort: str | None = None,
    memory: ProviderMemory | None = None,
    title: str = DEFAULT_TITLE,
) -> AsyncIterator[str | list[ToolCall]]:
    """Stream one chat completion: content deltas as they arrive (``str``) and,
    when the model called tools, one ``list[ToolCall]`` at the end, assembled
    from the streamed fragments (each call's ``id`` and ``name`` arrive once,
    its ``arguments`` in pieces, all keyed by ``index``).

    ``stats``, when given, is filled in as the call goes: whether the endpoint
    accepted it, and the token usage the stream's ``usage`` objects carried
    (``parse_usage``, merged field by field; all ``None`` when there was none). The
    request asks for usage with ``stream_options.include_usage``; an endpoint that
    answers a 4xx naming that option (not 401 / 403) is asked once more without it
    (``stats.retried``), and only when that retry is accepted is the endpoint and
    model remembered and not asked again while the process runs.

    ``temperature`` is 0.3 when not given. ``max_tokens`` (``DEFAULT_MAX_TOKENS`` when not
    given) goes out under ``max_tokens_param``; ``reasoning_effort`` only when given. ``memory``: the session's
    ``ProviderMemory`` - the extra keys of a tool call this endpoint and model returned go
    back on that call, and the extra keys of this reply's calls are kept there. ``api``
    ``"responses"`` hands the call to ``stream_responses`` (which takes no
    ``max_tokens_param`` and sends a temperature only when one is given).

    A reply that ends for its output limit (finish_reason ``length``) with no text and no
    tool call raises ``output_limit_error``. Raises ``LLMError`` when the endpoint answers
    with an error status; the message carries the status and a short body excerpt, never
    the request.
    """
    if api == RESPONSES_API:
        async for item in stream_responses(llm, messages, tools=tools, temperature=temperature,
                                           max_tokens=max_tokens, timeout=timeout, stats=stats,
                                           reasoning_effort=reasoning_effort, memory=memory, title=title):
            yield item
        return
    if not llm.configured:
        raise _not_configured()
    max_tokens = DEFAULT_MAX_TOKENS if max_tokens is None else max_tokens
    stats = stats if stats is not None else CallStats()
    url = completions_url(llm.base_url)
    image_bodies = _image_bodies(messages, stats.image_marker_cache)
    image_reply = []
    origin = _origin(url, llm.model)
    headers = {
        "Authorization": f"Bearer {llm.api_key}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "X-Title": title,
    }
    payload: dict = {
        "model": llm.model,
        "messages": with_call_extras(messages, memory, origin),
        "temperature": 0.3 if temperature is None else temperature,
        max_tokens_param: max_tokens,
        "stream": True,
    }
    if reasoning_effort is not None:
        payload["reasoning_effort"] = reasoning_effort
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    ask_usage = not _refuses_usage_option(url, llm.model)
    calls: dict[int, dict] = {}          # index -> {id, name, arguments, extra}
    finish: str | None = None
    wrote = False
    pending = ""
    client_timeout = httpx.Timeout(timeout, connect=15.0)
    # httpx's timeouts are per read: an endpoint that sends a byte now and then would
    # hold the call forever. Every wait below also stops at this deadline.
    limit = call_deadline(timeout)
    deadline = asyncio.get_running_loop().time() + limit
    try:
        # Bind credentials to this endpoint even if the provider redirects.
        async with httpx.AsyncClient(timeout=client_timeout, follow_redirects=False) as client:
            while True:
                body_json = {**payload, "stream_options": USAGE_OPTION} if ask_usage else payload
                if stats.request_bodies is not None:
                    stats.request_bodies.append(body_json)
                async with contextlib.AsyncExitStack() as stack:
                    try:
                        resp = await _before(deadline, stack.enter_async_context(
                            client.stream("POST", url, headers=headers, json=body_json)), limit)
                    except UnicodeEncodeError:
                        raise LLMError("Cannot encode model request") from None
                    if 300 <= resp.status_code < 400:
                        raise LLMError(f"Model endpoint returned HTTP {resp.status_code}: redirects are not followed",
                                       status=502)
                    if resp.status_code >= 400:
                        body = (await _before(deadline, resp.aread(), limit)).decode("utf-8", "replace")
                        if stats.allow_usage_retry and ask_usage and _names_usage_option(resp.status_code, body):
                            # Perhaps the provider does not take the option: once more without
                            # it. Remembered only if that attempt is accepted (below).
                            _log.info("model endpoint answered HTTP %d naming stream_options (%s): "
                                      "asking once more without it", resp.status_code, llm.model)
                            ask_usage = False
                            stats.retried = True
                            continue
                        raise _provider_error(resp.status_code, "" if image_bodies else body, llm.api_key)
                    stats.accepted = True
                    stats.asked_usage = ask_usage
                    if stats.retried:
                        _remember_refusal(url, llm.model)
                        _log.info("model endpoint takes the call without stream_options (%s): not asking "
                                  "this endpoint and model for usage again; read only if it sends it anyway",
                                  llm.model)
                    lines = resp.aiter_lines()
                    while True:
                        try:
                            line = await _before(deadline, anext(lines), limit)
                        except StopAsyncIteration:
                            break
                        if not line.startswith("data: "):
                            continue
                        data = line[6:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(chunk, dict):
                            continue
                        if isinstance(chunk.get("usage"), dict):
                            # OpenAI sends it once, in a chunk with no choices; some providers
                            # repeat a running total, some split it over chunks. A later number
                            # replaces an earlier one; a missing one erases nothing.
                            stats.usage = stats.usage.merged(parse_usage(chunk["usage"]))
                            thought = _count(_sub(chunk["usage"], "completion_tokens_details").get("reasoning_tokens"))
                            if thought is not None:
                                stats.reasoning = thought
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        choice = choices[0] if isinstance(choices[0], dict) else {}
                        if choice.get("finish_reason"):
                            finish = str(choice["finish_reason"])
                            stats.finish = clean_surrogates(finish[:FINISH_CHARS])
                        delta = choice.get("delta") or {}
                        thinking = delta.get("reasoning_content") or delta.get("reasoning")
                        if isinstance(thinking, str) and not image_bodies:
                            _keep_reasoning(stats, thinking)
                            if thinking and stats.reasoning_delta:
                                stats.reasoning_delta()
                        token = delta.get("content")
                        if token:
                            wrote = True
                            safe, pending = _safe_delta(pending, clean_surrogates(token), llm.api_key)
                            if safe:
                                if image_bodies:
                                    image_reply.append(safe)
                                else:
                                    yield safe
                        for fragment in delta.get("tool_calls") or []:
                            _merge_tool_call(calls, fragment)
                            if stats.argument_delta and isinstance(fragment, dict):
                                fn = fragment.get("function")
                                if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                                    stats.argument_delta(fn["arguments"])
                break
    except httpx.InvalidURL:
        raise LLMError("Model endpoint URL is not a valid URL", status=400) from None
    except httpx.HTTPError as exc:
        # httpx error text names the URL, not the headers.
        _log.warning("model request failed (%s): %s", llm.model, type(exc).__name__)
        raise _transport_error(exc) from None
    if pending:
        if image_bodies:
            image_reply.append(pending)
        else:
            yield pending
    for call in calls.values():
        _check_reply(call, llm.api_key)
    assembled = [ToolCall(id=c["id"] or f"call_{i}", name=c["name"], arguments=c["arguments"], extra=c["extra"])
                 for i, c in sorted(calls.items()) if c["name"]]
    if image_bodies:
        text = "".join(image_reply)
        await asyncio.to_thread(_check_image_echo, text, image_bodies, assembled)
        if text:
            yield text
    if finish == "length" and stats is not None:
        stats.cut = True
    if finish == "length" and not wrote and not assembled:
        raise output_limit_error(max_tokens_param, max_tokens)
    if memory is not None:
        for call in assembled:
            if call.extra:
                memory.remember(origin, call, dict(call.extra))
    if assembled:
        yield assembled


# -- the responses api -------------------------------------------------------------

def _text_of(content) -> str:
    """A message's content as text: a string as it is, a list of parts their ``text`` joined."""
    if isinstance(content, list):
        return "".join(p["text"] for p in content if isinstance(p, dict) and isinstance(p.get("text"), str))
    return content if isinstance(content, str) else ""


def responses_tools(tools: list[dict]) -> list[dict]:
    """Chat api function definitions in the responses api's flat form, not strict (the chat
    api's default: the schemas here are not written for strict mode)."""
    out = []
    for tool in tools:
        function = tool.get("function") if isinstance(tool, dict) and tool.get("type") == "function" else None
        if not isinstance(function, dict):
            continue
        out.append({"type": "function", "name": function.get("name"),
                    "description": function.get("description", ""),
                    "parameters": function.get("parameters") or {"type": "object", "properties": {}},
                    "strict": False})
    return out


def responses_input(messages: list[dict], memory: ProviderMemory | None = None, origin: str = "") -> list[dict]:
    """The conversation as input items: system, developer and user messages as they are; an
    assistant turn whose tool calls this endpoint and model made is replaced by that reply's
    output items as they came (``ProviderMemory``: reasoning with its encrypted content,
    function calls, a message), any other assistant turn is its text and a ``function_call``
    per tool call; a tool result is a ``function_call_output``."""
    items: list[dict] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role in ("system", "developer", "user"):
            content = message.get("content")
            if role == "user" and isinstance(content, list) and any(isinstance(p, dict) and p.get("type") == "image_url" for p in content):
                content = [{"type": "input_image", "image_url": p["image_url"]["url"]} if p.get("type") == "image_url"
                           else {"type": "input_text", "text": p["text"]} for p in content
                           if isinstance(p, dict) and ("text" in p or p.get("type") == "image_url")]
            else:
                content = _text_of(content)
            items.append({"role": role, "content": content})
        elif role == "assistant":
            parts = [p for p in message.get("tool_calls") or [] if isinstance(p, dict)]
            stored = memory.recall(origin, parts[0]) if memory is not None and parts else None
            if isinstance(stored, list) and all(memory.recall(origin, p) is stored for p in parts[1:]):
                items.extend(stored)
                continue
            text = _text_of(message.get("content"))
            if text:
                items.append({"role": "assistant", "content": text})
            for part in parts:
                function = part.get("function") if isinstance(part.get("function"), dict) else {}
                items.append({"type": "function_call", "call_id": part.get("id"), "name": function.get("name"),
                              "arguments": function.get("arguments") or ""})
        elif role == "tool":
            content = message.get("content")
            items.append({"type": "function_call_output", "call_id": message.get("tool_call_id"),
                          "output": content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)})
    return items


def parse_responses_usage(raw) -> Usage:
    """The responses api's ``usage``: ``input_tokens`` is the whole prompt, its
    ``input_tokens_details.cached_tokens`` the part read from the cache and
    ``input_tokens_details.cache_write_tokens`` the part written to it (when the provider
    reports one); ``output_tokens`` the output, reasoning included (billed as output)."""
    if not isinstance(raw, dict):
        return Usage()
    details = _sub(raw, "input_tokens_details")
    return Usage(input=_count(raw.get("input_tokens")), output=_count(raw.get("output_tokens")),
                 cache_read=_count(details.get("cached_tokens")), cache_write=_count(details.get("cache_write_tokens")))


def _replayable(output: list) -> bool:
    """A reply's output can go back as it came only when every reasoning item in it carries its
    encrypted content: with ``store`` false the provider keeps nothing to look an id up in."""
    return all(isinstance(item, dict) for item in output) and all(
        isinstance(item.get("encrypted_content"), str) and item["encrypted_content"]
        for item in output if item.get("type") == "reasoning")


def _reply_parts(output: list) -> tuple[str, list[ToolCall]]:
    """The text of a reply's message items and its function calls."""
    items = [item for item in output if isinstance(item, dict)]
    text = "".join(part["text"] for item in items if item.get("type") == "message"
                   for part in item.get("content") or []
                   if isinstance(part, dict) and part.get("type") == "output_text" and isinstance(part.get("text"), str))
    calls = [ToolCall(id=str(item.get("call_id") or f"call_{i}"), name=item["name"],
                      arguments=item["arguments"] if isinstance(item.get("arguments"), str) else "")
             for i, item in enumerate(items)
             if item.get("type") == "function_call" and isinstance(item.get("name"), str) and item["name"]]
    return clean_surrogates(text), calls


async def stream_responses(
    llm: LLMSettings,
    messages: list[dict],
    *,
    tools: list[dict] | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    stats: CallStats | None = None,
    reasoning_effort: str | None = None,
    memory: ProviderMemory | None = None,
    title: str = DEFAULT_TITLE,
) -> AsyncIterator[str | list[ToolCall]]:
    """One call of the responses api (``<base_url>/responses``), yielding what
    ``stream_completion`` yields: the reply's text (one ``str``) and its tool calls (one
    ``list[ToolCall]``).

    Not streamed: the call is made whole (``timeout`` bounds the one long read) and its
    result handed on through the same items, so the page's SSE stream is the same as for a
    chat call. Stateless (``store`` false): with ``reasoning_effort`` set the request asks
    for ``reasoning.encrypted_content``, and a reply with tool calls is kept in ``memory``
    so the next request sends its output items back as they came (``responses_input``).
    ``max_tokens`` (``DEFAULT_MAX_TOKENS`` when not given) goes out as ``max_output_tokens``;
    ``temperature`` only when given (some reasoning models refuse it); tools in the flat form,
    ``strict`` false. Usage: ``parse_responses_usage`` (``stats.asked_usage`` stays false: there
    is no option to ask with). ``LLMError`` as ``stream_completion`` raises it; a reply
    ``incomplete`` for ``max_output_tokens`` with no text and no tool call is
    ``output_limit_error``. A failed text-only request includes the provider's error code."""
    if not llm.configured:
        raise _not_configured()
    max_tokens = DEFAULT_MAX_TOKENS if max_tokens is None else max_tokens
    stats = stats if stats is not None else CallStats()
    url = responses_url(llm.base_url)
    image_bodies = _image_bodies(messages, stats.image_marker_cache)
    origin = _origin(url, llm.model)
    headers = {
        "Authorization": f"Bearer {llm.api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Title": title,
    }
    payload: dict = {"model": llm.model, "input": responses_input(messages, memory, origin), "store": False}
    if reasoning_effort is not None:
        payload["reasoning"] = {"effort": reasoning_effort}
        payload["include"] = ["reasoning.encrypted_content"]
    if tools:
        payload["tools"] = responses_tools(tools)
        payload["tool_choice"] = "auto"
    payload["max_output_tokens"] = max_tokens
    if temperature is not None:
        payload["temperature"] = temperature
    limit = call_deadline(timeout)
    deadline = asyncio.get_running_loop().time() + limit
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=15.0), follow_redirects=False) as client:
            if stats.request_bodies is not None:
                stats.request_bodies.append(payload)
            resp = await _before(deadline, client.post(url, headers=headers, json=payload), limit)
    except UnicodeEncodeError:
        raise LLMError("Cannot encode model request") from None
    except httpx.InvalidURL:
        raise LLMError("Model endpoint URL is not a valid URL", status=400) from None
    except httpx.HTTPError as exc:
        _log.warning("model request failed (%s): %s", llm.model, type(exc).__name__)
        raise _transport_error(exc) from None
    if 300 <= resp.status_code < 400:
        raise LLMError(f"Model endpoint returned HTTP {resp.status_code}: redirects are not followed", status=502)
    if resp.status_code >= 400:
        raise _provider_error(resp.status_code, "" if image_bodies else resp.text, llm.api_key)
    stats.accepted = True
    try:
        data = resp.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise LLMError("Model endpoint answered with something that is not a responses api object", status=502)
    stats.usage = parse_responses_usage(data.get("usage"))
    stats.reasoning = _count(_sub(data.get("usage") if isinstance(data.get("usage"), dict) else {},
                                  "output_tokens_details").get("reasoning_tokens"))
    reason = data.get("incomplete_details") if isinstance(data.get("incomplete_details"), dict) else {}
    ended = reason.get("reason") if data.get("status") == "incomplete" and reason.get("reason") else data.get("status")
    stats.finish = clean_surrogates(str(ended)[:FINISH_CHARS]) if isinstance(ended, str) and ended else None
    if data.get("status") == "failed":
        if image_bodies:
            raise LLMError("Model endpoint reported the response failed", status=502)
        error = data.get("error") if isinstance(data.get("error"), dict) else {}
        if is_secret_key(llm.api_key) and _error_echoes_key(str(error.get("code") or ""), llm.api_key):
            raise LLMError("Model endpoint included a credential in its reply")
        code = clean_surrogates(str(error.get("code") or "unknown")[:100])
        raise LLMError(f"Model endpoint reported the response failed ({code})", status=502)
    output = data.get("output") if isinstance(data.get("output"), list) else []
    _check_reply(output, llm.api_key)
    text, calls = _reply_parts(output)
    if not image_bodies:
        for item in output:
            if isinstance(item, dict) and item.get("type") == "reasoning":
                for part in item.get("summary") or []:  # the plain summary; never encrypted_content
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        _keep_reasoning(stats, part["text"])
    if image_bodies:
        await asyncio.to_thread(_check_image_echo, text, image_bodies, calls)
    _check_reply(text, llm.api_key)
    incomplete = data.get("incomplete_details") if isinstance(data.get("incomplete_details"), dict) else {}
    if data.get("status") == "incomplete" and incomplete.get("reason") == "max_output_tokens" and stats is not None:
        stats.cut = True
    if (data.get("status") == "incomplete" and incomplete.get("reason") == "max_output_tokens"
            and not text and not calls):
        raise output_limit_error("max_output_tokens", max_tokens)
    if memory is not None and calls and _replayable(output):
        for call in calls:
            memory.remember(origin, call, output)
    if text:
        yield text
    if calls:
        yield calls
