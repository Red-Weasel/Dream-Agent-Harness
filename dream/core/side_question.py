"""One ephemeral, tool-free HTTP lane. Never calls Engine.ask or persists text."""
import asyncio
import copy
from contextlib import asynccontextmanager
import json
import time
import secrets
from types import SimpleNamespace

import httpx

from .inference_coordination import EndpointCoordinator, local_endpoint, lease_slots

MAX_PREFIX_BYTES = 8_000_000
MAX_REPLY_BYTES = 64_000


def freeze(engine):
    """Bind endpoint, credential and model before any task scheduling or lease wait."""
    provider = engine.provider
    from .shared_completion import PROVIDERS
    shared = bool(getattr(engine, 'shared_signin', False) and provider.key in PROVIDERS)
    key = '' if shared else provider.api_key()
    frozen = SimpleNamespace(provider=SimpleNamespace(kind=provider.kind,key=provider.key,
        base_url=provider.base_url,api_key=lambda:key),backend=engine.backend,model=engine.model,
        session_id=engine.session_id,shared_signin=shared,runtime_meter=getattr(engine,'runtime_meter',None))
    if shared:
        frozen.provider = copy.copy(provider)
    return frozen


def output_limit(engine, requested):
    from .. import config
    values = [requested, config.MAX_OUTPUT_TOKENS,
              getattr(getattr(engine,'profile',None),'output_tokens',None),
              getattr(engine.backend,'_request_output_limit',None)]
    return min(value for value in values if type(value) is int and value>0)


def supported(engine):
    backend = getattr(engine, 'backend', None)
    return (getattr(engine.provider, 'kind', None) == 'openai'
            and isinstance(getattr(backend, 'messages', None), list))


def prefix(engine):
    if not supported(engine):
        raise ValueError('/btw needs Dream-owned HTTP context. This provider keeps its history inside its CLI/SDK.')
    backend = engine.backend
    # Capture an already prepared lead request while it is in flight, when available.
    active = [pair[0] for pair in getattr(backend, '_inspect_notes', {}).values()
              if pair[1].get('recipient') == 'lead' and pair[0].get('model') == engine.model]
    if active:
        payload = copy.deepcopy(active[-1])
        messages, tools = payload['messages'], payload.get('tools', [])
    else:
        messages = copy.deepcopy(backend.messages)
        tools = copy.deepcopy(backend._request_tools())
    if not messages or messages[0].get('role') != 'system':
        raise ValueError('No stable system prefix is available for a side question yet.')
    # A partial result group cannot be sent as a valid chat request. Keep the
    # completed prefix before that group, without synthesizing tool results.
    index = 0
    while index < len(messages):
        message = messages[index]
        if message.get('role') == 'tool':
            raise ValueError('The side-question prefix contains an unmatched tool result.')
        calls = message.get('tool_calls') or []
        if calls:
            ids = [call.get('id') for call in calls]
            end = index + 1
            results = []
            while end < len(messages) and messages[end].get('role') == 'tool':
                results.append(messages[end].get('tool_call_id'));end += 1
            if len(ids) != len(set(ids)) or sorted(ids) != sorted(results):
                messages = messages[:index];break
            index = end
        else:
            index += 1
    payload = {'model': engine.model, 'messages': messages, 'tools': tools,
               'tool_choice': 'none', 'stream': False, 'max_tokens': 2048}
    if len(json.dumps(payload).encode()) > MAX_PREFIX_BYTES:
        raise ValueError('Side-question prefix exceeds its bounded request size.')
    return payload


@asynccontextmanager
async def request_lease(engine, *, timeout, concurrent):
    endpoint = local_endpoint(engine.provider.base_url)
    receipt = {'sent': False, 'complete': False}
    if endpoint is None:
        yield receipt;return
    backend = engine.backend
    reported = backend._served_slots(engine.model)
    slots = min(2, lease_slots(reported)) if concurrent else lease_slots(reported)
    if concurrent and slots == 1 and getattr(backend, '_turn_active', False):
        raise ValueError('This local model reports one lane. Let the lead finish before asking /btw.')
    coordinator = EndpointCoordinator(endpoint, model=engine.model, slots=slots)
    completed_error = None
    async with coordinator.request(timeout=timeout):
        try:
            yield receipt
        except BaseException as exc:
            if receipt['complete'] or not receipt['sent']:completed_error = exc
            else:raise
    if completed_error is not None:raise completed_error


