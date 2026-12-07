import pytest

from revit_harness import auto


def test_exclusions_add_to_permanent_list(local):
    policy = auto.Policy.from_env({"AUTO_RUN_EXCLUDE": "copy_elements,Change_Type", "AUTO_RUN_MAX_STEPS": "3"},
                                  store=local.store)
    assert policy.max_steps == 3 and policy.excluded == {
        "copy_elements", "change_type", "delete_elements", "delete_selected", "delete_elements_by_category"}

@pytest.mark.parametrize("name,value", [("AUTO_RUN_EXCLUDE", "missing_tool"), ("AUTO_RUN_MAX_STEPS", "0"),
                                       ("AUTO_RUN_MAX_STEPS", "21"), ("AUTO_RUN_MAX_STEPS", "many")])
def test_invalid_auto_settings(local, name, value):
    with pytest.raises(auto.ConfigError, match=name):
        auto.Policy.from_env({name: value}, store=local.store)
