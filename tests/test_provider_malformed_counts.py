"""Malformed provider metadata/arguments must not discard completed work (B134/135)."""
import pytest

from dream.core.backends.openai_compat import _abandoned_starts, _parse_tool_args
from test_description_discovery_http import _backend, _call_round, _run, _sse, _text_round, _tool
from test_local_subagents import _backend as _worker_backend, _researcher, _sub_final
from test_salvage import _FakeClient
from test_generated_tool_json_recovery import _meter, _rejected


BAD_ARGUMENTS = ['{"n":' + '9' * 5000 + '}', '{"n":' + '[' * 12000 + '0' + ']' * 12000 + '}']
BAD_COUNTS = ['many', '12', '9' * 5000, -1, 3.9, True, [], {}, float('inf'), float('nan'), 10**400]


def _usage_round(usage, text='kept answer'):
    return [_sse({'choices': [{'delta': {'content': text}, 'finish_reason': 'stop'}], 'usage': usage}),
            'data: [DONE]']


@pytest.mark.parametrize('raw', BAD_ARGUMENTS, ids=['integer-limit', 'depth-limit'])
def test_argument_limit_is_a_bounded_tool_error(raw):
    args, error = _parse_tool_args(raw)
    assert args == {} and 'Nothing ran' in error and len(error) < 1000
    assert _abandoned_starts([{'name': 'inspect', 'args': raw}]) == {}


@pytest.mark.parametrize('raw', BAD_ARGUMENTS, ids=['integer-limit', 'depth-limit'])
async def test_bad_arguments_preserve_prior_receipt_and_do_not_execute(raw):
    calls = []
    backend = _backend([_tool('inspect', calls)])
    events = await _run(backend, [_call_round('inspect', {'p0': 'first'}, 'good'),
                                  _call_round('inspect', raw, 'bad'), _text_round('kept answer')])
    assert calls == [('inspect', {'p0': 'first'})]
    assert any(e.kind == 'assistant_done' and e.data == 'kept answer' for e in events)
    receipts = [m for m in backend.messages if m.get('role') == 'tool']
    assert [m['tool_call_id'] for m in receipts] == ['good', 'bad']
    assert 'Nothing ran' in receipts[-1]['content']


@pytest.mark.parametrize('bad', BAD_COUNTS, ids=[str(i) for i in range(len(BAD_COUNTS))])
async def test_bad_usage_does_not_kill_lead_or_reduce_totals(bad):
    backend = _backend([])
    events = await _run(backend, [_usage_round({'prompt_tokens': bad, 'completion_tokens': 7,
                                              'prompt_tokens_details': {'cached_tokens': bad}})])
    result = [e.data for e in events if e.kind == 'result'][-1]
    assert not result.get('is_error')
    assert result['stats']['prompt_tokens'] == 0
    assert result['stats']['completion_tokens'] == 7
    assert any(e.kind == 'assistant_done' and e.data == 'kept answer' for e in events)


@pytest.mark.parametrize('usage', ['bad', [1], {'prompt_tokens_details': 'bad'}])
async def test_malformed_usage_container_does_not_kill_lead(usage):
    events = await _run(_backend([]), [_usage_round(usage)])
    assert not [e.data for e in events if e.kind == 'result'][-1].get('is_error')


async def test_bad_salvage_usage_keeps_report():
    backend = _backend([])
    backend._client = _FakeClient(post_scripts=[{**_sub_final('saved findings'),
        'usage': {'prompt_tokens': 'many', 'completion_tokens': 8}}])
    assert await backend._salvage('test limit') == 'saved findings'
    assert backend._delegated_usage == {'prompt_tokens': 0, 'completion_tokens': 8}


@pytest.mark.parametrize('streamed', [False, True])
async def test_bad_worker_usage_keeps_report(streamed):
    backend = _worker_backend([], _researcher())
    backend.worker_streaming = streamed
    usage = {'prompt_tokens': 'many', 'completion_tokens': 9}
    backend._client = _FakeClient(stream_scripts=[_usage_round(usage, 'worker findings')],
        post_scripts=[{**_sub_final('worker findings'), 'usage': usage}])
    report, error = await backend._run_subagent('researcher', 'inspect fixtures')
    assert not error and 'worker findings' in report
    assert backend._delegated_usage == {'prompt_tokens': 0, 'completion_tokens': 9}


