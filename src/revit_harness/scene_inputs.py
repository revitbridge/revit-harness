"""Classify caller literals from C# tokens, independently of monitor-supplied metadata."""
import re
from bisect import bisect_right

from revit_bridge.capabilities.template import PLACEHOLDER_RE, STRING

from revit_harness import code_literals


_IDENTITY = {"document.Title", "document.PathName", "document.ProjectInformation.Name",
             "document.ProjectInformation.Number", "document.ActiveView.Name"}
_LOOKUPS = {"LookupParameter", "GetParameters", "get_Parameter", "GetCategory", "GetWorksetId"}
_NAME = re.compile(r"(?:Name|Title|PathName|FamilyName|TypeName|LevelName|MaterialName|ViewName|"
                   r"CategoryName|WorksetName|PhaseName|ParameterName|DocumentName)$", re.I)
_TOL = re.compile(r"(?i:toler|epsilon|(?:^|_)(?:eps|tol)(?:$|_|mm|ft|deg|m[23]?))|(?:Tol|Eps)(?:$|[A-Z])")
_UNIT = re.compile(r"(?:Mm|Feet|Deg|M2|M3|Metres|Meters|Inches|_m|_ft)$", re.I)
_QUANTITY = re.compile(r"length|height|width|depth|thickness|offset|spacing|radius|distance|elevation|diameter", re.I)
_TASK_UNIT = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:mm|cm|m|ft|feet|inches|degrees|mm2|m2|m3|"
                        r"millimeters|meters|毫米|厘米|米|英尺|度)(?![a-z0-9])", re.I)
_COUNT = re.compile(r"(?:count|quantity|copies|numberToCreate)$", re.I)


def _formals(helper):
    """Read parameter names from the pinned signature, skipping commas inside type arguments."""
    args = re.split(r"\b" + helper.name + r"(?:<\w+>)?\(", helper.signature, maxsplit=1)[1].rsplit(")", 1)[0]
    if not args.strip():
        return []
    names, depth, start = [], 0, 0
    for i, ch in enumerate(args + ","):
        if ch == "," and not depth:
            names.append(args[start:i].partition("=")[0].split()[-1])
            start = i + 1
        depth += (ch in "(<[") - (ch in ")>]")
    return names


