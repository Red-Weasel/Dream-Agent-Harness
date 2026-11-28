"""DREAM-592: a provider's "larger than the model's context" refusal is compacted and sent again, once.

Dream's own estimate can let a request through that the provider then refuses (context_length_exceeded,
context_window_exceeded, as an HTTP 400 or as an error inside the stream). The turn used to end there although
the conversation could be compacted. Now, when nothing of a reply was received, the existing admission gate
compacts the conversation and the request goes again -- once per refused request, and only when the
conversation really got smaller. Everything else is reported exactly as before. No model, no network.
"""

from __future__ import annotations

import copy
import json

import pytest

from test_backend_resilience import _backend, _Ctx, _multi_call_round, _Resp, _sse, _text_round, _tool

_OVERFLOW = {"error": {"message": "This model's maximum context length is 8192 tokens.",
                       "type": "invalid_request_error", "code": "context_length_exceeded"}}
_IN_STREAM = [_sse(_OVERFLOW), "data: [DONE]"]


class _Client:
    """Each step is a dict (an HTTP 400 with that body) or a list of SSE lines; the last step repeats. The size
    of each request is taken as it is sent: compaction rewrites the conversation's messages in place."""

    def __init__(self, script):
        self.script, self.sizes = list(script), []

    def stream(self, method, url, **request):
        step = self.script[min(len(self.sizes), len(self.script) - 1)]
        self.sizes.append(len(json.dumps(request["json"]["messages"])))
        if isinstance(step, dict):
            return _Ctx(resp=_Resp([], status=400, body=json.dumps(step).encode()))
        return _Ctx(resp=_Resp(step))


def _long(backend, pairs=20, chars=2000):
    """A history Dream's own estimate admits (about 20k tokens against the 32k it assumes)."""
    for i in range(pairs):
        backend.messages.append({"role": "user", "content": f"question {i} " + "q" * chars})
        backend.messages.append({"role": "assistant", "content": f"answer {i} " + "a" * chars})
    return backend


async def _ask(backend, script):
    backend._client = _Client(script)
    return [event async for event in backend.ask("and now?")]


def _said_resend(events) -> int:
    return sum(e.kind == "system" and "larger than the model's context" in e.data for e in events)


@pytest.mark.parametrize("refusal", [_OVERFLOW, _IN_STREAM], ids=["http_400", "in_stream"])
@pytest.mark.parametrize("code", ["context_length_exceeded", "context_window_exceeded"])
async def test_an_overflow_refusal_is_compacted_and_sent_again(refusal, code):
    refusal = json.loads(json.dumps(refusal).replace("context_length_exceeded", code))
    b = _long(_backend())
    events = await _ask(b, [refusal, _text_round("fits now")])
    assert not [e for e in events if e.kind == "error"]
    assert events[-1].data["subtype"] == "success"
    assert next(e.data for e in events if e.kind == "assistant_done") == "fits now"
    sizes = b._client.sizes
    assert len(sizes) == 2 and sizes[1] < sizes[0] / 2          # really smaller, by the usual compaction step
    assert _said_resend(events) == 1
    assert b.messages[-2]["content"].startswith("and now?") and b.messages[-1]["role"] == "assistant"


@pytest.mark.parametrize("refusal,subtype", [(_OVERFLOW, "request_failed"), (_IN_STREAM, "context_overflow")],
                         ids=["http_400", "in_stream"])
async def test_a_second_refusal_of_the_same_request_is_reported_and_not_sent_a_third_time(refusal, subtype):
    b = _long(_backend())
    events = await _ask(b, [refusal])
    assert len(b._client.sizes) == 2                             # the request and its one resend, no more
    assert len([e for e in events if e.kind == "error"]) == 1
    assert events[-1].data["is_error"] and events[-1].data["subtype"] == subtype
    assert _said_resend(events) == 1


