"""Dream does not throw away a provider's signed tool history by its own tidying (DREAM-568, second Codex audit).

Gemini 3 takes its tool calls back only with the signed items stored beside the reply, replayed while the reply is
unchanged. Dream stores a reply without its trailing whitespace, and compaction rewrote old tool-call messages:
either made the next request fail with "lost its thought signatures; start a new conversation".
"""
import json

import httpx
import pytest

from dream.core.backends.openai_compat import _compact_messages, _signature_bound
from dream.core.backends.transports.gemini import GeminiTransport
from dream.core.backends.transports.responses import reply_digest, stored_items

MODEL = "gemini-3.1-pro-preview"
API = GeminiTransport.api
CALLS = [{"id": "call_1", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "a.py"}'}}]
ITEMS = [{"text": "I will inspect it.\n", "thoughtSignature": "signed-text"},
         {"functionCall": {"name": "read_file", "args": {"path": "a.py"}}, "thoughtSignature": "signed-call"}]


def _reply(text, stored_text="I will inspect it.\n", arguments=None):
    """An assistant message as the backend stores it: `text` beside the items the provider sent for `stored_text`."""
    calls = json.loads(json.dumps(CALLS))
    if arguments is not None:
        calls[0]["function"]["arguments"] = arguments
    return {"role": "assistant", "content": text, "tool_calls": calls,
            "_provider": {API: {"model": MODEL, "digest": reply_digest(stored_text, CALLS), "items": ITEMS}}}


def test_a_reply_stored_without_its_trailing_newline_still_has_its_signed_items():
    assert stored_items(_reply("I will inspect it."), api=API, model=MODEL) == ITEMS
    assert stored_items(_reply("I will inspect it.\n"), api=API, model=MODEL) == ITEMS


def test_a_reply_whose_text_really_changed_does_not():
    assert stored_items(_reply("[elided: assistant message, 400 chars]"), api=API, model=MODEL) is None
    assert stored_items(_reply("I will inspect it.", arguments='{"path": "b.py"}'), api=API, model=MODEL) is None


def test_gemini_is_sent_its_signatures_for_a_reply_that_ended_in_a_newline():
    transport = GeminiTransport(api_key="test-only", base_url="https://provider.invalid/v1", timeout=httpx.Timeout(2))
    payload = {"model": MODEL, "messages": [
        {"role": "user", "content": "look at a.py"}, _reply("I will inspect it."),
        {"role": "tool", "tool_call_id": "call_1", "content": "print(1)"}]}
    wire = json.dumps(transport.build(payload))               # this raised "lost its thought signatures"
    assert "signed-call" in wire and "signed-text" in wire


def test_an_edited_signed_tool_reply_is_still_refused():
    transport = GeminiTransport(api_key="test-only", base_url="https://provider.invalid/v1", timeout=httpx.Timeout(2))
    payload = {"model": MODEL, "messages": [
        {"role": "user", "content": "look at a.py"}, _reply("edited"),
        {"role": "tool", "tool_call_id": "call_1", "content": "print(1)"}]}
    with pytest.raises(ValueError, match="thought signatures"):
        transport.build(payload)


def _history(signed):
    big = json.dumps({"path": "a.py", "content": "x = 1\n" * 4000})
    reply = _reply("Writing it.", stored_text="Writing it.", arguments=big)
    reply["_provider"][API]["digest"] = reply_digest("Writing it.", reply["tool_calls"])
    if not signed:
        reply["_provider"] = {"openai-responses": dict(reply["_provider"][API], model="gpt-6-astra")}
    messages = [{"role": "system", "content": "S"}]
    for turn in range(6):
        messages += [{"role": "user", "content": f"step {turn} [id:m{turn:04d}]"}, json.loads(json.dumps(reply)),
                     {"role": "tool", "tool_call_id": "call_1", "content": "wrote the file\n" + "ok " * 3000}]
    return messages, big


def test_compaction_leaves_a_signed_gemini_tool_call_whole_and_shortens_its_result():
    messages, big = _history(signed=True)
    assert _signature_bound(messages[2])
    assert _compact_messages(messages, 0) > 0
    transport = GeminiTransport(api_key="test-only", base_url="https://provider.invalid/v1", timeout=httpx.Timeout(2))
    old = messages[2]
    assert old["tool_calls"][0]["function"]["arguments"] == big and old["content"] == "Writing it."
    assert stored_items(old, api=API, model=MODEL) == ITEMS
    assert str(messages[3]["content"]).startswith("[elided")           # its result was the bulk, and went
    transport.build({"model": MODEL, "messages": messages})            # and the conversation can still be sent


def test_compaction_still_shortens_the_arguments_of_other_engines_calls():
    messages, big = _history(signed=False)
    assert not _signature_bound(messages[2])
    _compact_messages(messages, 0)
    assert messages[2]["tool_calls"][0]["function"]["arguments"] != big


def test_a_reply_saved_with_the_older_exact_digest_still_has_its_signed_items():
    """DREAM-582: replies saved before DREAM-568 carry a digest of their exact text, leading whitespace included."""
    from dream.core.backends.transports.responses import _exact_digest
    text = "  I will inspect it."                     # the backend keeps leading whitespace, so this is what is stored
    message = {"role": "assistant", "content": text, "tool_calls": json.loads(json.dumps(CALLS)),
               "_provider": {API: {"model": MODEL, "digest": _exact_digest(text, CALLS), "items": ITEMS}}}
    assert _exact_digest(text, CALLS) != reply_digest(text, CALLS)
    assert stored_items(message, api=API, model=MODEL) == ITEMS
    message["content"] = "something else"
    assert stored_items(message, api=API, model=MODEL) is None


def test_an_older_reply_stored_without_its_trailing_newline_gets_its_signed_items_back():
    """DREAM-585: the provider hashed "I will inspect it.\\n"; Dream stored "I will inspect it." Neither digest of
    the stored text matches, but the provider's own copy of the text does, and differs only by that newline."""
    from dream.core.backends.transports.responses import _exact_digest
    message = {"role": "assistant", "content": "I will inspect it.", "tool_calls": json.loads(json.dumps(CALLS)),
               "_provider": {API: {"model": MODEL, "digest": _exact_digest("I will inspect it.\n", CALLS), "items": ITEMS}}}
    assert stored_items(message, api=API, model=MODEL) == ITEMS
    transport = GeminiTransport(api_key="test-only", base_url="https://provider.invalid/v1", timeout=httpx.Timeout(2))
    wire = json.dumps(transport.build({"model": MODEL, "messages": [
        {"role": "user", "content": "look at a.py"}, message,
        {"role": "tool", "tool_call_id": "call_1", "content": "print(1)"}]}))
    assert "signed-call" in wire
    edited = dict(message, content="I will inspect it. And more.")           # a real change is still a change
    assert stored_items(edited, api=API, model=MODEL) is None
    changed_calls = dict(message, tool_calls=[dict(CALLS[0], function=dict(CALLS[0]["function"], arguments="{}"))])
    assert stored_items(changed_calls, api=API, model=MODEL) is None


def test_an_older_tool_reply_whose_text_was_only_whitespace_gets_its_signed_items_back():
    """DREAM-588: the backend stores such a reply with no text at all (None)."""
    from dream.core.backends.transports.responses import _exact_digest
    items = [{"text": "\n", "thoughtSignature": "signed-text"},
             {"functionCall": {"name": "read_file", "args": {"path": "a.py"}}, "thoughtSignature": "signed-call"}]
    message = {"role": "assistant", "content": None, "tool_calls": json.loads(json.dumps(CALLS)),
               "_provider": {API: {"model": MODEL, "digest": _exact_digest("\n", CALLS), "items": items}}}
    assert stored_items(message, api=API, model=MODEL) == items
    assert stored_items(dict(message, content="words that were never there"), api=API, model=MODEL) is None

