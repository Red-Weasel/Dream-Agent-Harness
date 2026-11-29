"""Explicit cross-provider agents owned by the currently bound lead session."""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from claude_agent_sdk import tool

from .context import bound_context, err, ok

AGENT_TOOL_NAMES = frozenset({'agent_catalog', 'agent_start', 'agent_status',
                              'agent_message', 'agent_stop', 'agent_wait', 'plan_gate'})
_WORKING = frozenset({'queued', 'running'})
_WAIT_DEFAULT_MIN, _WAIT_MAX_MIN = 10, 30      # one call's wait; the model calls again to keep waiting
# DREAM-786: from this many seconds of an agent showing nothing, agent_wait says so in words. Not a limit: Dream
# stops no agent for being quiet; the model waiting for it decides.
_QUIET_SAID_S = 300
# DREAM-787: from this many seconds of a running verifier showing nothing at all, the model whose phase it checks may
# stop it (the gate then checks again, nothing counted). Before that, and while it shows work, it may not (DREAM-781).
_VERIFIER_STOP_S = 600
_QUIET_MEANS = ('either one long step (a long command, a long reply or file being written, a model thinking without '
                'showing it, a provider\'s usage limit being waited out) or a request that went silent and will not '
                'come back. Dream stops no agent for being quiet.')
def _gate_start() -> asyncio.Lock:
    """The lock that makes "look, start the verifier, record it" one step: one verifier per phase. It is kept on
    the running event loop: a lock made at import and first used in another loop raises instead of locking."""
    loop = asyncio.get_running_loop()
    lock = getattr(loop, '_dream_gate_start', None)
    if lock is None:
        lock = asyncio.Lock()
        loop._dream_gate_start = lock
    return lock
_ID = re.compile(r'[0-9a-f]{32}\Z')
_ID_SCHEMA = {'type': 'string', 'pattern': '^[0-9a-f]{32}$',
              'description': 'Stable 32 lowercase hexadecimal request ID; reuse only for the identical request.'}
_OWNER_GUIDANCE = ('Waiting for approval/input or interrupted work requires the owner to resolve '
                   'the agent card in Dream Agents. Report the pending question/error to the owner; '
                   'do not repeatedly poll, approve on their behalf, or silently replace the provider. '
                   'agent_stop stops this run without acknowledging or replaying uncertain actions.')


def _context():
    from ..core.backends.openai_compat import active_worker
    context = bound_context()
    if (context is None or context.bot is not None or context.session_agents is None
            or active_worker() is not None):
        raise ValueError('Agent tools require a live, explicitly bound owner lead session; unavailable to delegated workers.')
    return context


def _validate(args, *, allowed, required=()):
    if not isinstance(args, dict) or set(args) - set(allowed):
        raise ValueError('Unknown agent tool arguments.')
    if any(key not in args for key in required):
        raise ValueError('Missing required agent tool arguments: ' + ', '.join(required))


def _text(args, key, limit):
    value = args.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f'{key} must be nonempty text of at most {limit} characters.')
    return value


_LABEL_SCHEMA = {'type': 'string', 'minLength': 1, 'maxLength': 120,
                 'description': 'Optional. Your own label for this request; reuse it only to send the identical '
                                'request again. Left out, Dream makes one.'}


def _request_id(args, key, *within):
    """DREAM-784: the id a request runs under. It was a 32-character hexadecimal id the model had to invent, and
    an invented "plan-report-tool-1" was refused (live). Now it is the model's own label and optional: 32 lowercase
    hexadecimal characters are used as they are (as before); any other label is turned into an id, the same label
    in the same conversation (and, for a message, the same run) always into the same id, so sending the identical
    request again is still recognised; with no label Dream makes a new id."""
    import hashlib
    from uuid import uuid4
    value = args.get(key)
    if value is None:
        return uuid4().hex
    if not isinstance(value, str) or not value.strip() or len(value) > 120:
        raise ValueError(f'{key} is optional text of at most 120 characters (your own label for this request).')
    if _ID.fullmatch(value):
        return value
    scope = '\0'.join([str(_context().session_id), key, *within, value.strip()])
    return hashlib.sha256(scope.encode()).hexdigest()[:32]


def _identifier(args, key):
    value = args.get(key)
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError(f'{key} must be 32 lowercase hexadecimal characters.')
    return value


# What every start is answered with. An agent's result reaches the model by itself only while the model's turn is
# still running: nothing starts a turn for it. Told only that the result "is handed to this conversation", a model
# ends its turn with "I will report when it is done" and the owner waits until he types again.
STARTED_NOTE = ('Started. To use its result in this turn, call agent_wait with this run_id (carry on with your own '
                'work first if you have any). Nothing calls you back after your turn ends: a result that arrives '
                'then is given to you at your next turn only if that turn comes within two hours; while this '
                'conversation is open, agent_wait or agent_status reads it. If the owner is waiting for this '
                'agent\'s answer, wait for it before you finish.')


async def _dispatch(action: str, payload: dict[str, Any]):
    context = _context()
    result = await context.session_agents({'action': action, 'session_id': context.session_id, **payload})
    if action != 'agent_catalog':
        result = _summary(result)
    if action == 'session_agent_start':
        result['note'] = STARTED_NOTE
    return ok(json.dumps(result, ensure_ascii=False))


