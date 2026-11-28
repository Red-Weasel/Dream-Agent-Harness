"""DeepSeek-V4 on MachX writes its tool calls as Claude-style XML in the message
body — MachX has no tool-call parser, so the structured `tool_calls` field is
never populated and the turn ended after the first call (openai_compat treats an
empty `tool_calls` as "the model is done talking").

Verified against the live server 2026-08-03: a /v1/chat/completions request with
a `tools` array came back finish_reason="stop" and content

    <tool_calls>
    <invoke name="list_dir">
    <parameter name="path" string="true">/tmp</parameter>
    </invoke>
    </tool_calls>

So the backend has to recover calls from the text when the server gives it none.
"""

from __future__ import annotations

import json

import pytest
from types import SimpleNamespace

from dream.core.backends.openai_compat import (
    OpenAICompatBackend,
    _parse_text_tool_calls,
    _open_call,
)


def _tool(name: str, fn) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        description=f"{name} tool",
        input_schema={"type": "object", "properties": {"path": {"type": "string"}}},
        handler=fn,
    )


def _backend(tools=()) -> OpenAICompatBackend:
    p = SimpleNamespace(
        key="machx", label="MachX", base_url="http://x/v1",
        multimodal=False, api_key=lambda: "n",
    )
    return OpenAICompatBackend(
        provider=p, model="m", system_prompt="s", tools=list(tools),
        permission_cb=None,
    )


class _FakeResponse:
    def __init__(self, lines):
        self.status_code = 200
        self._lines = lines

    async def aiter_lines(self):
        for ln in self._lines:
            yield ln

    async def aread(self):
        return b""


class _FakeStream:
    def __init__(self, lines):
        self._lines = lines

    async def __aenter__(self):
        return _FakeResponse(self._lines)

    async def __aexit__(self, *exc):
        return False


class _FakeClient:
    """Serves one scripted SSE stream per round, so a recovered tool call can be
    followed by a real answer."""

    def __init__(self, rounds):
        self._rounds = list(rounds)

    def stream(self, method, url, json=None):
        return _FakeStream(self._rounds.pop(0) if self._rounds else ["data: [DONE]"])


def _sse(obj) -> str:
    return "data: " + json.dumps(obj)


def _text_round(text: str) -> list[str]:
    return [
        _sse({"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]}),
        "data: [DONE]",
    ]


DEEPSEEK_BLOCK = (
    '<tool_calls>\n<invoke name="list_dir">\n'
    '<parameter name="path" string="true">/tmp</parameter>\n'
    "</invoke>\n</tool_calls>"
)


# --- the parser itself ------------------------------------------------------

def test_parses_a_deepseek_style_call_out_of_the_body():
    text, calls = _parse_text_tool_calls(DEEPSEEK_BLOCK)
    assert text == ""
    assert len(calls) == 1
    assert calls[0]["name"] == "list_dir"
    assert json.loads(calls[0]["args"]) == {"path": "/tmp"}


def test_keeps_the_prose_and_drops_only_the_call_block():
    body = f"Let me look at the workspace first.\n\n{DEEPSEEK_BLOCK}"
    text, calls = _parse_text_tool_calls(body)
    assert text == "Let me look at the workspace first."
    assert len(calls) == 1


def test_parses_several_invokes_in_one_block():
    body = (
        '<tool_calls>\n'
        '<invoke name="a"><parameter name="path">/x</parameter></invoke>\n'
        '<invoke name="b"><parameter name="path">/y</parameter></invoke>\n'
        "</tool_calls>"
    )
    _, calls = _parse_text_tool_calls(body)
    assert [c["name"] for c in calls] == ["a", "b"]
    assert json.loads(calls[1]["args"]) == {"path": "/y"}


def test_plain_prose_yields_no_calls():
    text, calls = _parse_text_tool_calls("No tools needed, the answer is 4.")
    assert calls == []
    assert text == "No tools needed, the answer is 4."


def test_a_lone_invoke_without_the_wrapper_still_parses():
    # Observed shape varies; the wrapper tag is not always emitted.
    _, calls = _parse_text_tool_calls(
        '<invoke name="list_dir"><parameter name="path">/tmp</parameter></invoke>'
    )
    assert len(calls) == 1
    assert calls[0]["name"] == "list_dir"


def test_a_truncated_block_is_left_as_prose():
    body = '<tool_calls>\n<invoke name="list_dir">\n<parameter name="path">/tm'
    text, calls = _parse_text_tool_calls(body)
    assert calls == []
    assert text == body


# --- the loop actually runs the recovered call ------------------------------

async def test_a_text_only_tool_call_still_runs_the_tool():
    seen: list[dict] = []

    async def handler(args):
        seen.append(args)
        return {"content": [{"type": "text", "text": "a.txt\nb.txt"}]}

    b = _backend([_tool("list_dir", handler)])
    b._client = _FakeClient([
        _text_round(f"Looking now.\n\n{DEEPSEEK_BLOCK}"),
        _text_round("There are two files."),
    ])

    kinds = []
    async for ev in b.ask("what's in /tmp?"):
        kinds.append((ev.kind, ev.data))

    assert seen == [{"path": "/tmp"}], "the tool must actually have run"
    tool_uses = [d for k, d in kinds if k == "tool_use"]
    assert len(tool_uses) == 1
    assert tool_uses[0]["name"] == "list_dir"
    # ...and the turn continued into a second round instead of stopping.
    assert any(k == "assistant_done" and d == "There are two files." for k, d in kinds)


async def test_an_unknown_recovered_tool_errors_instead_of_ending_the_turn():
    """An unregistered recovered tool returns an error and permits recovery."""
    async def handler(args):
        return {"content": [{"type": "text", "text": "ok"}]}

    b = _backend([_tool("list_dir", handler)])
    b._client = _FakeClient([
        _text_round('<invoke name="unregistered_fixture_tool">'
                    '<parameter name="path" string="true">/x.png</parameter></invoke>'),
        _text_round("That tool is unavailable; reporting the failure."),
    ])

    kinds = []
    async for ev in b.ask("look at it"):
        kinds.append((ev.kind, ev.data))

    results = [d for k, d in kinds if k == "tool_result"]
    assert len(results) == 1
    assert results[0]["is_error"] is True
    assert "unknown tool" in results[0]["content"]
    # ...and the model got a second round to react, rather than the turn ending.
    assert any(k == "assistant_done"
               and d == "That tool is unavailable; reporting the failure."
               for k, d in kinds)


class _FakePost:
    """Non-streaming responses for the subagent loop, one per round."""

    def __init__(self, rounds):
        self._rounds = list(rounds)

    async def __call__(self, payload):
        body = self._rounds.pop(0) if self._rounds else {
            "choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]
        }
        return SimpleNamespace(json=lambda: body)


def _msg(content, finish="stop") -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": content},
                         "finish_reason": finish}]}


