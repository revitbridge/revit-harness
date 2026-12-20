import pytest
import yaml

from revit_harness.config_file import ConfigError
from revit_harness.models import load_models, parse_models, resolve, resolve_entry


MIXED = """\
models:
  main:  { base_url: https://main.example/v1, model: main-model, api_key_env: W5A_FAKE_MAIN_KEY }
  small: { base_url: https://small.example/v1/, model: small-model, api_key_env: W5A_FAKE_SMALL_KEY,
           max_tokens: 512, temperature: 0 }
roles:
  planner: main
"""


def write_models(tmp_path, text: str, name: str = "models.yml"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


SECRET = "test-made-up-0123456789abcdefghijklmnopqrstuvwxyz"


REFUSED = [
    ("models:\n  main: {base_url: https://a.example/v1, model: m, api_key_env: K}\nroles: {analyst: main}\n",
     "roles.planner: missing"),
    (f"models:\n  main: {{base_url: https://a.example/v1, model: m, api_key_env: K, api_key: {SECRET}}}\n"
     "roles: {planner: main}\n", "models.main.api_key: not allowed - keys never go in this file"),
    ("models:\n  main: {base_url: http://a.example/v1, model: m, api_key_env: K}\nroles: {planner: main}\n",
     "models.main.base_url: must be https://"),
    ("models:\n  main: {base_url: https://a.example/v1, model: m, api_key_env: K, max_tokens: true}\n"
     "roles: {planner: main}\n", "models.main.max_tokens: must be a whole number"),
    ("models:\n  main: {base_url: https://a.example/v1, model: m, api_key_env: K, temperature: 3}\n"
     "roles: {planner: main}\n", "models.main.temperature: must be a number from 0 to 2"),
    ("models:\n  main: just-text\nroles: {planner: main}\n", "models.main: must be a mapping"),
    (f"models:\n  {SECRET}: {{base_url: https://a.example/v1, model: m, api_key_env: K}}\n"
     f"roles: {{planner: {SECRET}}}\n", "models: the name of entry 1 must be 1-32 letters"),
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


ENTRY = "models:\n  main: {base_url: https://a.example/v1, model: m, api_key_env: K}\nroles: {planner: main}\n"


def test_http_to_another_host_only_with_llm_allow_http(tmp_path):
    url = "http://models.lan:8080/v1"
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


def test_resolve_inherits_and_reads_each_key_on_every_call(tmp_path, monkeypatch):
    config = load_models(write_models(tmp_path, MIXED))
    monkeypatch.setenv("W5A_FAKE_MAIN_KEY", "test-planner-key")
    monkeypatch.setenv("W5A_FAKE_SMALL_KEY", "test-small-key")
    planner = resolve("planner", config)
    assert planner.api_key == "test-planner-key"
    assert resolve_entry("small", config).options == {"max_tokens": 512, "temperature": 0.0}
    monkeypatch.setenv("W5A_FAKE_SMALL_KEY", "test-rotated-key")
    assert resolve_entry("small", config).api_key == "test-rotated-key"
    monkeypatch.delenv("W5A_FAKE_SMALL_KEY")
    assert resolve_entry("small", config).api_key == ""
    assert resolve_entry("absent", config) is None
