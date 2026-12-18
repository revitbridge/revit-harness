"""Cross-process ownership and compare-and-swap for one published user pack."""
import hashlib
import json
import os
import time

from revit_bridge.jsonfile import LockedJsonFile

from revit_harness import evolution, helpers, written_code
from revit_harness.cards import CodeSpec, Replacement, SavedTool, code_too_long, compact
from revit_harness.generalize_checks import Failed, GENERALIZE_SECONDS, refused_source
from revit_harness.new_tools import pack_lock, visible_rows
from revit_harness.packs import pack_origin, tool_name_problem


def alive(pid):
    if type(pid) is not int or pid <= 0 or pid > 0x7fffffff:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        # os.kill(pid, 0) can terminate a Windows process. Query a wait handle instead.
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() == 5  # Access denied is not proof of death.
        try:
            return kernel.WaitForSingleObject(wintypes.HANDLE(handle), 0) != 0
        finally:
            kernel.CloseHandle(wintypes.HANDLE(handle))
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except ProcessLookupError:
        return False


def marker(store, name):
    return LockedJsonFile(store.user_dir / f"{name}.generalizing")


def live(data):
    beat = data.get("beat", data.get("start"))  # Older servers wrote only start.
    return (isinstance(beat, (float, int)) and time.time() - beat < GENERALIZE_SECONDS * 3
            and alive(data.get("pid")))


def active(store, name, *, strict=False):
    if tool_name_problem(name):
        return None
    file = marker(store, name)
    data = file.read_for_update() if strict else file.read()
    if not live(data):
        return None
    origin, path = pack_origin(store, name)
    try:
        if origin == "user" and path and hashlib.sha256(path.read_bytes()).hexdigest() == data.get("digest"):
            return data
    except OSError:
        if strict:
            raise


def scene(code):
    sites = written_code._target_sites(code)
    tokens = [code[t.start:t.end] for t in written_code.code_literals.tokens(code) if t.start in sites]
    return hashlib.sha256(compact(tokens).encode()).hexdigest()


def contribute(store, name, token, code, document, result):
    with pack_lock(store, name):
        data = active(store, name)
        if (not data or data["token"] != token or data.get("second")
                or (data["document"] == document and data["scene"] == scene(code))):
            return
        data["second"] = {"code": code, "result": result}
        marker(store, name).write(data)


def pending(rows, name):
    return next((row for row in rows if row["name"] == name), None)


CAUSES = {"output_cut", "provider_error", "invalid_reply", "io", "brief_too_large", "refused_check"}
RESTART = {"output_cut", "provider_error"}


def failed(reason, **fields):
    cause = reason if reason in CAUSES else "refused_check"
    return {"state": "failed", "reason": reason, "cause": cause, **fields}


def reconcile(revit):
    """Resolve abandoned claims under both locks. Older markers cannot supply a safe replay."""
    registry, store = revit.new_tools, revit.store
    if not registry.file.path.exists():
        return []
    with registry.file.locked(required=True):
        rows = registry.pending(strict=True)
        visible = visible_rows(store, rows)
        for row in visible:
            name = row["name"]
            if row.get("state") != "generalizing" or tool_name_problem(name):
                continue
            with pack_lock(store, name):
                file = marker(store, name)
                data = file.read_for_update()
                if live(data):
                    continue
                owned = data.get("token") and data["token"] == row.get("job")
                if owned and isinstance(data.get("inputs"), dict):
                    row["retry_inputs"] = data["inputs"]
                    if data.get("second"):
                        row["retry_inputs"]["second"] = data["second"]
                row.pop("job", None)
                row.pop("claimed_sha256", None)
                info = row.get("rewrite", {})
                row.update(state="stored", rewrite=failed("cancelled", via=info.get("via", data.get("via")),
                                                          model=info.get("model"), ms=info.get("ms", 0)))
                # Make recovery durable before removing the only replayable copy.
                registry.file.write({"tools": rows})
                if owned:
                    file.path.unlink(missing_ok=True)
        return [row for row in visible if row.get("retry_inputs") and not row["retry_inputs"].get("retried")
                and row.get("rewrite", {}).get("state") == "failed"
                and (row["rewrite"].get("cause") in RESTART or row["rewrite"].get("reason") == "cancelled")]


