"""Evidence for built-in calls and reuse of a pending user template's approval."""
from dataclasses import dataclass

from revit_harness import code_literals, helpers, new_tools
from revit_harness.cards import Replacement, careful_code, code_too_long, unattended_code
from revit_harness.evolution import file_stamp
from revit_harness.packs import ApprovedPackStore


@dataclass
class Approval:
    stamp: Replacement
    evidence_id: str
    skipped: int = 0


@dataclass(frozen=True)
class Skipped:
    derived: tuple[tuple[str, ...], ...]
    verdict = "approve"
    notes = ()

    @classmethod
    def for_entries(cls, items, **kwargs):
        derived = tuple(tuple(p.name for p in item.parameters if p.source == "agent") for item in items)
        return cls(derived, **kwargs)

    def fields(self, index=None):
        """Summarize a card or annotate just the entry that reached execution."""
        if index is None:
            names = list(dict.fromkeys(name for entry in self.derived for name in entry))
        else:
            names = list(self.derived[index])
        fields = {}
        if names:
            fields["derived_unreviewed"] = names
            if index is not None:
                fields["parameter_evidence"] = dict.fromkeys(names, "agent:derived")
        return fields


class Builtin(Skipped):
    reason = "The harness supplies this built-in function."
    def fields(self, index=None):
        return {"monitor": "builtin", **super().fields(index)}


@dataclass(frozen=True)
class ToolApproved(Builtin):
    """Task book 29 K6: a user tool whose installed bytes, version and pins equal a durable approval runs
    like a built-in creating tool."""
    evidence: tuple[str, ...] = ()
    reason = "The monitor approved these exact tool bytes in an earlier run."

    def fields(self, index=None):
        evidence = self.evidence[0] if len(set(self.evidence)) == 1 else list(self.evidence)
        if index is not None and len(self.evidence) > index:
            evidence = self.evidence[index]
        return {**super().fields(index), "monitor": "tool_approved", "monitor_evidence_id": evidence}


@dataclass(frozen=True)
class Reuse(Skipped):
    evidence: tuple[str, ...]
    reason = "The monitor approved this template in an earlier run on this connection."

    def fields(self, index=None):
        if index is None:
            evidence = self.evidence[0] if len(self.evidence) == 1 else list(self.evidence)
        else:
            evidence = self.evidence[index]
        return {"monitor": "template_approved", "monitor_evidence_id": evidence, **super().fields(index)}


def safe_template(pack):
    if not pack or pack.validation_errors or getattr(pack, "helper_error", None):
        return False
    source = helpers.Source(pack.code_template, helpers.pinned(getattr(pack, "uses", {})))
    return not careful_code(source.code)


def same_defaults(store, spec, stamp):
    """Positional first runs in particular can differ from an inline rendering."""
    name = spec.save.name
    pack = store.load(name)
    if not pack or file_stamp(store.path_of(name), pack.version) != stamp:
        return False
    body, errors = ApprovedPackStore(store, pack).render_body(name, {})
    return bool(body and not errors and code_literals.same_tokens(spec.action.code, body))


def safe_call(revit, item):
    """The bound file, a template without careful code and a rendered body without careful code
    (task book 29 K6). The approval itself is checked separately."""
    try:
        name = item.action.tool
        origin, path = revit.pack_origin(name)
        if origin != "user" or not path:
            return False
        pack = revit.pack_for(item)
        if not safe_template(pack) or file_stamp(path, pack.version) != item.published:
            return False
        body, errors = ApprovedPackStore(revit.store, pack).render_body(name, item.execution_projection()["params"])
        return not (errors or not body or code_too_long(body, unattended=unattended_code.get()) or careful_code(body))
    except (ValueError, KeyError, OSError, TypeError, AttributeError, RecursionError):
        return False


def safe_entries(revit, items):
    """Check the live pending digest, helpers, template and each rendered body."""
    try:
        registry = revit.new_tools
        pending = {row["name"]: row["code_sha256"] for row in registry.pending(strict=True)}
        registry.kept()  # An unreadable trust record still requires review.
        for item in items:
            name = item.action.tool
            origin, path = revit.pack_origin(name)
            if origin != "user" or not path or name not in pending:
                return False
            pack = revit.pack_for(item)
            if not safe_template(pack) or file_stamp(path, pack.version) != item.published:
                return False
            if pending[name] != new_tools.code_digest(pack.code_template, getattr(pack, "uses", {})):
                return False
            body, errors = ApprovedPackStore(revit.store, pack).render_body(name, item.execution_projection()["params"])
            if (errors or not body or code_too_long(body, unattended=unattended_code.get())
                    or careful_code(body)):
                return False
    except (ValueError, KeyError, OSError, TypeError, AttributeError, RecursionError):
        return False
    return True
