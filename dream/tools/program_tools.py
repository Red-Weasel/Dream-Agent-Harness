"""Explicit, session-owned JavaScript tool orchestration."""
from __future__ import annotations

import json

from claude_agent_sdk import tool

from ..core.tool_program import validate_request
from .context import bound_context, err, ok

PROGRAM_TOOL_NAMES = frozenset({'program_execute'})


@tool('program_execute',
      'Run bounded JavaScript orchestration over an explicit list of exact tool names. '
      'Use await tools.call(name, arguments) for full JSON tool results and text(value) for selected final output. '
      'Inspect discovered schemas first. Calls retain normal session permissions and approvals. '
      'Default serial; concurrency up to 4 overlaps only trusted read-only tools. '
      'No recursive wrappers, agent/session controls, automatic retry or replay. '
      'Supported on the shared HTTP/local dispatcher; native CLI/SDK callers without scoped identity use direct tools. '
      'Returns selected output and compact call receipts; raw child results stay outside model context.',
      {'type': 'object', 'properties': {
          'code': {'type': 'string', 'minLength': 1, 'maxLength': 65536},
          'tools': {'type': 'array', 'minItems': 1, 'maxItems': 32, 'uniqueItems': True,
                    'items': {'type': 'string', 'minLength': 1, 'maxLength': 256}},
          'max_calls': {'type': 'integer', 'minimum': 1, 'maximum': 64},
          'concurrency': {'type': 'integer', 'minimum': 1, 'maximum': 4}},
       'required': ['code', 'tools'], 'additionalProperties': False})
async def program_execute(args):
    try:
        validate_request(args)
        context = bound_context()
        callback = getattr(context, 'program_executor', None)
        if context is None or not callable(callback):
            raise ValueError('Program execution requires an explicitly bound owning session and supported caller identity.')
        result = await callback(args)
        response = ok(json.dumps(result, ensure_ascii=False))
        if result.get('status') != 'completed':
            response['is_error'] = True
        return response
    except (ValueError, TypeError, KeyError, OSError) as exc:
        return err(str(exc))


PROGRAM_TOOLS = [program_execute]