def _summary(row, *, include_events=False, event_limit=10):
    from ..bots.host import pending
    result = {key: row[key] for key in ('run_id', 'session_id', 'agent_session_id', 'name',
              'provider', 'model', 'effort', 'state', 'result', 'error', 'failure_kind',
              'usage', 'tool_count', 'quiet_s', 'permission', 'revision') if key in row}
    for key in ('result', 'error'):
        if isinstance(result.get(key), str) and len(result[key]) > 4096:
            result[key] = result[key][:4096]
            result[key + '_truncated'] = True
    frames = row.get('events', [])
    result['pending'] = [{key: frame[key] for key in ('id', 't', 'text', 'title', 'question', 'q', 'question_id',
                           'choices', 'options', 'state') if key in frame}
                         for frame in frames if pending(frame) or frame.get('t') == 'recovery'][-10:]
    if include_events:
        result['events'] = frames[-event_limit:]
    return result


@tool('agent_catalog',
      'List the owner’s saved agents (name, what each is for, its model and access), cross-provider agent choices, '
      'exact suggested model IDs, provenance and concise role templates. '
      'Pass agent (a saved agent’s name or id) or template_id to inspect its full instructions. '
      'Account access is unchecked until a request runs. Does not load models, sign in or contact providers. '
      'Use agent_start for Grok, Claude, Gemini or Codex workers instead of the same-provider task tool.',
      {'type': 'object', 'properties': {'template_id': {'type': 'string'},
                                        'agent': {'type': 'string', 'maxLength': 120}},
       'additionalProperties': False})
async def agent_catalog(args):
    try:
        _validate(args, allowed={'template_id', 'agent'})
        if 'template_id' in args and 'agent' in args:
            raise ValueError('Inspect one saved agent or one template at a time.')
        return await _dispatch('agent_catalog', args)
    except (ValueError, TypeError, KeyError, OSError) as exc:
        return err(str(exc))


@tool('agent_start',
      'Start an independent tool-using agent in this session workspace. Three ways to say which agent: `agent` (one '
      'of the owner’s saved agents, by name or id: it brings its own instructions, model, access, tools and skills, '
      'so provider and model may be left out), a template_id, or custom instructions (both need an explicit provider '
      'and exact model, unless Sandman is on: then leave both out and Dream picks the owner’s model for that kind '
      'of work). When the owner asks for an agent by name ("have the Verifier check this"), use `agent`. '
      'Read agent_catalog first. Supply a concrete task, assigned file scope and acceptance criteria. '
      'Returns immediately with a run_id. Carry on with your own work, then call agent_wait to get the result in '
      'this turn. Nothing calls you back after your turn ends (a result that arrives then is given to you at your '
      'next turn if that comes within two hours; while this conversation is open, agent_wait or agent_status '
      'reads it), so when the owner is waiting for the agent\'s answer, wait for it before you finish. '
      'agent_status shows progress at any time. '
      'request_id is optional: your own label for this request, reused only to send the identical request '
      'again. The run_id in the result is what agent_wait, agent_status, agent_message and agent_stop take. '
      'No fallback or model loading; permissions cannot exceed the owner. ' + _OWNER_GUIDANCE,
      {'type': 'object', 'properties': {
          'request_id': _LABEL_SCHEMA, 'provider': {'type': 'string'}, 'model': {'type': 'string'},
          'prompt': {'type': 'string', 'minLength': 1, 'maxLength': 100000},
          'agent': {'type': 'string', 'maxLength': 120},
          'template_id': {'type': 'string'}, 'instructions': {'type': 'string', 'maxLength': 16000},
          'name': {'type': 'string', 'maxLength': 60}, 'effort': {'type': 'string'},
          'permission': {'type': 'string', 'enum': ['plan', 'ask', 'accept-edits', 'auto']}},
       'required': ['prompt'], 'additionalProperties': False})
async def agent_start(args):
    try:
        _validate(args, allowed={'request_id', 'provider', 'model', 'prompt', 'template_id', 'agent',
                                'instructions', 'name', 'effort', 'permission'},
                  required=('prompt',))
        if 'agent' in args:
            return await _start_saved(args)
        routed = None
        if 'provider' not in args and 'model' not in args:
            # DREAM-794: Sandman routes. No model was named, so Dream picks which of the owner's models does
            # this kind of work, from his own list of helpers and their roles, and says which and why.
            routed = await _route(args)
            args = {**args, 'provider': routed['row']['provider'], 'model': routed['row']['model']}
            if 'effort' not in args and routed['row'].get('effort'):
                args['effort'] = routed['row']['effort']
        if 'provider' not in args or 'model' not in args:
            raise ValueError('Missing required agent tool arguments: provider, model '
                             '(or name one of the owner’s saved agents with `agent`).')
        from ..core.agent_templates import get_template
        from ..core.session_agents import SUPPORTED_PROVIDERS
        provider = _text(args, 'provider', 32)
        if provider not in SUPPORTED_PROVIDERS:
            raise ValueError('Unsupported provider; use agent_catalog for exact provider keys.')
        if ('template_id' in args) == ('instructions' in args):
            raise ValueError('Supply exactly one of agent, template_id or custom instructions.')
        template = get_template(args['template_id']) if 'template_id' in args else None
        payload = {'run_id': _request_id(args, 'request_id'), 'provider': provider,
                   'model': _text(args, 'model', 200), 'prompt': _text(args, 'prompt', 100000),
                   'name': _text(args, 'name', 60) if 'name' in args else (template['name'] if template else 'Custom agent'),
                   'instructions': template['instructions'] if template else _text(args, 'instructions', 16000)}
        for key in ('effort', 'permission'):
            if key in args:
                payload[key] = _text(args, key, 32)
        started = await _dispatch('session_agent_start', payload)
        if not routed:
            return started
        # Counted as a job only now that the agent was actually started.
        from ..core import sandman
        await asyncio.to_thread(sandman.record, 'task', routed['row'], {}, 'agent_start', _context().session_id, 'routed')
        return _said_route(started, routed)
    except (ValueError, TypeError, KeyError, OSError) as exc:
        return err(str(exc))


