"""Check an extension against the installed file and publish a verified replacement."""
import hashlib
from contextlib import nullcontext

import yaml
from revit_bridge.capabilities.schema import SEMVER_RE, validate_pack
from revit_bridge.capabilities.store import PACK_FIELDS, normalize_pack

from revit_harness.cards import Replacement
from revit_harness.new_tools import code_digest, fixed_units, pack_lock, publish_bytes, single_use_names
from revit_harness.packs import healthy, pack_origin, tool_name_problem


MISSING_DEFAULT = "An added parameter needs a default. For replaces, supply a default for every parameter."


def file_stamp(path, version):
    return Replacement(version=version, file_sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def extension_target(revit, name, submitted, parameters, *, allow_single=False, preserve_defaults=False):
    """The same structural checks for explicit and monitor-suggested targets."""
    store = revit.store
    if tool_name_problem(name):
        raise ValueError("The target must be an installed user tool. Use harness_tools to find its exact name for replaces.")
    origin, path = pack_origin(store, name)
    if origin != "user":
        raise ValueError("A built-in tool cannot be replaced. Submit a new tool under a new name without replaces.")
    if path is None or path.is_symlink() or path.resolve().parent != store.user_dir.resolve():
        raise ValueError("The target must be an installed user tool. Use harness_tools to find its exact name for replaces.")
    original = path.read_bytes()
    old = store.load(name)
    if (old is None or old.name != name or not healthy(old) or not SEMVER_RE.fullmatch(old.version)
            or not isinstance(old.code_template, str) or not old.code_template.strip()):
        raise ValueError("The target is unhealthy or unreadable. Repair it before using replaces.")
    if not getattr(revit, "new_tools", None):
        raise ValueError("The user tool review store is unavailable. Restore it before using replaces.")
    if not allow_single and old.name in single_use_names(revit.new_tools, store, [old]):
        raise ValueError("A single-use tool cannot be extended. Submit a new tool under a new name without replaces.")
    if submitted is not None and submitted != name:
        raise ValueError("The submitted name must match replaces. Omit name.")
    table = normalize_pack({"parameters": parameters})["parameters"]
    added = {p["name"]: p for p in table}
    if len(added) != len(table):
        raise ValueError("Use unique parameter names and keep the originals for replaces.")
    for param in old.parameters:
        key = param["name"]
        if key not in added:
            raise ValueError(f"Missing original parameter {key}. For replaces, include it with its original type and unit.")
        new = added.pop(key)
        for field in (("type", "unit", "default") if preserve_defaults else ("type", "unit")):
            if param.get(field) != new.get(field):
                raise ValueError(f"Parameter {key} changed {field}. For replaces, restore the original {field}.")
    for param in added.values():
        if param.get("default") is None:
            raise ValueError(MISSING_DEFAULT)
    if original != path.read_bytes():
        raise ValueError("The target changed during review. Inspect the current version with harness_tools before retrying replaces.")
    stamp = Replacement(version=old.version, file_sha256=hashlib.sha256(original).hexdigest())
    return stamp, path, original


def recheck(revit, spec, *, generalized=False):
    saved = spec.save
    stamp, path, original = extension_target(revit, saved.name, saved.name, saved.parameters,
                                             allow_single=generalized or spec.active_replacement,
                                             preserve_defaults=generalized)
    if stamp != spec.replacement or not (spec.expect or getattr(spec, "elements", None)):
        raise ValueError("The extension target changed or the expected checks are missing.")
    return path, original


def _prune(folder, name, restore):
    versions = []
    for file in folder.glob(f"{name}@*.yaml"):
        version = file.stem.removeprefix(name + "@")
        if SEMVER_RE.fullmatch(version) and file.is_file():
            versions.append((tuple(map(int, version.split("."))), file))
    # A sequence of unreviewed replacements must not evict the designer's last kept version.
    pinned = folder / f"{name}@{restore['version']}.yaml" if restore else None
    versions.sort(key=lambda item: (item[1] == pinned, item[0]), reverse=True)
    for _, file in versions[5:]:
        file.unlink()


def replace_tool(revit, spec, result, *, single_use, limits=None, locked=False, before_publish=None, brace_escapes=None,
                 size=None, scene_default=None, rewrite=None, document_id=None):
    """Archive the exact previous bytes before atomically switching the live file."""
    registry = revit.new_tools
    saved = spec.save
    name = saved.name
    folder = registry.file.path.parent / "tool_versions"
    # A proposal is selected under both locks. Normal replacements take them here, in the same order.
    with (nullcontext() if locked else registry.file.locked(required=True)), (
            nullcontext() if locked else pack_lock(revit.store, name)):
        path, original = recheck(revit, spec, generalized=limits is not None)
        data = normalize_pack(yaml.safe_load(original), fallback_name=name)
        previous = data["version"]
        major, minor, _ = map(int, previous.split("."))
        version = f"{major}.{minor + 1}.0"
        digest = registry.kept().get(name.casefold())
        template_hash = code_digest(data["code_template"], data.get("uses"))
        kept = digest == template_hash
        if kept:
            restore = {"version": previous, "file_sha256": spec.replacement.file_sha256,
                       "code_sha256": template_hash, "single_use": registry.single_use().get(name.casefold()) == digest}
        else:
            restore = next((row.get("restore") for row in registry.pending(strict=True)
                            if row["name"] == name and row.get("file_sha256") == spec.replacement.file_sha256), None)
        data.update(schema_version=1, version=version, code_template=saved.code_template, parameters=saved.parameters,
                    source_query=spec.task, description=saved.description, approved_by=None, approved_at=None)
        pack = {key: data[key] for key in PACK_FIELDS if key in data}
        if problems := validate_pack(pack):
            raise ValueError("; ".join(problems))
        if saved.uses:
            pack["uses"] = saved.uses
        if brace_escapes is not None:
            pack["brace_escapes"] = brace_escapes
        content = yaml.safe_dump(pack, allow_unicode=True, sort_keys=False).encode("utf-8")
        folder.mkdir(parents=True, exist_ok=True)
        if path.read_bytes() != original:
            raise ValueError("The target changed before replacement.")
        if before_publish:
            before_publish()
        publish_bytes(folder / f"{name}@{previous}.yaml", original)
        if digest:
            registry.untrust(name)  # Even a return to an earlier trusted template needs a fresh keep.
        if single_use:
            registry.mark_single_use(name, saved.code_template, uses=saved.uses)
        if before_publish:
            before_publish()
        publish_bytes(path, content)
        stamp = Replacement(version=version, file_sha256=hashlib.sha256(content).hexdigest())
        result.update(changed_from=previous, version=version, replaced=True, saved=True)
        if single_use:
            result["single_use"] = True
        if kept:
            result["keep_ended"] = True
        try:
            if not single_use:
                registry.mark_single_use(name, None)
            revit.store.usage.forget(name)
            _prune(folder, name, restore)
        except OSError:
            result["warning"] = "Check the tool usage counters and version archive."
        registry.add_locked(name=name, description=saved.description, task=spec.task, code=saved.code_template,
                            fixed_units=fixed_units(saved.parameters), document_id=document_id,
                            single_use=single_use, changed_from=previous, limits=limits, uses=saved.uses,
                            file_sha256=stamp.file_sha256, restore=restore, size=size, scene_default=scene_default, rewrite=rewrite)
        result["review"] = "pending"
        return stamp
