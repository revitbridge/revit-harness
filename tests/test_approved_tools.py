"""Task book 29 K6: a monitor-approved user tool runs like a built-in creating tool on later calls."""
import json

import pytest

from revit_harness import mcp_server
from revit_harness.approved_tools import ApprovedTools
from revit_harness.new_tools import code_digest
from tests.test_autonomy import AUTO, unattended, unattended_card
from tests.test_element_rows import LEVEL, Rows
from tests.test_grants_and_review import accepting
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, REJECT, monitored, reply
from tests.test_probe import dry_runs
from tests.test_template_review import CALL, NAME, approve_code
from tests.test_write_code import (
    ARGS, DELETING, LEVEL_DELETED, LEVELS_UNCHANGED, call, compiling, level_counts, publication,
)

pytestmark = pytest.mark.anyio
DIGEST = "a" * 64


def granted(monitored, **options):
    host = monitored(**options)
    host.grants.add("*")
    return host


def approvals(host):
    return host.h.ports.revit.new_tools.approved


def rows(host):
    path = approvals(host).file.path
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


async def first_storey(host, model, client):
    """A new user row function; the monitor approves its first run."""
    model.turns.append(reply(**APPROVE))
    first = await call(client, "code", **LEVEL)
    assert first["state"] == "done" and first.get("monitor") != "tool_approved", first
    return first


def test_store_matches_exact_bytes_and_sets_aside_a_bad_file(tmp_path):
    store = ApprovedTools(tmp_path / "approved_tools.json")
    pins = {"OffsetLoop": "1"}
    store.record("Make_Thing", DIGEST, "1.0.0", pins, "b" * 64, "ev_1")
    row = json.loads(store.file.path.read_text(encoding="utf-8"))["make_thing"]
    assert set(row) == {"code_sha256", "file_sha256", "version", "uses", "build", "monitor_evidence_id", "time"}
    assert store.find("MAKE_THING", DIGEST, "1.0.0", pins, "b" * 64) == "ev_1"
    for changed in [dict(digest="c" * 64), dict(version="1.0.1"), dict(uses={"OffsetLoop": "2"}), dict(uses={}),
                    dict(file_sha256="c" * 64)]:
        args = dict(digest=DIGEST, version="1.0.0", uses=pins, file_sha256="b" * 64) | changed
        assert store.find("make_thing", **args) is None, changed
    assert store.find("other", DIGEST, "1.0.0", pins, "b" * 64) is None
    store.revoke("make_thing")
    assert store.find("make_thing", DIGEST, "1.0.0", pins, "b" * 64) is None
    store.record("make_thing", DIGEST, "1.0.0", pins, "b" * 64, "ev_2")
    for bad in ("{not json", "[]", json.dumps({"make_thing": {"code_sha256": DIGEST}}), json.dumps({"Upper": {}})):
        store.file.path.write_text(bad, encoding="utf-8")
        assert store.find("make_thing", DIGEST, "1.0.0", pins, "b" * 64) is None  # approves nothing
    store.record("other_thing", DIGEST, "1.0.0", {}, "b" * 64, "ev_3")
    assert list(json.loads(store.file.path.read_text(encoding="utf-8"))) == ["other_thing"]
    assert any(p.name.startswith("approved_tools.json.bad") for p in tmp_path.iterdir())


async def test_approval_recorded_then_used_by_a_new_host(monitored, model, revit):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        first = await first_storey(host, model, client)
        record = rows(host)[LEVEL["name"]]
        pack = host.h.ports.revit.store.load(LEVEL["name"])
        pins = getattr(pack, "uses", None) or {}
        assert record["code_sha256"] == code_digest(pack.code_template, pins)
        assert record["version"] == pack.version and record["uses"] == pins
        assert record["monitor_evidence_id"] == first["evidence_id"] and record["build"]
        tool, = (await call(client, "tools", names=[LEVEL["name"]]))["tools"]
        assert tool["pending_review"]  # the monitor approval is not the designer's trust
        assert not host.h.ports.revit.new_tools.kept()
    other = monitored()  # a new process on the same data folder
    async with connect(other) as client:
        await unattended(client)
        card = await call(client, "call", tool=LEVEL["name"], rows=[dict(height=2000), dict(height=3000)])
        result = await call(client, "confirm", **unattended_card(card), **AUTO)
        assert result["state"] == "done" and result["monitor"] == "tool_approved", result
        assert result["monitor_evidence_id"] == first["evidence_id"]
        again = await call(client, "call", tool=LEVEL["name"], rows=[dict(height=4000)])
        assert again["state"] == "done" and again["monitor"] == "tool_approved", again
        assert len(doc.writes) == 3 and not dry_runs(revit)
        assert len(model.requests) == 1 and other.granted_runs == 0
        status = await call(client, "status", report="full")
        assert status["monitor"]["tool_approved"] == 2 and status["monitor"]["calls"] == 0
        assert status["unattended_report"]["tool_approved"].startswith("2 calls to user tools ran on")
        assert status["autonomy_runs"][-1]["monitor"] == "tool_approved"
        pending = await other.pending_tools()  # still listed for the designer at task end
        assert [row["name"] for row in pending] == [LEVEL["name"]]