async def _route(args) -> dict:
    """DREAM-794: pick the owner's model for an agent the main model started without naming one. ValueError, in
    words the model can act on, when Sandman is off or no helper can take it."""
    from ..core import sandman
    if not await asyncio.to_thread(sandman.on):
        raise ValueError('Missing required agent tool arguments: provider, model (or name one of the owner’s saved '
                         'agents with `agent`). With Sandman on, both may be left out and Dream picks the '
                         'owner’s model for the kind of work; Sandman is off.')
    context = _context()
    try:
        lead = await context.session_agents({'action': 'lead_model', 'session_id': context.session_id})
        main = (lead['provider'], lead['model']) if lead.get('provider') and lead.get('model') else None
    except (ValueError, TypeError, KeyError, AttributeError):
        main = None
    work = sandman.TEMPLATE_WORK.get(str(args.get('template_id') or ''), 'anything')
    row, why, passed = await asyncio.to_thread(lambda: sandman.route(work, main=main))
    if row is None:
        skipped = ('; '.join(passed[:4]) + '. ') if passed else ''
        raise ValueError('Sandman has no other model to give this to right now. ' + skipped + 'Do the work yourself, '
                         'or name a provider and model, or one of the owner’s saved agents with `agent`.')
    return {'row': row, 'why': why, 'work': work}


def _said_route(started: dict, routed: dict) -> dict:
    """The start's own answer, with who was chosen and why put first, for the model and the owner to read."""
    row = routed['row']
    note = f"Sandman gave this to {row['provider_label']} · {row['model_label']}: {routed['why']}."
    content = list(started.get('content') or [])
    for index, block in enumerate(content):
        if isinstance(block, dict) and block.get('type') == 'text':
            try:
                body = json.loads(block.get('text') or '')
            except ValueError:
                body = None
            text = (json.dumps({'sandman': note, **body}, ensure_ascii=False) if isinstance(body, dict)
                    else f"{note}\n{block.get('text', '')}")
            content[index] = {**block, 'text': text}
            break
    return {**started, 'content': content}


async def _start_saved(args):
    """agent_start with `agent` (DREAM-780): the owner's saved agent, as he saved it. The model may give this one
    run another model (provider and model together), an effort, or a tighter permission; it cannot rewrite the
    agent's instructions, tools or skills, and the host still caps the permission at the owner's current mode."""
    if 'template_id' in args or 'instructions' in args:
        raise ValueError('Supply exactly one of agent, template_id or custom instructions.')
    if ('provider' in args) != ('model' in args):
        raise ValueError('To run a saved agent on another model give provider and model together; '
                         'leave both out to use the agent’s own.')
    from ..core.session_agents import SUPPORTED_PROVIDERS
    from ..gui.dream_agents import DefinitionStore, find_agent, validate_definition
    data = await asyncio.to_thread(DefinitionStore().read)
    saved = dict(find_agent(_text(args, 'agent', 120), data['definitions']))
    if 'provider' in args:
        provider = _text(args, 'provider', 32)
        if provider not in SUPPORTED_PROVIDERS:
            raise ValueError('Unsupported provider; use agent_catalog for exact provider keys.')
        saved.update(provider=provider, model=_text(args, 'model', 200), effort=None)
    if 'effort' in args:
        if not saved['provider']:
            raise ValueError('This saved agent runs on the main conversation’s model; give provider and model to '
                             'choose an effort for it.')
        saved['effort'] = _text(args, 'effort', 32)
    saved = validate_definition(saved)
    payload = {'run_id': _request_id(args, 'request_id'), 'provider': saved['provider'], 'model': saved['model'],
               'prompt': _text(args, 'prompt', 100000),
               'name': _text(args, 'name', 60) if 'name' in args else saved['name'][:60],
               'instructions': saved['instructions']}
    if saved['effort'] is not None:
        payload['effort'] = saved['effort']
    permission = saved['permission']
    if 'permission' in args:
        order = ('plan', 'ask', 'accept-edits', 'auto')
        permission = _text(args, 'permission', 32)
        if permission not in order:
            raise ValueError('permission must be one of: ' + ', '.join(order))
        if saved['permission'] and order.index(permission) > order.index(saved['permission']):
            raise ValueError(f"The owner saved this agent with {saved['permission']} access; a run may be given "
                             'less, never more. Leave permission out, or ask the owner to change the agent.')
    if permission:
        payload['permission'] = permission
    for key in ('tools_off', 'skills'):
        if saved[key]:
            payload[key] = list(saved[key])
    return await _dispatch('session_agent_start', payload)


@tool('agent_status',
      'Read this session’s agent runs, progress, results, errors and pending questions. Optional run_id selects one run. '
      'Optional wait_seconds waits at most 30 seconds for active work; expiry reports running, never cancels generation. '
      'Default is a compact summary; include_events opts into the latest bounded event records. '
      'No model call or automatic retry. ' + _OWNER_GUIDANCE,
      {'type': 'object', 'properties': {'run_id': _ID_SCHEMA,
          'wait_seconds': {'type': 'number', 'minimum': 0, 'maximum': 30},
          'include_events': {'type': 'boolean'}, 'event_limit': {'type': 'integer', 'minimum': 1, 'maximum': 20}},
       'additionalProperties': False})
