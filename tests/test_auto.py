import pytest

from revit_harness import auto


@pytest.mark.parametrize("name,value", [("AUTO_RUN_MAX_STEPS", "21")])
def test_invalid_auto_settings(local, name, value):
    with pytest.raises(auto.ConfigError, match=name):
        auto.Policy.from_env({name: value}, store=local.store)
