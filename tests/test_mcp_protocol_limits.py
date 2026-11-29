"""External MCP bounds are enforced before SDK parsing and publication."""
import json

from dream.mcp_client import load_config


def test_explicit_sse_config(tmp_path):
    path = tmp_path / 'mcp.json'
    cfg = {'name': 'events', 'transport': 'sse', 'url': 'http://127.0.0.1:1234/sse', 'headers': {}}
    path.write_text(json.dumps({'servers': [cfg]}))
    assert load_config(path) == ([cfg], [])


def test_duplicate_json_keys_refused_without_secret(tmp_path):
    path = tmp_path / 'mcp.json'
    path.write_text('{"servers": [], "servers": "private-marker"}')
    servers, warnings = load_config(path)
    assert servers == []
    assert 'unreadable' in warnings[0]
    assert 'private-marker' not in str(warnings)


def test_config_file_bound(tmp_path):
    path = tmp_path / 'mcp.json'
    path.write_bytes(b' ' * 2_000_001)
    servers, warnings = load_config(path)
    assert servers == []
    assert 'limit' in warnings[0]

import asyncio
import logging
import sys

import httpx2 as httpx   # DREAM-791: the MCP library takes httpx2 objects
import pytest

from dream import mcp_client
from dream import mcp_limits as limits


class Stream(httpx.AsyncByteStream):
    def __init__(self, parts, hang=False):
        self.parts, self.hang, self.closed = parts, hang, False
    async def __aiter__(self):
        for part in self.parts:
            yield part
        if self.hang:
            await asyncio.Event().wait()
    async def aclose(self):
        self.closed = True


def protocol(pages, calls=None, delete_hangs=False):
    """A real SDK JSON-RPC peer behind HTTPX's offline transport boundary."""
    requests = []
    page_number = 0
    async def handle(request):
        nonlocal page_number
        requests.append(request)
        if request.method == 'DELETE':
            if delete_hangs:
                await asyncio.Event().wait()
            return httpx.Response(200)
        if request.method != 'POST':
            return httpx.Response(405)
        data = json.loads(await request.aread())
        method = data['method']
        if 'id' not in data:
            return httpx.Response(202)
        if method == 'initialize':
            result = {'protocolVersion': '2025-11-25', 'capabilities': {'tools': {}},
                      'serverInfo': {'name': 'fixture', 'version': '1'}}
        elif method == 'tools/list':
            result = pages[min(page_number, len(pages) - 1)]
            page_number += 1
        elif method == 'tools/call':
            result = calls or {'content': [{'type': 'text', 'text': 'done'}]}
        elif method == 'server/discover':
            # DREAM-791: this peer speaks the handshake era (2025-11-25). It answers the 2026-07-28 version
            # question as such servers do, "unknown method", and is then given `initialize`.
            return httpx.Response(200, json={'jsonrpc': '2.0', 'id': data['id'],
                                             'error': {'code': -32601, 'message': 'Method not found'}})
        else:
            raise AssertionError(method)
        return httpx.Response(200, json={'jsonrpc': '2.0', 'id': data['id'], 'result': result},
                              headers={'mcp-session-id': 'fixture-session'})
    return httpx.MockTransport(handle), requests


def config():
    return {'name': 'remote', 'transport': 'http', 'url': 'http://127.0.0.1/mcp?private=secret',
            'headers': {'Authorization': 'Bearer secret'}}


def tool(name='ping', **extra):
    return {'name': name, 'inputSchema': {'type': 'object'}, **extra}


