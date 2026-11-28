"""Bounded cached JSON Schema validation before a tool is invoked.

Schemas are normalized by the caller. Errors never include argument values.
External references cannot be retrieved; local schema references remain usable.
"""
from __future__ import annotations

from functools import lru_cache
import asyncio
import json
from pathlib import Path
import sys
from typing import Any
import weakref

from jsonschema import exceptions, validators
from referencing import Registry
from referencing.exceptions import Unresolvable
from .._mcp_wire_json import MAX_CATALOG_BYTES, MAX_NODES, MAX_RECEIVE_NODES, MAX_SCHEMA_BYTES as _MAX_SCHEMA_BYTES
# DREAM-513: one vocabulary for both sides of the pipe. Importing the worker runs nothing.
from ._schema_worker import LIMIT_RULES, MAX_NAMES, MAX_PATH, RULES, clean_name, short_scalar

_MAX_ERROR = 300


@lru_cache(maxsize=128)
def _compiled(serialized: str):
    schema = json.loads(serialized)
    validator_type = (validators.validator_for(schema, default=None)
                      if isinstance(schema, dict) and '$schema' in schema
                      else validators.Draft202012Validator)
    if validator_type is None:
        raise ValueError('Unsupported JSON Schema dialect.')
    validator_type.check_schema(schema)
    # Registry's default retrieve raises NoSuchResource. Never use the legacy
    # resolver, which may fetch a remote $ref while validating model arguments.
    return validator_type(schema, registry=Registry())


def _location(error) -> str:
    # Map keys can be user data, such as an email address or a secret identifier.
    # Reveal only names explicitly declared by properties along this schema path.
    schema_path = list(error.absolute_schema_path)
    fields = {schema_path[index + 1] for index, part in enumerate(schema_path[:-1])
              if part == 'properties'}
    parts = [str(part) if isinstance(part, int) or part in fields else '<field>'
             for part in error.absolute_path]
    return '.'.join(parts)[:100] or 'arguments'


def _describe(error) -> str:
    location, rule = _location(error), error.validator
    if rule == 'required' and isinstance(error.instance, dict):
        missing = [str(key) for key in error.validator_value if key not in error.instance]
        detail = 'missing required field ' + ', '.join(missing)
    elif rule == 'type':
        types = error.validator_value
        detail = 'expected ' + (', '.join(types) if isinstance(types, list) else str(types))
    elif rule == 'additionalProperties':
        detail = 'additionalProperties disallows an unexpected field; use only schema fields'
    elif rule in ('minimum', 'maximum', 'exclusiveMinimum', 'exclusiveMaximum', 'multipleOf',
                  'minLength', 'maxLength', 'minItems', 'maxItems', 'minProperties', 'maxProperties'):
        detail = f'{rule} constraint is {error.validator_value}'
    elif rule in ('enum', 'const', 'pattern', 'format', 'uniqueItems', 'anyOf', 'oneOf', 'allOf', 'not'):
        detail = f'does not satisfy {rule}; use the tool schema'
    else:
        detail = f'does not satisfy {rule or "the tool schema"}'
    return f'Invalid tool arguments at {location}: {detail}. Nothing ran.'[:_MAX_ERROR]


