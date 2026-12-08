import tomllib
from pathlib import Path

from revit_harness import embed


def test_embedding_exports():
    """Mutation: omit list_views from the public host API."""
    expected = {
        "Service", "Approvals", "Harness", "Ports", "TurnOptions", "RevitPort", "ModelPort", "CallLog",
        "ModelTarget", "LLMSettings", "LLMError", "ApiError", "DesignerAnswers", "CallStats", "stream_completion",
        "completions_url", "has_credential", "clean_surrogates", "APIS", "MAX_TOKENS_PARAMS", "REASONING_EFFORTS",
        "RESPONSES_API", "list_views", "view_id_supported",
    }
    assert set(embed.__all__) == expected and all(getattr(embed, name) is not None for name in expected)


def test_anyio_is_a_core_dependency():
    project = Path(__file__).resolve().parents[1] / "pyproject.toml"
    deps = tomllib.loads(project.read_text("utf-8"))["project"]["dependencies"]
    assert any(dep.split(">=")[0] == "anyio" for dep in deps)
