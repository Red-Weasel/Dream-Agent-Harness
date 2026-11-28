"""The context warning never changes a message the engine's cache already holds (DREAM-572, second Codex audit)."""
from dream.core.backends.openai_compat import _attach_note, _visual_message
from dream.core.backends.anthropic import _merged_usage

NOTE = "[Dream] the context is 70% full"


def _round():
    return [{"role": "system", "content": "S"}, {"role": "user", "content": "do it [id:m0001]"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function",
                                                               "function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "the file"}]


def test_the_warning_joins_the_current_steps_tool_result():
    messages = _round()
    _attach_note(messages, NOTE)
    assert messages[-1]["role"] == "tool" and messages[-1]["content"] == "the file\n\n" + NOTE


def test_a_round_that_ends_with_a_screenshot_still_gets_it_on_the_tool_result():
    messages = _round() + [_visual_message([{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}])]
    _attach_note(messages, NOTE)
    assert messages[-2]["content"].endswith(NOTE) and messages[-1]["name"] == "dream_visual_evidence"


def test_a_tool_result_sent_before_an_owner_message_is_left_alone():
    """The request after that result failed before any reply; the owner wrote again; the line was crossed."""
    messages = _round() + [{"role": "user", "content": "and also this [id:m0002]"}]
    _attach_note(messages, NOTE)
    assert messages[3]["content"] == "the file"                            # unchanged: it already went out
    assert messages[-1] == {"role": "user", "name": "dream_recovery_instruction", "content": NOTE}


def test_sdk_usage_of_a_follow_up_turn_is_added_to_the_first():
    first = {"input_tokens": 100_000, "output_tokens": 5_000, "cache_read_input_tokens": 90_000, "server_tool_use": {"a": 1}}
    second = {"input_tokens": 100_000, "output_tokens": 5_000, "cache_read_input_tokens": 95_000, "service_tier": "standard"}
    merged = _merged_usage(first, second)
    assert merged["input_tokens"] == 200_000 and merged["output_tokens"] == 10_000
    assert merged["cache_read_input_tokens"] == 185_000 and merged["service_tier"] == "standard"
    assert merged["server_tool_use"] == {"a": 1}
    assert _merged_usage(None, second) is second and _merged_usage(first, None) == first