def validate_arguments(schema: dict[str, Any] | bool, args: Any) -> str | None:
    """Return None if valid, otherwise an actionable error of at most 300 chars."""
    try:
        serialized = json.dumps(schema, sort_keys=True, separators=(',', ':'), allow_nan=False)
        validator = _compiled(serialized)
    except (exceptions.SchemaError, TypeError, ValueError, RecursionError):
        return 'Tool schema is invalid or uses an unsupported dialect. Nothing ran; repair the tool schema.'
    try:
        # Native JSON arguments cannot include NaN, infinity or Python-only values.
        json.dumps(args, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return 'Invalid tool arguments: expected finite JSON values. Nothing ran.'
    try:
        error = next(validator.iter_errors(args), None)
    except Unresolvable:
        return 'Tool schema reference could not be resolved locally. Nothing ran; provide a self-contained schema.'
    except (exceptions.SchemaError, RecursionError):
        return 'Tool schema could not be evaluated. Nothing ran; repair the tool schema.'
    return _describe(error) if error is not None else None


# External JSON Schema is a program: pattern, reference expansion and uniqueItems
# can consume arbitrary CPU. A thread timeout cannot stop that work or the GIL.
# Only host-created tool objects carry this identity; wire annotations cannot.
_EXTERNAL = object()
_EXTERNAL_TIMEOUT = 3.0
_MAX_INPUT_BYTES = 1024 * 1024
_MAX_OUTPUT_BYTES = 8 * 1024 * 1024
_MAX_REPLY_BYTES = 1024
_MAX_EXTERNAL_ERROR = 400
_states = weakref.WeakKeyDictionary()


def mark_external_tool(tool):
    tool._dream_external_schema = _EXTERNAL
    return tool


def is_external_tool(tool) -> bool:
    return getattr(tool, '_dream_external_schema', None) is _EXTERNAL


def copy_external_marker(source, target):
    if is_external_tool(source):
        mark_external_tool(target)
    return target


class _ValidationState:
    def __init__(self):
        self.slots = asyncio.Semaphore(4)
        self.pending = 0


def _external_json(value, limit, *, max_nodes=MAX_NODES):
    # Structural bounds precede serialization; no schema interpretation here.
    pending = [(value, 0)]
    count = 0
    while pending:
        item, depth = pending.pop()
        count += 1
        if count > max_nodes or depth > 32:
            raise ValueError('structure')
        if isinstance(item, (dict, list)):
            if count + len(pending) + len(item) > max_nodes:
                raise ValueError('structure')
            if isinstance(item, dict):
                if any(not isinstance(key, str) or len(key) > limit for key in item):
                    raise ValueError('keys')
                pending.extend((v, depth + 1) for v in item.values())
            else:
                pending.extend((v, depth + 1) for v in item)
        elif isinstance(item, str):
            if len(item) > limit:
                raise ValueError('string')
        elif item is not None and type(item) not in (int, float, bool):
            raise ValueError('json')
    chunks = []
    size = 0
    for part in json.JSONEncoder(ensure_ascii=False, allow_nan=False).iterencode(value):
        chunk = part.encode('utf-8')
        size += len(chunk)
        if size > limit:
            raise ValueError('bytes')
        chunks.append(chunk)
    return b''.join(chunks)


async def _reap_validation(spawn):
    # Spawn is shielded so cancellation cannot lose ownership of a new child.
    try:
        proc = await spawn
    except (Exception, asyncio.CancelledError):
        return
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    # A paused full stdout pipe can keep asyncio's subprocess waiter alive even
    # after the child exits. Drain the killed child's finite pipe in small chunks.
    if proc.stdout is not None:
        while await proc.stdout.read(65536):
            pass
    await proc.wait()


async def _external_exchange(request, *, catalog=False):
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        sys.executable, '-I', str(Path(__file__).with_name('_schema_worker.py')),
        *(['--catalog'] if catalog else []),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, env={'LANG': 'C.UTF-8'},
        limit=_MAX_REPLY_BYTES + 1, start_new_session=True,
    ))
    try:
        proc = await asyncio.shield(spawn)
        try:
            proc.stdin.write(request)
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            proc.stdin.close()
        try:
            reply = await proc.stdout.readexactly(_MAX_REPLY_BYTES + 1)
            raise ValueError('oversized reply')
        except asyncio.IncompleteReadError as exc:
            reply = exc.partial
        code = await proc.wait()
        if code != 0:
            return 'limit', None
        result = json.loads(reply)
        # DREAM-513: 'kind' is still the whole verdict. Only a refused instance may add 'detail',
        # and _external_refusal cleans and bounds it again before any of it is shown.
        if (not isinstance(result, dict) or not {'kind'} <= set(result) <= {'kind', 'detail'} or
                result['kind'] not in ('valid', 'schema', 'reference', 'instance', 'limit', 'unavailable')):
            raise ValueError('invalid reply')
        return result['kind'], result.get('detail') if result['kind'] == 'instance' else None
    finally:
        cleanup = asyncio.create_task(_reap_validation(spawn))
        # Repeated Stop/cancel still waits for the owned process to be reaped.
        cancelled = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled = True
                continue
        cleanup.result()
        if cancelled:
            raise asyncio.CancelledError


