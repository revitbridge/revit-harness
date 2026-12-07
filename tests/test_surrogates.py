import json


from revit_harness.llm import MEMORY_VALUE_MAX, ProviderMemory, ToolCall, clean_surrogates


BAD = "Level \ud800"




def test_clean_surrogates_preserves_unicode_and_identity():
    for text in ["", "A literal \\ud800", "A plan \U0001f4d0", json.loads(r'"\ud83d\udcd0"')]:
        assert clean_surrogates(text) is text
    assert clean_surrogates("\ud800x\udfff\U00010000") == "\ufffdx\ufffd\U00010000"


def test_unencodable_memory_is_unusable_even_with_a_larger_size_limit():
    memory = ProviderMemory(value_max=MEMORY_VALUE_MAX * 2)
    call = ToolCall("id", "query", "{}")
    memory.remember("provider", call, [{"nested": {BAD: "value"}}])
    assert memory.recall("provider", call.as_message_part()) is None
    memory.remember("provider", call, {"signature": "later"})
    assert memory.recall("provider", call.as_message_part()) is None