class Caller:
    def __init__(self, code):
        self.tokens = [t for t in code_literals.tokens(code) if not t.context.endswith("comment")]
        self.words = words = [code[t.start:t.end] for t in self.tokens]
        self.ends, self.parent = code_literals.groups(words)
        self.methods, self.commas, self.references = {}, {}, {}
        self.openings = {end: start for start, end in self.ends.items()}
        for i, word in enumerate(words):
            if word == ",":
                self.commas.setdefault(self.parent.get(i), []).append(i)
            if word.isidentifier():
                self.references.setdefault(word, []).append(i)
                if opening := code_literals.call_open(words, i):
                    self.methods[opening] = word

    def method(self, group):
        return self.methods.get(group, "")

    def comparison(self, i):
        """Member compared to a single token by ==, !=, instance Equals or string.Equals."""
        w = self.words
        if i >= 2 and w[i-1] in ("==", "!="):
            end = i - 1
        elif i + 1 < len(w) and w[i+1] in ("==", "!="):
            end = None
            start = i + 2
        elif w[i+1:i+4] == [".", "Equals", "("]:
            end = None
            start = i + 4
        else:
            group = self.parent.get(i)
            if self.method(group) != "Equals":
                return ""
            if w[i-1] == ",":
                end = i - 1
            elif w[group-3:group-1] in (["string", "."], ["String", "."]):
                end = None
                start = i + 2
            else:
                end = group - 2
        if end is None:
            end = start + 1
            while w[end:end+1] == ["."]:
                end += 2
        else:
            start = end - 1
            while start >= 2 and w[start-1] == ".":
                start -= 2
        return "".join(w[start:end])

    def identity_guard(self, i):
        if self.comparison(i) not in _IDENTITY:
            return False
        group = self.parent.get(i)
        while group is not None and self.words[group] == "(":
            if self.method(group) == "if" and group in self.ends:
                body = self.ends[group] + 1
                if self.words[body:body+1] == ["{"]:
                    body += 1
                return self.words[body:body+1] in (["throw"], ["return"])
            group = self.parent.get(group)
        return False

    def identity_defaults(self, names, starts):
        """A lookup, label or other non-guard use disqualifies the whole parameter."""
        w = self.words
        aliases, used, other = {}, {}, set()
        for i, token in enumerate(self.tokens):
            if token.context == STRING:
                slots = [m[1] for m in PLACEHOLDER_RE.finditer(w[i]) if m[1] in names]
                if not slots:
                    continue
                name = slots[0]
                if w[i] != '"{' + name + '}"':
                    other.update(slots)
                    continue
                if i >= 3 and w[i-3] in ("var", "string") and w[i-1] == "=" and w[i+1:i+2] == [";"]:
                    aliases[w[i-2]] = name
                    continue
            elif w[i] in aliases and w[i-1] != ".":
                name = aliases[w[i]]
            else:
                continue
            if self.identity_guard(i):
                used.setdefault(name, bisect_right(starts, token.start) + 1)
            else:
                other.add(name)
        return {name: line for name, line in used.items() if name not in other}

    def argument(self, group, i, formals):
        w = self.words
        method = self.method(group)
        if i >= 2 and w[i-1] == ":":
            return w[i-2]
        index = bisect_right(self.commas.get(group, ()), i)
        names = formals.get(method, ())
        if method == "LoopOf":
            index = 0
        return names[index] if index < len(names) else ""

    def name_ground(self, i, formals):
        w = self.words
        group = self.parent.get(i)
        method = self.method(group)
        field = self.argument(group, i, formals)
        if method in formals and field not in ("name", "levelName", "newName"):
            return "helper_option"
        if w[i-1] in ("(", ",", ":") and w[i+1:i+2] in ([")"], [","]):
            if method.endswith("ByName") or method in _LOOKUPS or method == "WallLines" and field == "levelName":
                return None
        comparison = self.comparison(i)
        if comparison in _IDENTITY or _NAME.fullmatch(comparison.split(".")[-1]):
            return None
        return "text"

    def tolerance(self, i):
        """Include thresholds wrapped in a conversion, such as Abs(x) > Ft(5)."""
        w = self.words
        while i >= 2 and w[i-1] == "(" and w[i-2] in ("Ft", "Mm", "ConvertToInternalUnits"):
            i -= 2
        if i < 2 or w[i-1] not in ("=", ":", "<", ">", "<=", ">="):
            return False
        return _TOL.search(w[i-2]) or self.method(self.openings.get(i-2)) in ("Abs", "DistanceTo")

    def creates(self, group):
        if self.method(group) != "for" or group not in self.ends:
            return False
        start = self.ends[group] + 1
        end = self.ends.get(start)
        if end is None:
            end = next((j for j in range(start, len(self.words)) if self.words[j] == ";"), len(self.words))
        return any(w.startswith(("Create", "New", "Copy", "Duplicate")) for w in self.words[start:end])

    def ground(self, site, i, end, formals, targets, quantities):
        """None is a positive match. A proposal must qualify at every one of its sites."""
        if site.kind == "bool":
            return "bool"
        w = self.words
        while i and w[i-1] == "(" and self.ends.get(i-1) == end and not self.method(i-1):
            i -= 1
            end += 1
        before = w[i-1] if i else ""
        after = w[end] if end < len(w) else ""
        group = self.parent.get(i)
        method = self.method(group)
        field = self.argument(group, i, formals)
        assigned = w[i-2] if i >= 2 and before == "=" else ""
        target = site.start in targets or self.tokens[end-1].start in targets
        if site.kind == "string":
            if target:
                return None
            if not site.value.strip():
                return "text"
            if i >= 3 and assigned and w[i-3] in ("string", "var") and after == ";":
                uses = [j for j in self.references.get(assigned, ()) if j > i]
                if uses:
                    return next((g for j in uses if (g := self.name_ground(j, formals))), None)
            return self.name_ground(i, formals)
        if _TOL.search(field) or self.tolerance(i):
            return "tolerance"
        if before in ("*", "/", "%") or after in ("*", "/", "%"):
            # The distance is the numerator in mm / 304.8. The divisor is never an input.
            if after == "/" and w[end+1:end+2] == ["304.8"] and before not in ("*", "/", "%"):
                return None
            return "arithmetic"
        if (group is not None and w[group] == "[") or field.endswith("Index"):
            return "arithmetic"
        if target:
            return None
        if method in ("XYZ", "Pt", "LoopOf", "Ft", "Mm") or _UNIT.search(field):
            return None
        if _UNIT.search(assigned) or (method not in formals and _UNIT.search(method)):
            return None
        if method in ("ConvertToInternalUnits", "ConvertFromInternalUnits") and after == ",":
            return None
        if field == "count" and (method == "CurveSamples" or method.startswith(("Create", "Copy", "New"))):
            return None
        if before in ("<", "<=") and self.creates(group):
            return None
        if _COUNT.search(assigned) and any(self.creates(self.parent.get(j)) for j in self.references.get(assigned, ())):
            return None
        if abs(site.value) in quantities and (_QUANTITY.search(assigned) or method in ("Create", "Set")):
            return None
        return "arithmetic" if before in ("+", "-") or after in ("+", "-") or method == "for" else "constant"


def grounds(code, sites, task, functions, targets):
    caller = Caller(code)
    formals = {h.name: _formals(h) for h in functions}
    quantities = {float(m[1]) for m in _TASK_UNIT.finditer(task)}
    indices = {t.start: i for i, t in enumerate(caller.tokens)}
    ends = {t.end: i + 1 for i, t in enumerate(caller.tokens)}
    return {s.brief["index"]: caller.ground(s, indices[s.start], ends[s.end], formals, targets, quantities)
            for s in sites}
