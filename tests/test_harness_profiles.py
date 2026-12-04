from pathlib import Path

import pytest
import yaml

from revit_harness.config_file import ConfigError
from revit_harness.profiles import load_harness


SECRET = "private-value-7261"


def write_harness(tmp_path, profiles, **fields):
    path = tmp_path / "data" / "harness.yml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(yaml.safe_dump({"profiles": profiles, **fields}, sort_keys=False), encoding="ascii")
    return path


@pytest.mark.parametrize("body,problem", [
    ("", "top level: must be a mapping"),
    ("[1, 2]", "top level: must be a mapping"),
    ("default: absent", "profiles: missing"),
    ("profiles: null", "profiles: must be a mapping"),
    ("profiles: {}\nregion: " + SECRET, "'region' is not a field"),
    ("profiles: {}\ndefault: " + SECRET, "default: must name a profile"),
    ("profiles: {}\ndefault: single", "default: must name a profile"),
    ("profiles: {}\ndefault: []", "default: must name a profile"),
    ("profiles: {x: &alias {base: roles}, y: *alias}", "aliases (*name) are not allowed"),
    ("profiles: {x: {base: single, base: roles}}", "a key is given twice"),
    ("profiles: !!int " + SECRET, "a value YAML cannot read"),
    ("profiles: !" + SECRET + " {}", "not valid YAML"),
    ("profiles: {x: [" + SECRET, "not valid YAML"),
    ("profiles: {x: " + SECRET + "}", "profiles.x: must be a mapping"),
    ("profiles: {x: {}}", "profiles.x.base: missing"),
    ("profiles: {x: {base: " + SECRET + "}}", "profiles.x.base: must be one of"),
    ("profiles: {x: {base: single, region: " + SECRET + "}}", "profiles.x: 'region' is not a field"),
    ("profiles: {x: {base: single, roles: []}}", "profiles.x.roles: must be a mapping"),
    ("profiles: {x: {base: roles, roles: {planner: off}}}", "roles: 'planner' is not a field"),
    ("profiles: {x: {base: roles, roles: {reviewer: " + SECRET + "}}}", "roles.reviewer: must be on or off"),
    ("profiles: {x: {base: roles, roles: {looker: 1}}}", "roles.looker: must be on or off"),
    ("profiles: {x: {base: roles, escalate: []}}", "profiles.x.escalate: must be a mapping"),
    ("profiles: {x: {base: single, escalate: {}}}", "profiles.x.escalate: not allowed with base single"),
    ("profiles: {x: {base: roles, escalate: {optimizer: strong}}}", "escalate: 'optimizer' is not a field"),
    ("profiles: {x: {base: roles, escalate: {planner: 'a/b'}}}", "escalate.planner: must name a library entry"),
    ("profiles: {x: {base: roles, escalate: {analyst: null}}}", "escalate.analyst: must name a library entry"),
    ("profiles: {x: {base: roles, budget: null}}", "profiles.x.budget: must be a mapping"),
    ("profiles: {x: {base: roles, budget: {calls: 1}}}", "budget: 'calls' is not a field"),
])
def test_invalid_file_refuses_start(tmp_path, body, problem):
    path = tmp_path / "harness.yml"
    path.write_text(body, encoding="ascii")
    with pytest.raises(ConfigError) as error:
        load_harness(path, explicit=True)
    assert str(error.value).startswith(f"harness file {path}: ")
    assert problem in str(error.value)
    assert SECRET not in str(error.value)


@pytest.mark.parametrize("name", ["auto", "single", "roles", "roles_analyst", "mixed", "", "aa-aa", "AB", "a" * 33, 42, "\u00e9"])
def test_invalid_and_reserved_names(tmp_path, name):
    path = write_harness(tmp_path, {name: {"base": SECRET}})
    with pytest.raises(ConfigError, match="name of profile 1") as error:
        load_harness(path)
    assert SECRET not in str(error.value)


@pytest.mark.parametrize("base", ["single", "roles", "roles_analyst"])
@pytest.mark.parametrize("role", ["scout", "reviewer", "looker"])
def test_role_switch_refusals(tmp_path, base, role, monkeypatch):
    path = write_harness(tmp_path, {"x": {"base": base, "roles": {role: True}}})
    if base == "roles_analyst" or (base == "roles" and role != "scout"):
        assert load_harness(path).profile("x").roles == (role,)
        monkeypatch.setattr("revit_harness.profiles.IMPLEMENTED_EXTRA_ROLES", ())
        with pytest.raises(ConfigError, match=f"roles.{role}: this version does not run that role yet"):
            load_harness(path)
        return
    with pytest.raises(ConfigError) as error:
        load_harness(path)
    if role == "scout" and base != "roles_analyst":
        assert "requires base roles_analyst" in str(error.value)
    elif base == "single":
        assert "requires a base with roles" in str(error.value)


@pytest.mark.parametrize("key,invalid", [
    ("model_calls", 0), ("model_calls", 201), ("model_calls", True), ("model_calls", 2.0), ("model_calls", "2"),
    ("seconds", 9), ("seconds", 1801), ("seconds", False), ("seconds", 10.1), ("seconds", None),
])
def test_budget_bounds(tmp_path, key, invalid):
    path = write_harness(tmp_path, {"x": {"base": "single", "budget": {key: invalid}, "base_url": SECRET}})
    with pytest.raises(ConfigError) as error:
        load_harness(path)
    assert f"budget.{key}: must be a whole number" in str(error.value)
    assert SECRET not in str(error.value)


def test_file_errors(tmp_path):
    path = tmp_path / "custom.yml"
    assert not load_harness(path).profiles
    with pytest.raises(ConfigError, match="does not exist") as error:
        load_harness(path, explicit=True)
    assert str(path) in str(error.value)
    with pytest.raises(ConfigError, match="not a file"):
        load_harness(tmp_path)
    for data, problem in [(b"\xff", "not UTF-8"), (b"x" * 65537, "larger than 64 KB")]:
        path.write_bytes(data)
        with pytest.raises(ConfigError, match=problem):
            load_harness(path)


def test_explicit_path_and_example():
    path = Path(__file__).resolve().parents[1] / "harness.example.yml"
    path.read_bytes().decode("ascii")
    assert load_harness(path, explicit=True).profiles