async def test_a_subagent_recovers_a_text_tool_call_too():
    """The subagent loop is non-streaming and read `tool_calls` the same way, so
    a dispatched researcher on DeepSeek handed the lead its raw XML as if it were
    the answer."""
    seen = []

    async def handler(args):
        seen.append(args)
        return {"content": [{"type": "text", "text": "a.txt"}]}

    b = _backend([_tool("list_dir", handler)])
    b._subagents = {
        "explorer": SimpleNamespace(prompt="explore", tool_names=("list_dir",))
    }
    b._post_with_retry = _FakePost([
        _msg(DEEPSEEK_BLOCK),
        _msg("There is one file, a.txt."),
    ])

    text, is_error = await b._run_subagent("explorer", "what's in /tmp?")

    assert seen == [{"path": "/tmp"}], "the subagent's tool must actually have run"
    assert is_error is False
    assert text == "There is one file, a.txt."
    assert "<invoke" not in text, "raw XML must never come back as the answer"


async def test_a_call_cut_off_mid_write_says_so_instead_of_stopping_silently():
    """A big write_file can hit the token ceiling before `</invoke>` arrives. The
    parser is right to refuse a half-call — but the turn then ended with no
    explanation, which is indistinguishable from the original bug."""
    b = _backend([_tool("write_file", lambda a: None)])
    cut = ('<tool_calls>\n<invoke name="write_file">\n'
           '<parameter name="path" string="true">/tmp/site/index.html</parameter>\n'
           '<parameter name="content" string="true"><!DOCTYPE html><html><body>')
    cut_round = [_sse({"choices": [{"delta": {"content": cut}, "finish_reason": "length"}]}), "data: [DONE]"]
    b._client = _FakeClient([cut_round, cut_round, cut_round])   # both automatic continuations are cut off too

    kinds = []
    async for ev in b.ask("build the site"):
        kinds.append((ev.kind, ev.data))

    systems = [d for k, d in kinds if k == "system"]
    assert systems, "a truncated tool call must be reported, not swallowed"
    assert "truncat" in systems[0].lower() or "cut off" in systems[0].lower()
    assert sum("smaller pieces" in s for s in systems) == 2, "DREAM-117: two continuations in smaller pieces"
    result = [d for k, d in kinds if k == "result"][0]
    assert result["subtype"] == "length"


