"""An extension keeps one installed name and never replaces the pack on a failed check."""
import pytest

from tests.test_grants_and_review import accepting, identities
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_monitor import APPROVE, IDENTITY, REJECT, brief, monitored, reply
from tests.test_write_batch import card_ids
from tests.test_write_code import (
    publication,
    ARGS, DELETING, LEVEL_DELETED, LEVELS_UNCHANGED, MARK, call, checked, compiling, level_counts, ran,
)

pytestmark = pytest.mark.anyio
NAME = ARGS["name"]
EXTRA = {"name": "offset", "type": "int", "default": 5, "description": "Value to add"}
TASK = "统计楼层，在结果中加上偏移量"
EXTEND = {**ARGS, "replaces": NAME, "expect": LEVELS_UNCHANGED, "task": TASK,
          "code": ARGS["code"].replace("n * {factor}", "n * {factor} + {offset}"),
          "parameters": [*ARGS["parameters"], EXTRA]}
WHY = "The new version allows an optional offset."


def install(host):
    port = host.h.ports.revit
    port.store.solidify(name=NAME, code=ARGS["code"], description=ARGS["description"], parameters=ARGS["parameters"])
    return port, port.store.path_of(NAME), port.new_tools.file.path.parent / "tool_versions"


async def test_kept_replacement_after_verification_and_review(server, level_counts, revit):
    host = server()
    port, path, folder = install(host)
    old = path.read_bytes()
    port.store.record_usage(NAME)
    port.store.record_usage(NAME, False)
    port.new_tools.trust(port.store, NAME)
    args = EXTEND.copy()
    del args["name"]
    async with connect(host) as client:
        held = await call(client, "code", **args)
        assert held["code"] == "ask_in_chat" and "Replace version 1.0.0" in held["text"]
        assert path.read_bytes() == old and not folder.exists() and len(checked(revit)) == 1 and not ran(revit)
        done = await call(client, "confirm", **card_ids(held), designer_reply="Once")
        assert done["checks"][0]["passed"] and len(ran(revit)) == 1
        saved = await publication(client, done)
        assert saved["saved"] and saved["changed_from"] == "1.0.0" and saved["version"] == "1.1.0", saved
        assert saved["keep_ended"] and "saving" in done["text"].lower()
        assert (folder / f"{NAME}@1.0.0.yaml").read_bytes() == old
        tool = port.store.load(NAME)
        assert tool.code_template == args["code"] and tool.source_query == TASK
        assert tool.version == "1.1.0" and tool.failure_count == tool.execution_count == 0
        assert tool.parameters[-1]["default"] == 5
        listed, = (await call(client, "tools", query=NAME))["tools"]
        assert "kept" not in listed and listed["pending_review"] and listed["careful"]
        assert port.new_tools.pending()[0]["changed_from"] == "1.0.0"
        assert "document_id" not in port.new_tools.pending()[0]  # No document watcher for this run.
        status = await call(client, "status", report="full")
        change, = status["tool_changes"]
        assert change["event"] == "replaced" and change["keep_ended"] and change["name"] == NAME
        assert status["tools_to_review"][0]["changed_from"] == "1.0.0"
    prompts = []
    async with connect(host, accepting(prompts, {"keep": ["t1"]})) as client:
        await call(client, "review_tools")
    assert "changed from version 1.0.0" in str(prompts[0].requested_schema)
    assert host.user_review(NAME) == (None, True)


@pytest.mark.parametrize("kind,hint", [
    ("missing", "installed user tool"), ("builtin", "built-in"), ("single", "single-use"),
    ("unhealthy", "unhealthy"), ("removed", "missing original parameter"), ("type", "type"),
    ("unit", "unit"), ("default", "default"), ("name", "name must match"),
])
async def test_structural_gate(server, revit, compiling, kind, hint):
    host = server()
    port, path, _ = install(host)
    params = [p.copy() for p in EXTEND["parameters"]]
    args = dict(EXTEND, parameters=params)
    if kind == "missing":
        args["replaces"] = "missing_counter"
    elif kind == "builtin":
        args["replaces"] = "create_wall"
    elif kind == "single":
        port.store.solidify(name=NAME, code=DELETING["code"], parameters=DELETING["parameters"],
                            description="A single-use tool.")
        port.new_tools.mark_single_use(NAME, DELETING["code"])
    elif kind == "unhealthy":
        for _ in range(2):
            port.store.record_usage(NAME, False)
    elif kind == "removed":
        params[0]["name"] = "prefix2"
    elif kind == "type":
        params[1]["type"] = "double"
    elif kind == "unit":
        params[1]["unit"] = "mm"
    elif kind == "default":
        del params[-1]["default"]
    else:
        args["name"] = "different_name"
    original = path.read_bytes()
    async with connect(host) as client:
        result = await call(client, "code", **args)
    assert result["code"] == "not_an_extension" and hint in result["text"].lower()
    assert "replaces" in result["text"] and "replaces" in result["next"]
    assert ("new name" in result["text"]) == (kind in ("single", "builtin"))
    assert "Pass replaces with the existing" not in result["text"] + result["next"]
    assert not checked(revit) and not ran(revit)
    if kind == "default":
        assert "An added parameter needs a default." in result["text"] and "offset" not in result["text"]
    assert path.read_bytes() == original and not identities()