async def agent_status(args):
    try:
        _validate(args, allowed={'run_id', 'wait_seconds', 'include_events', 'event_limit'})
        context = _context()
        run_id = _identifier(args, 'run_id') if 'run_id' in args else None
        wait = args.get('wait_seconds', 0)
        include = args.get('include_events', False)
        limit = args.get('event_limit', 10)
        if type(wait) not in (int, float) or not 0 <= wait <= 30:
            raise ValueError('wait_seconds must be between 0 and 30.')
        if type(include) is not bool or type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError('include_events must be boolean and event_limit between 1 and 20.')
        deadline = asyncio.get_running_loop().time() + wait
        while True:
            result = await context.session_agents({'action': 'session_agent_status', 'session_id': context.session_id})
            rows = result['runs']
            if run_id is not None:
                rows = [row for row in rows if row['run_id'] == run_id]
                if not rows:
                    raise ValueError('Agent run not found in this owner session.')
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0 or not rows or any(row.get('state') not in {'queued', 'running'} for row in rows):
                break
            await asyncio.sleep(min(.25, remaining))
        summarized = [_summary(row, include_events=include, event_limit=limit) for row in rows]
        result = summarized[0] if run_id is not None else {'runs': summarized}
        return ok(json.dumps({'status': result, 'owner_action_guidance': _OWNER_GUIDANCE}, ensure_ascii=False))
    except (ValueError, TypeError, KeyError, OSError) as exc:
        return err(str(exc))


@tool('agent_message',
      'Continue one existing session agent with a concrete follow-up. message_id is optional: your own label, '
      'reused only to send the identical message again. '
      'Does not answer owner approvals or resume interrupted work. ' + _OWNER_GUIDANCE,
      {'type': 'object', 'properties': {'run_id': _ID_SCHEMA, 'message_id': _LABEL_SCHEMA,
                                       'prompt': {'type': 'string', 'minLength': 1, 'maxLength': 100000}},
       'required': ['run_id', 'prompt'], 'additionalProperties': False})
async def agent_message(args):
    try:
        _validate(args, allowed={'run_id', 'message_id', 'prompt'}, required=('run_id', 'prompt'))
        await _not_a_gate(_context(), _identifier(args, 'run_id'))
        return await _dispatch('session_agent_message', {
            'run_id': _identifier(args, 'run_id'),
            'message_id': _request_id(args, 'message_id', _identifier(args, 'run_id')),
            'prompt': _text(args, 'prompt', 100000)})
    except (ValueError, TypeError, KeyError, OSError) as exc:
        return err(str(exc))


@tool('agent_stop',
      'Stop one agent owned by this session, including queued or waiting work. Does not stop the parent or other agents. '
      'A verifier checking one of your phases only after it has shown nothing for ten minutes. '
      'Keeps results and unresolved action receipts; does not replay or acknowledge effects.',
      {'type': 'object', 'properties': {'run_id': _ID_SCHEMA}, 'required': ['run_id'], 'additionalProperties': False})
async def agent_stop(args):
    try:
        _validate(args, allowed={'run_id'}, required=('run_id',))
        context, run_id = _context(), _identifier(args, 'run_id')
        if await _is_gate(context, run_id):
            # DREAM-787: a verifier is not stopped by the model whose work it checks (DREAM-781), except one that is
            # running and has shown nothing at all for _VERIFIER_STOP_S: that one may have a request that went
            # silent, and without this only the owner could set the build going again. The host's own count decides.
            status = await context.session_agents({'action': 'session_agent_status',
                                                   'session_id': context.session_id})
            row = next((item for item in status['runs'] if item.get('run_id') == run_id), {})
            quiet = row.get('quiet_s')
            if not (row.get('state') == 'running' and type(quiet) is int and quiet >= _VERIFIER_STOP_S):
                raise ValueError(
                    'That agent is the verifier checking one of your phases. It is not sent messages or stopped by '
                    'the model whose work it checks: its verdict comes from its own check. Call plan_gate for '
                    f'the phase to wait for it. Only a verifier that is running and has shown nothing at all for '
                    f'{_VERIFIER_STOP_S // 60} minutes (quiet_s {_VERIFIER_STOP_S} or more) is yours to stop. The '
                    'owner can stop it in Dream Agents.')
        return await _dispatch('session_agent_stop', {'run_id': run_id})
    except (ValueError, TypeError, KeyError, OSError) as exc:
        return err(str(exc))


async def _watch(context, run_ids, minutes):
    """Wait until one of `run_ids` (None: every run of this session) is no longer working, the wait is over, or
    the owner has sent a message. -> (this session's rows for those runs, whether the owner is waiting)."""
    deadline = asyncio.get_running_loop().time() + minutes * 60
    while True:
        # `waiting_for`: this conversation reads these runs' results itself, so the host does not also hand them
        # to it as a note (it would get every result twice)
        status = await context.session_agents({'action': 'session_agent_status', 'session_id': context.session_id,
                                               'waiting_for': 'all' if run_ids is None else list(run_ids)})
        rows = [row for row in status['runs'] if run_ids is None or row['run_id'] in run_ids]
        if run_ids is not None:
            missing = [i for i in run_ids if i not in {row['run_id'] for row in rows}]
            if missing:
                raise ValueError('Agent run not found in this owner session: ' + missing[0])
        if not rows or any(row.get('state') not in _WORKING for row in rows):
            return rows, False
        try:
            owner = await context.session_agents({'action': 'owner_waiting', 'session_id': context.session_id})
        except (ValueError, TypeError, KeyError):
            owner = {}
        if isinstance(owner, dict) and owner.get('waiting'):
            return rows, True
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return rows, False
        await asyncio.sleep(min(1.0, remaining))


async def _whole(context, row, every=False):
    """One ended run with its whole last reply (the status row carries a bounded preview). `every`: its last few
    replies too, oldest first, for the gate (never shown to the model as a list)."""
    result = await context.session_agents({'action': 'session_agent_result', 'session_id': context.session_id,
                                           'run_id': row['run_id']})
    summary = _summary(row)
    summary['result'] = result.get('result', '') if isinstance(result, dict) else ''
    summary.pop('result_truncated', None)
    if every:
        said = result.get('replies') if isinstance(result, dict) else None
        summary['replies'] = [text for text in said if isinstance(text, str)] if isinstance(said, list) else []
    return summary