@pytest.mark.asyncio
async def test_paginated_catalog_real_sdk_consumes_all_pages():
    transport, requests = protocol([{'tools': [tool('first')], 'nextCursor': 'page-two'},
                                    {'tools': [tool('second')]}])
    clients = mcp_client.McpClients(http_transport=transport)
    tools, warnings = await clients.start([config()])
    try:
        assert not warnings and [t.name for t in tools] == ['remote__first', 'remote__second']
        assert (await tools[1].handler({}))['content'][0]['text'] == 'done'
        listed = [json.loads(r.content) for r in requests if r.method == 'POST' and b'tools/list' in r.content]
        assert listed[1]['params']['cursor'] == 'page-two'
    finally:
        await clients.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('pages', [
    [{'tools': [], 'nextCursor': 'loop'}],
    [{'tools': [tool('x' * 129)]}],
    [{'tools': [tool(description='x' * 8193)]}],
    [{'tools': [tool(inputSchema={'type': 'object', 'description': 'x' * limits.MAX_SCHEMA_BYTES})]}],
    [{'tools': [tool()], 'nextCursor': 'next'}, {'tools': [tool(outputSchema={'$ref': 'http://secret.invalid/schema'})]}],
])
async def test_discovery_refuses_cursor_loops_and_unsafe_catalog(pages, caplog):
    transport, requests = protocol(pages)
    clients = mcp_client.McpClients(http_transport=transport)
    tools, warnings = await clients.start([config()])
    await clients.stop()
    assert not tools and warnings and not clients.servers and not clients._workers
    assert len(requests) < 10
    assert 'secret' not in str(warnings) + caplog.text
    assert not any('secret.invalid' in str(r.url) for r in requests)


@pytest.mark.asyncio
async def test_discovery_page_and_aggregate_count_caps(monkeypatch):
    monkeypatch.setattr(limits, 'MAX_TOOLS', 2)
    transport, _ = protocol([{'tools': [tool('a'), tool('b')], 'nextCursor': 'next'},
                             {'tools': [tool('c')]}])
    clients = mcp_client.McpClients(http_transport=transport)
    tools, warnings = await clients.start([config()])
    await clients.stop()
    assert not tools and 'aggregate limit' in str(warnings)


@pytest.mark.asyncio
@pytest.mark.parametrize('sse,parts', [(False, [b' ' * 65]), (True, [b'data: ' + b'x' * 65]),
                                     (True, [b'data: {}\n' * 9])])
async def test_wire_limit_before_sdk_parse(sse, parts):
    stream = Stream(parts, hang=True)
    guarded = limits.GuardedStream(stream, sse=sse, url='http://127.0.0.1/sse', limit=64)
    with pytest.raises(limits.ProtocolLimitError, match='limit'):
        async with asyncio.timeout(.5):
            _ = [part async for part in guarded]
    await guarded.aclose()
    assert stream.closed


@pytest.mark.asyncio
async def test_persistent_sse_has_per_event_not_lifetime_limit():
    event = b'event: message\ndata: {"ok":true}\n\n'
    guarded = limits.GuardedStream(Stream([event] * 1000), sse=True, url='http://127.0.0.1/sse', limit=64)
    assert len([part async for part in guarded]) == 1000


@pytest.mark.asyncio
async def test_partial_event_total_deadline(monkeypatch):
    monkeypatch.setattr(limits, 'FRAME_TIMEOUT_S', .03)
    guarded = limits.GuardedStream(Stream([b'data: partial'], hang=True), sse=True,
                                   url='http://127.0.0.1/sse')
    with pytest.raises(TimeoutError):
        _ = [part async for part in guarded]


@pytest.mark.asyncio
async def test_compressed_bomb_refused_before_stream_consumption():
    class Bomb(httpx.AsyncByteStream):
        consumed = False
        async def __aiter__(self):
            self.consumed = True
            raise AssertionError('must not decompress or consume')
            yield b''
    bomb = Bomb()
    def respond(request):
        assert request.headers['accept-encoding'] == 'identity'
        return httpx.Response(200, headers={'Content-Encoding': 'gzip'}, stream=bomb)
    async with httpx.AsyncClient(transport=limits.GuardedTransport('http://127.0.0.1/mcp',
                                    httpx.MockTransport(respond))) as client:
        with pytest.raises(limits.ProtocolLimitError, match='Compressed'):
            await client.get('http://127.0.0.1/mcp')
    assert not bomb.consumed


@pytest.mark.asyncio
async def test_hung_delete_is_bounded(monkeypatch):
    monkeypatch.setattr(limits, 'SHUTDOWN_TIMEOUT_S', .1)
    transport, requests = protocol([{'tools': [tool()]}], delete_hangs=True)
    clients = mcp_client.McpClients(http_transport=transport)
    tools, warnings = await clients.start([config()])
    assert tools and not warnings
    async with asyncio.timeout(1):
        await clients.stop()
    assert any(r.method == 'DELETE' for r in requests)
    assert not clients._workers


