import pytest

from revit_harness import llm
from revit_harness.handoffs import FROM_HOST


@pytest.fixture(autouse=True)
def _fresh_usage_option_memory():
    """Which endpoints refused ``stream_options`` is process state: no test inherits it."""
    llm.reset_usage_option_memory()
    yield
    llm.reset_usage_option_memory()


@pytest.fixture(params=[" ", "\t", "\n", "\r", "\u00a0", "\u200b", "\u2060"],
                ids=["space", "tab", "lf", "cr", "nbsp", "zero-width-space", "word-joiner"])
def marked_host_text(request):
    return FROM_HOST.replace("; ", ";" + request.param)
