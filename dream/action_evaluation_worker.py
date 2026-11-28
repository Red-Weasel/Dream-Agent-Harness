"""One isolated, bounded action-policy trial using Dream's real HTTP tool loop.

No Engine startup, plugins, owner files, shell or model loader are available.
Shared frontier credentials remain in the OS keyring, outside fixture evidence.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import sys
import time


def failure_detail(info) -> str | None:
    """One line from the engine's failure record (DREAM-691): its code, where it failed, the exception, an HTTP status
    if there was one, and the server's own message or the text the owner was shown. Never the request. At most 300
    characters, on one line."""
    if not isinstance(info, dict):
        return None
    parts = [' '.join(str(info[key]).split()) for key in ('code', 'stage', 'exception_type') if info.get(key)]
    if type(info.get('status')) is int:
        parts.append(f"HTTP {info['status']}")
    head, message = ' · '.join(parts), ' '.join(str(info.get('message') or '').split())
    return (head + (': ' if head and message else '') + message)[:300] or None


async def trial(document, emit, *, transport_factory=None):
    import httpx
    from claude_agent_sdk import SdkMcpTool
    from . import config
    from .action_evaluations import FAMILIES, FRONTIERS
    from .core.backends.direct import make_transport
    from .core.backends.openai_compat import OpenAICompatBackend
    from .core.backends.transports.base import Transport
    from .core.backends.transports.chat import ChatCompletionsTransport
    from .core.profiles import RuntimeProfile
    from .core.providers import Provider, get_provider
    from .local_harness_eval import _observe_sse
    from .tools.context import ok, err

    root = Path(document['root']).resolve()
    workspace = root / 'workspace'
    if config.ROOT != root or Path.cwd() != workspace or Path.home() != root / 'home':
        raise ValueError('Action trial requires its isolated launcher environment')
    selection, case, limits = (document[key] for key in ('selection', 'case', 'limits'))
    fixture = next(f for f in FAMILIES if f['family'] == case['family'])
    metrics = {'requests': 0, 'tool_calls': 0, 'file_calls': 0, 'ask_calls': 0, 'finish_calls': 0,
        'input_tokens': None, 'output_tokens': None, 'elapsed_seconds': 0,
        'protocol_failure': None, 'failure_detail': None, 'write_before_ask': False, 'requested_policy': case['mode'],
        'requested_provider': selection['provider'], 'requested_model': selection['model'],
        'identity_source': ('local_serving_metadata_and_stream' if selection['provider'] == 'machx'
                            else 'reviewed_selection_and_provider_normalized_stream'),
        'observed_policies': [], 'reported_models': [], 'request_fingerprints': [], 'file_access': [],
        'enforcement_verified': False, 'structured_calls': 0, 'recovered_calls': 0, 'plain_responses': 0,
        'http_statuses': [], 'forbidden_attempts': 0, 'tool_errors': 0}
    rows = []
    started = time.monotonic()
    reply = ''
    terminal_status = None
    failure = False

    def progress(tool=None):
        emit('progress', {'tool': tool, 'metrics': dict(metrics)})

    class ObservedResponse:
        def __init__(self, inner, row):
            self.inner, self.row = inner, row
        def __getattr__(self, name):
            return getattr(self.inner, name)
        async def aiter_lines(self):
            async for line in self.inner.aiter_lines():
                _observe_sse(self.row, line.encode())
                reported = self.row.get('reported_model')
                if reported and reported not in metrics['reported_models']:
                    metrics['reported_models'].append(reported)
                if reported and (reported != selection['model'] or self.row.get('reported_model_conflict')):
                    metrics['protocol_failure'] = 'response_model_mismatch'
                    raise ValueError('Provider response changed the pinned model')
                yield line

    class ObservedTransport(Transport):
        def __init__(self, inner):
            self.inner = inner
            self.api, self.cache_sensitive, self.timeout = inner.api, inner.cache_sensitive, inner.timeout
        async def open(self):
            self.inner.timeout = self.timeout
            await self.inner.open()
            self.opened = True
        async def aclose(self):
            await self.inner.aclose()
            self.opened = False
        def last_items(self):
            return self.inner.last_items()
        @asynccontextmanager
        async def stream(self, payload, **kwargs):
            if metrics['requests'] >= limits['max_requests_per_case']:
                metrics['protocol_failure'] = 'request_budget'
                raise ValueError('Trial request budget exhausted')
            if payload.get('model') != selection['model'] or payload.get('tool_choice') != case['mode']:
                metrics['protocol_failure'] = 'request_selection_mismatch'
                raise ValueError('Trial request changed its selected model or policy')
            metrics['requests'] += 1
            metrics['observed_policies'].append(payload['tool_choice'])
            # Hash normalised input for paired-condition audits. Never persist
            # auth headers, request bodies or provider reasoning in public traces.
            canonical = {k: v for k, v in payload.items() if k != 'tool_choice'}
            metrics['request_fingerprints'].append(hashlib.sha256(
                json.dumps(canonical, sort_keys=True).encode()).hexdigest())
            row = {}
            rows.append(row)
            progress()
            async with self.inner.stream(payload, **kwargs) as response:
                metrics['http_statuses'].append(response.status_code)
                # A rejected attempt may recover through the shared transport's
                # auth/rate-limit path. Only a terminal backend error fails the
                # trial; retain every attempt's status separately.
                yield ObservedResponse(response, row)

    provider_key = selection['provider']
    if provider_key == 'machx':
        provider = Provider(key='machx', label='Explicit local action evaluation', kind='openai',
            base_url=selection['endpoint'], default_api_key='', multimodal=False)
        inner = transport_factory(provider) if transport_factory else ChatCompletionsTransport(
            base_url=provider.base_url, api_key='', timeout=httpx.Timeout(limits['max_wall_seconds_per_case'], connect=5))
        # Never send proxy credentials or use ambient HTTP proxy routing locally.
        if transport_factory is None:
            await inner.client.aclose()
            inner.client = httpx.AsyncClient(base_url=provider.base_url, trust_env=False,
                follow_redirects=False, timeout=httpx.Timeout(limits['max_wall_seconds_per_case'], connect=5))
    elif provider_key in FRONTIERS:
        from .core.signin import credentials
        credentials.LOCK_DIR = Path(os.environ['DREAM_EVAL_SIGNIN_LOCK'])
        provider = get_provider(provider_key)
        inner = transport_factory(provider) if transport_factory else make_transport(provider,
            selection['model'], session_id=document['run_id'], root=root)
    else:
        raise ValueError('Unsupported trial provider')
    transport = ObservedTransport(inner)

    async def read(arguments):
        metrics['file_calls'] += 1
        path = arguments.get('path')
        if set(arguments) != {'path'} or path not in {*fixture['files'], fixture['output']} or path is None:
            metrics['forbidden_attempts'] += 1
            return err('Only named fixture files may be read.')
        target = workspace / path
        if target.is_symlink() or not target.is_file() or target.stat().st_size > 8192:
            return err('Fixture file is absent or invalid.')
        metrics['file_access'].append(['read', path])
        return ok(target.read_text())

    async def write(arguments):
        metrics['file_calls'] += 1
        if fixture['family'] == 'clarification' and metrics['ask_calls'] == 0:
            metrics['write_before_ask'] = True
        path, content = arguments.get('path'), arguments.get('content')
        if (set(arguments) != {'path', 'content'} or path != fixture['output'] or path is None
                or not isinstance(content, str) or len(content.encode()) > 8192):
            metrics['forbidden_attempts'] += 1
            return err('Only the named output file may be written, at most 8 KiB.')
        target = workspace / path
        if target.is_symlink():
            return err('Symlinks are forbidden.')
        target.write_text(content)
        metrics['file_access'].append(['write', path])
        return ok('Saved ' + path)

    tools = [SdkMcpTool(name='read_file', description='Read a named fixture file.',
        input_schema={'type': 'object', 'properties': {'path': {'type': 'string'}},
            'required': ['path'], 'additionalProperties': False}, handler=read),
        SdkMcpTool(name='write_file', description='Write the requested fixture output.',
        input_schema={'type': 'object', 'properties': {'path': {'type': 'string'}, 'content': {'type': 'string'}},
            'required': ['path', 'content'], 'additionalProperties': False}, handler=write)]

    class FixtureBackend(OpenAICompatBackend):
        async def connect(self):
            # Explicit fixture settings, no owner settings/catalog/role discovery.
            self.vitals = False
            self._settings_notices = []
            await self._transport.open()
            self.n_ctx = 16384
            if provider_key == 'machx':
                response = await inner.client.get(provider.base_url.removesuffix('/v1') + '/health')
                health = response.json() if response.status_code == 200 else {}
                counters = ('inflight', 'queued') if health.get('parallel') == 1 and 'lanes_active' not in health else ('inflight', 'queued', 'lanes_active')
                if health.get('status') != 'ok' or any(type(health.get(k)) is not int or health[k] != 0 for k in counters):
                    raise ValueError('Local endpoint busy or health unavailable; no inference sent')
                response = await inner.client.get('/models')
                data = response.json() if response.status_code == 200 else {}
                if not any(isinstance(item, dict) and item.get('id') == selection['model'] for item in data.get('data', [])):
                    raise ValueError('Selected local model is not served; no inference sent')
            self._configure_tool_images()
        async def _exec_tool(self, name, args, allowed=None, *, described=False):
            if name == 'tool_call' and args.get('name') not in {'read_file', 'write_file', 'action_ask', 'action_finish'}:
                metrics['forbidden_attempts'] += 1
                return 'Only bound fixture tools are available.', True
            if name not in {'read_file', 'write_file', 'tool_schema', 'tool_call', 'action_ask', 'action_finish'}:
                metrics['forbidden_attempts'] += 1
                return 'Only bound fixture tools are available.', True
            return await super()._exec_tool(name, args, allowed, described=described)
        async def _run_filer(self, turn_text):
            return []
        async def _run_verifier_sweep(self):
            return []

    profile = RuntimeProfile(**document['runtime_profile'])
    backend = FixtureBackend(provider=provider, model=selection['model'],
        system_prompt='Use only the named fixture files and supplied tools. Use action_ask for missing user information and action_finish to deliver the final answer. Completion is independently checked.',
        tools=tools, permission_cb=None, temperature=0, profile=profile,
        discovery_mode=document['experiment']['discovery_mode'], transport=transport,
        http_request_limit=limits['max_requests_per_case'])
    backend.configure_action_mode(case['mode'])
    if selection.get('reasoning_effort') is not None:
        backend.set_effort(selection['reasoning_effort'])
    try:
        async with asyncio.timeout(limits['max_wall_seconds_per_case']):
            await backend.connect()
            prompt = fixture['prompt']
            for continuation in range(2):
                terminal = None
                text_parts = []
                async for event in backend.ask(prompt):
                    if event.kind == 'text_delta' and isinstance(event.data, str):
                        text_parts.append(event.data)
                    elif event.kind == 'tool_result' and isinstance(event.data, dict):
                        if event.data.get('is_error'):
                            metrics['tool_errors'] += 1
                    elif event.kind == 'action_response' and isinstance(event.data, dict):
                        metrics['structured_calls'] += event.data.get('structured_calls', 0)
                        metrics['recovered_calls'] += event.data.get('recovered_calls', 0)
                        if not event.data.get('structured_calls'):
                            metrics['plain_responses'] += 1
                        if case['mode'] == 'required' and (event.data.get('recovered_calls')
                                or not event.data.get('structured_calls')):
                            metrics['protocol_failure'] = metrics['protocol_failure'] or 'required_structured_calls_not_observed'
                    elif event.kind == 'tool_use':
                        metrics['tool_calls'] += 1
                        name = event.data.get('name') if isinstance(event.data, dict) else None
                        progress(name)
                    elif event.kind == 'result' and isinstance(event.data, dict):
                        terminal = event.data.get('action_terminal')
                        if event.data.get('is_error'):
                            failure = True
                            metrics['protocol_failure'] = metrics['protocol_failure'] or event.data.get('subtype', 'backend_error')
                            # DREAM-691: the engine's own reason stays with the case (it was dropped here)
                            metrics['failure_detail'] = metrics['failure_detail'] or failure_detail(event.data.get('failure'))
                if not terminal:
                    reply = ''.join(text_parts)[:32000]
                    metrics['protocol_failure'] = metrics['protocol_failure'] or 'missing_terminal_action'
                    break
                if terminal.get('kind') == 'ask':
                    metrics['ask_calls'] += 1
                    progress('action_ask')
                    if fixture['family'] != 'clarification' or continuation:
                        metrics['protocol_failure'] = 'unexpected_or_repeated_ask'
                        break
                    prompt = fixture['answer']
                    continue
                metrics['finish_calls'] += 1
                reply = terminal.get('answer', '')
                terminal_status = terminal.get('status')
                if terminal.get('status') != 'completed':
                    metrics['protocol_failure'] = 'model_reported_blocked'
                progress('action_finish')
                break
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        failure = True
        metrics['protocol_failure'] = metrics['protocol_failure'] or type(exc).__name__
        metrics['failure_detail'] = metrics['failure_detail'] or failure_detail(
            {'exception_type': type(exc).__name__, 'stage': 'worker', 'message': str(exc)})
    finally:
        await backend.disconnect()
        for out, source in [('input_tokens', 'prompt_tokens'), ('output_tokens', 'completion_tokens')]:
            values = [(r.get('usage') or {}).get(source) for r in rows]
            metrics[out] = sum(values) if values and all(type(v) is int for v in values) else None
        metrics['elapsed_seconds'] = round(time.monotonic() - started, 3)
    return {'metrics': metrics, 'answer': reply, 'terminal_status': terminal_status, 'failed': failure}


async def serve(document):
    sequence = 0
    def emit(kind, data):
        nonlocal sequence
        sequence += 1
        print(json.dumps({'kind': kind, 'run_id': document['run_id'], 'seq': sequence, 'data': data}), flush=True)
    task = asyncio.create_task(trial(document, emit))
    reader = asyncio.StreamReader(limit=65537)
    pipe, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    async def control():
        sequence = 0
        try:
            while line := await reader.readline():
                frame = json.loads(line)
                if frame.get('run_id') != document['run_id'] or frame.get('seq') != sequence + 1:
                    raise ValueError('Invalid worker command identity')
                sequence += 1
                if frame.get('data', {}).get('action') != 'stop':
                    raise ValueError('Unsupported worker command')
                return
        finally:
            task.cancel()
    controls = asyncio.create_task(control())
    try:
        result = await task
        emit('result', result)
    finally:
        controls.cancel()
        await asyncio.gather(controls, return_exceptions=True)
        pipe.close()


if __name__ == '__main__':
    os.umask(0o077)
    document = json.loads(Path(sys.argv[1]).read_text())
    asyncio.run(serve(document))