def _minutes(args):
    minutes = args.get('minutes', _WAIT_DEFAULT_MIN)
    if isinstance(minutes, str):                # a model sometimes sends the number as text
        try:
            minutes = float(minutes.strip())
        except ValueError:
            minutes = None
    if type(minutes) not in (int, float) or minutes != minutes or not 0 < minutes <= _WAIT_MAX_MIN:
        raise ValueError(f'minutes must be more than 0 and at most {_WAIT_MAX_MIN}.')
    return minutes


@tool('agent_wait',
      'Wait for agents you started. Returns as soon as one of them finishes, fails, stops or needs the owner, with '
      'the WHOLE result of each one that has ended (agent_status shows only a preview), and says which are still '
      'working. Optional run_ids chooses which agents to wait for (default: all of this session\'s); optional '
      f'minutes is how long this one call waits (default {_WAIT_DEFAULT_MIN}, at most {_WAIT_MAX_MIN}). When the '
      'wait ends with agents still working, call it again: waiting is part of the work, not a reason to stop or to '
      'do their task yourself. quiet_s, when shown, is how long a working agent has shown nothing. '
      'It returns at once when the owner sends a message. ' + _OWNER_GUIDANCE,
      {'type': 'object', 'properties': {
          'run_ids': {'type': 'array', 'items': _ID_SCHEMA, 'maxItems': 64},
          'minutes': {'type': ['number', 'string'], 'exclusiveMinimum': 0, 'maximum': _WAIT_MAX_MIN}},
       'additionalProperties': False})
async def agent_wait(args):
    try:
        _validate(args, allowed={'run_ids', 'minutes'})
        context = _context()
        run_ids = args.get('run_ids')
        if run_ids is not None:
            if not isinstance(run_ids, list) or not run_ids or len(run_ids) > 64:
                raise ValueError('run_ids must list 1 to 64 agent runs.')
            for value in run_ids:
                if not isinstance(value, str) or not _ID.fullmatch(value):
                    raise ValueError('run_ids must be 32 lowercase hexadecimal characters each.')
        minutes = _minutes(args)
        earlier = []
        if run_ids is None:
            # No runs named: wait for the agents working now. Ones that ended before this call are listed by name,
            # not handed back whole every time (name a run to read its whole result).
            status = await context.session_agents({'action': 'session_agent_status',
                                                   'session_id': context.session_id})
            run_ids = [row['run_id'] for row in status['runs'] if row.get('state') in _WORKING]
            earlier = [{key: row.get(key) for key in ('run_id', 'name', 'state')}
                       for row in status['runs'] if row.get('state') not in _WORKING]
            if not run_ids:
                return ok(json.dumps({'finished': [], 'still_working': [], 'ended_earlier': earlier,
                                      'owner_message_waiting': False,
                                      'note': ('No agent is working now.' + (' Name a run in run_ids to read its '
                                               'whole result.' if earlier else ' None has been started in this '
                                               'session.'))}, ensure_ascii=False))
        rows, owner = await _watch(context, run_ids, minutes)
        ended = [row for row in rows if row.get('state') not in _WORKING]
        finished = [await _whole(context, row) for row in ended]
        told = [row['run_id'] for row in ended if row.get('state') in ('completed', 'failed')]
        if told:
            await context.session_agents({'action': 'session_agent_seen', 'session_id': context.session_id,
                                          'run_ids': told})
        working = [{key: row.get(key) for key in ('run_id', 'name', 'state', 'tool_count', 'quiet_s') if key in row}
                   for row in rows if row.get('state') in _WORKING]
        if owner:
            note = 'The owner has sent a message: read and answer it before waiting again.'
        elif working and not finished:
            note = 'Still working. Call agent_wait again to keep waiting; do not take over their tasks.'
        elif working:
            note = 'Read the results above, then call agent_wait again for the agents still working.'
        else:
            note = 'Every agent waited for has ended.'
        quiet = [row for row in working if type(row.get('quiet_s')) is int and row['quiet_s'] >= _QUIET_SAID_S]
        if quiet and not owner:
            # DREAM-786: said as it is, for the model to judge. Nothing is stopped for it.
            def named(rows):
                return ', '.join(f'"{row.get("name") or row["run_id"]}" for {row["quiet_s"] // 60} min' for row in rows)
            checking = set()
            for row in quiet:
                try:
                    if await _is_gate(context, row['run_id']):
                        checking.add(row['run_id'])
                except (ValueError, OSError):
                    pass                        # an unreadable gate record: agent_stop itself says so
            mine = [row for row in quiet if row['run_id'] not in checking]
            theirs = [row for row in quiet if row['run_id'] in checking]
            note += (' quiet_s is how long a working agent has shown nothing at all (no text, no tool call) since '
                     'it was last given work: ' + _QUIET_MEANS)
            if mine:
                note += (f' Quiet now: {named(mine)}. You decide: if one stays quiet across another wait and its '
                         'task has no step that long, agent_stop it and start it again with agent_start: the same '
                         'task, and no request_id or a new one (the old one gives you back the stopped run). The '
                         'files it wrote stay as they are.')
            if theirs:
                note += (f' Quiet now, and checking one of your phases: {named(theirs)}. Call plan_gate for its '
                         f'phase to wait for it. A verifier is yours to stop only after it has shown nothing for '
                         f'{_VERIFIER_STOP_S // 60} minutes (then agent_stop it and call plan_gate for its phase '
                         'again); the owner can stop it in Dream Agents.')
        return ok(json.dumps({'finished': finished, 'still_working': working, 'ended_earlier': earlier,
                              'owner_message_waiting': owner,
                              'note': note, 'owner_action_guidance': _OWNER_GUIDANCE}, ensure_ascii=False))
    except (ValueError, TypeError, KeyError, OSError) as exc:
        return err(str(exc))