async def complete(engine, payload, *, scope='btw', transport=None, timeout=None):
    """Tool-free text completion; cloud generation waits until done or cancelled.

    An explicit deadline still applies. Local inference keeps its 120s default.
    Request/reply sizes remain bounded independently of generation duration.
    """
    if engine.provider.kind != 'openai':raise ValueError('A tool-free HTTP adapter is required.')
    local = engine.provider.key == 'machx' or local_endpoint(engine.provider.base_url) is not None
    if timeout is None and local:
        timeout = 120.0
    if timeout is not None and (type(timeout) not in (int, float) or not 0 < timeout < float('inf')):
        raise ValueError('Side-question timeout must be a finite positive number or None.')
    ceiling=output_limit(engine,payload.get('max_tokens',2048))
    engine=freeze(engine)
    payload = copy.deepcopy(payload)
    payload['max_tokens']=ceiling
    payload.update(model=engine.model, stream=False, tool_choice='none')
    if len(json.dumps(payload).encode()) > MAX_PREFIX_BYTES:raise ValueError('Request exceeds its size limit.')
    from .review_usage import attributed_meter
    meter = attributed_meter(engine.provider, scope=scope, meter=getattr(engine, 'runtime_meter', None))
    if meter:meter.check()
    started = time.monotonic()
    async with asyncio.timeout(timeout):
        async with request_lease(engine, timeout=timeout, concurrent=scope == 'btw') as receipt:
            if engine.shared_signin:
                from .shared_completion import post
                receipt['sent'] = True
                data = await post(engine.provider, engine.model, payload, session_id=engine.session_id)
            else:
                from .frontier_runtime import generation_timeout
                client_timeout = timeout if timeout is not None else generation_timeout()
                async with httpx.AsyncClient(transport=transport, timeout=client_timeout, follow_redirects=False) as client:
                    from .raw_trace import install_http_capture
                    install_http_capture(client, provider=engine.provider.key)
                    receipt['sent'] = True
                    async with client.stream('POST', engine.provider.base_url.rstrip('/')+'/chat/completions',
                        headers={'Authorization':'Bearer '+engine.provider.api_key()},json=payload) as response:
                        if 400 <= response.status_code < 500 and response.status_code != 408:receipt['complete'] = True
                        response.raise_for_status()
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            body.extend(chunk)
                            if len(body) > 262_144:raise ValueError('Side response exceeds its size limit.')
                data = json.loads(body)
            choices = data.get('choices', []) if isinstance(data, dict) else []
            if (not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict)
                    or not isinstance(choices[0].get('finish_reason'), str) or not choices[0]['finish_reason']):
                raise ValueError('Side request completion is unconfirmed. Inspect local request state before retrying.')
            receipt['complete'] = True
        choice = choices[0];message = choice.get('message') or {}
        if (choice['finish_reason'] != 'stop' or message.get('tool_calls') or message.get('function_call')
                or message.get('refusal') or not isinstance(message.get('content'), str)):
            raise ValueError('Side response did not finish as a tool-free answer.')
        answer = message['content'].strip()
        if not answer or len(answer.encode()) > MAX_REPLY_BYTES:raise ValueError('Side answer is empty or too large.')
        usage = data.get('usage') if isinstance(data.get('usage'), dict) else {}
        if meter:meter.usage(usage)
        details = usage.get('prompt_tokens_details') or {}
        cached = details.get('cached_tokens') if isinstance(details, dict) else None
        if type(cached) is not int or cached < 0:cached = None
        return {'answer':answer,'model':str(data.get('model') or engine.model)[:200],
                'provider':engine.provider.key,'usage':usage,'cached_tokens':cached,
                'elapsed_s':round(time.monotonic()-started,3)}


class SideQuestion:
    def __init__(self, engine, workspace, *, completion=complete):
        self.engine,self.workspace,self.completion = engine,str(workspace),completion
        self.session_id,self.model = engine.session_id,engine.model
        self.backend,self.provider_key,self.endpoint = engine.backend,engine.provider.key,engine.provider.base_url
        self.task = None
        self.result = {'state':'empty','question':'','answer':''}

    def status(self):
        return {'session_id':self.session_id,'supported':supported(self.engine),
                'model':self.model,'provider':self.provider_key,**self.result}

    def start(self, question):
        if not isinstance(question,str) or not question.strip() or len(question)>8000 or '\0' in question:
            raise ValueError('Give a side question of at most 8,000 characters.')
        if self.task is not None and not self.task.done():raise ValueError('A side question is already running. Cancel it first.')
        payload = prefix(self.engine)
        payload['max_tokens']=output_limit(self.engine,payload['max_tokens'])
        request_engine=freeze(self.engine)
        payload['messages'].append({'role':'user','content':
            'Side question only. Answer from the supplied conversation. Tools are disabled. '
            'Do not continue or claim to change the main task. If evidence is missing, say so.\n\n'+question.strip()})
        self.result = {'state':'running','request_id':secrets.token_hex(8),'question':question.strip(),'answer':'',
                       'cache_note':'Lead prefix reused; cache hits are only known from server usage.'}
        self.task = asyncio.create_task(self._run(payload,request_engine))
        return self.status()

    async def _run(self, payload, request_engine):
        try:
            result = await self.completion(request_engine,payload)
            if (self.engine.session_id != self.session_id or self.engine.model != self.model
                    or self.engine.backend is not self.backend or self.engine.provider.key != self.provider_key
                    or self.engine.provider.base_url != self.endpoint):
                self.result.update(state='cancelled',answer='',error='The lead session or model changed.');return
            self.result.update(result,state='completed')
        except asyncio.CancelledError:
            self.result.update(state='cancelled',answer='',error='Side question cancelled. Local request state may need reconciliation.');raise
        except Exception as exc:
            self.result.update(state='failed',answer='',error='Side question failed ('+type(exc).__name__+'). '+
                (str(exc) if isinstance(exc,ValueError) else 'Inspect provider and local request state before retrying.'))

    async def cancel(self):
        if self.task is not None and not self.task.done():
            self.task.cancel()
            try:await self.task
            except asyncio.CancelledError:pass
        return self.status()