async def test_the_recovered_call_is_recorded_as_a_real_tool_call_pair():
    async def handler(args):
        return {"content": [{"type": "text", "text": "ok"}]}

    b = _backend([_tool("list_dir", handler)])
    b._client = _FakeClient([_text_round(DEEPSEEK_BLOCK), _text_round("done")])
    async for _ in b.ask("go"):
        pass

    assistant = [m for m in b.messages if m.get("role") == "assistant" and m.get("tool_calls")]
    assert len(assistant) == 1
    tc = assistant[0]["tool_calls"][0]
    assert tc["function"]["name"] == "list_dir"
    # The XML must not survive into history as content — it would teach the model
    # the format is fine and double-count the call.
    assert "<invoke" not in (assistant[0].get("content") or "")
    ids = {tc["id"]} & {m.get("tool_call_id") for m in b.messages if m.get("role") == "tool"}
    assert ids, "every recovered call needs its matching tool result"


# --- Qwen's own form ---------------------------------------------------------
# Qwen3.8 (Flash-Next, the 27B) writes <tool_call><function=NAME><parameter=K>V</parameter>. MachX parses that
# form only for a function the request's tools array lists, so a call to a tool Dream deferred came back as text
# and ended the turn (2026-10-12: all 5 of Flash-Next's "no answer" misses on the 50-task check). This is the
# reply from one of them, verbatim.
QWEN_BLOCK = (
    "<tool_call>\n<function=web_search>\n<parameter=query>\n"
    'creditcard.csv "StratifiedKFold" credit card fraud detection folds cross-validation n_splits\n'
    "</parameter>\n<parameter=limit>\n10\n</parameter>\n</function>\n</tool_call>"
)


