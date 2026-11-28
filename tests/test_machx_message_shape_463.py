"""DREAM-463: never send a strict local server (MachX) a message with null content.

Owner, 2026-11-15: [feedback] A tool-only reply set content=None; MachX rejects null content, and the bad message then broke every
later turn. The reply now uses "" and a wire guard coerces any stray None/role before the request goes out.
"""
from dream.core.backends.openai_compat import _StreamedReply, _wire_safe


def test_tool_only_reply_has_empty_string_content_not_none():
    reply = _StreamedReply()
    # A reply that is only a tool call, with no text.
    reply.tool_calls[0] = {"id": "call_1", "name": "run_bash", "args": "{}"}
    msg = reply.message()
    assert msg["content"] == "" and msg["content"] is not None
    assert msg["role"] == "assistant" and msg["tool_calls"][0]["id"] == "call_1"


def test_wire_safe_coerces_none_content_and_bad_role_but_leaves_valid_messages():
    valid = {"role": "user", "content": "hello"}
    msgs = [
        {"role": "assistant", "content": None, "tool_calls": [{"id": "1"}]},
        valid,
        {"role": None, "content": None},
        {"role": "assistant", "content": [{"type": "text", "text": "array ok"}]},
    ]
    out = _wire_safe(msgs)
    assert out[0]["content"] == "" and out[0]["tool_calls"][0]["id"] == "1"   # tool call preserved
    assert out[1] is valid                                                    # valid message untouched (same object)
    assert isinstance(out[2]["role"], str) and out[2]["content"] == ""
    assert out[3]["content"] == [{"type": "text", "text": "array ok"}]        # array content left as-is
    # No message leaves with a non-string role or null content.
    assert all(isinstance(m["role"], str) and m["content"] is not None for m in out)
