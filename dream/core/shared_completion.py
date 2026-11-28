"""One isolated request through an explicitly selected shared-account transport."""
from __future__ import annotations

import asyncio

PROVIDERS = frozenset({'anthropic', 'codex', 'grok', 'gemini', 'antigravity', 'copilot'})


def selected(engine):
    return bool(getattr(engine, 'shared_signin', False) and engine.provider.key in PROVIDERS)


async def post(provider, model, payload, *, session_id):
    from .backends.direct import make_transport
    transport = make_transport(provider, model, session_id=session_id)
    try:
        await transport.open()
        response = await transport.post(payload)
        if response.status_code // 100 != 2:
            raise ValueError('The shared account request did not succeed. No alternate provider was used.')
        if len(response.text.encode('utf-8')) > 262144:
            raise ValueError('The shared account response exceeds its size limit.')
        data = response.json()
        if not isinstance(data, dict) or data.get('error'):
            raise ValueError('The shared account returned an invalid response.')
        return data
    finally:
        await asyncio.wait_for(transport.aclose(), timeout=5)