def restore(revit, row):
    """Rebuild only writer inputs from the exact pack. No grant, session or confirmation survives."""
    data = row["retry_inputs"]
    stamp = Replacement.model_validate(data["stamp"])
    name = row["name"]
    if tool_name_problem(name):
        raise ValueError("Invalid name")
    origin, path = pack_origin(revit.store, name)
    if (origin != "user" or not path or path.is_symlink() or path.resolve().parent != revit.store.user_dir.resolve()
            or evolution.file_stamp(path, stamp.version) != stamp):
        raise ValueError("Changed pack")
    pack = revit.store.load(name)
    save = SavedTool(name=name, description=pack.description, parameters=pack.parameters,
                     code_template=pack.code_template, uses=getattr(pack, "uses", {}))
    spec = CodeSpec(task=row["task"], parameters=[], action={"kind": "execute_code", "code": data["body"]},
                    save=save, expect=data["expect"], snapshot_document_id=data["document"])
    if not spec.snapshot_document_id or not spec.expect or evolution.file_stamp(path, stamp.version) != stamp:
        raise ValueError("Missing or stale evidence")
    return spec, stamp, written_code.review_template(pack)


def unavailable(revit, name, stamp, reason, job=None):
    registry = revit.new_tools
    with registry.file.locked(required=True), pack_lock(revit.store, name):
        rows = registry.pending(strict=True)
        row = pending(rows, name)
        origin, path = pack_origin(revit.store, name)
        if (row and not row.get("job") and origin == "user" and path
                and evolution.file_stamp(path, stamp.version) == stamp):
            row["rewrite"] = failed(reason, **(job.metrics() if job else dict(via=None, model=None, ms=0)))
            if job:
                row["retry_inputs"] = job.inputs()
            registry.file.write({"tools": rows})


def claim(job):
    registry = job.revit.new_tools
    store = job.revit.store
    with registry.file.locked(required=True), pack_lock(store, job.name):
        rows = registry.pending(strict=True)
        row = pending(rows, job.name)
        origin, path = pack_origin(store, job.name)
        if (origin != "user" or not path or not row or not (row.get("single_use") or row.get("oversize"))
                or path.is_symlink() or evolution.file_stamp(path, job.stamp.version) != job.stamp):
            return False
        file = marker(store, job.name)
        if (job.shown is not None and row != job.shown) or live(file.read_for_update()):
            return False
        file.path.unlink(missing_ok=True)
        now = time.time()
        data = {"pid": os.getpid(), "start": now, "beat": now, "digest": job.stamp.file_sha256, "token": job.token,
                "document": job.spec.snapshot_document_id, "scene": scene(job.spec.action.code),
                "progress": job.progress.snapshot(), "via": job.writer.via, "inputs": job.inputs()}
        if job.example:
            data["second"] = job.example
        row["rewrite"] = {"state": "pending", **job.metrics()}
        # The marker and review file are separate atomic writes. A lost marker
        # must not strand a row whose claim made it to disk.
        row["retry_inputs"] = data["inputs"]
        if job.unattended:
            data["unattended"] = True
        out = file.path.open("x", encoding="utf-8")
        try:
            with out:
                json.dump(data, out)
            row.update(state="generalizing", job=job.token, claimed_sha256=job.stamp.file_sha256)
            registry.file.write({"tools": rows})
        except BaseException:
            file.path.unlink(missing_ok=True)
            raise
        return True


def update_stage(job, stage=None):
    store = job.revit.store
    with pack_lock(store, job.name):
        data = active(store, job.name, strict=True)
        if not data or data.get("token") != job.token:
            raise Failed("superseded")
        if stage == "writing":
            job.example = data.get("second")
        data["beat"] = time.time()
        if stage is not None:
            data["progress"] = job.progress.snapshot()
        marker(store, job.name).write(data)


class Proposal:
    """Only the fields consumed by T42. Never persist an approval, card, session or writer context."""

    def __init__(self, row, proposal):
        self.task = row["task"]
        self.save = SavedTool.model_validate(proposal["save"])
        self.replacement = Replacement.model_validate(proposal["replacement"])
        self.expect = proposal["expect"]
        if self.save.name != row["name"] or not self.expect:
            raise ValueError("Invalid proposal.")