@pytest.mark.parametrize('raw', BAD_ARGUMENTS, ids=['integer-limit', 'depth-limit'])
@pytest.mark.parametrize('worker', [False, True])
async def test_text_argument_limits_reject_entire_batch_and_keep_response(raw, worker):
    calls = []
    backend = _backend([_tool('inspect', calls)], subagents=_researcher())
    body = ('Evidence retained.\n<invoke name="inspect"><parameter name="p0">first</parameter></invoke>\n'
            '<invoke name="inspect"><parameter name="n">' + raw + '</parameter></invoke>')
    if worker:
        backend.worker_streaming = True
        backend._client = _FakeClient(stream_scripts=[_text_round(body)])
        report, error = await backend._run_subagent('researcher', 'inspect fixtures')
        assert error and body in report and 'parsing budget' in report
    else:
        events = await _run(backend, [_text_round(body)])
        result = [e.data for e in events if e.kind == 'result'][-1]
        assert result['is_error'] and result['subtype'] == 'text_tool_parse_limit'
        assert backend.messages[-1]['content'] == body
    assert not calls


@pytest.mark.parametrize('phase', ['lead', 'worker'])
async def test_bad_rejected_usage_does_not_hide_error_or_lose_partial_response(phase):
    backend = _backend([])
    backend.runtime_meter, records = _meter(1000)
    rounds = [_rejected(delta={'content': 'partial evidence'}, usages=[
        {'prompt_tokens': 'many', 'completion_tokens': 4,
         'cache_read_input_tokens': [], 'prompt_tokens_details': 'bad'}]), _usage_round(
             {'prompt_tokens': 10, 'completion_tokens': 3}, 'final evidence')]
    if phase == 'lead':
        events = await _run(backend, rounds)
        assert not [e.data for e in events if e.kind == 'result'][-1].get('is_error')
        assert any(m.get('content') == 'partial evidence' for m in backend.messages)
    else:
        from test_description_discovery_http import _FakeClient as StreamClient
        backend._client = StreamClient(rounds)
        state = {'attempted': False}
        data, streamed = await backend._subagent_stream({'model': 'm', 'messages': [], 'tools': []}, 0,
                                                       _json_recovery_state=state)
        assert streamed and data['choices'][0]['message']['content'] == 'final evidence'
        assert state['history'][0]['content'] == 'partial evidence'
        # The worker loop owns the corrected request's usage; this call charges only the rejection.
        assert backend._delegated_usage == {'prompt_tokens': 0, 'completion_tokens': 4}
    assert all(r['input_tokens'] >= 0 and r['output_tokens'] >= 0 for k, r in records if k == 'usage')


async def test_valid_counts_keep_exact_values_and_missing_stays_missing():
    from dream.core.backends.openai_compat import _MAX_USAGE_COUNT, _provider_usage
    usage = {'prompt_tokens': 120, 'completion_tokens': 7, 'total_tokens': 127,
             'prompt_tokens_details': {'cached_tokens': 100}, 'output_tokens_partial': True}
    assert _provider_usage(usage) == usage
    assert _provider_usage({'prompt_tokens': _MAX_USAGE_COUNT}) == {'prompt_tokens': _MAX_USAGE_COUNT}
    assert _provider_usage({'prompt_tokens': _MAX_USAGE_COUNT + 1}) == {}
    backend = _backend([])
    backend.runtime_meter, records = _meter(1000)
    events = await _run(backend, [_usage_round(usage)])
    stats = [e.data for e in events if e.kind == 'result'][-1]['stats']
    assert (stats['prompt_tokens'], stats['completion_tokens']) == (120, 7)
    assert (backend.runtime_meter.prompt_tokens, backend.runtime_meter.cached_tokens) == (120, 100)
    assert backend.last_usage == usage


@pytest.mark.parametrize('raw', BAD_ARGUMENTS, ids=['integer-limit', 'depth-limit'])
async def test_malformed_shell_argument_cannot_bypass_permission_on_next_call(raw):
    calls, approvals = [], []
    backend = _backend([_tool('run_bash', calls)])
    async def deny(name, args):
        approvals.append((name, args))
        return False
    backend.permission_cb = deny
    events = await _run(backend, [_call_round('run_bash', raw, 'bad'),
                                  _call_round('run_bash', {'p0': 'valid'}, 'denied'), _text_round()])
    assert not calls and approvals == [('run_bash', {'p0': 'valid'})]
    assert not [e.data for e in events if e.kind == 'result'][-1].get('is_error')


