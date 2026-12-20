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
    ("profiles: {}\ndefault: single", "default: must name a profile"),
    ("profiles: {x: &alias {base: roles}, y: *alias}", "aliases (*name) are not allowed"),
    ("profiles: !!int " + SECRET, "a value YAML cannot read"),
    ("profiles: {x: " + SECRET + "}", "profiles.x: must be a mapping"),
])
def test_invalid_file_refuses_start(tmp_path, body, problem):
    path = tmp_path / "harness.yml"
    path.write_text(body, encoding="ascii")
    with pytest.raises(ConfigError) as error:
        load_harness(path, explicit=True)
    assert str(error.value).startswith(f"harness file {path}: ")
    assert problem in str(error.value)
    assert SECRET not in str(error.value)


@pytest.mark.parametrize("key,invalid", [("seconds", None)])
def test_budget_bounds(tmp_path, key, invalid):
    path = write_harness(tmp_path, {"x": {"base": "lean", "budget": {key: invalid}, "base_url": SECRET}})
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