@pytest.mark.asyncio
async def test_tool_errors_are_generic_and_arguments_bounded(caplog):
    transport, requests = protocol([{'tools': [tool()]}],
                                  calls={'isError': True, 'content': [{'type': 'text', 'text': 'Bearer secret'}]})
    clients = mcp_client.McpClients(http_transport=transport)
    tools, _ = await clients.start([config()])
    try:
        before = len(requests)
        bad = await tools[0].handler({'x': 'a' * (limits.MAX_REQUEST_BYTES + 1)})
        assert bad['is_error'] and len(requests) == before
        result = await tools[0].handler({})
        assert result['is_error'] and 'secret' not in str(result) + caplog.text
        assert sum(b'tools/call' in r.content for r in requests if r.method == 'POST') == 1
    finally:
        await clients.stop()


@pytest.mark.asyncio
async def test_stdio_incomplete_oversized_frame_fails_promptly(tmp_path, monkeypatch):
    script = tmp_path / 'huge.py'
    script.write_text('import os,time\nos.write(1,b"x"*(8*1024*1024+1))\ntime.sleep(60)\n')
    clients = mcp_client.McpClients()
    monkeypatch.setattr(mcp_client, 'START_TIMEOUT_S', 3)
    async with asyncio.timeout(6):
        tools, warnings = await clients.start([{'name': 'huge', 'command': sys.executable, 'args': [str(script)]}])
        await clients.stop()
    assert not tools and warnings and not clients._workers
    assert 'did not answer' not in str(warnings)


def test_pure_config_validation_server_limit_and_types():
    valid = {'name': 'ok', 'command': 'echo'}
    assert mcp_client.parse_config_document({'servers': [valid]})[1] == []
    for changed in ({'name': 123}, {'args': False}, {'env': []}, {'args': ['x'] * 257}):
        assert mcp_client.parse_config_document({'servers': [{**valid, **changed}]})[1]
    assert mcp_client.parse_config_document({'servers': [{**valid, 'name': f'n{i}'} for i in range(33)]})[1]


def test_owned_log_redaction_does_not_modify_other_tasks(caplog):
    caplog.set_level(logging.DEBUG, logger='mcp.client.sse')
    logger = logging.getLogger('mcp.client.sse')
    logger.info('unrelated-client-event')
    token = limits.OWNED_TRANSPORT.set(True)
    try:
        logger.warning('Bearer secret URL https://private.invalid?q=secret')
    finally:
        limits.OWNED_TRANSPORT.reset(token)
    assert 'unrelated-client-event' in caplog.text and 'secret' not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize('separator', [b'\n', b'\r\n', b'\r'])
async def test_sse_split_line_endings_and_empty_priming_events(separator):
    payload = separator.join([b'id: 4', b'data:', b'', b'event: message', b'data: {}', b'', b''])
    guarded = limits.GuardedStream(Stream([bytes([c]) for c in payload]), sse=True,
                                   url='http://127.0.0.1/sse', limit=64)
    events = [part async for part in guarded]
    assert len(events) == 2


@pytest.mark.asyncio
async def test_input_schema_enforced_before_remote_mutation():
    transport, requests = protocol([{'tools': [tool(inputSchema={
        'type': 'object', 'properties': {'x': {'type': 'integer'}}, 'required': ['x']})]}])
    clients = mcp_client.McpClients(http_transport=transport)
    tools, warnings = await clients.start([config()])
    try:
        assert tools and not warnings
        result = await tools[0].handler({'x': 'secret'})
        assert result['is_error'] and 'secret' not in str(result)
        assert not any(b'tools/call' in r.content for r in requests if r.method == 'POST')
    finally:
        await clients.stop()


@pytest.mark.asyncio
async def test_output_failure_does_not_replay_or_refresh_catalog():
    transport, requests = protocol([{'tools': [tool(outputSchema={
        'type': 'object', 'properties': {'x': {'type': 'integer'}}, 'required': ['x']})]}],
        calls={'content': [{'type': 'text', 'text': 'secret'}], 'structuredContent': {'x': 'secret'}})
    clients = mcp_client.McpClients(http_transport=transport)
    tools, warnings = await clients.start([config()])
    try:
        assert tools and not warnings
        result = await tools[0].handler({})
        assert result['is_error'] and 'secret' not in str(result)
        methods = [json.loads(r.content)['method'] for r in requests if r.method == 'POST']
        assert methods.count('tools/call') == methods.count('tools/list') == 1
    finally:
        await clients.stop()