async def test_deleting_row_function_is_reviewed_for_each_table(monitored, model, revit):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    host = granted(monitored)
    deleting = dict(LEVEL, code="document.Delete(new ElementId((long)height));\n" + LEVEL["code"])
    async with connect(host, accepting([])) as client:
        model.turns.extend([reply(**APPROVE), reply(**APPROVE)])
        first = await call(client, "code", **deleting)
        assert first["state"] == "done" and first["monitor_reviewed"], first
        again = await call(client, "call", tool=LEVEL["name"], rows=[dict(height=2000)])
        assert again["state"] == "done" and len(model.requests) == 2, again
        assert again["monitor_reviewed"] and again.get("monitor") not in ("template_approved", "tool_approved")
        assert LEVEL["name"] not in rows(host)


async def test_unpublished_row_replacement_does_not_approve_old_bytes(monitored, model, revit):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    host = monitored()
    name = LEVEL["name"]
    async with connect(host, accepting([])) as client:
        assert (await call(client, "code", **LEVEL))["state"] == "done"
        path = host.h.ports.revit.store.path_of(name)
        original = path.read_bytes()
        host.grants.add("*")
        model.turns.extend([reply(**APPROVE), reply(**APPROVE)])
        doc.missing = 1
        update = dict(LEVEL, replaces=name, code=LEVEL["code"].replace("height", "(height + 1)"))
        checked = await call(client, "code", **update)
        assert checked["state"] == "check" and checked["ok"] == 1 and checked["monitor_reviewed"], checked
        assert path.read_bytes() == original and name not in rows(host)
        doc.missing = 0
        old = await call(client, "call", tool=name, rows=[dict(height=2000)])
        assert old["state"] == "done" and old["monitor_reviewed"] and len(model.requests) == 2, old


@pytest.mark.parametrize("change", ["bytes", "pins"])
async def test_changed_bytes_or_pins_are_reviewed(monitored, model, revit, change):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        await first_storey(host, model, client)
    path = host.h.ports.revit.store.path_of(LEVEL["name"])
    if change == "bytes":
        path.write_bytes(path.read_bytes() + b"\n# changed\n")
    else:  # the record no longer names the installed pins
        record = rows(host)
        record[LEVEL["name"]]["uses"] = {"OffsetLoop": "1"}
        approvals(host).file.path.write_text(json.dumps(record), encoding="utf-8")
    model.turns.append(reply(**APPROVE))
    async with connect(granted(monitored), accepting([])) as client:
        result = await call(client, "call", tool=LEVEL["name"], rows=[dict(height=2000)])
        assert result.get("monitor") != "tool_approved" and len(model.requests) == 2, result


@pytest.mark.usefixtures("saving_cards")
async def test_replacement_is_reviewed_and_its_approval_recorded(monitored, model, level_counts):
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        done = await approve_code(client, model)
        await publication(client, done)
        assert rows(host)[NAME]["monitor_evidence_id"] == done["execution"]["evidence_id"]
        model.turns.append(reply(**APPROVE))
        update = dict(ARGS, replaces=NAME, code=ARGS["code"].replace("factor", "factor * 1"))
        replaced = await call(client, "code", **update, expect=LEVELS_UNCHANGED)
        assert replaced["monitor_reviewed"] and replaced["execution"]["success"], replaced
        await publication(client, replaced)
        assert len(model.requests) == 2
    async with connect(granted(monitored), accepting([])) as client:
        result = await call(client, "call", **CALL)
        assert result["monitor"] == "tool_approved", result
        assert result["monitor_evidence_id"] == replaced["execution"]["evidence_id"]


@pytest.mark.parametrize("kind", ["delete", "excluded"])
@pytest.mark.usefixtures("saving_cards")
async def test_careful_code_and_excluded_tools_are_reviewed(monitored, model, level_counts, kind):
    host = monitored(no_generalize=True)
    host.grants.add("*")
    args, entry = (DELETING, dict(tool=DELETING["name"], params={}, expect=LEVEL_DELETED)) if kind == "delete" else (
        ARGS, CALL)
    async with connect(host, accepting([])) as client:
        done = await approve_code(client, model, args=args, expect=entry["expect"])
        await publication(client, done)
        assert args["name"] in rows(host)  # recorded, yet not enough for careful or excluded tools
        if kind == "excluded":
            host.excluded = {NAME}
        model.turns.append(reply(**APPROVE))
        result = await call(client, "call", **entry)
        assert result.get("monitor_reviewed") and result.get("monitor") != "tool_approved", result