async def test_a_later_request_of_the_turn_may_be_compacted_once_too():
    async def read(args):
        return {"content": [{"type": "text", "text": "r" * 30000}]}

    b = _long(_backend([_tool("read_file", read)]))
    events = await _ask(b, [_OVERFLOW, _multi_call_round(1), _OVERFLOW, _text_round("done")])
    assert events[-1].data["subtype"] == "success" and not [e for e in events if e.kind == "error"]
    sizes = b._client.sizes
    assert len(sizes) == 4 and sizes[1] < sizes[0] and sizes[3] < sizes[2]
    assert _said_resend(events) == 2


async def test_nothing_is_resent_once_any_of_the_reply_was_shown():
    b = _long(_backend())
    before = copy.deepcopy(b.messages)
    partial = [_sse({"choices": [{"delta": {"content": "half an ans"}}]}), *_IN_STREAM]
    events = await _ask(b, [partial, _text_round("would duplicate")])
    assert [e.data for e in events if e.kind == "text_delta"] == ["half an ans"]
    assert len(b._client.sizes) == 1 and events[-1].data["subtype"] == "context_overflow"
    assert b.messages[:len(before)] == before and not _said_resend(events)       # and nothing was compacted


async def test_nothing_is_resent_once_a_tool_call_of_the_reply_arrived():
    ran = []

    async def write(args):
        ran.append(args)
        return {"content": [{"type": "text", "text": "written"}]}

    b = _long(_backend([_tool("write_file", write)]))
    call = _sse({"choices": [{"delta": {"tool_calls": [
        {"index": 0, "id": "c0", "function": {"name": "write_file", "arguments": "{}"}}]}}]})
    events = await _ask(b, [[call, *_IN_STREAM], _text_round("would duplicate")])
    assert len(b._client.sizes) == 1 and events[-1].data["is_error"]
    assert not ran and not _said_resend(events)


async def test_a_conversation_that_cannot_get_smaller_is_reported_as_before():
    b = _backend()                                               # only the system prompt and this request
    events = await _ask(b, [_OVERFLOW, _text_round("never reached")])
    assert len(b._client.sizes) == 1
    errors = [e.data for e in events if e.kind == "error"]
    assert len(errors) == 1 and "400" in errors[0] and "maximum context length" in errors[0]
    assert events[-1].data["subtype"] == "request_failed" and not _said_resend(events)
    assert [m["role"] for m in b.messages] == ["system", "user"]


async def test_a_handoff_conversation_is_not_compacted():
    b = _long(_backend())
    b._context_overflow = "handoff"                              # a Handoff never compacts (DREAM-176)
    before = copy.deepcopy(b.messages)
    events = await _ask(b, [_OVERFLOW, _text_round("never reached")])
    assert len(b._client.sizes) == 1 and events[-1].data["is_error"]
    assert b.messages[:len(before)] == before and not _said_resend(events)


@pytest.mark.parametrize("error", [
    {"error": {"message": "bad tool schema", "type": "invalid_request_error", "code": "invalid_request_error"}},
    {"error": {"message": "context deadline exceeded", "type": "server_error", "code": "context_canceled"}},
    {"error": {"message": "Dream's own gate", "code": "context_overflow"}},
])
async def test_another_refusal_compacts_nothing(error):
    b = _long(_backend())
    before = copy.deepcopy(b.messages)
    events = await _ask(b, [error, _text_round("never reached")])
    assert len(b._client.sizes) == 1 and events[-1].data["is_error"]
    assert b.messages[:len(before)] == before and not _said_resend(events)


async def test_no_resend_when_the_request_limit_leaves_none_to_send():
    b = _long(_backend())
    b._http_request_limit, b._http_requests_started = 1, 0
    before = copy.deepcopy(b.messages)
    events = await _ask(b, [_OVERFLOW, _text_round("never reached")])
    assert len(b._client.sizes) == 1 and events[-1].data["is_error"]
    assert b.messages[:len(before)] == before and not _said_resend(events)