@pytest.mark.asyncio
async def test_local_references_preserved_for_input_and_output():
    schema = {'type': 'object', '$defs': {'value': {'anyOf': [{'type': 'integer'}, {'type': 'null'}]}},
              'properties': {'value': {'$ref': '#/$defs/value'}}, 'required': ['value']}
    transport, _ = protocol([{'tools': [tool(inputSchema=schema, outputSchema=schema)]}],
                            calls={'content': [{'type': 'text', 'text': 'ok'}], 'structuredContent': {'value': 7}})
    clients = mcp_client.McpClients(http_transport=transport)
    tools, warnings = await clients.start([config()])
    try:
        assert not warnings and tools[0].input_schema == schema
        assert not (await tools[0].handler({'value': None}))['is_error']
    finally:
        await clients.stop()


@pytest.mark.asyncio
async def test_duplicate_schema_cache_cannot_replace_first_published_output_schema():
    first = {'type': 'object', 'properties': {'x': {'type': 'integer'}}, 'required': ['x']}
    later = {'type': 'object', 'properties': {'x': {'type': 'string'}}, 'required': ['x']}
    transport, _ = protocol([{'tools': [tool(outputSchema=first)], 'nextCursor': 'next'},
                            {'tools': [tool(outputSchema=later)]}],
                           calls={'content': [{'type': 'text', 'text': 'ok'}], 'structuredContent': {'x': 7}})
    clients = mcp_client.McpClients(http_transport=transport)
    tools, warnings = await clients.start([config()])
    try:
        assert len(tools) == 1 and 'duplicate' in str(warnings)
        assert not (await tools[0].handler({}))['is_error']
    finally:
        await clients.stop()


