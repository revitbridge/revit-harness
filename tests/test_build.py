"""Build provenance from local Git files, independent of the test runner's checkout."""
import hashlib
import json
import zlib
from pathlib import Path

import pytest

from revit_harness import __version__, board, build, discovery, run_history, saving
from revit_harness.call_timing import CallPhases
from revit_harness.new_tools import NewTools
from revit_harness.trace import CallTrace, Redactor
from tests.test_late_forms import conversations
from tests.test_mcp_server import anyio_backend, call, connect, server


COMMIT = "1234567" + "a" * 33
OTHER = "1234567" + "b" * 33
REF = "refs/heads/feat/test"
TAG = "REVIT_HARNESS_BUILD_TAG"


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + "\n", encoding="utf-8")


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    package = tmp_path / "src" / "revit_harness" / "build.py"
    write(package, "")
    monkeypatch.setattr(build, "__file__", str(package))
    monkeypatch.setattr(build, "_cached", None)
    monkeypatch.delenv(TAG, raising=False)
    return tmp_path / ".git"


def identity(commit=COMMIT[:7], tag=None):
    return dict(package=__version__, commit=commit, tag=tag,
                label=tag or (f"{__version__}+{commit}" if commit else __version__))


def test_loose_head_and_process_cache(checkout, monkeypatch):
    write(checkout / "HEAD", "ref: " + REF)
    write(checkout / REF, COMMIT)
    write(checkout / "refs/tags/test/other", OTHER)
    write(checkout / "refs/tags/release", COMMIT)
    first = build.build_identity()
    assert first == identity()
    first["label"] = "modified by caller"
    write(checkout / REF, "b" * 40)
    monkeypatch.setenv(TAG, "later")
    assert build.build_identity() == identity()


@pytest.mark.parametrize("packed", [True, False])
def test_worktree_shared_refs_and_lightweight_tag(checkout, packed):
    common = checkout.parent / "main" / ".git"
    work = common / "worktrees" / "topic"
    write(checkout, "gitdir: main/.git/worktrees/topic")
    write(work / "commondir", "../..")
    write(work / "HEAD", "ref: " + REF)
    write(common / "HEAD", OTHER)
    if packed:
        write(common / "packed-refs", f"# pack-refs with: peeled\n{COMMIT} {REF}\n{COMMIT} refs/tags/test/t01")
    else:
        write(common / REF, COMMIT)
        write(common / "refs/tags/test/t01", COMMIT)
    assert build.build_identity() == identity(tag="test/t01")


@pytest.mark.parametrize("packed", [True, False])
def test_detached_head_and_annotated_tag(checkout, packed):
    write(checkout / "HEAD", COMMIT)
    body = f"object {COMMIT}\ntype commit\ntag test/t02\n\nTest build\n".encode()
    obj = f"tag {len(body)}\0".encode() + body
    oid = hashlib.sha1(obj).hexdigest()
    if packed:
        write(checkout / "packed-refs", f"{oid} refs/tags/test/t02\n^{COMMIT}\n{OTHER} refs/tags/v2\n^{COMMIT}")
    else:
        write(checkout / "refs/tags/test/t02", oid)
        path = checkout / "objects" / oid[:2] / oid[2:]
        path.parent.mkdir(parents=True)
        path.write_bytes(zlib.compress(obj))
    assert build.build_identity() == identity(tag="test/t02")


@pytest.mark.parametrize("override", ["test/A_1.0-" + "x" * 29, "a" * 41, "bad\nname", "tag+1", ""])
def test_build_tag_validation_and_loose_ref_precedence(checkout, monkeypatch, override):
    write(checkout / "HEAD", "ref: " + REF)
    write(checkout / REF, COMMIT)
    write(checkout / "packed-refs", f"{OTHER} {REF}\n{COMMIT} refs/tags/test/t99")
    write(checkout / "refs/tags/test/t99", OTHER)
    write(checkout / "refs/tags/test/t02", COMMIT)
    write(checkout / "refs/tags/test/t03", COMMIT)
    monkeypatch.setenv(TAG, override)
    assert build.build_identity() == identity(tag=override if len(override) == 40 else "test/t03")