async def test_rejection_revokes(monitored, model, revit):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        await first_storey(host, model, client)
    assert LEVEL["name"] in rows(host)
    model.turns.append(reply(**REJECT))
    async with connect(granted(monitored, review_every_call=True), accepting([])) as client:
        denied = await call(client, "call", tool=LEVEL["name"], rows=[dict(height=2000)])
        assert denied["code"] == "monitor_rejected", denied
    assert LEVEL["name"] not in rows(host)
    model.turns.append(reply(**APPROVE))
    async with connect(granted(monitored), accepting([])) as client:
        result = await call(client, "call", tool=LEVEL["name"], rows=[dict(height=2000)])
        assert result.get("monitor") != "tool_approved" and len(model.requests) == 3, result


async def test_all_rows_failing_revokes_but_a_partial_result_does_not(monitored, model, revit):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        await first_storey(host, model, client)
        doc.fail = {1: "exception"}
        partial = await call(client, "call", tool=LEVEL["name"], rows=[dict(height=2000), dict(height=3000)])
        assert partial["monitor"] == "tool_approved" and partial["ok"] == 1, partial
        assert LEVEL["name"] in rows(host)
        doc.fail = {0: "exception", 1: "exception"}
        failed = await call(client, "call", tool=LEVEL["name"], rows=[dict(height=2000), dict(height=3000)])
        assert failed["monitor"] == "tool_approved" and failed["ok"] == 0, failed
        assert LEVEL["name"] not in rows(host)
        assert len(model.requests) == 1
    doc.fail = {}
    model.turns.append(reply(**APPROVE))
    async with connect(granted(monitored), accepting([])) as client:
        result = await call(client, "call", tool=LEVEL["name"], rows=[dict(height=2000)])
        assert result.get("monitor") != "tool_approved" and len(model.requests) == 2, result


async def test_corrupt_file_approves_nothing_and_is_set_aside(monitored, model, revit):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        await first_storey(host, model, client)
    path = approvals(host).file.path
    path.write_text("{ broken", encoding="utf-8")
    model.turns.append(reply(**APPROVE))
    async with connect(granted(monitored), accepting([])) as client:
        result = await call(client, "call", tool=LEVEL["name"], rows=[dict(height=2000)])
        assert result.get("monitor") != "tool_approved" and len(model.requests) == 2, result
    assert (path.parent / "approved_tools.json.bad").read_text(encoding="utf-8") == "{ broken"
    assert rows(host)[LEVEL["name"]]["monitor_evidence_id"] == result["evidence_id"]


async def test_review_every_call_reviews(monitored, model, revit):
    doc = Rows(revit)
    doc.category = "OST_Levels"
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        await first_storey(host, model, client)
    model.turns.append(reply(**APPROVE))
    async with connect(monitored(review_every_call=True)) as client:
        await unattended(client)
        card = await call(client, "call", tool=LEVEL["name"], rows=[dict(height=2000)])
        result = await call(client, "confirm", **unattended_card(card), **AUTO)
        assert result.get("monitor_reviewed") and result.get("monitor") != "tool_approved", result
        assert len(model.requests) == 2


async def test_write_limit_between_reviews_applies(monitored, model, revit, monkeypatch):
    monkeypatch.setattr(mcp_server, "MAX_BUILTIN_WRITES", 2)
    doc = Rows(revit)
    doc.category = "OST_Levels"
    host = monitored()
    host.grants.add("*")
    async with connect(host, accepting([])) as client:
        await first_storey(host, model, client)  # the review resets the count
        for _ in range(2):
            ran = await call(client, "call", tool=LEVEL["name"], rows=[dict(height=2000)])
            assert ran["monitor"] == "tool_approved", ran
        model.turns.append(reply(**APPROVE))
        third = await call(client, "call", tool=LEVEL["name"], rows=[dict(height=2000)])
        assert third.get("monitor") != "tool_approved" and len(model.requests) == 2, third
        fourth = await call(client, "call", tool=LEVEL["name"], rows=[dict(height=2000)])
        assert fourth["monitor"] == "tool_approved", fourth


@pytest.mark.usefixtures("saving_cards")
async def test_frozen_protocol_records_and_uses_nothing(monitored, model, level_counts):
    host = granted(monitored)
    async with connect(host, accepting([])) as client:
        done = await approve_code(client, model)
        await publication(client, done)
    before = rows(host)
    assert NAME in before
    frozen = granted(monitored, no_chat_approval=True)
    model.turns.append(reply(**APPROVE))
    async with connect(frozen, accepting([])) as client:
        result = await call(client, "call", **CALL)
        assert result.get("monitor") != "tool_approved" and "tool_approved" not in json.dumps(result), result
        status = await call(client, "status")
        assert status["monitor"]["tool_approved"] == 0
    assert rows(host) == before


@pytest.mark.usefixtures("saving_cards")
async def test_designer_discard_removes_the_record(monitored, model, level_counts):
    host = granted(monitored)
    async with connect(host, accepting([], {"keep": []})) as client:
        done = await approve_code(client, model)
        await publication(client, done)
        assert NAME in rows(host)
        assert (await call(client, "review_tools"))["discarded"] == [NAME]
    assert NAME not in rows(host)