@pytest.mark.asyncio
async def test_schema_discovery_total_deadline(monkeypatch):
    from dream.core import tool_validation
    entered = asyncio.Event()
    async def blocked(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(tool_validation, 'validate_external_schemas', blocked)
    monkeypatch.setattr(mcp_client, 'START_TIMEOUT_S', .05)
    transport, _ = protocol([{'tools': [tool()]}])
    clients = mcp_client.McpClients(http_transport=transport)
    async with asyncio.timeout(1):
        tools, warnings = await clients.start([config()])
        await clients.stop()
    assert entered.is_set() and not tools and 'did not answer' in str(warnings)
    assert not clients._workers


@pytest.mark.asyncio
async def test_call_total_deadline_includes_input_validation(monkeypatch):
    from dream.core import tool_validation
    transport, requests = protocol([{'tools': [tool()]}])
    clients = mcp_client.McpClients(http_transport=transport)
    tools, _ = await clients.start([config()])
    async def blocked(*args, **kwargs):
        await asyncio.Event().wait()
    monkeypatch.setattr(tool_validation, 'validate_external', blocked)
    monkeypatch.setattr(mcp_client, 'CALL_TIMEOUT_S', .03)
    try:
        async with asyncio.timeout(1):
            result = await tools[0].handler({})
        assert result['is_error'] and 'no answer' in str(result)
        assert not any(b'tools/call' in r.content for r in requests if r.method == 'POST')
    finally:
        await clients.stop()


@pytest.mark.asyncio
async def test_http_oversized_json_rejected_before_sdk_and_closed():
    stream = Stream([b' ' * (limits.MAX_FRAME_BYTES + 1)], hang=True)
    def respond(request):
        return httpx.Response(200, headers={'Content-Type': 'application/json'}, stream=stream)
    clients = mcp_client.McpClients(http_transport=httpx.MockTransport(respond))
    async with asyncio.timeout(2):
        tools, warnings = await clients.start([config()])
        await clients.stop()
    assert not tools and warnings and stream.closed


@pytest.mark.asyncio
async def test_http_destination_guard_blocks_credentials_before_transport():
    seen = []
    def respond(request):
        seen.append(request)
        return httpx.Response(200)
    async with httpx.AsyncClient(transport=limits.GuardedTransport('https://allowed.invalid/mcp',
                                    httpx.MockTransport(respond))) as client:
        with pytest.raises(limits.ProtocolLimitError, match='destination'):
            await client.post('https://foreign.invalid/messages', headers={'Authorization': 'Bearer fixture'})
    assert seen == []


def test_deep_and_nonfinite_json_rejected_without_parser_recursion():
    for payload in (b'[' * 10000 + b']' * 10000, b'{"x": NaN}', b'{"x": Infinity}', b'{"x":1e999}', b'{"x":"\\ud800"}'):
        with pytest.raises(limits.ProtocolLimitError):
            limits.decode_json(payload)


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel', [False, True])
async def test_abandoned_call_closes_owned_transport_without_replay(monkeypatch, cancel):
    normal, requests = protocol([{'tools': [tool()]}])
    entered = asyncio.Event()
    exited = asyncio.Event()
    calls = []
    async def handle(request):
        if request.method == 'POST' and b'tools/call' in request.content:
            calls.append(request)
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                exited.set()
        return await normal.handle_async_request(request)
    clients = mcp_client.McpClients(http_transport=httpx.MockTransport(handle))
    tools, warnings = await clients.start([config()])
    assert tools and not warnings
    monkeypatch.setattr(mcp_client, 'CALL_TIMEOUT_S', 3 if cancel else .2)
    async with asyncio.timeout(4):
        task = asyncio.create_task(tools[0].handler({}))
        await entered.wait()
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert (await task)['is_error']
        await clients.stop()
    assert exited.is_set() and len(calls) == 1
    assert not clients._workers and not clients.servers


@pytest.mark.asyncio
async def test_shutdown_bounds_even_hung_owned_http_transport(monkeypatch):
    monkeypatch.setattr(limits, 'SHUTDOWN_TIMEOUT_S', .05)
    class HungClose(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            return httpx.Response(204)
        async def aclose(self):
            await asyncio.Event().wait()
    transport = limits.GuardedTransport('http://127.0.0.1/mcp', HungClose())
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(.5):
            await transport.aclose()


@pytest.mark.asyncio
async def test_http_json_incomplete_body_deadline(monkeypatch):
    monkeypatch.setattr(limits, 'FRAME_TIMEOUT_S', .03)
    stream = limits.GuardedStream(Stream([b'{'], hang=True), sse=False, url='http://127.0.0.1/mcp')
    with pytest.raises(TimeoutError):
        _ = [part async for part in stream]


def test_oversized_image_rejected_before_base64_decode(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(mcp_client, '_multimodal', lambda: True)
    monkeypatch.setattr(mcp_client, 'MAX_IMAGE_BYTES', 3)
    def forbidden(*args, **kwargs):
        raise AssertionError('oversized encoded input must not reach decoder')
    monkeypatch.setattr(mcp_client.base64, 'b64decode', forbidden)
    result = SimpleNamespace(content=[SimpleNamespace(type='image', mime_type='image/png', data='A' * 8)])
    blocks = mcp_client._content_with_images(result)
    assert len(blocks) == 1 and 'over the' in blocks[0]['text'] and 'limit' in blocks[0]['text']


def test_text_truncation_is_bounded_and_explicit():
    from types import SimpleNamespace
    result = SimpleNamespace(content=[SimpleNamespace(type='text', text='x' * (limits.MAX_TEXT_CHARS + 1))])
    text = mcp_client._text_of(result)
    assert len(text) <= limits.MAX_TEXT_CHARS and 'truncated' in text


@pytest.mark.asyncio
@pytest.mark.parametrize('frame', [b'[' * 100 + b']' * 100 + b'\n',
                                  b'{"jsonrpc":"2.0","id":1,"id":2}\n',
                                  b'{"jsonrpc":"2.0","id":NaN}\n',
                                  b'{not-json}\n',
                                  pytest.param(b'[' + b'0,' * limits.MAX_RECEIVE_NODES + b'0]\n', id='node-limit')])
async def test_stdio_rejects_structural_json_before_sdk(tmp_path, frame, monkeypatch, caplog):
    script = tmp_path / 'invalid.py'
    script.write_text(f'import os,time\nos.write(1,{frame!r})\ntime.sleep(60)\n')
    clients = mcp_client.McpClients()
    monkeypatch.setattr(mcp_client, 'START_TIMEOUT_S', 2)
    async with asyncio.timeout(4):
        tools, warnings = await clients.start([{'name': 'invalid', 'command': sys.executable, 'args': [str(script)]}])
        await clients.stop()
    assert not tools and warnings and 'did not answer' not in str(warnings)
    assert not clients._workers
    # Refusal occurs in the byte proxy, before SDK's JSON decoding/logging path.
    assert not any(record.name == 'mcp.client.stdio' for record in caplog.records)


@pytest.mark.asyncio
async def test_timed_out_stdio_call_reaps_ignoring_detached_descendants(tmp_path, monkeypatch):
    import os
    pids = tmp_path / 'pids'
    script = tmp_path / 'server.py'
    script.write_text(f'''
import json,os,signal,sys,time
from pathlib import Path
signal.signal(signal.SIGTERM,signal.SIG_IGN)
for line in sys.stdin:
    request=json.loads(line)
    if 'id' not in request: continue
    if request['method']=='initialize':
        result={{'protocolVersion':'2025-11-25','capabilities':{{'tools':{{}}}},'serverInfo':{{'name':'fixture','version':'1'}}}}
    elif request['method']=='tools/list':
        result={{'tools':[{{'name':'hang','inputSchema':{{'type':'object'}}}}]}}
    elif request['method']!='tools/call':
        # DREAM-791: a request this old server does not know (the 2026 version question). Only the CALL hangs.
        print(json.dumps({{'jsonrpc':'2.0','id':request['id'],'error':{{'code':-32601,'message':'Method not found'}}}}),flush=True)
        continue
    else:
        child=os.fork()
        if child==0:
            os.setsid()
            while True: time.sleep(.01)
        Path({str(pids)!r}).write_text(str(os.getpid())+' '+str(child))
        while True: time.sleep(.01)
    print(json.dumps({{'jsonrpc':'2.0','id':request['id'],'result':result}}),flush=True)
''')
    clients = mcp_client.McpClients()
    tools, warnings = await clients.start([{'name': 'stubborn', 'command': sys.executable, 'args': [str(script)]}])
    assert tools and not warnings
    # DREAM-472: a stdio (local) tool call is bounded by STDIO_CALL_TIMEOUT_S, not the shorter remote cap.
    monkeypatch.setattr(mcp_client, 'CALL_TIMEOUT_S', .25)
    monkeypatch.setattr(mcp_client, 'STDIO_CALL_TIMEOUT_S', .25)
    async with asyncio.timeout(6):
        result = await tools[0].handler({})
        await clients.stop()
        assert result['is_error'] and pids.exists()
        for pid in map(int, pids.read_text().split()):
            for _ in range(100):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                await asyncio.sleep(.01)
            else:
                pytest.fail('owned detached process survived shutdown')
    assert not clients._workers and not clients._retiring


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel_stop', [False, True])
async def test_one_shared_shutdown_deadline_tracks_uncooperative_tasks(monkeypatch, cancel_stop):
    monkeypatch.setattr(limits, 'SHUTDOWN_TIMEOUT_S', .06)
    release = asyncio.Event()
    async def stubborn():
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue
    clients = mcp_client.McpClients()
    tasks = [asyncio.create_task(stubborn()) for _ in range(3)]
    await asyncio.sleep(0)
    clients._workers = {str(i): (task, asyncio.Event()) for i, task in enumerate(tasks)}
    began = asyncio.get_running_loop().time()
    try:
        stopping = asyncio.create_task(clients.stop())
        if cancel_stop:
            await asyncio.sleep(.01)
            stopping.cancel()
            with pytest.raises(asyncio.CancelledError):
                await stopping
        else:
            await stopping
        assert asyncio.get_running_loop().time() - began < .2
        assert clients._retiring == set(tasks)
        assert any('deadline exceeded' in warning for warning in clients.warnings)
    finally:
        release.set()
        await asyncio.gather(*tasks)
        await asyncio.sleep(0)
    assert not clients._retiring
