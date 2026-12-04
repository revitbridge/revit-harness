import pytest

from revit_harness.config_file import ConfigError
from revit_harness.models import load_models


@pytest.mark.parametrize("contents,expected", [
    (b"models: [main}\n",
     "models file {path}: not valid YAML (line 1, column 14: expected ... or ..., but got ...)"),
    (b"models: &main {}\nroles: *main\n",
     "models file {path}: not valid YAML (line 2, column 8: aliases (*name) are not allowed)"),
    (b"models: {}\nmodels: {}\n",
     "models file {path}: not valid YAML (line 2, column 1: a key is given twice in one mapping)"),
    (None, "models file {path} does not exist: create it (see models.example.yml) "
           "or omit --models to use LLM_*"),
    (b"\xff", "models file {path}: not UTF-8 text"),
    (b" " * 65537, "models file {path}: larger than 64 KB"),
    (b"models: {main: {base_url: https://example.com, model: m, api_key_env: KEY}}\n"
     b"roles: {planner: main}\nextra: ignored\n",
     "models file {path}: 'extra': not a field of the file (only models and roles)"),
], ids=["syntax", "alias", "duplicate", "missing", "encoding", "size", "unknown"])
def test_exact_models_file_diagnostic(tmp_path, contents, expected):
    path = tmp_path / "models.yml"
    if contents is not None:
        path.write_bytes(contents)
    with pytest.raises(ConfigError) as error:
        load_models(path, explicit=True)
    assert str(error.value) == expected.format(path=path)
