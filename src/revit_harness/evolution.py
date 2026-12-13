"""Check an extension against the installed file and publish a verified replacement."""
import hashlib
import tempfile
from pathlib import Path

import yaml
from revit_bridge.capabilities.schema import SEMVER_RE, validate_pack
from revit_bridge.capabilities.store import PACK_FIELDS, normalize_pack

from revit_harness.cards import Replacement
from revit_harness.new_tools import code_digest, single_use_names
from revit_harness.packs import healthy, pack_origin, tool_name_problem


def extension_target(revit, name, submitted, parameters):
    """The same structural checks for explicit and monitor-suggested targets."""
    store = revit.store
    if tool_name_problem(name):
        raise ValueError("The target must be an installed user tool.")
    origin, path = pack_origin(store, name)
    if origin != "user":
        raise ValueError("A built-in tool cannot be replaced.")
    if path is None or path.is_symlink() or path.resolve().parent != store.user_dir.resolve():
        raise ValueError("The target must be an installed user tool.")
    original = path.read_bytes()
    old = store.load(name)
    if (old is None or old.name != name or not healthy(old) or not SEMVER_RE.fullmatch(old.version)
            or not isinstance(old.code_template, str) or not old.code_template.strip()):
        raise ValueError("The target is unhealthy or unreadable.")
    if not getattr(revit, "new_tools", None):
        raise ValueError("The user tool review store is unavailable.")
    if old.name in single_use_names(revit.new_tools, store, [old]):
        raise ValueError("A single-use tool cannot be extended.")
    if submitted is not None and submitted != name:
        raise ValueError("The submitted name must match the target name or be omitted.")
    table = normalize_pack({"parameters": parameters})["parameters"]
    added = {p["name"]: p for p in table}
    if len(added) != len(table):
        raise ValueError("Parameter names must be unique.")
    for param in old.parameters:
        key = param["name"]
        if key not in added:
            raise ValueError(f"Missing original parameter {key}.")
        new = added.pop(key)
        for field in ("type", "unit"):
            if param.get(field) != new.get(field):
                raise ValueError(f"Parameter {key} changed {field}.")
    for key, param in added.items():
        if param.get("default") is None:
            raise ValueError(f"Added parameter {key} needs a default.")
    if original != path.read_bytes():
        raise ValueError("The target changed during review.")
    stamp = Replacement(version=old.version, file_sha256=hashlib.sha256(original).hexdigest())
    return stamp, path, original


def recheck(revit, spec):
    saved = spec.save
    stamp, path, original = extension_target(revit, saved.name, saved.name, saved.parameters)
    if stamp != spec.replacement or not spec.expect:
        raise ValueError("The extension target changed or the expected checks are missing.")
    return path, original


def _publish(path, data):
    out = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(out.name)
    try:
        with out:
            out.write(data)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _prune(folder, name):
    versions = []
    for file in folder.glob(f"{name}@*.yaml"):
        version = file.stem.removeprefix(name + "@")
        if SEMVER_RE.fullmatch(version) and file.is_file():
            versions.append((tuple(map(int, version.split("."))), file))
    for _, file in sorted(versions, reverse=True)[5:]:
        file.unlink()


def replace_tool(revit, spec, result, *, single_use):
    """Archive the exact previous bytes before atomically switching the live file."""
    registry = revit.new_tools
    saved = spec.save
    name = saved.name
    folder = registry.file.path.parent / "tool_versions"
    with registry.file.locked(required=True):
        path, original = recheck(revit, spec)
        data = normalize_pack(yaml.safe_load(original), fallback_name=name)
        previous = data["version"]
        major, minor, _ = map(int, previous.split("."))
        version = f"{major}.{minor + 1}.0"
        digest = registry.kept().get(name.casefold())
        kept = digest == code_digest(data["code_template"])
        data.update(schema_version=1, version=version, code_template=saved.code_template, parameters=saved.parameters,
                    source_query=spec.task, description=saved.description, approved_by=None, approved_at=None)
        pack = {key: data[key] for key in PACK_FIELDS if key in data}
        if problems := validate_pack(pack):
            raise ValueError("; ".join(problems))
        content = yaml.safe_dump(pack, allow_unicode=True, sort_keys=False).encode("utf-8")
        folder.mkdir(parents=True, exist_ok=True)
        if path.read_bytes() != original:
            raise ValueError("The target changed before replacement.")
        _publish(folder / f"{name}@{previous}.yaml", original)
        registry.mark_single_use(name, saved.code_template if single_use else None)
        if digest == code_digest(saved.code_template):
            registry.untrust(name)  # Even a return to an earlier trusted template needs a fresh keep.
        _publish(path, content)
        result.update(changed_from=previous, version=version, replaced=True, saved=True)
        if single_use:
            result["single_use"] = True
        if kept:
            result["keep_ended"] = True
        try:
            revit.store.usage.forget(name)
            _prune(folder, name)
        except OSError:
            result["warning"] = "Check the tool usage counters and version archive."
        registry.add_locked(name=name, description=saved.description, task=spec.task, code=saved.code_template,
                            single_use=single_use, changed_from=previous)
        result["review"] = "pending"
