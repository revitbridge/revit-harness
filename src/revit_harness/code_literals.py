"""Literal sites in bridge templates and a lossless comparison of rendered C# tokens."""
import re
from bisect import bisect_right
from dataclasses import dataclass
from string import digits, hexdigits

from revit_bridge.capabilities.template import CODE, STRING, Lexer, Token, template_slots


KEYWORDS = frozenset("""
abstract as base bool break byte case catch char checked class const continue decimal default delegate do double
else enum event explicit extern false finally fixed float for foreach goto if implicit in int interface internal
is lock long namespace new null object operator out override params private protected public readonly ref return
sbyte sealed short sizeof stackalloc static string struct switch this throw true try typeof uint ulong unchecked
unsafe ushort using virtual void volatile while __arglist __makeref __reftype __refvalue
add alias and ascending async await by descending dynamic equals file from get global group init into join let
managed nameof nint not notnull nuint on or orderby partial record remove required scoped select set unmanaged
var when where with yield
""".split())
_OPERATORS = frozenset("""
++ -- -> && || ?? ?. :: => == != <= >= += -= *= /= %= &= |= ^= << >> .. <<= >>= >>> ??= >>>=
""".split())
_STRINGS = (STRING, "verbatim string literal", "raw string literal")
_COMMENTS = ("line comment", "block comment")


class ExpressionLexer(Lexer):
    """The bridge treats an interpolated string as opaque. Collect its executable holes too."""

    def __init__(self, code):
        super().__init__(code)
        self.expressions = []

    def _hole_end(self, pos, dollars, verbatim, quotes):
        end = super()._hole_end(pos, dollars, verbatim, quotes)
        self.expressions.append((pos, self.code[pos:end - dollars]))
        return end


def groups(words):
    """Match nested delimiters in a token stream with opaque strings and comments."""
    stack, ends, parent = [], {}, {}
    for i, word in enumerate(words):
        if stack:
            parent[i] = stack[-1]
        if word in ("(", "[", "{"):
            stack.append(i)
        elif word in (")", "]", "}") and stack:
            ends[stack.pop()] = i
    return ends, parent


def call_open(words, i):
    """Opening parenthesis after a method name and optional generic type arguments."""
    j = i + 1
    if words[j:j + 1] == ["<"]:
        depth = 1
        j += 1
        while j < len(words) and depth > 0:
            part = words[j]
            if part == "<":
                depth += 1
            elif part in (">", ">>", ">>>"):
                depth -= len(part)
            elif not (part.removeprefix("@").isidentifier() or part in (".", "::", ",", "?", "[", "]", "(", ")")):
                return None
            j += 1
        if depth or j == i + 3:
            return None
    if words[j:j + 1] == ["("]:
        return j


def _number_end(code, pos, end):
    """The bridge yields whole code spans. Keep numeric suffixes and exponent signs together."""
    def consume(i, chars):
        while i < end and code[i] in chars:
            i += 1
        return i

    prefix = code[pos:pos + 2].lower()
    if prefix in ("0x", "0b"):
        pos = consume(pos + 2, (hexdigits if prefix == "0x" else "01") + "_")
    else:
        pos = consume(pos, digits + "_")
        if pos + 1 < end and code[pos] == "." and code[pos + 1] in digits:
            pos = consume(pos + 1, digits + "_")
        if pos < end and code[pos] in "eE":
            pos += 1
            if pos < end and code[pos] in "+-":
                pos += 1
            pos = consume(pos, digits + "_")
    return consume(pos, "uUlLfFdDmM")


def tokens(code):
    """Refine only CODE spans, preserving opaque tokens, offsets and compound operators."""
    for span in Lexer(code).tokens():
        if span.context != CODE:
            yield span
            continue
        i = span.start
        while i < span.end:
            start = i
            ch = code[i]
            if ch.isspace():
                i += 1
                continue
            if ch in digits or (ch == "." and i + 1 < span.end and code[i + 1] in digits):
                i = _number_end(code, i, span.end)
            elif ch.isalpha() or ch in "_@":
                i += 1
                while i < span.end and (code[i].isalnum() or code[i] == "_"):
                    i += 1
            else:
                i += 1
                while i < span.end and code[start:i + 1] in _OPERATORS:
                    i += 1
            yield Token(CODE, start, i)