BAD_WIRE = ['{"usage":{"prompt_tokens":' + '9' * 5000 + '}}',
            '{"usage":' + '[' * 12000 + '0' + ']' * 12000 + '}', '{broken']


@pytest.mark.parametrize('body', BAD_WIRE, ids=['integer', 'depth', 'syntax'])
async def test_bad_wire_lead_preserves_receipt_partial_and_rejects_pending_call(body):
    calls = []
    backend = _backend([_tool('inspect', calls)])
    partial = _sse({'choices': [{'delta': {'content': 'partial evidence',
        'reasoning_content': 'partial analysis', 'tool_calls': [
            {'index': 0, 'id': 'pending', 'function': {'name': 'inspect', 'arguments': '{}'}}]}}]})
    events = await _run(backend, [_call_round('inspect', {'p0': 'first'}, 'good'),
        [partial, 'data: ' + body, 'data: [DONE]']])
    result = [e.data for e in events if e.kind == 'result'][-1]
    assert result['is_error'] and result['failure']['code'] == 'stream_protocol_error'
    assert calls == [('inspect', {'p0': 'first'})]
    assert len(backend._client.payloads) == 2
    assert any(m.get('tool_call_id') == 'good' for m in backend.messages)
    assert 'partial evidence' in backend.messages[-1]['content']
    assert backend.messages[-1]['reasoning_content'] == 'partial analysis'
    assert not backend.messages[-1].get('tool_calls')


@pytest.mark.parametrize('body', BAD_WIRE, ids=['integer', 'depth', 'syntax'])
async def test_bad_wire_streamed_worker_preserves_partial_and_does_not_retry(body):
    from test_description_discovery_http import _FakeClient as StreamClient
    backend = _worker_backend([], _researcher())
    backend.worker_streaming = True
    backend._client = StreamClient([[
        _sse({'choices': [{'delta': {'content': 'partial evidence', 'reasoning_content': 'partial analysis'}}]}),
        'data: ' + body, 'data: [DONE]']])
    report, error = await backend._run_subagent('researcher', 'inspect fixtures')
    assert error and 'partial evidence' in report and 'no collected tool calls' in report.lower()
    assert len(backend._client.payloads) == 1


@pytest.mark.parametrize('body', BAD_WIRE, ids=['integer', 'depth', 'syntax'])
async def test_bad_wire_nonstream_request_is_structured_and_not_retried(body):
    import json
    from dream.core.backends.openai_compat import _RequestFailed
    backend = _backend([])
    class Response:
        status_code = 200
        text = body
        def json(self):
            return json.loads(self.text)
    class Client:
        sent = 0
        async def post(self, *args, **kwargs):
            self.sent += 1
            return Response()
    backend._client = Client()
    with pytest.raises(_RequestFailed) as failed:
        await backend._post_with_retry({'model': 'm', 'messages': []})
    assert failed.value.code == 'response_protocol_error'
    assert backend._client.sent == 1


@pytest.mark.parametrize('streamed', [False, True])
async def test_wire_decode_failure_unwinds_coordination_as_uncertain(streamed):
    import json
    from contextlib import asynccontextmanager
    from dream.core.backends.openai_compat import _RequestFailed
    from test_description_discovery_http import _FakeClient as StreamClient
    seen = []
    backend = _backend([])
    @asynccontextmanager
    async def coordination(*args):
        try:
            yield
        except BaseException as exc:
            seen.append(exc)
            raise
    backend._request_coordination = coordination
    if streamed:
        backend._client = StreamClient([['data: ' + BAD_WIRE[1]]])
        events = [e async for e in backend.ask('fixture')]
        assert [e.data for e in events if e.kind == 'result'][-1]['is_error']
    else:
        class Response:
            status_code = 200
            def json(self):
                return json.loads(BAD_WIRE[1])
        class Client:
            async def post(self, *args, **kwargs):
                return Response()
        backend._client = Client()
        with pytest.raises(_RequestFailed):
            await backend._post_with_retry({'model': 'm', 'messages': []})
    assert len(seen) == 1 and not isinstance(seen[0], _RequestFailed)