@pytest.mark.parametrize("kind", ["failure", "mismatch", "changed", "no_check"])
async def test_no_replacement_on_failure_or_drift(server, level_counts, revit, kind):
    host = server()
    port, path, folder = install(host)
    port.new_tools.trust(port.store, NAME)
    args = EXTEND.copy()
    if kind == "mismatch":
        args["expect"] = [{"category": "OST_Levels", "added": 2}]
    elif kind == "no_check":
        del args["expect"]
    elif kind == "failure":
        original = revit.handler

        def fail(request):
            if request["method"] == "send_code_to_revit" and MARK in request["params"]["code"]:
                return revit.code_result(request["id"], None, success=False, error="Failed")
            return original(request)
        revit.handler = fail
    async with connect(host) as client:
        held = await call(client, "code", **args)
        if kind == "changed":
            path.write_bytes(path.read_bytes() + b"\n# external edit\n")
        previous = path.read_bytes()
        done = held if kind == "no_check" else await call(client, "confirm", **card_ids(held), designer_reply="Once")
        assert done["code"] == {"failure": "execution_failed", "mismatch": "expect_mismatch",
                                "changed": "card_changed", "no_check": "expect_required"}[kind]
        assert len(ran(revit)) == int(kind in ("failure", "mismatch"))
        assert path.read_bytes() == previous and not folder.exists() and host.user_review(NAME) == (None, True)
        assert not port.new_tools.pending() and not (await call(client, "status"))["tool_changes"]


async def test_prune_only_this_tool(server, level_counts):
    host = server()
    port, _, folder = install(host)
    folder.mkdir(parents=True)
    unrelated = folder / "other@1.0.0.yaml"
    unrelated.touch()
    async with connect(host, accepting([])) as client:
        for n in range(7):
            done = await call(client, "code", **dict(EXTEND, code=EXTEND["code"] + f" // edit {n}"))
            assert (await publication(client, done))["version"] == f"1.{n + 1}.0"
    assert {file.name for file in folder.iterdir()} == {unrelated.name, *(f"{NAME}@1.{n}.0.yaml" for n in range(2, 7))}
    assert len(port.new_tools.pending()) == 1


async def test_replacement_with_fixed_targets_becomes_single_use(server, level_counts):
    host = server(no_generalize=True)
    port = host.h.ports.revit
    port.store.solidify(name=NAME, code="return 1;", description="Returns one.")
    args = dict(DELETING, name=NAME, replaces=NAME, expect=LEVEL_DELETED)
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **args)
        saved = await publication(client, done)
        assert saved["replaced"] and saved["single_use"]
        assert port.new_tools.pending()[0]["single_use"]
        assert (await call(client, "tools", query=NAME))["tools"][0]["single_use"]
        assert (await call(client, "code", **args))["code"] == "not_an_extension"


@pytest.mark.parametrize("relation", ["same", "new", "extension", "reject", "bad_type", "different_name"])
@pytest.mark.usefixtures("saving_cards")
async def test_monitor_relations_use_same_gate(monitored, model, revit, level_counts, relation):
    host = monitored()
    port, path, folder = install(host)
    old = path.read_bytes()
    host.grants.add("*")
    args = EXTEND.copy()
    del args["replaces"]
    if relation in ("different_name", "new"):
        args.update(name="label_level_count_other", task=ARGS["task"])
    if relation == "bad_type":
        args["parameters"] = [ARGS["parameters"][0], dict(ARGS["parameters"][1], type="double"), EXTRA]
    model.turns.extend([reply(relation=relation if relation in ("same", "new") else "extension",
                              tool=None if relation == "new" else NAME, why=WHY),
                        reply(**(REJECT if relation == "reject" else APPROVE))])
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **args)
        request = brief(model.requests[0])
        assert request["operation"] == "relation" and request["submitted"]["code"] == EXTEND["code"]
        candidate, = request["candidates"]
        assert candidate["code"] == ARGS["code"] and candidate["parameters"]
        if relation in ("same", "bad_type", "reject"):
            expected = {"same": "duplicate_code", "reject": "monitor_rejected"}.get(relation, "not_an_extension")
            assert done["code"] == expected and not ran(revit) and not folder.exists() and path.read_bytes() == old
            assert len(checked(revit)) == int(relation == "reject")
            assert not identities()
            return
        assert identities() == [IDENTITY] and (await publication(client, done))["saved"]
        assert done["usage"][0]["calls"] == 2
        assert brief(model.requests[1])["operation"] == "review"
        assert (path.read_bytes() == old) == (relation in ("new", "different_name"))
        assert port.store.load(args["name"]).code_template == EXTEND["code"]
        if relation == "extension":
            again = await call(client, "code", **dict(EXTEND, code=EXTEND["code"] + " // next",
                                                        session_id=done["session_id"]))
            assert again["monitor"] == "unavailable"
            assert brief(model.requests[-1])["last_result"]["success"]