async def _is_gate(context, run_id):
    """Whether `run_id` is the verifier of a phase of this conversation's gated plan (checking, or having ruled)."""
    from ..core import build_pipeline, plan_store

    def checking():
        try:
            path = plan_store.plan_path(context.workspace, context.session_id)
        except (OSError, ValueError):
            return False
        if path is None:
            return False
        record = build_pipeline.load(path)
        # the verifier of any phase of this plan, while it checks and after it has ruled: neither messaged nor
        # stopped by the model whose work it checked
        return record['gated'] and any(attempt.get('run_id') == run_id
                                       for row in record['phases'].values() for attempt in row['attempts'])
    return bool(await asyncio.to_thread(checking))


async def _not_a_gate(context, run_id):
    """DREAM-781: the verifier checking a phase is not sent messages by the model whose work it is checking. Its
    verdict is recorded from its own report; a builder that could talk to it could talk it into a pass."""
    if await _is_gate(context, run_id):
        raise ValueError('That agent is the verifier checking one of your phases. It is not sent messages or '
                         'stopped by the model whose work it checks: its verdict comes from its own check. Call '
                         'plan_gate for the phase to wait for it. The owner can stop it in Dream Agents.')


def _plan_file(context):
    from ..core import plan_store
    path = plan_store.plan_path(context.workspace, context.session_id)
    if path is None:
        raise ValueError('There is no plan yet. Save one with update_plan(gated: true) first.')
    return path


async def _verifier(context, main, mode=None, another=None, named=''):
    """The agent that checks a phase: the owner's saved Verifier (as he edited it), else the ready-made one. Whatever
    was saved, it is started with its file-editing tools off: it runs the checks, it does not change the work.
    Its access is the saved one (the conversation's own by default), because a read-only agent cannot run a
    command in Dream and a verifier that cannot run the tests verifies nothing. With Sandman on and a saved
    Verifier that has no model of its own, it runs on another maker's model when one of the owner's helpers can: a
    check is worth most from a different maker than the model that did the work.
    `another`: this gate keeps failing, and these are the verifiers that failed it. With Sandman on the check then
    goes to a model that has not checked it yet, where the owner has one that is at least as strong as the one
    that has been checking (his word, 2026-11-28: bring in a better model and keep trying), whatever model the
    saved Verifier names. With none, the same verifier checks again.
    -> (payload fields, who it is, for the record)."""
    from ..core.agent_templates import get_template
    from ..gui.dream_agents import DefinitionStore, validate_definition
    definitions = (await asyncio.to_thread(DefinitionStore().read))['definitions']
    saved = None
    if named:
        # DREAM-785: the phase names who checks it. Gone since the plan was saved: the Verifier checks instead
        # (a build is not stopped for a deleted agent).
        try:
            from ..gui.dream_agents import find_agent
            saved = find_agent(named, definitions)
        except ValueError:
            saved = None
    if saved is None:
        saved = next((d for d in definitions if d['id'] == 'verifier'), None)
    if saved is None:
        template = get_template('verifier')
        saved = {'name': template['name'], 'instructions': template['instructions'], 'provider': '', 'model': '',
                 'effort': None, 'tools_off': [], 'skills': [], 'permission': ''}
    else:
        saved = validate_definition(saved)
    provider, model = saved['provider'], saved['model']
    if not provider or another:
        try:
            from ..core import sandman
            if sandman.on():
                ordered, _ = await asyncio.to_thread(lambda: sandman.candidates('verify', main=main))
                usable = [c for c in ordered if c.get('provider') and c.get('model')]
                picked = usable[0] if usable and not provider else None
                if another:
                    # A model that has not failed this gate yet, strongest first, and never a weaker one than the
                    # model that has been checking: failing three times must not buy an easier check.
                    level = {'small': 0, 'mid': 1, 'strong': 2}

                    def rank(row):
                        return level[sandman.strength(row['provider'], row['model'])]
                    now = ({'provider': provider, 'model': model} if provider else picked
                           or ({'provider': main[0], 'model': main[1]} if main else None))
                    fresh = sorted((c for c in usable
                                    if not any(str(by).endswith(' · ' + c['model']) for by in another)),
                                   key=lambda c: -rank(c))             # Sandman's own order within one level
                    if fresh and (now is None or rank(fresh[0]) >= rank(now)):
                        picked = fresh[0]
                if picked:
                    provider, model = picked['provider'], picked['model']
        except Exception:
            # no helper to borrow: the saved Verifier's own model, else the main conversation's, checks
            provider, model = saved['provider'], saved['model']
    fields = {'provider': provider, 'model': model, 'name': saved['name'][:60],
              'instructions': saved['instructions'], 'context': 'none',
              'tools_off': sorted({*saved['tools_off'], 'edit'})}
    # Its access is the saved one when that is BELOW the conversation's (the owner wants its commands asked about,
    # say). Saved 'plan' could run no check, and saved access above the conversation's is not something an agent
    # may have (the host refuses it): in both cases, and when the conversation's mode is not known, no access is
    # sent and the host gives it the conversation's own.
    order = ('plan', 'ask', 'accept-edits', 'auto')
    if (saved['permission'] in order[1:] and mode in order
            and order.index(saved['permission']) < order.index(mode)):
        fields['permission'] = saved['permission']
    if saved['effort'] is not None and provider == saved['provider']:
        fields['effort'] = saved['effort']
    if saved['skills']:
        fields['skills'] = list(saved['skills'])
    return fields, saved['name'] + (f' · {model}' if model else '')