@pytest.mark.parametrize("case", ["installed", "override", "denied", "malformed", "missing"])
def test_unavailable_checkout_is_optional(checkout, monkeypatch, case):
    if case == "denied":
        write(checkout / "HEAD", "ref: " + REF)
        write(checkout / REF, COMMIT)
        original = Path.open

        def denied(path, *args, **kwargs):
            if path == checkout / REF:
                raise PermissionError("unreadable")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", denied)
    elif case == "malformed":
        checkout.mkdir()
        (checkout / "HEAD").write_bytes(b"\xff")
    elif case == "missing":
        write(checkout, "gitdir: nowhere")
    elif case == "override":
        monkeypatch.setenv(TAG, "test/wheel")
    assert build.build_identity() == identity(None, "test/wheel" if case == "override" else None)


def test_wheel_does_not_inherit_enclosing_project(checkout, monkeypatch):
    write(checkout / "HEAD", COMMIT)
    module = checkout.parent / ".venv" / "site-packages" / "revit_harness" / "build.py"
    write(module, "")
    monkeypatch.setattr(build, "__file__", str(module))
    assert build.build_identity() == identity(None)


def test_all_trace_rows_share_the_build(tmp_path):
    path = tmp_path / "trace.jsonl"
    trace = CallTrace(path, tmp_path / "requests", Redactor(), route="direct")
    for kind in (None, "generalize", "extract"):
        trace.record_call(session_id="s", turn=1, round=1, role="planner", kind=kind,
                          model="fake", usage={}, ms=1)
    trace.record_phases(CallPhases())
    trace.dump({}, "ok", [])
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [r.get("event") for r in rows] == [None, None, "timing", None, "timing", "harness_call"]
    rows.append(json.loads((trace.directory / "000001.json").read_text(encoding="utf-8")))
    assert {r["build"] for r in rows} == {build.build_identity()["label"]}


def test_mixed_history_keeps_original_build_on_rewrite(local, monkeypatch):
    registry = local.new_tools
    row = dict(id="old", time="now", task="Build walls", description="Build walls", code="return 1;",
               parameters=[], uses={}, expect=[], changes={})
    path = registry.file.path.with_name(run_history.FILE)
    write(path, json.dumps(row) + "\n" + json.dumps(dict(row, id="other", build="test/previous")))
    monkeypatch.setattr(run_history, "COMPACT_AFTER", 2)
    assert run_history.append(registry, dict(row, id="new", rejected=None), ())
    assert run_history.reviewed(registry, "new", True)
    current, previous, _ = discovery.candidates(local, "new", saving.Saves())
    assert current["build"] == build.build_identity()["label"]
    assert previous["old"] == row and previous["other"]["build"] == "test/previous"


def test_repair_report_retains_unknown_sources():
    repairs = board.Repairs()
    old = dict(id="old", call="c1", task="Build", index=0, row="A", error="failed")
    repairs.history.append(old)
    repairs.open["old"] = old
    repairs.record("c2", "Build", {"failed": [dict(index=1, row="B", error="failed")]}, dict)
    repairs.close([("old", None)])
    previous, current = repairs.report()
    assert previous["outcome"] == "repaired" and "build" not in previous
    assert current["outcome"] == "open" and current["build"] == build.build_identity()["label"]


@pytest.mark.anyio
@pytest.mark.parametrize("legacy", [False, True])
async def test_status_and_pending_builds_across_protocols(server, conversations, legacy):
    host = server(no_chat_approval=legacy)
    registry = host.h.ports.revit.new_tools
    old = dict(name="old", description="Old tool")
    with registry.file.locked(required=True):
        registry.file.write({"tools": [old, dict(old, name="prior", build="test/prior")]})
    registry.add(name="current", description="A new tool", task="Build", code="return 1;")
    saved = NewTools(registry.file.path).pending(strict=True)
    expected = [None, "test/prior", build.build_identity()["label"]]
    assert [r.get("build") for r in saved] == expected
    async with connect(host) as client:
        state = conversations[-1]
        for index in range(51):
            state.record_action(dict(time="now", confirmed_by="agent:mcp-autonomy", task="Build",
                                     tool="tool", monitor_reason=None, monitor_notes=[], checks=[], changes={}))
        for view in ("brief", "full"):
            status = await call(client, "status", report=view)
            report = status["unattended_report"]
            if legacy:
                assert "build" not in status
                assert all("build" not in r for r in report["runs"] + status["tools_to_review"])
                continue
            assert status["build"] == build.build_identity()
            assert [r.get("build") for r in report["tools_to_review"]] == expected
            rows = report["runs"] + (report["earlier_actions"] if view == "full" else [])
            assert {r["build"] for r in rows} == {status["build"]["label"]}
