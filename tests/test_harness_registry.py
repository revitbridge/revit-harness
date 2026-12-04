from revit_harness import handoffs, models, names
from revit_harness.spec import REGISTRY


def test_registry_names_are_accepted_by_the_models_file(tmp_path):
    assert tuple(REGISTRY) == names.ALL_ROLES == models.ALL_ROLES == (
        "analyst", "planner", "supervisor", "optimizer", "reviewer", "scout", "looker")
    assert tuple(spec.name for spec in REGISTRY.values()) == tuple(REGISTRY)
    assert names.CHAT_ROLES == models.ROLES == ("analyst", "planner", "supervisor")
    assert tuple(spec.name for spec in REGISTRY.values()
                 if spec.package_role is not None and spec.name not in names.EXTRA_ROLES) == names.CHAT_ROLES
    for spec in REGISTRY.values():
        assert spec.inherits == names.INHERITS.get(spec.name)
    mapping = dict.fromkeys(REGISTRY, "main")
    entry = {"base_url": "https://example.org", "model": "test", "api_key_env": "MODEL_KEY"}
    parsed = models.parse_models({"models": {"main": entry}, "roles": mapping}, tmp_path / "models.yml")
    assert parsed.roles == mapping


def test_registry_tools_match_the_chat_routes():
    assert {name: spec.tools for name, spec in REGISTRY.items()} == {
        "analyst": (),
        "planner": handoffs.ROUTE_TOOLS,
        "supervisor": handoffs.SUPERVISOR_TOOLS,
        "optimizer": (),
        "reviewer": (),
        "scout": handoffs.SCOUT_TOOLS,
        "looker": (),
    }