async def _start_gate(context, path, name, evidence, files):
    """Start the one verifier for phase `name`, unless one is already checking it. -> (run_id, row). Held under a
    lock from the look to the record, so two calls for a phase at once start one verifier, not two."""
    from uuid import uuid4
    from ..core import build_pipeline, gate_evidence
    from . import project
    async with _gate_start():
        _, row = await asyncio.to_thread(build_pipeline.phase, path, name)
        run_id = build_pipeline.pending_run(row)
        if run_id is not None:
            pending_files = (row['attempts'][-1].get('manifest') or {}).get('files', {})
            if files is not None and files != sorted(pending_files):
                raise ValueError('A verifier is already checking another file list. Omit files to get its verdict.')
            return run_id, row
        stale = await asyncio.to_thread(build_pipeline.stale_pass, context.workspace, row)
        prior = build_pipeline.pass_manifest(row)
        if row['state'] == 'passed' and not stale and (files is None or files == sorted(prior['files'])):
            return None, row
        if files is None:
            raise ValueError('To start a fresh verifier, pass files: all workspace-relative files material to '
                             'the acceptance checks (use [] only if there are none).'
                             + (f' Earlier PASS is stale: {stale}' if stale else ''))
        try:
            lead = await context.session_agents({'action': 'lead_model', 'session_id': context.session_id})
            main = (lead['provider'], lead['model']) if lead.get('provider') and lead.get('model') else None
            mode = lead.get('mode')
        except (ValueError, TypeError, KeyError, AttributeError):
            main, mode = None, None
        failed_by = [a.get('by') for a in row['attempts'] if a.get('verdict') == 'fail']
        fields, who = await _verifier(
            context, main, mode, failed_by if len(failed_by) >= build_pipeline.RETHINK_AFTER else None,
            row.get('verifier') or '')
        title = ''
        try:
            first = (await asyncio.to_thread(project.read_plan, path)).splitlines()[:1]
            title = first[0].removeprefix('# Plan').lstrip(': ').strip() if first else ''
        except OSError:
            pass
        run_id = uuid4().hex
        manifest = await asyncio.to_thread(gate_evidence.capture, context.workspace, files)
        if not row['started']:
            # Freeze the checks before launching (DREAM-784), but not on an invalid file list.
            row = await asyncio.to_thread(build_pipeline.start, path, name)
        task = build_pipeline.verifier_task(title, name, row['acceptance'], evidence, row, files)
        started = await context.session_agents({'action': 'session_agent_start', 'session_id': context.session_id,
                                                'run_id': run_id, 'prompt': task, **fields})
        if not isinstance(started, dict) or started.get('run_id') != run_id:
            raise ValueError('The verifier could not be started; nothing was recorded against the gate.')
        row = await asyncio.to_thread(build_pipeline.begin, path, name, run_id, who, manifest)
        return run_id, row


@tool('plan_gate',
      'Send one finished phase of a gated plan (update_plan with gated: true) to its verifier and get the verdict. '
      'Dream starts a Verifier agent that did none of the work and has no file-editing tools, gives it the phase\'s '
      'acceptance checks as they were written before the work plus your `evidence` (where the work is: files, '
      'commands, how to run it). To start a fresh check, pass `files`: workspace-relative regular files material '
      'to the verdict, or [] only for checks with no workspace files. Dream binds PASS to their fingerprints. '
      'Omit files when polling a running verifier. Only a current recorded PASS '
      'lets update_plan mark the phase done. On FAIL: fix what it found (send the findings to the builder with '
      'agent_message, or start a fix), then call plan_gate for the phase again. After three fails at one gate '
      'the note tells you to step back and rethink before the next try, and another model checks it where the '
      'owner has one; fails never stop the build. The verifier is not yours to message, nor to stop unless it has shown '
      'nothing for ten minutes. '
      f'Optional minutes is how long this call waits (default {_WAIT_DEFAULT_MIN}, at most {_WAIT_MAX_MIN}); call '
      'it again to keep waiting for the same verifier. ' + _OWNER_GUIDANCE,
      {'type': 'object', 'properties': {
          'phase': {'type': 'string', 'minLength': 1, 'maxLength': 300},
          'evidence': {'type': 'string', 'maxLength': 8000},
          'files': {'type': 'array', 'items': {'type': 'string', 'maxLength': 1024}, 'maxItems': 128},
          'minutes': {'type': ['number', 'string'], 'exclusiveMinimum': 0, 'maximum': _WAIT_MAX_MIN}},
       'required': ['phase'], 'additionalProperties': False})
