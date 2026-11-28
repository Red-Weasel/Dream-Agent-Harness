"""DREAM-696: a Codex conversation was refused as "no longer fits" for good. Its turns carry the provider's own
replay data (encrypted reasoning, megabytes of it), which the fit check counted as prompt text."""
import pytest

from dream.core.context_budget import ContextOverflow, account, admit, estimate


def turn(n, blob):
    call = {"id": f"call_{n}", "type": "function", "function": {"name": "run_bash", "arguments": "{}"}}
    return [{"role": "assistant", "content": "", "tool_calls": [call],
             "_provider": {"openai-codex-responses": {"model": "gpt-6.2-sol", "response_id": f"resp_{n}", "digest": "d" * 64,
                                                      "items": [{"type": "reasoning", "id": f"rs_{n}",
                                                                 "encrypted_content": blob}]}}},
            {"role": "tool", "tool_call_id": f"call_{n}", "content": "[elided]"}]


def conversation(turns, blob):
    messages = [{"role": "system", "content": "You are Dream."}, {"role": "user", "content": "go on"}]
    for n in range(turns):
        messages += turn(n, blob)
    return messages


def without_provider(messages):
    return [{k: v for k, v in message.items() if k != "_provider"} for message in messages]


def test_the_providers_replay_data_is_not_counted_as_prompt_text():
    heavy = conversation(40, "A" * 200_000)                          # 8 MB of encrypted reasoning
    assert estimate(heavy) == estimate(without_provider(heavy))
    assert estimate(heavy) < 5_000                                    # it was about 2,300,000
    assert estimate(heavy[2]) == estimate(without_provider(heavy[2:3])[0])


def test_a_conversation_that_fits_is_admitted_whatever_its_turns_carry():
    heavy = conversation(40, "A" * 200_000)
    report = admit(heavy, [], 500_000, 8_192)                        # the owner's window; this was a ContextOverflow
    assert report.remaining > 480_000
    assert account(heavy, [], 500_000, 8_192).history == account(without_provider(heavy), [], 500_000, 8_192).history


def test_real_text_still_counts_and_still_overflows():
    wordy = [{"role": "system", "content": "You are Dream."}, {"role": "user", "content": "x" * 4_000_000}]
    with pytest.raises(ContextOverflow):
        admit(wordy, [], 500_000, 8_192)
    named = {"role": "tool", "content": '{"_provider": "this is ordinary text in a result"}'}
    assert estimate(named) > 10                                       # the words, inside text, are counted as ever
