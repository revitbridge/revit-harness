from pathlib import Path

import pytest
import yaml

from revit_harness import models
from revit_harness.config_file import ConfigError
from revit_harness.models import load_models, parse_models, resolve, resolve_entry
from revit_harness.names import ALL_ROLES


MIXED = """\
models:
  main:  { base_url: https://main.example/v1, model: main-model, api_key_env: W5A_FAKE_MAIN_KEY }
  small: { base_url: https://small.example/v1/, model: small-model, api_key_env: W5A_FAKE_SMALL_KEY,
           max_tokens: 512, temperature: 0 }
roles:
  analyst: small
  planner: main
  supervisor: small
"""


def write_models(tmp_path, text: str, name: str = "models.yml"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_a_missing_role_uses_the_planners_entry_and_an_entry_may_be_unused(tmp_path):
    text = """\
models:
  main: {base_url: "https://main.example/v1", model: main-model, api_key_env: MAIN_KEY}
  spare: {base_url: "http://127.0.0.1:11434/v1", model: local-model, api_key_env: SPARE_KEY}
  dev: {base_url: "http://localhost:8000/v1", model: dev-model, api_key_env: _DEV2}
roles:
  planner: main
"""
    models = parse_models(yaml.safe_load(text), tmp_path / "models.yml")
    assert models.roles == {"analyst": "main", "planner": "main", "supervisor": "main"}
    assert models.model_names() == {"analyst": "main-model", "planner": "main-model", "supervisor": "main-model"}
    assert set(models.entries) == {"main", "spare", "dev"}


SECRET = "test-made-up-0123456789abcdefghijklmnopqrstuvwxyz"


REFUSED = [
    # (file text, what the message names)
    ("models: [\n  - 1\nroles: {", "not valid YAML (line"),
    (f"models:\n  main: {{base_url: https://a.example/v1, model: m, api_key_env: K}}\n  "
     f"bad: {{base_url: {SECRET}: x}}\nroles: {{planner: main}}\n", "not valid YAML (line 3"),
    ("models:\n  main: &m {base_url: https://a.example/v1, model: m, api_key_env: K}\n  copy: *m\n"
     "roles: {planner: main}\n", "aliases (*name) are not allowed"),
    ("models:\n  main: {base_url: https://a.example/v1, model: m, api_key_env: K}\n"
     "  main: {base_url: https://b.example/v1, model: m, api_key_env: K}\nroles: {planner: main}\n",
     "a key is given twice"),
    ("", "the file must be a mapping with models and roles"),
    ("- models\n", "the top level must be a mapping"),
    ("roles: {planner: main}\n", "models: missing"),
    ("models: {}\nroles: {planner: main}\n", "models: must be a mapping of entry names"),
    ("models:\n  main: {base_url: https://a.example/v1, model: m, api_key_env: K}\n", "roles: missing"),
    ("models:\n  main: {base_url: https://a.example/v1, model: m, api_key_env: K}\nroles: {analyst: main}\n",
     "roles.planner: missing"),
    ("models:\n  main: {base_url: https://a.example/v1, model: m, api_key_env: K}\n"
     "roles: {planner: main, painter: main}\n", "roles: 'painter' is not a role"),
    ("models:\n  main: {base_url: https://a.example/v1, model: m, api_key_env: K}\n"
     "roles: {planner: main, analyst: nowhere}\n", "roles.analyst: must name an entry under models"),
    ("models:\n  main: {base_url: https://a.example/v1, model: m, api_key_env: K}\nroles: {planner: main}\n"
     "extra: 1\n", "'extra': not a field of the file"),
    (f"models:\n  main: {{base_url: https://a.example/v1, model: m, api_key_env: K, api_key: {SECRET}}}\n"
     "roles: {planner: main}\n", "models.main.api_key: not allowed - keys never go in this file"),
    (f"models:\n  main: {{base_url: https://a.example/v1, model: m, api_key_env: K, key: {SECRET}}}\n"
     "roles: {planner: main}\n", "models.main.key: not allowed"),
    (f"models:\n  main: {{base_url: https://a.example/v1, model: m, api_key_env: K, token: {SECRET}}}\n"
     "roles: {planner: main}\n", "models.main.token: not allowed"),
    (f"models:\n  main: {{base_url: https://a.example/v1, model: m, api_key_env: K, "
     f"extra_headers: {{Authorization: Bearer {SECRET}}}}}\nroles: {{planner: main}}\n",
     "models.main.extra_headers: not allowed"),
    ("models:\n  main: {base_url: https://a.example/v1, model: m, api_key_env: K, region: eu}\n"
     "roles: {planner: main}\n", "models.main: 'region' is not a field of an entry"),
    (f"models:\n  main: {{base_url: https://a.example/v1, model: m, api_key_env: K, {SECRET}: 1}}\n"
     "roles: {planner: main}\n", "models.main: a field (name not shown)"),
    ("models:\n  main: {model: m, api_key_env: K}\nroles: {planner: main}\n", "models.main.base_url: missing"),
    ("models:\n  main: {base_url: https://a.example/v1, api_key_env: K}\nroles: {planner: main}\n",
     "models.main.model: missing"),
    ("models:\n  main: {base_url: https://a.example/v1, model: m}\nroles: {planner: main}\n",
     "models.main.api_key_env: missing"),
    (f"models:\n  main: {{base_url: https://a.example/v1, model: m, api_key_env: {SECRET}}}\n"
     "roles: {planner: main}\n", "models.main.api_key_env: must be the NAME of an environment variable"),
    ("models:\n  main: {base_url: https://a.example/v1, model: m, api_key_env: lower_case}\n"
     "roles: {planner: main}\n", "models.main.api_key_env: must be the NAME"),
    ("models:\n  main: {base_url: http://a.example/v1, model: m, api_key_env: K}\nroles: {planner: main}\n",
     "models.main.base_url: must be https://"),
    ("models:\n  main: {base_url: http://192.168.1.20:11434/v1, model: m, api_key_env: K}\n"
     "roles: {planner: main}\n", "models.main.base_url: must be https://"),
    ("models:\n  main: {base_url: ftp://a.example/v1, model: m, api_key_env: K}\nroles: {planner: main}\n",
     "models.main.base_url: must be https://"),
    (f"models:\n  main: {{base_url: 'https://user:{SECRET}@a.example/v1', model: m, api_key_env: K}}\n"
     "roles: {planner: main}\n", "models.main.base_url: must not carry a user name or password"),
    (f"models:\n  main: {{base_url: 'https://a.example/v1?key={SECRET}', model: m, api_key_env: K}}\n"
     "roles: {planner: main}\n", "models.main.base_url: must not have a query"),
    ("models:\n  main: {base_url: 'https://a b/v1', model: m, api_key_env: K}\nroles: {planner: main}\n",
     "models.main.base_url: not a valid URL"),
    ("models:\n  main: {base_url: 42, model: m, api_key_env: K}\nroles: {planner: main}\n",
     "models.main.base_url: must be a URL"),
    ("models:\n  main: {base_url: https://a.example/v1, model: 7, api_key_env: K}\nroles: {planner: main}\n",
     "models.main.model: must be the model's name"),
    ("models:\n  main: {base_url: https://a.example/v1, model: m, api_key_env: K, max_tokens: 0}\n"
     "roles: {planner: main}\n", "models.main.max_tokens: must be a whole number"),
    ("models:\n  main: {base_url: https://a.example/v1, model: m, api_key_env: K, max_tokens: true}\n"
     "roles: {planner: main}\n", "models.main.max_tokens: must be a whole number"),
    ("models:\n  main: {base_url: https://a.example/v1, model: m, api_key_env: K, temperature: 3}\n"
     "roles: {planner: main}\n", "models.main.temperature: must be a number from 0 to 2"),
    ("models:\n  main: {base_url: https://a.example/v1, model: m, api_key_env: K, temperature: .nan}\n"
     "roles: {planner: main}\n", "models.main.temperature: must be a number"),
    ("models:\n  main: just-text\nroles: {planner: main}\n", "models.main: must be a mapping"),
    (f"models:\n  {SECRET}: {{base_url: https://a.example/v1, model: m, api_key_env: K}}\n"
     f"roles: {{planner: {SECRET}}}\n", "models: the name of entry 1 must be 1-32 letters"),
    ("models:\n  main: {base_url: https://a.example/v1, model: m, api_key_env: K}\nroles: {planner: main}\n"
     "!!python/object:os.system {}: 1\n", "not valid YAML"),
]


@pytest.mark.parametrize("text, needle", REFUSED)
def test_an_invalid_file_refuses_to_start_naming_file_field_and_problem(tmp_path, text, needle):
    path = write_models(tmp_path, text)
    with pytest.raises(ConfigError) as exc:
        load_models(path, explicit=True)
    message = str(exc.value)
    assert message.startswith(f"models file {path}: "), message
    assert needle in message, message
    assert SECRET not in message and "made-up" not in message


def test_every_problem_is_listed(tmp_path):
    with pytest.raises(ConfigError) as exc:
        parse_models({"models": {"a": {"base_url": "http://x.example", "model": "", "api_key_env": "k"}},
                      "roles": {"planner": "b", "boss": "a"}}, tmp_path / "models.yml")
    message = str(exc.value)
    for needle in ("models.a.base_url: must be https://", "models.a.model: must be", "models.a.api_key_env: must be",
                   "roles.planner: must name an entry", "roles: 'boss' is not a role"):
        assert needle in message


def test_the_example_file_is_valid_and_holds_no_key():
    path = Path(__file__).resolve().parent.parent / "models.example.yml"
    models = load_models(path, explicit=True)
    assert models.model_names() == {"analyst": "some-small-model", "planner": "some-model",
                                    "supervisor": "some-small-model"}
    assert {e.api_key_env for e in models.entries.values()} == {"LLM_API_KEY"}
    text = path.read_text(encoding="utf-8")
    # Key prefixes, spelled in pieces so the repository's own key scan finds nothing here.
    prefixes = ["sk" + "-", "AI" + "za", "gh" + "p_", "Bearer"]
    assert text.isascii() and not any(prefix in text for prefix in prefixes)


ENTRY = "models:\n  main: {base_url: https://a.example/v1, model: m, api_key_env: K}\nroles: {planner: main}\n"


@pytest.mark.parametrize("url", ["http://192.168.1.20:11434/v1", "http://models.lan:8080/v1", "http://a.example/v1"])
def test_http_to_another_host_only_with_llm_allow_http(tmp_path, url):
    path = tmp_path / "models.yml"
    data = yaml.safe_load(ENTRY)
    data["models"]["main"]["base_url"] = url
    with pytest.raises(ConfigError) as exc:
        parse_models(data, path)
    assert str(exc.value) == (f"models file {path}: models.main.base_url: must be https:// (http:// only to a "
                              f"loopback address such as 127.0.0.1 or localhost, or to any host with "
                              f"LLM_ALLOW_HTTP=1)")
    assert parse_models(data, path, allow_http=True).entries["main"].base_url == url
    for bad in (url.replace("http://", "ftp://"), url.replace("http://", "http://u:p@"), url + "?k=v"):
        data["models"]["main"]["base_url"] = bad
        with pytest.raises(ConfigError):
            parse_models(data, path, allow_http=True)


def test_http_to_loopback_needs_no_switch(tmp_path):
    data = yaml.safe_load(ENTRY)
    for url in ("http://127.0.0.1:11434/v1", "http://localhost:8000/v1", "http://[::1]:9000/v1", "http://127.1/v1"):
        data["models"]["main"]["base_url"] = url
        assert parse_models(data, tmp_path / "models.yml").entries["main"].base_url == url


LONG_DIGITS = "7" * 5000


UNREADABLE = [
    # (file text, a made-up value that must not appear anywhere)
    ("models:\n  main: {base_url: https://a.example/v1, model: m, api_key_env: !!int test-made-up-123}\n"
     "roles: {planner: main}\n", "test-made-up-123"),
    ("models:\n  main: {base_url: https://a.example/v1, model: !!bool madeupboolvalue, api_key_env: K}\n"
     "roles: {planner: main}\n", "madeupboolvalue"),
    ("models:\n  main: {base_url: https://a.example/v1, model: !!float madeupfloatvalue, api_key_env: K}\n"
     "roles: {planner: main}\n", "madeupfloatvalue"),
    ("models:\n  main: {base_url: https://a.example/v1, model: 2024-02-30, api_key_env: K}\n"
     "roles: {planner: main}\n", "2024-02-30"),
    ("models:\n  main: {base_url: https://a.example/v1, model: !!timestamp madeuptimevalue, api_key_env: K}\n"
     "roles: {planner: main}\n", "madeuptimevalue"),
    (f"models:\n  main: {{base_url: https://a.example/v1, model: m, api_key_env: K, max_tokens: {LONG_DIGITS}}}\n"
     "roles: {planner: main}\n", "7777777777"),
]


@pytest.mark.parametrize("text, value", UNREADABLE)
def test_a_value_yaml_cannot_read_refuses_the_start_by_its_type_only(tmp_path, text, value):
    path = write_models(tmp_path, text)
    with pytest.raises(ConfigError) as exc:
        load_models(path, explicit=True)
    message = str(exc.value)
    assert message.startswith(f"models file {path}: not valid YAML (a value YAML cannot read: "), message
    assert value not in message and exc.value.__cause__ is None and exc.value.__suppress_context__


def test_a_huge_temperature_is_a_plain_problem(tmp_path):
    huge = "9" * 400                                         # past what a float holds
    path = write_models(tmp_path, ENTRY.replace("api_key_env: K}", f"api_key_env: K, temperature: {huge}}}"))
    with pytest.raises(ConfigError) as exc:
        load_models(path, explicit=True)
    assert str(exc.value) == f"models file {path}: models.main.temperature: must be a number from 0 to 2"
    for value in (f"-{huge}", "1e400", "-.inf", ".inf"):
        write_models(tmp_path, ENTRY.replace("api_key_env: K}", f"api_key_env: K, temperature: {value}}}"))
        with pytest.raises(ConfigError) as exc:
            load_models(path, explicit=True)
        assert "models.main.temperature: must be a number from 0 to 2" in str(exc.value)


def test_anything_the_check_trips_over_is_reported_by_type(monkeypatch, tmp_path):
    def broken(data, path, **options):
        raise OverflowError("made-up-text-of-the-exception")
    monkeypatch.setattr(models, "parse_models", broken)
    path = write_models(tmp_path, ENTRY)
    with pytest.raises(ConfigError) as exc:
        load_models(path)
    assert str(exc.value) == f"models file {path}: cannot be checked (OverflowError)"


def test_a_long_entry_name_is_shown_by_position(tmp_path):
    long_name = "a-name-of-17-char"                          # 17 characters: not shown
    short_name = "sixteen-chars-ok"                          # 16: shown
    assert len(long_name) == 17 and len(short_name) == 16
    path = write_models(tmp_path, (
        f"models:\n  {short_name}: {{base_url: http://a.example/v1, model: m, api_key_env: K}}\n"
        f"  {long_name}: {{base_url: http://a.example/v1, model: m, api_key_env: K}}\n"
        f"roles: {{planner: {short_name}}}\n"))
    with pytest.raises(ConfigError) as exc:
        load_models(path, explicit=True)
    message = str(exc.value)
    assert f"models.{short_name}.base_url: must be https://" in message
    assert "models.<entry #2>.base_url: must be https://" in message
    assert long_name not in message and str(path) in message


def test_resolve_inherits_and_reads_each_key_on_every_call(tmp_path, monkeypatch):
    config = load_models(write_models(tmp_path, MIXED))
    monkeypatch.setenv("W5A_FAKE_MAIN_KEY", "test-planner-key")
    monkeypatch.setenv("W5A_FAKE_SMALL_KEY", "test-analyst-key")
    planner = resolve("planner", config)
    for role in ("reviewer", "looker", "optimizer"):
        assert resolve(role, config) == planner
    scout = resolve("scout", config)
    assert scout == resolve("analyst", config) == resolve_entry("small", config)
    assert scout.api_key == "test-analyst-key"
    assert scout.options == {"max_tokens": 512, "temperature": 0.0}
    monkeypatch.setenv("W5A_FAKE_SMALL_KEY", "test-rotated-key")
    assert resolve("scout", config).api_key == resolve_entry("small", config).api_key == "test-rotated-key"
    monkeypatch.delenv("W5A_FAKE_SMALL_KEY")
    assert resolve_entry("small", config).api_key == ""
    assert resolve_entry("absent", config) is None


def test_explicit_extra_role_and_unused_escalation_entry(tmp_path):
    data = yaml.safe_load(MIXED)
    data["models"]["strong"] = dict(data["models"]["main"], api="responses", timeout_s=400, vision=True)
    data["roles"].update(scout="main", reviewer="small")
    config = parse_models(data, tmp_path / "models.yml")
    assert resolve("scout", config).entry == "main"
    assert resolve("reviewer", config).entry == "small"
    strong = resolve_entry("strong", config)
    assert strong.vision and strong.options == {"api": "responses", "timeout": 400.0}


def test_environment_entry_for_every_role(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://inference.internal:9000/v1/")
    monkeypatch.setenv("LLM_MODEL", "some-model")
    monkeypatch.setenv("LLM_API_KEY", "test-key-only")
    with pytest.raises(ConfigError, match="LLM_BASE_URL: must be https://"):
        resolve_entry("environment")
    target = resolve_entry("environment", allow_http=True)
    assert all(resolve(role, allow_http=True) == target for role in ALL_ROLES)
    assert target.base_url == "http://inference.internal:9000/v1"
    assert target.model == "some-model" and target.api_key == "test-key-only"
    monkeypatch.setenv("LLM_API_KEY", "test-key-changed")
    assert resolve_entry("environment", allow_http=True).api_key == "test-key-changed"
    assert resolve_entry("absent") is None


def test_a_large_or_undecodable_file_is_refused(tmp_path):
    path = write_models(tmp_path, ENTRY + "#" * (64 * 1024))
    with pytest.raises(ConfigError) as exc:
        load_models(path)
    assert "larger than 64 KB" in str(exc.value)
    path.write_bytes(b"models:\n  main: {model: \xff\xfe}\n")
    with pytest.raises(ConfigError) as exc:
        load_models(path)
    assert str(exc.value) == f"models file {path}: not UTF-8 text"
    path.write_bytes(b"\xef\xbb\xbf" + ENTRY.encode())      # Notepad's BOM is fine
    assert load_models(path) is not None
