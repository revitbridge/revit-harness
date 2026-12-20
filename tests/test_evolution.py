"""An extension keeps one installed name and never replaces the pack on a failed check."""
import pytest

from tests.test_grants_and_review import identities
from tests.test_mcp_server import anyio_backend, connect, server
from tests.test_write_batch import card_ids
from tests.test_write_code import ARGS, DELETING, LEVELS_UNCHANGED, MARK, call, checked, compiling, level_counts, ran

pytestmark = pytest.mark.anyio
NAME = ARGS["name"]
EXTRA = {"name": "offset", "type": "int", "default": 5, "description": "Value to add"}
TASK = "统计楼层，在结果中加上偏移量"
EXTEND = {**ARGS, "replaces": NAME, "expect": LEVELS_UNCHANGED, "task": TASK,
          "code": ARGS["code"].replace("n * {factor}", "n * {factor} + {offset}"),
          "parameters": [*ARGS["parameters"], EXTRA]}
def install(host):
    port = host.h.ports.revit
    port.store.solidify(name=NAME, code=ARGS["code"], description=ARGS["description"], parameters=ARGS["parameters"])
    return port, port.store.path_of(NAME), port.new_tools.file.path.parent / "tool_versions"


@pytest.mark.parametrize("kind,hint", [("name", "name must match")])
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


async def test_no_replacement_on_failure_or_drift(server, level_counts, revit):
    kind = "changed"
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
        path.write_bytes(path.read_bytes() + b"\n# external edit\n")
        previous = path.read_bytes()
        done = held if kind == "no_check" else await call(client, "confirm", **card_ids(held), designer_reply="Once")
        assert done["code"] == {"failure": "execution_failed", "mismatch": "expect_mismatch",
                                "changed": "card_changed", "no_check": "expect_required"}[kind]
        assert len(ran(revit)) == int(kind in ("failure", "mismatch"))
        assert path.read_bytes() == previous and not folder.exists() and host.user_review(NAME) == (None, True)
        assert not port.new_tools.pending() and not (await call(client, "status"))["tool_changes"]