# DREAM-575: what the caller about to run an external tool has just checked, so the tool's own wrapper does not
# launch a second validator for the same schema and arguments. Set for the handler call only.
import contextvars as _contextvars
import hashlib as _hashlib

_checked_input: "_contextvars.ContextVar[str | None]" = _contextvars.ContextVar("dream_checked_input", default=None)


def _input_digest(schema, value) -> str | None:
    try:
        raw = json.dumps([schema, value], sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return None
    return _hashlib.sha256(raw.encode("utf-8")).hexdigest()


def mark_checked_input(schema, value):
    """Record that `value` passed validation against `schema`; returns the token to reset with."""
    return _checked_input.set(_input_digest(schema, value))


def unmark_checked_input(token) -> None:
    _checked_input.reset(token)


def input_already_checked(schema, value) -> bool:
    """Whether the caller recorded this exact schema and value as checked (DREAM-575)."""
    recorded = _checked_input.get()
    return recorded is not None and recorded == _input_digest(schema, value)


async def validate_external(schema, value, *, purpose='input') -> str | None:
    """Evaluate external schemas in a resource-limited, disposable process.

    Returns a bounded error that never quotes an argument value, or None. An
    error that opens "Could not check these arguments" means no verdict was
    reached. Cancellation propagates after child cleanup. Queue time is
    included in the wall deadline; no network is used.
    """
    if purpose not in ('schema', 'input', 'output'):
        raise ValueError('Unknown schema validation purpose.')
    return await _validate_external(schema, value, purpose=purpose)


async def validate_external_schemas(schemas) -> str | None:
    """Check one bounded discovery catalog without one process per schema."""
    return await _validate_external(schemas, None, purpose='schemas')


def _undecided(purpose, state, suffix) -> str:
    """DREAM-513: the validator reached no verdict. Fail closed without blaming the arguments."""
    if purpose != 'input':
        # A tool's own output or schema is not "these arguments", and a tool that already ran
        # must not be called again on this advice.
        return 'External schema validation ' + state + '.' + suffix
    # A model told that valid arguments were invalid rewrote them again and again. The
    # dispatcher keys on this exact opening to stop saying "Invalid arguments".
    return ('Could not check these arguments: external schema validation ' + state.partition(';')[0] +
            '. This is not a problem with your arguments; retry the call once.' + suffix)


def _external_refusal(purpose, detail, suffix) -> str:
    """DREAM-513: name the first broken rule in _describe's wording, never a value.

    The worker chose every fact from the schema or from the keys of the refused object. Each
    is cleaned and bounded again here: that reply is external text about to reach a model.
    """
    head = 'External tool ' + purpose + ' does not satisfy its declared schema'
    if not isinstance(detail, dict):
        return head + '.' + suffix
    more = detail.get('more') if isinstance(detail.get('more'), list) else []

    def names(key):
        raw = detail.get(key)
        cleaned = (clean_name(item) for item in (raw[:MAX_NAMES] if isinstance(raw, list) else ()))
        return [name for name in cleaned if name]

    def listed(key, quote=''):
        return ', '.join(quote + name + quote for name in names(key)) + (' and more' if key in more else '')

    rule = detail.get('rule')
    rule = rule if isinstance(rule, str) and rule in RULES else None
    path = detail.get('path') if isinstance(detail.get('path'), list) else []
    where = '.'.join(str(part) if type(part) is int else clean_name(part) or '<field>' for part in path[:MAX_PATH])
    if where and 'path' in more:
        where = '...' + where
    facts = []
    if names('missing'):
        facts.append('missing required field(s): ' + listed('missing'))
    # Only a caller's own typed keys are named; a tool's output keys are remote data.
    unexpected = names('unexpected') if purpose == 'input' else []
    if unexpected or rule == 'additionalProperties':
        fact = 'unexpected field'
        if unexpected:
            fact += ('s ' if len(unexpected) > 1 else ' ') + listed('unexpected', "'")
        if names('allowed'):
            fact += '; allowed: ' + listed('allowed')
        elif detail.get('allowed') == [] and 'allowed' not in more:
            fact += '; no fields are allowed here'
        else:
            fact += '; use only schema fields'
        facts.append(fact)
    options, limit = detail.get('options'), detail.get('limit')
    if facts or rule is None:
        pass  # the field facts above are the whole explanation, or the worker named no rule
    elif rule == 'type' and names('expected'):
        facts.append('expected ' + ' or '.join(names('expected')))
    elif (rule == 'enum' and isinstance(options, list) and 0 < len(options) <= MAX_NAMES
          and all(map(short_scalar, options))):
        facts.append('expected one of: ' + ', '.join(json.dumps(option, ensure_ascii=False) for option in options))
    elif rule in LIMIT_RULES and type(limit) in (int, float) and short_scalar(limit):
        facts.append(f'{rule} constraint is {limit}')
    elif rule == 'pattern' and clean_name(detail.get('pattern'), 80):
        facts.append('does not match pattern ' + clean_name(detail.get('pattern'), 80))
    elif rule == 'format' and clean_name(detail.get('format'), 40):
        facts.append('expected format ' + clean_name(detail.get('format'), 40))
    else:
        facts.append(f'fails the {rule} rule; use the tool schema')
    text = head + (' at ' + where[:100] if where else '') + (': ' + '; '.join(facts) if facts else '')
    return text[:_MAX_EXTERNAL_ERROR - len(suffix) - 1] + '.' + suffix


async def _validate_external(schema, value, *, purpose) -> str | None:
    suffix = ' Nothing ran.' if purpose == 'input' else ''
    loop = asyncio.get_running_loop()
    state = _states.setdefault(loop, _ValidationState())
    if state.pending >= 20:
        return _undecided(purpose, 'is busy; retry when capacity is available', suffix)
    state.pending += 1
    try:
        async with asyncio.timeout(10.0 if purpose == 'schemas' else _EXTERNAL_TIMEOUT):
            async with state.slots:
                try:
                    if purpose == 'schemas':
                        if not isinstance(schema, list) or len(schema) > 1024:
                            raise ValueError('catalog')
                        for item in schema:
                            _external_json(item, _MAX_SCHEMA_BYTES)
                    schema_json = _external_json(schema, MAX_CATALOG_BYTES if purpose == 'schemas' else _MAX_SCHEMA_BYTES,
                                                 max_nodes=MAX_RECEIVE_NODES if purpose == 'schemas' else MAX_NODES)
                    value_json = _external_json(None if purpose in ('schema', 'schemas') else value,
                                               _MAX_OUTPUT_BYTES if purpose == 'output' else _MAX_INPUT_BYTES)
                except (TypeError, ValueError, OverflowError, RecursionError):
                    return 'External schema or value is invalid or exceeds a supported limit.' + suffix
                request = (b'{"schema":' + schema_json + b',"value":' + value_json +
                           b',"purpose":' + json.dumps(purpose).encode('ascii') + b'}')
                reply = await _external_exchange(request, catalog=True) if purpose == 'schemas' else await _external_exchange(request)
        # DREAM-513: an exchange that answers with the bare kind (a test double) has no detail.
        kind, detail = reply if isinstance(reply, tuple) else (reply, None)
        if kind == 'valid':
            return None
        if kind == 'reference':
            return 'External schema reference cannot be resolved locally.' + suffix
        if kind == 'instance':
            return _external_refusal(purpose, detail, suffix)
        if kind == 'schema':
            return 'External tool schema is invalid or uses an unsupported dialect.' + suffix
        if kind == 'unavailable':
            return _undecided(purpose, 'is unavailable', suffix)
        return _undecided(purpose, 'exceeded its resource limit', suffix)
    except TimeoutError:
        return _undecided(purpose, 'exceeded its time limit', suffix)
    except (OSError, ValueError, RuntimeError):
        return _undecided(purpose, 'is unavailable', suffix)
    finally:
        state.pending -= 1