async def test_nonstream_worker_retains_prior_receipt_on_decode_failure():
    import json
    from test_local_subagents import _sub_toolcall, _tool as worker_tool
    calls = []
    async def handler(args):
        calls.append(args)
        return {'content': 'verified fixture'}
    backend = _worker_backend([worker_tool('web_search', handler)], _researcher())
    class Response:
        status_code = 200
        def __init__(self, text):
            self.text = text
        def json(self):
            return json.loads(self.text)
    class Client:
        posted = []
        async def post(self, url, json=None):
            import copy
            self.posted.append(copy.deepcopy(json))
            if len(self.posted) == 1:
                from json import dumps
                return Response(dumps(_sub_toolcall('web_search', {'query': 'fixture'})))
            return Response(BAD_WIRE[1])
    backend._client = Client()
    report, error = await backend._run_subagent('researcher', 'inspect fixtures')
    assert error and 'Unreadable JSON response' in report
    assert calls == [{'query': 'fixture'}] and len(backend._client.posted) == 2
    assert any(m.get('role') == 'tool' and 'verified fixture' in m['content']
               for m in backend._client.posted[-1]['messages'])


async def test_small_output_cap_does_not_claim_context_is_full(monkeypatch):
    backend = _backend([])
    backend.n_ctx = 100000
    monkeypatch.setattr(backend, '_max_tokens', lambda *args, **kwargs: 256)
    events = await _run(backend, [_sse_round_cut()])
    notices = '\n'.join(e.data for e in events if e.kind == 'system')
    assert '256' in notices and 'cut off' in notices
    assert 'nearly full' not in notices and '/new' not in notices
    assert 'pieces' in notices


async def test_output_notice_does_not_claim_original_budget_was_sent(monkeypatch):
    backend = _backend([])
    backend.runtime_meter, records = _meter(100000)
    monkeypatch.setattr(backend, '_max_tokens', lambda *args, **kwargs: 4096)
    monkeypatch.setattr(backend, '_limited_payload', lambda payload: {**payload, 'max_tokens': 256})
    events = await _run(backend, [_sse_round_cut()])
    assert all(p['max_tokens'] == 256 for p in backend._client.payloads)
    notices = '\n'.join(e.data for e in events if e.kind == 'system' and 'cut off at' in e.data)
    assert '4,096' in notices and 'configured' in notices
    assert 'sent for this request' not in notices
    assert 'provider' in notices and 'lower' in notices
    recovery = [m['content'] for m in backend._client.payloads[1]['messages']
                if m.get('name') == 'dream_recovery_instruction']
    assert recovery and all('configured budget: 4,096' in text and 'may lower' in text for text in recovery)
    assert all('4,096-token output ceiling' not in e.data for e in events if e.kind == 'system')
    continued = [record for kind, record in records if kind == 'length_continuation']
    assert continued and all(r['ceiling'] == 4096 and r['ceiling_source'] == 'configured_before_transport'
                             and r['provider_ceiling'] is None for r in continued)


@pytest.mark.parametrize('status', [400, 503])
@pytest.mark.parametrize('streamed', [False, True])
async def test_deep_http_error_retains_status_and_uncertainty(status, streamed):
    from dream.core.backends.openai_compat import _RequestFailed
    from dream.core.inference_coordination import CoordinationError
    backend = _backend([])
    backend._coordinator = lambda: object()  # exercise local HTTP uncertainty, no actual lease/server
    body = '{"error":' + '[' * 12000 + '0' + ']' * 12000 + '}'
    class Response:
        status_code = status
        text = body
        async def aread(self):
            return body.encode()
    class Stream:
        async def __aenter__(self):
            return Response()
        async def __aexit__(self, *args):
            return False
    class Client:
        sent = 0
        async def post(self, *args, **kwargs):
            self.sent += 1
            return Response()
        def stream(self, *args, **kwargs):
            self.sent += 1
            return Stream()
    backend._client = Client()
    with pytest.raises(CoordinationError if status == 503 else _RequestFailed) as failed:
        if streamed:
            async with backend._stream_uncoordinated({'model': 'm', 'messages': []}):
                pytest.fail('HTTP rejection must never be yielded as a successful stream')
        else:
            await backend._post_retry({'model': 'm', 'messages': []})
    assert failed.value.code == f'http_{status}'
    assert failed.value.message == body[:1000]
    assert str(status) in str(failed.value) and len(str(failed.value)) < 1400
    assert backend._client.sent == 1
    if status == 503:
        assert 'uncertain' in str(failed.value)
    else:
        assert failed.value.status == 400


def _sse_round_cut():
    return [_sse({'choices': [{'delta': {'content': '<invoke name="inspect"><parameter name="n">'},
                              'finish_reason': 'length'}]}), 'data: [DONE]']