def same_tokens(executed, rendered):
    """Compare decoded string values. Keep interpolation, comments and numeric spelling exact."""
    def stream(body):
        for token in tokens(body):
            raw = body[token.start:token.end]
            if token.context in (STRING, "verbatim string literal"):
                yield STRING, _string_value(raw)
            else:
                yield token.context, raw

    return list(stream(executed)) == list(stream(rendered))


def wrap(code, width):
    """Split only between whole tokens. Keep placeholder braces, escaped identifiers and u8 suffixes intact."""
    breaks = [*re.finditer(r"\r\n|[\r\n\x85\u2028\u2029]|\Z", code)]
    if all(end.start() - start <= width for start, end in zip([0] + [m.end() for m in breaks], breaks)):
        return code
    spans = list(tokens(code))
    cuts = []
    for left, right in zip(spans, spans[1:]):
        before, after = code[left.start:left.end], code[right.start:right.end]
        if (before == "{" or after == "}" or after.lower() == "u8"
                or before == "\\" or after == "\\" or left.context == "line comment"):
            continue
        # Prefer complete statements and logical clauses, then existing spaces.
        weight = 3 if before == ";" or after in ("||", "&&") else 2 if before == "," else int(left.end < right.start)
        cuts.append((left.end, right.start, weight))
    positions = [c[0] for c in cuts]
    parts = []
    start = 0
    for end in breaks:
        while end.start() - start > width:
            options = cuts[bisect_right(positions, start):bisect_right(positions, start + width)]
            options = [c for c in options if c[1] < end.start()]
            if not options:
                break
            # Balance the final pair of lines without using extra lines just for aesthetics.
            target = min(start + width, (start + end.start()) // 2)
            pos, following, _ = max(options, key=lambda c: (end.start() - c[1] <= width,
                                                            c[0] >= start + width // 3, c[2], -abs(target - c[0])))
            parts.append(code[start:pos] + "\n")
            start = following
        parts.append(code[start:end.end()])
        start = end.end()
    result = "".join(parts)
    return result if same_tokens(code, result) else code


@dataclass(frozen=True)
class Candidate:
    start: int
    end: int
    kind: str
    value: str | int | float | bool
    brief: dict


def _string_value(text):
    if text.startswith('@"'):
        return text[2:-1].replace('""', '"')
    if text.startswith('"""'):
        width = len(text) - len(text.lstrip('"'))
        return text[width:-width]
    # Lexer already verified the C# escape grammar. Decode once, without interpreting escaped backslashes twice.
    escapes = dict(zip("0abfnrtv", "\0\a\b\f\n\r\t\v"))
    parts = []
    i = 1
    while i < len(text) - 1:
        ch = text[i]
        i += 1
        if ch == "\\":
            ch = text[i]
            i += 1
            if ch in "uUx":
                end = i + (8 if ch == "U" else 4)
                if ch == "x":
                    end = i
                    while end < i + 4 and text[end] in hexdigits:
                        end += 1
                ch = chr(int(text[i:end], 16))
                i = end
            else:
                ch = escapes.get(ch, ch)
        parts.append(ch)
    return "".join(parts).encode("utf-16-le", "surrogatepass").decode("utf-16-le")


def _string_input(words, i, text):
    if i >= 2 and words[i - 1] == "(" and words[i - 2] in ("nameof", "typeof", "ToString", "Format", "AppendFormat"):
        return False
    if i + 1 < len(words) and words[i + 1] in (".", "?.", "u8", "U8"):
        return False
    # Enum.Parse(typeof(...), "Member"), Enum.TryParse<T>("Member", ...), and composite formats.
    depth = 0
    for j in range(i - 1, -1, -1):
        if words[j] in (";", "{", "}"):
            break
        if words[j] == ")":
            depth += 1
        elif words[j] == "(":
            if not depth:
                if j and (words[j - 1] in ("nameof", "typeof") or words[j - 1].endswith("Exception")):
                    return False
                if j and words[j - 1] == ">":
                    while j and words[j - 1] != "<" and words[j - 1] != ";":
                        j -= 1
                    j -= 1
                if j >= 3 and words[j - 3:j - 1] == ["Enum", "."]:
                    return False
                break
            depth -= 1
    return not any(ch == "{" and text[n + 1:n + 2].isdigit() for n, ch in enumerate(text))


def _signed(words, i, value):
    if i and words[i - 1] in ("-", "+") and (i == 1 or words[i - 2] in (
            "(", "[", "{", ",", "=", "=>", "?", ":", "return", "case", "+", "-", "*", "/", "%", "==", "!=",
            ">", "<", ">=", "<=", "+=", "-=", "*=", "/=", "??")):
        return i - 1, -value if words[i - 1] == "-" else value
    return i, value


def numbers(code):
    """All numeric literals, including constants ineligible for parameterization."""
    spans = [t for t in tokens(code) if t.context not in _COMMENTS]
    words = [code[t.start:t.end] for t in spans]
    for i, word in enumerate(words):
        if spans[i].context != CODE or word[0] not in digits + "." or word in (".", ".."):
            continue
        raw = word.replace("_", "").lower()
        if raw.startswith(("0x", "0b")):
            value = int(raw.rstrip("ul"), 0)
        else:
            value = float(raw.rstrip("ulfdm"))
        yield _signed(words, i, value)[1]


def _numeric(words, i):
    raw = words[i].replace("_", "").lower()
    if raw.startswith(("0x", "0b")):
        if raw.endswith(("u", "l")):
            return None
        value = int(raw, 0)
    elif raw.endswith(("u", "l", "m", "f")):
        return None
    elif "." in raw or "e" in raw or raw.endswith("d"):
        value = float(raw.removesuffix("d"))
    else:
        value = int(raw)
    if i >= 2 and words[i - 1] in ("=", ":", "<", ">", "<=", ">=") and re.search(
            r"tolerance|(?:^|_)(?:tol|epsilon|eps)(?:$|_)", words[i - 2], re.I):
        return None
    if value in (0, 1) or 0 < abs(value) <= 0.001:
        return None
    first, value = _signed(words, i, value)
    if abs(value) in (304.8, 0.3048, 152.4) and ((first and words[first - 1] in ("*", "/"))
                                        or (i + 1 < len(words) and words[i + 1] in ("*", "/"))):
        return None
    return first, "int" if isinstance(value, int) else "double", value


def candidates(code, parameters):
    """One-based indices refer only to literals in the template, never to expanded defaults."""
    slots, errors = template_slots(code, {p["name"]: p for p in parameters})
    if errors:
        raise ValueError("Invalid template")
    occupied = {slot.start for slot in slots}
    spans = [t for t in tokens(code) if t.context not in _COMMENTS]
    words = [code[t.start:t.end] for t in spans]
    starts = [0] + [i + 1 for i, ch in enumerate(code) if ch in "\n\x85\u2028\u2029"
                    or ch == "\r" and code[i + 1:i + 2] != "\n"]
    result = []
    for i, token in enumerate(spans):
        word = words[i]
        first = i
        if token.context in _STRINGS:
            if any(token.start <= pos < token.end for pos in occupied) or not _string_input(words, i, word):
                continue
            kind, value = "string", _string_value(word)
        elif token.context == CODE and word in ("true", "false"):
            kind, value = "bool", word == "true"
        elif token.context == CODE and (word[0] in digits or word.startswith(".") and len(word) > 1 and word[1] in digits):
            number = _numeric(words, i)
            if number is None:
                continue
            first, kind, value = number
        else:
            continue
        start = spans[first].start
        context = [w[:48] for w in words[max(0, first - 3):i + 4]]
        brief = {"index": len(result) + 1, "text": code[start:token.end], "type": kind,
                 "line": bisect_right(starts, start), "context": context}
        result.append(Candidate(start, token.end, kind, value, brief))
    return result


def scene_input(site):
    """Find potential design inputs, avoiding arithmetic constants, flags and return labels."""
    context = site.brief["context"]
    if site.kind == "bool":
        return False
    if site.kind == "string":
        return bool(site.value and any(ch.isalnum() for ch in site.value) and
                    (any(re.search(r"(name|material|type|floor|level|wall|roof|family)", w, re.I)
                         for w in context if not w.startswith(('"', '@"')))
                     or re.fullmatch(r"(?:floor|level|concrete|roof|wall|steel)(?:[- ,].{0,40})?", site.value, re.I)))
    return any(re.search(r"^(?:Pt|XYZ|LoopOf|Mm|Ft|.*(?:thickness|offset|width|height|length|radius|_mm))$", w, re.I)
               for w in context)