def publish(revit, row, proposal, check=None):
    """Caller holds the review lock. T42 rechecks the digest under the sibling pack lock."""
    spec = Proposal(row, proposal)
    # Also guard proposals from disk, including ones written before the probe rules changed.
    saved = spec.save
    functions = helpers.pinned(saved.uses)
    code, inline, _, _, problems = written_code._render(
        dict(name=saved.name, code=saved.code_template, template=saved.code_template, parameters=saved.parameters))
    if (problems or code is None or code_too_long(code)
            or code_too_long(written_code.review_template(saved, proposal.get("brace_escapes")))):
        raise ValueError("Invalid generalized template.")
    for body in dict.fromkeys((saved.code_template, inline, code)):
        source = helpers.Source(body, functions)
        if refused_source(source):
            raise Failed("probe_refused")
    template = written_code.review_template(saved, proposal.get("brace_escapes"))
    if written_code._target_sites(template, {p["name"] for p in saved.parameters}):
        raise Failed("scene_literal")
    fixed = written_code.hard_coded_targets(template, saved.parameters)
    result = {}
    evolution.replace_tool(revit, spec, result, single_use=fixed, locked=True, document_id=row.get("document_id"),
                           scene_default=written_code.scene_defaults(template, saved.parameters),
                           rewrite={**row.get("rewrite", {}), "state": "published", "via": proposal["via"]},
                           limits=proposal["limits"], before_publish=check, brace_escapes=proposal.get("brace_escapes"))
    return {"event": "generalized", "state": "stored", "name": row["name"], "generalized": True,
            "limits": proposal["limits"], "via": proposal["via"],
            **{k: result[k] for k in ("version", "changed_from", "keep_ended") if k in result}}


def accept(revit, shown):
    registry = revit.new_tools
    with registry.file.locked(required=True), pack_lock(revit.store, shown["name"]):
        row = pending(registry.pending(strict=True), shown["name"])
        if row != shown or not row.get("proposal"):
            raise ValueError("Proposal changed. Review the tool again.")
        try:
            change = publish(revit, row, row["proposal"])
        except Failed as exc:
            raise ValueError(str(exc)) from exc
        registry.changes.append(change)
        return change


def finish(job, outcome, failure):
    """Always release our own marker, including after a discard or another process's takeover."""
    registry = job.revit.new_tools
    store = job.revit.store
    file = marker(store, job.name)
    follow = False

    def check():
        if job.cancelled:
            raise Failed(job.cancelled)
        data = active(store, job.name, strict=True)
        if not data or data["token"] != job.token:
            raise Failed("superseded")

    try:
        with registry.file.locked(required=True), pack_lock(store, job.name):
            rows = registry.pending(strict=True)
            row = pending(rows, job.name)
            if not row or row.get("job") != job.token:
                return {"event": "generalize_superseded"}
            row.pop("retry_inputs", None)
            try:
                check()
                data = file.read_for_update()
                if (data.get("second") and job.example is None and job.sent and not job.followup
                        and failure != "dry_run_not_rolled_back"):
                    # A new scene arrived after dispatch. Keep D until both examples have been checked.
                    data["beat"] = time.time()
                    file.write(data)
                    follow = True
                    return {"event": "generalize_superseded", "state": "generalizing",
                            "reason": "second_example", "followup": True}
                if failure:
                    raise Failed(failure)
                saved, limits, offsets = outcome
                proposal = {"save": saved.model_dump(), "replacement": job.stamp.model_dump(),
                            "expect": [entry.model_dump() for entry in job.spec.expect],
                            "limits": limits, "via": job.writer.via}
                if offsets is not None:
                    proposal["brace_escapes"] = offsets
                row["rewrite"] = {"state": "needs_designer", **job.metrics()}
                if job.progress.monitor and not job.unattended:
                    return publish(job.revit, row, proposal, check)
                check()
                row["proposal"] = proposal
                return {"event": "needs_designer", "limits": limits}
            except (Failed, OSError, ValueError) as exc:
                reason = str(exc) if isinstance(exc, Failed) else "io" if isinstance(exc, OSError) else "publication"
                row["rewrite"] = failed(reason, **job.metrics())
                if reason == "superseded":
                    return {"event": "generalize_superseded"}
                if reason != "dry_run_not_rolled_back":
                    row["retry_inputs"] = job.inputs()
                return {"event": "generalize_failed", "check": reason, "cause": row["rewrite"]["cause"]}
            finally:
                current = pending(registry.pending(strict=True), job.name)
                if not follow and current and current.get("job") == job.token:
                    row.pop("job", None)
                    row.pop("claimed_sha256", None)
                    row["state"] = "stored"
                    registry.file.write({"tools": rows})
    finally:
        if not follow:
            with pack_lock(store, job.name):
                if file.read().get("token") == job.token:
                    file.path.unlink(missing_ok=True)