async def plan_gate(args):
    try:
        _validate(args, allowed={'phase', 'evidence', 'files', 'minutes'}, required=('phase',))
        from ..core import build_pipeline, gate_evidence
        context = _context()
        asked = _text(args, 'phase', 300).strip()
        evidence = args.get('evidence', '')
        if not isinstance(evidence, str) or len(evidence) > 8000:
            raise ValueError('evidence must be text of at most 8000 characters.')
        minutes = _minutes(args)
        path = await asyncio.to_thread(_plan_file, context)
        # the phase by the name the plan records it under (a caller may have tidied the spaces in it)
        name, _ = await asyncio.to_thread(build_pipeline.phase, path, asked)
        files = gate_evidence.paths(args['files']) if 'files' in args else None
        run_id, row = await _start_gate(context, path, name, evidence, files)
        if run_id is None:              # already passed: no second verifier
            return ok(json.dumps({'phase': name, 'verdict': 'PASS', 'note': 'This phase has already passed its '
                                  'gate. Mark it done with a summary (update_plan), then start the next phase.'}))
        from . import project
        await asyncio.to_thread(project.show_gates, context, path) if hasattr(project, 'show_gates') else None
        status = await context.session_agents({'action': 'session_agent_status', 'session_id': context.session_id})
        if not any(row_['run_id'] == run_id for row_ in status['runs']):
            # The verifier this gate was waiting on no longer exists (its records were lost): no verdict, nothing
            # counted, and the gate can be tried again instead of waiting for ever.
            await asyncio.to_thread(lambda: build_pipeline.record(path, name, run_id, '', ended='lost'))
            await asyncio.to_thread(project.show_gates, context, path) if hasattr(project, 'show_gates') else None
            return ok(json.dumps({'phase': name, 'verdict': None, 'verifier_run_id': run_id, 'state': 'lost',
                                  'note': 'The verifier that was checking this phase is gone, so nothing was '
                                          'counted for or against the gate. Call plan_gate for this phase again to '
                                          'run the check again.'}, ensure_ascii=False))
        rows, owner = await _watch(context, [run_id], minutes)
        state = rows[0].get('state') if rows else 'interrupted'
        if state in _WORKING:
            quiet = rows[0].get('quiet_s')
            quiet = quiet if type(quiet) is int else None
            note = ('The owner has sent a message: read and answer it, then call plan_gate for this phase again.'
                    if owner else 'The verifier is still checking. Call plan_gate for this phase again to keep '
                                  'waiting; do not mark the phase done.')
            if not owner and quiet is not None and quiet >= _QUIET_SAID_S:
                # DREAM-786: the fact, as agent_wait gives it. A verifier is not the builder's to stop (DREAM-781).
                note += (f' It has shown nothing at all for {quiet // 60} min (quiet_s): ' + _QUIET_MEANS + (
                    ' You decide: if its check has no step that long, agent_stop it (verifier_run_id) and call '
                    'plan_gate for this phase again. A FAIL it had already written still counts; otherwise '
                    'nothing is counted and the check runs again.' if quiet >= _VERIFIER_STOP_S else
                    f' A verifier is yours to stop only after {_VERIFIER_STOP_S // 60} minutes of nothing; the '
                    'owner can stop it in Dream Agents.'))
            return ok(json.dumps({'phase': name, 'verdict': None, 'verifier_run_id': run_id, 'state': state,
                                  **({'quiet_s': quiet} if quiet is not None else {}),
                                  'owner_message_waiting': owner, 'note': note}, ensure_ascii=False))
        if state in ('waiting_for_approval', 'waiting_for_input'):
            return ok(json.dumps({'phase': name, 'verdict': None, 'verifier_run_id': run_id, 'state': state,
                                  'pending': _summary(rows[0])['pending'],
                                  'note': 'The verifier is waiting for the owner. ' + _OWNER_GUIDANCE},
                                 ensure_ascii=False))
        whole = await _whole(context, rows[0], every=True)
        # The verdict is the verifier's last reply that gives one. A later reply without a verdict (its answer to a
        # message someone sent it) does not unsay it: read as the report, it left the gate with no verdict and the
        # FAIL uncounted.
        report = (next((text for text in reversed(whole.pop('replies', [])) if build_pipeline.parse_verdict(text)), None)
                  or whole.get('result') or '')
        row = await asyncio.to_thread(build_pipeline.record, path, name, run_id, report, ended=state,
                                      workspace=context.workspace)
        await context.session_agents({'action': 'session_agent_seen', 'session_id': context.session_id,
                                      'run_ids': [run_id]})
        await asyncio.to_thread(project.show_gates, context, path) if hasattr(project, 'show_gates') else None
        fails = build_pipeline.fails(row)
        if row['state'] == 'passed':
            verdict, note = 'PASS', ('The gate passed. Mark this phase done with a summary (update_plan), then start '
                                     'the next phase. After the last phase: check the whole against the goal, then '
                                     'report each gate\'s verdict.')
        elif row['state'] == 'failed' and fails >= build_pipeline.RETHINK_AFTER:
            verdict, note = 'FAIL', (f'Fail {fails} at this gate. ' + build_pipeline.RETHINK + ' Do not change the '
                                     'acceptance checks and do not mark the phase done. ' + build_pipeline.WRONG_CHECK)
        elif row['state'] == 'failed':
            verdict, note = 'FAIL', (f'Fail {fails} at this gate. Fix exactly what the '
                                     'verifier found, and its cause: send the findings to the builder '
                                     '(agent_message) or start a fix. Then call plan_gate for this phase again. Do '
                                     'not change the acceptance checks and do not mark the phase done. '
                                     + build_pipeline.WRONG_CHECK)
        elif why := row['attempts'][-1].get('evidence_error'):
            verdict, note = None, (f'The verifier reported PASS, but this check cannot be used: {why} '
                                   'Call plan_gate again with files once the work is stable.')
        else:
            verdict, note = None, ('The verifier ended without a verdict (' + str(state) + '), so nothing was counted '
                                   'for or against the gate. Call plan_gate for this phase again to run the check '
                                   'again.' + (' Its error: ' + str(whole.get('error'))[:600] if whole.get('error') else ''))
        return ok(json.dumps({'phase': name, 'verdict': verdict, 'verifier': rows[0].get('name'),
                              'verifier_model': rows[0].get('model'), 'verifier_run_id': run_id,
                              'report': report, 'note': note}, ensure_ascii=False))
    except (ValueError, TypeError, KeyError, OSError) as exc:
        return err(str(exc))


AGENT_TOOLS = [agent_catalog, agent_start, agent_status, agent_message, agent_stop, agent_wait, plan_gate]