def _search_schema() -> dict:
    return {"type": "function", "function": {"name": "web_search", "parameters": {
        "type": "object", "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}}}}}


def test_parses_a_qwen_style_call_typed_by_its_schema():
    text, calls = _parse_text_tool_calls(QWEN_BLOCK, [_search_schema()])
    assert text == ""
    assert [c["name"] for c in calls] == ["web_search"]
    assert json.loads(calls[0]["args"]) == {
        "query": 'creditcard.csv "StratifiedKFold" credit card fraud detection folds cross-validation n_splits',
        "limit": 10,
    }


def test_a_qwen_string_parameter_that_looks_like_a_number_stays_a_string():
    body = "<tool_call>\n<function=web_search>\n<parameter=query>\n2010\n</parameter>\n</function>\n</tool_call>"
    _, calls = _parse_text_tool_calls(body, [_search_schema()])
    assert json.loads(calls[0]["args"]) == {"query": "2010"}


def _read_schema(extra: dict | None = None) -> dict:
    return {"type": "function", "function": {"name": "read_file", "parameters": {
        "type": "object", "properties": {"path": {"type": "string"}, "offset": {"type": "integer"}, **(extra or {})},
        "required": ["path"]}}}


def test_a_qwen_call_nesting_its_fields_under_arguments_is_unwrapped():
    # DREAM-434 (2026-11-14): Flash-Next nested the fields in one `arguments` parameter; read_file refused
    # {"arguments": {...}} twice before the model retried.
    body = ("<tool_call>\n<function=read_file>\n<parameter=arguments>\n"
            '{"path": "/tmp/monitor/src/kern.rs", "offset": 0}\n</parameter>\n</function>\n</tool_call>')
    _, calls = _parse_text_tool_calls(body, [_read_schema()])
    assert json.loads(calls[0]["args"]) == {"path": "/tmp/monitor/src/kern.rs", "offset": 0}


def test_a_declared_arguments_field_or_a_plain_string_is_kept_as_written():
    body = "<tool_call>\n<function=read_file>\n<parameter=arguments>\n{\"path\": \"a\"}\n</parameter>\n</function>\n</tool_call>"
    _, calls = _parse_text_tool_calls(body, [_read_schema({"arguments": {"type": "object"}})])
    assert json.loads(calls[0]["args"]) == {"arguments": {"path": "a"}}
    text = "<tool_call>\n<function=read_file>\n<parameter=arguments>\nkern.rs\n</parameter>\n</function>\n</tool_call>"
    _, calls = _parse_text_tool_calls(text, [_read_schema()])
    assert json.loads(calls[0]["args"]) == {"arguments": "kern.rs"}


def test_a_truncated_qwen_block_is_left_as_prose():
    body = "<tool_call>\n<function=web_search>\n<parameter=query>\ncredit"
    text, calls = _parse_text_tool_calls(body, [_search_schema()])
    assert calls == []
    assert text == body


async def test_a_qwen_text_call_runs_the_tool_and_the_turn_goes_on():
    seen: list[dict] = []

    async def handler(args):
        seen.append(args)
        return {"content": [{"type": "text", "text": "no results"}]}

    tool = SimpleNamespace(name="web_search", description="web_search tool", handler=handler,
                           input_schema=_search_schema()["function"]["parameters"])
    b = _backend([tool])
    b._client = _FakeClient([_text_round(QWEN_BLOCK), _text_round("Computing it from the data instead.")])

    kinds = []
    async for ev in b.ask("answer the question"):
        kinds.append((ev.kind, ev.data))

    assert seen and seen[0]["limit"] == 10, "the tool must actually have run, with typed arguments"
    assert not any(k == "assistant_done" and "<tool_call>" in d for k, d in kinds), \
        "the raw call must never be shown as the answer"
    assert any(k == "assistant_done" and d == "Computing it from the data instead." for k, d in kinds)


# B137: quoted documentation is never an executable model action.
_CALL_FORMS = [
    DEEPSEEK_BLOCK,
    '<tool_call><function=list_dir><parameter=path>/tmp</parameter></function></tool_call>',
]
_QUOTES = [
    ('```xml\n', '\n```'),
    ('~~~xml\n', '\n~~~'),
    ('````xml\n```\n', '\n```\n````'),
    ('~~~~xml\n~~~\n', '\n~~~\n~~~~'),
    ('   ```xml\n', '\n   `````'),
    ('`', '`'),
    ('``', '``'),
    ('```xml\n', ''),
    ('~~~xml\n', ''),
    ('```xml\n', '\n~~~'),
    ('~~~xml\n', '\n```'),
    ('``', ''),
]


@pytest.mark.parametrize('call', _CALL_FORMS)
@pytest.mark.parametrize(('opening', 'closing'), _QUOTES)
def test_quoted_calls_are_preserved_without_recovery(call, opening, closing):
    body = 'Example only:\n' + opening + call + closing
    assert _parse_text_tool_calls(body) == (body, [])
    assert not _open_call(body)


@pytest.mark.parametrize('call', _CALL_FORMS)
@pytest.mark.parametrize(('opening', 'closing'), _QUOTES)
def test_quoted_incomplete_calls_are_not_reported_as_actions(call, opening, closing):
    body = 'Example only:\n' + opening + call[:call.index('</parameter>')] + closing
    assert _parse_text_tool_calls(body) == (body, [])
    assert not _open_call(body)


@pytest.mark.parametrize('example', _CALL_FORMS)
@pytest.mark.parametrize('actual', _CALL_FORMS)
def test_only_the_unquoted_call_is_recovered(example, actual):
    prose = 'Example only:\n~~~xml\n' + example + '\n~~~\nNow act.'
    text, calls = _parse_text_tool_calls(prose + '\n' + actual)
    assert text == prose
    assert len(calls) == 1
    assert json.loads(calls[0]['args']) == {'path': '/tmp'}


@pytest.mark.parametrize('call', _CALL_FORMS)
def test_markdown_inside_actual_arguments_does_not_quote_later_calls(call):
    # The value deliberately opens an unclosed fence. It is tool data, not
    # answer markup, and must not swallow the following real call.
    value = 'Example:\n```python\nprint(`literal`)'
    call = call.replace('/tmp', value)
    text, calls = _parse_text_tool_calls(call + '\n' + DEEPSEEK_BLOCK)
    assert text == ''
    assert len(calls) == 2
    assert json.loads(calls[0]['args']) == {'path': value}
    assert json.loads(calls[1]['args']) == {'path': '/tmp'}


@pytest.mark.parametrize('complete', _CALL_FORMS)
@pytest.mark.parametrize('incomplete', _CALL_FORMS)
def test_incomplete_batch_does_not_recover_its_complete_prefix(complete, incomplete):
    body = complete + '\n' + incomplete[:incomplete.index('</parameter>')]
    assert _parse_text_tool_calls(body) == (body, [])
    assert _open_call(body)


@pytest.mark.parametrize('worker', [False, True], ids=['lead', 'worker'])
@pytest.mark.parametrize('call', _CALL_FORMS)
@pytest.mark.parametrize('fence', ['```', '~~~', '````', '`'])
async def test_quoted_calls_never_reach_lead_or_worker_handler(worker, call, fence):
    seen = []

    async def handler(args):
        seen.append(args)
        return {'content': [{'type': 'text', 'text': 'executed'}]}

    body = 'Here is the syntax:\n' + fence + '\n' + call + '\n' + fence
    backend = _backend([_tool('list_dir', handler)])
    if worker:
        backend._subagents = {'explorer': SimpleNamespace(prompt='explain', tool_names=('list_dir',))}
        backend._post_with_retry = _FakePost([_msg(body)])
        text, failed = await backend._run_subagent('explorer', 'explain the syntax')
        assert not failed
        assert text == body
    else:
        backend._client = _FakeClient([_text_round(body)])
        events = [event async for event in backend.ask('explain the syntax')]
        assert any(event.kind == 'assistant_done' and event.data == body for event in events)
        assert not any(event.kind == 'tool_use' for event in events)
        assert not any(event.kind == 'error' for event in events)
    assert seen == []


@pytest.mark.parametrize('worker', [False, True], ids=['lead', 'worker'])
@pytest.mark.parametrize('call', _CALL_FORMS)
@pytest.mark.parametrize('tail', [None, '<invoke', '<tool_call>', '<tool_call'])
async def test_incomplete_batch_fails_visibly_without_any_dispatch(worker, call, tail):
    seen = []

    async def handler(args):
        seen.append(args)
        return {'content': [{'type': 'text', 'text': 'executed'}]}

    body = call + '\n' + (tail if tail is not None else call[:call.index('</parameter>')])
    backend = _backend([_tool('list_dir', handler)])
    if worker:
        backend._subagents = {'explorer': SimpleNamespace(prompt='explore', tool_names=('list_dir',))}
        backend._post_with_retry = _FakePost([_msg(body)])
        text, failed = await backend._run_subagent('explorer', 'list the files')
        assert failed
        assert 'unfinished' in text
        assert body in text
    else:
        backend._client = _FakeClient([_text_round(body)])
        events = [event async for event in backend.ask('list the files')]
        result = next(event.data for event in events if event.kind == 'result')
        assert result['is_error']
        assert any(event.kind == 'system' and 'unfinished' in event.data for event in events)
        assert any(event.kind == 'assistant_done' and event.data == body for event in events)
    assert seen == []


@pytest.mark.parametrize('worker', [False, True], ids=['lead', 'worker'])
@pytest.mark.parametrize('allowed', [False, True], ids=['denied', 'allowed'])
@pytest.mark.parametrize('actual', _CALL_FORMS)
async def test_real_call_after_example_retains_permission_and_exactly_once_dispatch(worker, allowed, actual):
    seen, requested = [], []

    async def handler(args):
        seen.append(args)
        return {'content': [{'type': 'text', 'text': 'executed'}]}

    async def permission(name, args):
        requested.append((name, args))
        return allowed

    body = 'Example only:\n~~~xml\n' + DEEPSEEK_BLOCK.replace('/tmp', '/example') + '\n~~~\n' + actual
    backend = _backend([_tool('list_dir', handler)])
    backend.permission_cb = permission
    backend.ask_tools = frozenset({'list_dir'})
    if worker:
        backend._subagents = {'explorer': SimpleNamespace(prompt='explore', tool_names=('list_dir',))}
        backend._post_with_retry = _FakePost([_msg(body), _msg('reported')])
        text, failed = await backend._run_subagent('explorer', 'list the files')
        assert text == 'reported'
        assert not failed
    else:
        backend._client = _FakeClient([_text_round(body), _text_round('reported')])
        events = [event async for event in backend.ask('list the files')]
        assert any(event.kind == 'assistant_done' and event.data == 'reported' for event in events)
    assert requested == [('list_dir', {'path': '/tmp'})]
    assert seen == ([{'path': '/tmp'}] if allowed else [])


_REVIEW_QUOTES = [
    lambda call: '\n'.join('    ' + line for line in call.splitlines()),
    lambda call: '\n'.join('\t' + line for line in call.splitlines()),
    lambda call: '> ~~~xml\n' + '\n'.join('> ' + line for line in call.splitlines()) + '\n> ~~~',
    lambda call: call.replace('<invoke', r'\<invoke').replace('<tool_call>', r'\<tool_call>'),
]


@pytest.mark.parametrize('call', _CALL_FORMS)
@pytest.mark.parametrize('quote', _REVIEW_QUOTES, ids=['indented', 'tab', 'blockquote', 'escaped'])
def test_review_quoted_actions_are_preserved(call, quote):
    body = quote(call)
    assert _parse_text_tool_calls(body) == (body, [])
    assert not _open_call(body)


@pytest.mark.parametrize('call', _CALL_FORMS)
def test_escaped_literal_backtick_does_not_hide_a_real_action(call):
    prose = r'Here is a literal backtick: \`'
    text, calls = _parse_text_tool_calls(prose + '\n' + call)
    assert text == prose
    assert len(calls) == 1


@pytest.mark.parametrize('tail', ['<invoke', '<invoke ', '<tool_call>', '<tool_call'])
@pytest.mark.parametrize('complete', _CALL_FORMS)
def test_bare_incomplete_opening_invalidates_the_entire_batch(complete, tail):
    body = complete + '\n' + tail
    assert _parse_text_tool_calls(body) == (body, [])
    assert _open_call(body)


@pytest.mark.parametrize('worker', [False, True], ids=['lead', 'worker'])
@pytest.mark.parametrize('call', _CALL_FORMS)
@pytest.mark.parametrize('quote', _REVIEW_QUOTES, ids=['indented', 'tab', 'blockquote', 'escaped'])
async def test_review_quoted_actions_never_dispatch_even_at_start_of_response(worker, call, quote):
    seen = []

    async def handler(args):
        seen.append(args)
        return {'content': [{'type': 'text', 'text': 'executed'}]}

    body = quote(call)
    backend = _backend([_tool('list_dir', handler)])
    if worker:
        backend._subagents = {'explorer': SimpleNamespace(prompt='explain', tool_names=('list_dir',))}
        backend._post_with_retry = _FakePost([_msg(body)])
        text, failed = await backend._run_subagent('explorer', 'explain syntax')
        assert not failed
        assert text == body
    else:
        backend._client = _FakeClient([_text_round(body)])
        events = [event async for event in backend.ask('explain syntax')]
        assert any(event.kind == 'assistant_done' and event.data == body for event in events)
        assert not any(event.kind == 'error' for event in events)
    assert seen == []


@pytest.mark.parametrize('call', _CALL_FORMS)
@pytest.mark.parametrize('quote', _REVIEW_QUOTES, ids=['indented', 'tab', 'blockquote', 'escaped'])
def test_review_quoted_prose_stays_intact_beside_a_real_call(call, quote):
    prose = quote(call)
    text, calls = _parse_text_tool_calls(prose + '\n' + DEEPSEEK_BLOCK)
    assert text == prose
    assert len(calls) == 1


@pytest.mark.parametrize('call', _CALL_FORMS)
def test_an_escaped_backslash_does_not_escape_the_following_call(call):
    # Two source backslashes render one literal slash; the call stays unescaped.
    text, calls = _parse_text_tool_calls('\\\\' + call)
    assert text == '\\\\'
    assert len(calls) == 1


_LIST_FENCES = [
    ('', '- ', '  '),
    ('', '+ ', '  '),
    ('', '* ', '  '),
    ('', '1. ', '   '),
    ('', '12) ', '    '),
    ('- Parent\n', '  - ', '    '),
    ('', '- - ', '    '),
    ('', '> - ', '>   '),
    ('', '- > ', '  > '),
    ('> - Parent\n', '>   1. ', '>      '),
]


def _list_fenced_call(call, container, *, closed=True):
    intro, opening, continuation = container
    body = intro + opening + '~~~xml\n' + '\n'.join(continuation + line for line in call.splitlines())
    return body + ('\n' + continuation + '~~~' if closed else '')


@pytest.mark.parametrize('call', _CALL_FORMS)
@pytest.mark.parametrize('container', _LIST_FENCES)
@pytest.mark.parametrize('closed', [False, True])
def test_list_container_fences_are_prose(call, container, closed):
    body = _list_fenced_call(call, container, closed=closed)
    assert _parse_text_tool_calls(body) == (body, [])
    assert not _open_call(body)


@pytest.mark.parametrize('call', _CALL_FORMS)
@pytest.mark.parametrize('container', _LIST_FENCES)
def test_list_fenced_examples_preserve_a_later_real_action(call, container):
    prose = _list_fenced_call(call, container)
    body = prose + '\n\n' + DEEPSEEK_BLOCK
    text, calls = _parse_text_tool_calls(body)
    assert text == prose
    assert len(calls) == 1


@pytest.mark.parametrize('worker', [False, True], ids=['lead', 'worker'])
@pytest.mark.parametrize('call', _CALL_FORMS)
@pytest.mark.parametrize('container', _LIST_FENCES)
async def test_list_fenced_examples_never_reach_lead_or_worker_handlers(worker, call, container):
    seen = []

    async def handler(args):
        seen.append(args)
        return {'content': [{'type': 'text', 'text': 'executed'}]}

    body = _list_fenced_call(call, container)
    backend = _backend([_tool('list_dir', handler)])
    if worker:
        backend._subagents = {'explorer': SimpleNamespace(prompt='explain', tool_names=('list_dir',))}
        backend._post_with_retry = _FakePost([_msg(body)])
        text, failed = await backend._run_subagent('explorer', 'explain syntax')
        assert text == body
        assert not failed
    else:
        backend._client = _FakeClient([_text_round(body)])
        events = [event async for event in backend.ask('explain syntax')]
        assert any(event.kind == 'assistant_done' and event.data == body for event in events)
        assert not any(event.kind == 'error' for event in events)
    assert seen == []


@pytest.mark.parametrize('call', _CALL_FORMS)
def test_a_list_fence_with_tabbed_close_preserves_the_next_real_action(call):
    prose = '- ~~~xml\n  ' + call.replace('\n', '\n  ') + '\n\t~~~'
    text, calls = _parse_text_tool_calls(prose + '\n\n' + DEEPSEEK_BLOCK)
    assert text == prose
    assert len(calls) == 1


@pytest.mark.parametrize('call', _CALL_FORMS)
@pytest.mark.parametrize('closing', ['~~~', '  ~~', '  ```', '- ~~~'])
def test_a_wrong_container_or_marker_does_not_expose_fence_contents(call, closing):
    body = '- ~~~xml\n  example\n' + closing + '\n' + call
    assert _parse_text_tool_calls(body) == (body, [])
    assert not _open_call(body)


@pytest.mark.parametrize('call', _CALL_FORMS)
@pytest.mark.parametrize('prefix', ['- Example\n  ', '> - Example\n>   '])
def test_list_continuation_fence_and_outdented_new_fence_remain_prose(call, prefix):
    body = prefix + '~~~xml\n' + prefix.split('\n')[-1] + 'example\n~~~\n' + call + '\n~~~'
    assert _parse_text_tool_calls(body) == (body, [])
    assert not _open_call(body)


@pytest.mark.parametrize('call', _CALL_FORMS)
def test_indented_top_level_fence_accepts_a_valid_unindented_close(call):
    prose = '  ~~~xml\n' + call + '\n~~~'
    text, calls = _parse_text_tool_calls(prose + '\n' + DEEPSEEK_BLOCK)
    assert text == prose
    assert len(calls) == 1


@pytest.mark.parametrize('call', _CALL_FORMS)
def test_real_argument_markdown_does_not_change_following_example_boundaries(call):
    value = '~~~python\n- Example\n  \\`literal\n> ~~~xml\nprint(1)'
    actual = call.replace('/tmp', value)
    quoted = '- ~~~xml\n  ' + DEEPSEEK_BLOCK.replace('\n', '\n  ') + '\n  ~~~'
    text, calls = _parse_text_tool_calls(actual + '\n' + quoted + '\n' + call)
    assert text.lstrip('\n') == quoted
    assert len(calls) == 2
    assert json.loads(calls[0]['args']) == {'path': value}


@pytest.mark.parametrize('call', _CALL_FORMS)
@pytest.mark.parametrize('marker', ['```', '````', '~~~~'])
def test_nested_list_long_and_backtick_fences_preserve_real_calls(call, marker):
    prose = '- Parent\n  1. ' + marker + 'xml\n     ' + call.replace('\n', '\n     ') + '\n     ' + marker
    text, calls = _parse_text_tool_calls(prose + '\n\n' + DEEPSEEK_BLOCK)
    assert text == prose
    assert len(calls) == 1


def test_large_real_source_argument_is_preserved_without_rendering_its_markdown():
    value = ('~~~python\n- list item\n> quote\n`literal`\n' * 5000) + 'tail'
    actual = DEEPSEEK_BLOCK.replace('/tmp', value)
    text, calls = _parse_text_tool_calls(actual + '\n' + DEEPSEEK_BLOCK)
    assert text == ''
    assert len(calls) == 2
    assert json.loads(calls[0]['args']) == {'path': value}


@pytest.mark.parametrize('actual', _CALL_FORMS)
@pytest.mark.parametrize('with_parameter', [False, True])
@pytest.mark.parametrize('marker', ['~~~', '```'])
def test_incomplete_quoted_example_cannot_swallow_a_later_real_call(actual, with_parameter, marker):
    example = actual[:actual.index('</parameter>')] if with_parameter else actual[:actual.index('<parameter')]
    example = example.replace('list_dir', 'example')
    prose = marker + 'xml\n' + example + '\n' + marker
    text, calls = _parse_text_tool_calls(prose + '\n\n' + actual)
    assert text == prose
    assert len(calls) == 1
    assert calls[0]['name'] == 'list_dir'
    assert json.loads(calls[0]['args']) == {'path': '/tmp'}


@pytest.mark.parametrize('worker', [False, True], ids=['lead', 'worker'])
@pytest.mark.parametrize('actual', _CALL_FORMS)
async def test_real_call_after_incomplete_example_runs_once_for_lead_and_worker(worker, actual):
    seen = []

    async def handler(args):
        seen.append(args)
        return {'content': [{'type': 'text', 'text': 'executed'}]}

    example = actual[:actual.index('<parameter')].replace('list_dir', 'example')
    body = '~~~xml\n' + example + '\n~~~\n\n' + actual
    backend = _backend([_tool('list_dir', handler)])
    if worker:
        backend._subagents = {'explorer': SimpleNamespace(prompt='explore', tool_names=('list_dir',))}
        backend._post_with_retry = _FakePost([_msg(body), _msg('reported')])
        text, failed = await backend._run_subagent('explorer', 'list the files')
        assert not failed
        assert text == 'reported'
    else:
        backend._client = _FakeClient([_text_round(body), _text_round('reported')])
        events = [event async for event in backend.ask('list the files')]
        assert any(event.kind == 'assistant_done' and event.data == 'reported' for event in events)
    assert seen == [{'path': '/tmp'}]


@pytest.mark.parametrize('actual', _CALL_FORMS)
@pytest.mark.parametrize('marker', ['~~~xml', '~~~', '```'])
def test_argument_fence_then_incomplete_example_does_not_cross_the_quote_boundary(actual, marker):
    value = '\n~~~python\nprint(1)'
    first = actual.replace('/tmp', value)
    example = actual[:actual.index('<parameter')].replace('list_dir', 'example')
    prose = marker + '\n' + example + '\n' + marker[:3]
    text, calls = _parse_text_tool_calls(first + '\n\n' + prose + '\n\n' + actual)
    assert text.lstrip('\n') == prose
    assert len(calls) == 2
    assert all(call['name'] == 'list_dir' for call in calls)
    assert json.loads(calls[0]['args']) == {'path': value.lstrip('\n') if actual.startswith('<tool_call>') else value}


@pytest.mark.parametrize('limit', ['_TEXT_CALL_MAX_INPUT_CHARS', '_TEXT_CALL_SCAN_BUDGET', '_TEXT_CALL_MAX_PASSES'])
def test_text_recovery_limits_fail_explicitly(monkeypatch, limit):
    from dream.core.backends import openai_compat as module
    monkeypatch.setattr(module, limit, 1)
    with pytest.raises(module._TextToolCallLimit, match='parsing budget'):
        _parse_text_tool_calls(DEEPSEEK_BLOCK)
    assert _open_call(DEEPSEEK_BLOCK)


@pytest.mark.parametrize('worker', [False, True], ids=['lead', 'worker'])
@pytest.mark.parametrize('limit', ['_TEXT_CALL_MAX_INPUT_CHARS', '_TEXT_CALL_SCAN_BUDGET', '_TEXT_CALL_MAX_PASSES'])
async def test_text_recovery_limit_never_dispatches_or_reports_success(monkeypatch, worker, limit):
    from dream.core.backends import openai_compat as module
    monkeypatch.setattr(module, limit, 1)
    seen = []

    async def handler(args):
        seen.append(args)
        return {'content': [{'type': 'text', 'text': 'executed'}]}

    backend = _backend([_tool('list_dir', handler)])
    if worker:
        backend._subagents = {'explorer': SimpleNamespace(prompt='explore', tool_names=('list_dir',))}
        backend._post_with_retry = _FakePost([_msg(DEEPSEEK_BLOCK)])
        text, failed = await backend._run_subagent('explorer', 'list the files')
        assert failed
        assert 'parsing budget' in text
        assert DEEPSEEK_BLOCK in text
    else:
        backend._client = _FakeClient([_text_round(DEEPSEEK_BLOCK)])
        events = [event async for event in backend.ask('list the files')]
        result = next(event.data for event in events if event.kind == 'result')
        assert result['is_error'] and result['subtype'] == 'text_tool_parse_limit'
        assert any(event.kind == 'system' and 'parsing budget' in event.data for event in events)
        assert any(event.kind == 'assistant_done' and event.data == DEEPSEEK_BLOCK for event in events)
    assert seen == []


def test_many_simple_calls_are_masked_in_one_batch(monkeypatch):
    from dream.core.backends import openai_compat as module
    body = '\n'.join([DEEPSEEK_BLOCK] * 200)
    scans = []
    parse_blocks = module._text_code_blocks

    def counted(source):
        scans.append(len(source))
        return parse_blocks(source)

    monkeypatch.setattr(module, '_text_code_blocks', counted)
    monkeypatch.setattr(module, '_TEXT_CALL_MAX_PASSES', 3)
    monkeypatch.setattr(module, '_TEXT_CALL_SCAN_BUDGET', len(body) * 3)
    text, calls = _parse_text_tool_calls(body)
    assert text == '' and len(calls) == 200
    assert len(scans) == 2, 'Batch masking must not rescan once per ordinary call'


def test_successively_exposed_argument_fences_obey_the_pass_limit(monkeypatch):
    from dream.core.backends import openai_compat as module
    value = '\n~~~python\nprint(1)'
    body = '\n'.join([DEEPSEEK_BLOCK.replace('/tmp', value)] * 30)
    monkeypatch.setattr(module, '_TEXT_CALL_MAX_PASSES', 4)
    with pytest.raises(module._TextToolCallLimit, match='parsing budget'):
        _parse_text_tool_calls(body)