async def test_english_threshold_and_source_query(server, compiling, revit):
    host = server(no_chat_approval=True)
    async with connect(host, accepting([])) as client:
        for bad in (dict(ARGS, description="说明 12345"), dict(ARGS, description="abcdefgh墙"),
                    dict(ARGS, parameters=[dict(ARGS["parameters"][0], description="标签"), ARGS["parameters"][1]])):
            result = await call(client, "code", **bad)
            assert result["code"] == "invalid_args" and "English" in result["text"]
        assert not checked(revit)
        done = await call(client, "code", **dict(ARGS, task=TASK, description="abcdefghi墙"))
        assert (await publication(client, done))["saved"]
        assert host.h.ports.revit.store.load(NAME).source_query == TASK
        assert (await call(client, "status"))["tool_changes"] == [{"event": "saved", "name": NAME, "state": "stored", "parameterization": "nothing_to_add"}]


async def test_change_history_records_quarantine_and_single_use(server, compiling, revit):
    host = server(no_chat_approval=True)
    original = revit.handler
    async with connect(host, accepting([])) as client:
        done = await call(client, "code", **DELETING)
        assert (await publication(client, done))["single_use"]
        port, _, _ = install(host)

        def fail(request):
            if request["method"] == "send_code_to_revit" and MARK in request["params"]["code"]:
                return revit.code_result(request["id"], None, success=False, error="Refused")
            return original(request)

        revit.handler = fail
        for _ in range(3):
            await call(client, "call", tool=NAME, params={})
        changes = (await call(client, "status"))["tool_changes"]
        assert [c["event"] for c in changes] == ["single_use", "quarantined"]
        for n in range(25):
            port.new_tools.changes.append({"event": "saved", "name": f"tool_{n}"})
        brief = await call(client, "status")
        latest = (await call(client, "status", report="full"))["tool_changes"]
        assert len(latest) == 20 and latest[0]["name"] == "tool_5"
        assert brief["tool_changes"] == latest[-10:] and brief["tool_changes_older"] == 10


@pytest.mark.parametrize("prior", ["unkept", "kept", "two_keeps", "tampered"])
async def test_discard_replacement_uses_last_kept_bytes(server, level_counts, prior):
    host = server()
    port, path, folder = install(host)
    if prior != "unkept":
        port.new_tools.trust(port.store, NAME)
    original = path.read_bytes()
    version = "1.0.0"
    async with connect(host, accepting([])) as client:
        for i in range(7 if prior == "kept" else 3):  # exercise archive pruning while the keep is pinned
            done = await call(client, "code", **dict(EXTEND, code=EXTEND["code"] + f" // {i}"))
            assert (await publication(client, done))["saved"]
            if i == 0 and prior == "two_keeps":
                port.new_tools.trust(port.store, NAME, pending=port.new_tools.pending()[0])
                version, original = "1.1.0", path.read_bytes()
        changed = path.read_bytes()
        action = (await call(client, "status", report="full"))["tools_to_review"][0]["discard_action"]
        if prior == "tampered":
            (folder / f"{NAME}@{version}.yaml").write_bytes(b"changed")
    prompts = []
    async with connect(host, accepting(prompts, {"keep": []})) as client:
        result = await call(client, "review_tools")
    assert action in str(prompts[0].requested_schema)
    if prior == "unkept":
        assert "deletes" in action and not path.exists()
    elif prior == "tampered":
        assert not result["discarded"] and path.read_bytes() == changed and port.new_tools.pending()
    else:
        assert "restores" in action and version in action and result["discarded"] == [NAME]
        assert path.read_bytes() == original and not port.new_tools.pending()
        assert host.user_review(NAME) == (None, True)


@pytest.mark.usefixtures("saving_cards")
async def test_considered_overrides_same_once_without_another_comparison(monitored, model, level_counts):
    host = monitored()
    port, path, folder = install(host)
    old = path.read_bytes()
    host.grants.add("*")
    args = dict(EXTEND, name="label_another_count")
    del args["replaces"]
    model.turns.extend([reply(relation="same", tool=NAME, why=WHY), reply(**APPROVE)])
    async with connect(host, accepting([])) as client:
        first = await call(client, "code", **args)
        assert first["code"] == "duplicate_code"
        args["considered"] = [*args["considered"], f"{NAME}: this needs an extra offset for the count"]
        result = await call(client, "code", **args)
        assert (await publication(client, result))["saved"] and path.read_bytes() == old
        assert [brief(r)["operation"] for r in model.requests] == ["relation", "review"]
