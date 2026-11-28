"""External schemas cannot execute unbounded validation on Dream's event loop."""
import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from dream.core import tool_validation as validation


@pytest.mark.asyncio
async def test_local_refs_unions_and_legacy_dependencies_keep_their_meaning():
    schema = {'$schema': 'http://json-schema.org/draft-07/schema#',
              'definitions': {'n': {'type': ['integer', 'null']}},
              'type': 'object', 'properties': {'n': {'$ref': '#/definitions/n'}},
              'dependencies': {'n': {'required': ['other']}}}
    assert await validation.validate_external(schema, None, purpose='schema') is None
    assert await validation.validate_external(schema, {'n': None, 'other': 1}) is None
    error = await validation.validate_external(schema, {'n': 1})
    assert error and 'Nothing ran' in error
    assert await validation.validate_external(False, {}) is not None


@pytest.mark.asyncio
async def test_remote_references_refused_even_inside_legacy_dependencies():
    schema = {'$schema': 'http://json-schema.org/draft-07/schema#',
              'dependencies': {'trigger': {'$ref': 'https://private.example/secret'}}}
    error = await validation.validate_external(schema, None, purpose='schema')
    assert error and 'reference' in error
    assert 'private.example' not in error and 'secret' not in error


@pytest.mark.asyncio
async def test_pathological_regex_is_bounded_and_event_loop_keeps_running():
    pulses = []
    async def heartbeat():
        while True:
            pulses.append(time.monotonic())
            await asyncio.sleep(.02)
    beat = asyncio.create_task(heartbeat())
    started = time.monotonic()
    try:
        error = await validation.validate_external({'type': 'string', 'pattern': '^(a+)+$'}, 'a' * 40 + '!')
        assert error and 'limit' in error
        assert time.monotonic() - started < 5
        assert len(pulses) > 5
        assert max(b-a for a,b in zip(pulses, pulses[1:])) < .5
    finally:
        beat.cancel()
        await asyncio.gather(beat, return_exceptions=True)


@pytest.mark.asyncio
async def test_private_errors_and_non_json_values():
    for schema, value in [({'type': 'string', 'const': 'private-schema'}, 'private-value'),
                          ({'type': 'invalid-private'}, None), (True, float('nan'))]:
        error = await validation.validate_external(schema, value)
        assert error and 'private' not in error and len(error) <= 300


def test_only_host_identity_marks_external_tools():
    tool = SimpleNamespace(_dream_external_schema=True)
    assert not validation.is_external_tool(tool)
    validation.mark_external_tool(tool)
    assert validation.is_external_tool(tool)
    wrapper = SimpleNamespace()
    validation.copy_external_marker(tool, wrapper)
    assert validation.is_external_tool(wrapper)
    assert not validation.is_external_tool(SimpleNamespace(_dream_external_schema='external'))


@pytest.mark.asyncio
async def test_cancel_reaps_owned_child_and_next_validation_works(monkeypatch):
    spawned = []
    original = asyncio.create_subprocess_exec
    async def capture(*args, **kwargs):
        proc = await original(*args, **kwargs)
        spawned.append(proc)
        return proc
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', capture)
    task = asyncio.create_task(validation.validate_external({'pattern': '^(a+)+$'}, 'a'*40+'!'))
    for _ in range(200):
        if spawned:
            break
        await asyncio.sleep(.01)
    assert spawned
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert all(proc.returncode is not None for proc in spawned)
    assert await validation.validate_external({'type': 'integer'}, 3) is None


@pytest.mark.asyncio
async def test_cancel_during_spawn_retains_ownership_and_repeated_stop_reaps(monkeypatch):
    original = asyncio.create_subprocess_exec
    created, release = asyncio.Event(), asyncio.Event()
    children = []
    async def delayed_spawn(*args, **kwargs):
        child = await original(*args, **kwargs)
        children.append(child)
        created.set()
        await release.wait()
        return child
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', delayed_spawn)
    task = asyncio.create_task(validation.validate_external(True, {}))
    await asyncio.wait_for(created.wait(), 2)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert children and all(child.returncode is not None for child in children)


@pytest.mark.asyncio
async def test_queue_limits_active_work_and_refuses_excess_without_spawn(monkeypatch):
    release = asyncio.Event()
    active = 0
    peak = 0
    async def held(request):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await release.wait()
            return 'valid'
        finally:
            active -= 1
    monkeypatch.setattr(validation, '_external_exchange', held)
    tasks = [asyncio.create_task(validation.validate_external(True, {})) for _ in range(21)]
    try:
        for _ in range(20):
            await asyncio.sleep(0)
        assert peak == 4
        assert tasks[-1].done() and 'busy' in tasks[-1].result()
    finally:
        release.set()
        results = await asyncio.gather(*tasks)
    assert results[:-1] == [None] * 20
    assert validation._states[asyncio.get_running_loop()].pending == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('script', ["print('x'*2048)", "print('private-child-exception')", "raise SystemExit(9)",
                                   "import os,time; os.write(1,b'x'*1000000); time.sleep(60)"])
async def test_bad_worker_output_is_private_and_reaped(monkeypatch, script):
    original = asyncio.create_subprocess_exec
    children = []
    async def substitute(executable, *args, **kwargs):
        proc = await original(executable, '-I', '-c', script, **kwargs)
        children.append(proc)
        return proc
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', substitute)
    error = await validation.validate_external(True, {})
    assert error and 'private-child' not in error
    assert children and all(child.returncode is not None for child in children)


@pytest.mark.asyncio
async def test_schema_data_is_not_mistaken_for_a_reference_or_pattern():
    value = {'$ref': 'https://literal.example/value', 'pattern': '['}
    schema = {'enum': [value]}
    assert await validation.validate_external(schema, None, purpose='schema') is None
    assert await validation.validate_external(schema, value) is None


@pytest.mark.asyncio
async def test_recursive_references_fail_with_bounded_private_error():
    schema = {'$defs': {'loop': {'$ref': '#/$defs/loop'}}, '$ref': '#/$defs/loop'}
    error = await validation.validate_external(schema, 'private-instance')
    assert error and 'private-instance' not in error


@pytest.mark.asyncio
async def test_catalog_checks_unique_schemas_in_one_child_and_refuses_bad_member(monkeypatch):
    original = asyncio.create_subprocess_exec
    children = []
    async def capture(*args, **kwargs):
        child = await original(*args, **kwargs)
        children.append(child)
        return child
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', capture)
    schemas = [{'type': 'object', 'properties': {f'field{i}': {'type': 'integer'}}} for i in range(512)]
    assert await validation.validate_external_schemas(schemas) is None
    assert len(children) == 1 and children[0].returncode == 0
    assert await validation.validate_external_schemas([True, {'type': 'bad'}]) is not None
    assert await validation.validate_external_schemas([True]*1025) is not None


@pytest.mark.asyncio
async def test_compatible_dispatch_uses_external_boundary_before_permission_and_execution(monkeypatch):
    from test_schema_deferral import _backend, _tool
    executions, validations = [], []
    tool = _tool('remote__write', calls=executions)
    validation.mark_external_tool(tool)
    backend = _backend([tool])
    async def refuse(schema, value, *, purpose='input'):
        validations.append((schema, value))
        return 'External schema refused. Nothing ran.'
    async def forbidden(*args):
        pytest.fail('Invalid external input reached permission or native validation')
    monkeypatch.setattr(validation, 'validate_external', refuse)
    monkeypatch.setattr(validation, 'validate_arguments', forbidden)
    backend.permission_cb = forbidden
    text, failed = await backend._exec_tool(tool.name, {'p0': 'value'})
    assert failed and 'External schema refused' in text
    assert validations == [(tool.input_schema, {'p0': 'value'})] and not executions


@pytest.mark.asyncio
@pytest.mark.parametrize('dialect', ['http://json-schema.org/draft-04/schema#',
                                   'http://json-schema.org/draft-06/schema#',
                                   'http://json-schema.org/draft-07/schema#',
                                   'https://json-schema.org/draft/2019-09/schema',
                                   'https://json-schema.org/draft/2020-12/schema'])
async def test_supported_dialects(dialect):
    schema = {'$schema': dialect, 'type': 'integer'}
    assert await validation.validate_external(schema, 2) is None
    assert await validation.validate_external(schema, True) is not None


@pytest.mark.asyncio
async def test_unknown_or_unsupported_nested_dialect_is_explicitly_refused():
    schema = {'properties': {'x': {'$schema': 'http://json-schema.org/draft-03/schema#'}}}
    error = await validation.validate_external(schema, None, purpose='schema')
    assert error and 'unsupported dialect' in error


@pytest.mark.asyncio
@pytest.mark.parametrize('purpose', ['schema', 'input', 'output'])
async def test_unknown_dialect_selected_by_local_ref_is_not_an_annotation(purpose):
    schema = {'type': 'object', '$ref': '#/selected', 'selected': {
        '$schema': 'https://invalid.example/private-dialect', 'type': 'object',
        'properties': {'n': {'type': 'integer'}}, 'required': ['n'],
    }}
    error = await validation.validate_external(schema, {'n': 3}, purpose=purpose)
    assert error and 'unsupported dialect' in error and 'private' not in error


@pytest.mark.asyncio
async def test_unknown_dialect_literal_stays_data_unless_a_reference_selects_it():
    value = {'$schema': 'https://invalid.example/private-dialect', 'type': 'integer'}
    schema = {'const': value}
    assert await validation.validate_external(schema, value) is None
    schema['$ref'] = '#/const'
    assert await validation.validate_external(schema, None, purpose='schema') is not None


@pytest.mark.asyncio
async def test_reference_closure_preserves_nested_id_scope_and_recursive_schema():
    schema = {'$id': 'https://schemas.invalid/root', 'type': 'object', '$defs': {
        'child': {'$id': 'child', 'type': 'object', '$defs': {'n': {'type': 'integer'}},
                  'properties': {'n': {'$ref': '#/$defs/n'}}}},
              'properties': {'child': {'$ref': '#/$defs/child'}}}
    assert await validation.validate_external(schema, None, purpose='schema') is None
    assert await validation.validate_external(schema, {'child': {'n': 2}}) is None
    assert await validation.validate_external(schema, {'child': {'n': True}}) is not None
    recursive = {'type': 'object', 'properties': {'next': {'anyOf': [{'type': 'null'}, {'$ref': '#'}]}}}
    assert await validation.validate_external(recursive, None, purpose='schema') is None
    assert await validation.validate_external(recursive, {'next': {'next': None}}) is None


@pytest.mark.asyncio
async def test_reference_closure_checks_multi_hop_and_target_schema_syntax():
    schema = {'$ref': '#/first', 'first': {'$ref': '#/second'}, 'second': {'type': 'invalid-private'}}
    error = await validation.validate_external(schema, None, purpose='schema')
    assert error and 'schema' in error and 'private' not in error


# DREAM-513. The input schema rea__procedure_assembly declares, as its server sends it. Before the
# fix all three mistakes below produced one identical sentence and the model guessed again.
_ASSEMBLY = {
    '$defs': {'__schema0': {'description': 'The procedure name or address', 'type': 'string'},
              '__schema1': {'$ref': '#/$defs/__schema2', 'description': 'The provider document name'},
              '__schema2': {'type': 'string'}},
    '$schema': 'https://json-schema.org/draft/2020-12/schema', 'additionalProperties': False,
    'examples': [{'procedure': 'main'}],
    'properties': {'document': {'$ref': '#/$defs/__schema1', 'description': 'The provider document name'},
                   'procedure': {'$ref': '#/$defs/__schema0', 'description': 'The procedure name or address'}},
    'required': ['procedure'], 'type': 'object'}
_REFUSED = 'External tool input does not satisfy its declared schema'
_SECRET = 'sk-live-AAAA1111'


@pytest.mark.asyncio
@pytest.mark.parametrize('args,explanation', [
    ({'address': '0x100003f20'},
     ": missing required field(s): procedure; unexpected field 'address'; allowed: document, procedure"),
    ({'procedure': 4294983456}, ' at procedure: expected string'),
    ({'procedure': 'main', 'binary': '/bin/ls'}, ": unexpected field 'binary'; allowed: document, procedure"),
])
async def test_each_argument_mistake_names_its_field_and_rule_513(args, explanation):
    error = await validation.validate_external(_ASSEMBLY, args)
    assert error == _REFUSED + explanation + '. Nothing ran.'
    assert not any(str(value) in error for value in args.values())


@pytest.mark.asyncio
async def test_misspelt_field_reads_the_same_whichever_rule_fails_first_513():
    # Validators meet keywords in the schema's own key order; the model needs both facts either way.
    reordered = {key: _ASSEMBLY[key] for key in ('type', 'properties', 'required', 'additionalProperties', '$defs')}
    assert (await validation.validate_external(reordered, {'address': '0x1'})
            == await validation.validate_external(_ASSEMBLY, {'address': '0x1'}))


@pytest.mark.asyncio
async def test_argument_values_never_reach_the_error_513():
    schema = {'type': 'object', 'additionalProperties': False, 'required': ['mode'], 'properties': {
        'token': {'type': 'integer'}, 'mode': {'enum': ['asm', 'pseudo']},
        'tags': {'type': 'array', 'items': {'type': 'string', 'maxLength': 4}},
        'labels': {'type': 'object', 'additionalProperties': {'type': 'integer'}},
        'when': {'type': 'string', 'pattern': '^[0-9]+$'}, 'fixed': {'const': 'only'},
        'maybe': {'anyOf': [{'type': 'integer'}, {'type': 'null'}]}}}
    expected = [
        ({'token': _SECRET, 'mode': 'asm'}, ' at token: expected integer'),
        ({'mode': _SECRET}, ' at mode: expected one of: "asm", "pseudo"'),
        ({'mode': 'asm', 'tags': ['ok', _SECRET]}, ' at tags.1: maxLength constraint is 4'),
        # A map key is data, not a declared field: neither the key nor its value is shown.
        ({'mode': 'asm', 'labels': {_SECRET: _SECRET}}, ' at labels.<field>: expected integer'),
        ({'mode': 'asm', 'when': _SECRET}, ' at when: does not match pattern ^[0-9]+$'),
        ({'mode': 'asm', 'fixed': _SECRET}, ' at fixed: fails the const rule; use the tool schema'),
        ({'mode': 'asm', 'maybe': _SECRET}, ' at maybe: expected integer or null'),
        ({'mode': 'asm', 'token': {'nested': [_SECRET]}}, ' at token: expected integer'),
        ({'mode': 'asm', 'extra': _SECRET},
         ": unexpected field 'extra'; allowed: token, mode, tags, labels, when, fixed, maybe"),
    ]
    for args, explanation in expected:
        error = await validation.validate_external(schema, args)
        assert error == _REFUSED + explanation + '. Nothing ran.'
        assert _SECRET not in error and 'AAAA' not in error
    # A tool's own output keys are remote data: the rule is named, the key is not.
    error = await validation.validate_external(schema, {'mode': 'asm', _SECRET: 1}, purpose='output')
    assert error == ('External tool output does not satisfy its declared schema: unexpected field; '
                     'allowed: token, mode, tags, labels, when, fixed, maybe.')


@pytest.mark.asyncio
async def test_explanation_is_bounded_and_one_printable_line_513():
    schema = {'type': 'object', 'additionalProperties': False,
              'properties': {f'field_{index:02d}': {'type': 'string'} for index in range(40)}}
    error = await validation.validate_external(schema, {'bad\x1b[31m\nkey' + 'k' * 500: 1, 'z' * 900: 2})
    assert len(error) <= 400 and error.endswith('. Nothing ran.') and error.isprintable()
    assert "unexpected fields 'bad[31mkey" in error and 'k' * 58 not in error and 'z' * 58 not in error
    assert 'field_11 and more' in error and 'field_12' not in error
    wide = {'type': 'object', 'additionalProperties': False,
            'properties': {chr(0x4e00 + index) * 60: {'type': 'string'} for index in range(40)}}
    error = await validation.validate_external(wide, {'k' * 70: 1})
    assert len(error) <= 400 and error.endswith('. Nothing ran.') and 'unexpected field' in error


def test_worker_reply_keeps_kind_as_the_whole_verdict_513():
    worker = Path(validation.__file__).with_name('_schema_worker.py')

    def reply(schema, value, purpose='input'):
        request = json.dumps({'schema': schema, 'value': value, 'purpose': purpose}).encode()
        done = subprocess.run([sys.executable, '-I', str(worker)], input=request, capture_output=True, timeout=20)
        assert done.returncode == 0 and len(done.stdout) <= 1024
        return json.loads(done.stdout)

    assert reply(_ASSEMBLY, {'procedure': 'main'}) == {'kind': 'valid'}
    assert reply({'type': 'bad'}, {}) == {'kind': 'schema'}
    refused = reply(_ASSEMBLY, {'address': _SECRET})
    assert refused['kind'] == 'instance' and set(refused) == {'kind', 'detail'}
    assert refused['detail']['unexpected'] == ['address'] and _SECRET not in json.dumps(refused)
    # Names that cannot fit the parent's bounded read are dropped; the verdict is not.
    huge = {'type': 'object', 'additionalProperties': False,
            'properties': {chr(0x4e00 + index) * 60: {'type': 'string'} for index in range(40)}}
    assert reply(huge, {chr(0x5e00) * 60: _SECRET})['kind'] == 'instance'


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['timeout', 'unavailable', 'limit', 'oserror', 'crash', 'busy'])
async def test_undecided_check_is_not_reported_as_invalid_arguments_513(monkeypatch, outcome):
    async def exchange(request, *, catalog=False):
        if outcome == 'timeout':
            await asyncio.sleep(5)
        if outcome == 'oserror':
            raise OSError('cannot start')
        return outcome

    if outcome == 'crash':
        original = asyncio.create_subprocess_exec

        async def crashed(executable, *args, **kwargs):
            return await original(executable, '-I', '-c', 'import os, signal; os.kill(os.getpid(), signal.SIGKILL)', **kwargs)
        monkeypatch.setattr(asyncio, 'create_subprocess_exec', crashed)
    elif outcome == 'busy':
        state = validation._states.setdefault(asyncio.get_running_loop(), validation._ValidationState())
        monkeypatch.setattr(state, 'pending', 20)
    else:
        monkeypatch.setattr(validation, '_EXTERNAL_TIMEOUT', .05)
        monkeypatch.setattr(validation, '_external_exchange', exchange)
    error = await validation.validate_external(_ASSEMBLY, {'procedure': 'main'})
    assert error.startswith('Could not check these arguments: external schema validation ')
    assert error.endswith('. This is not a problem with your arguments; retry the call once. Nothing ran.')
    assert 'does not satisfy' not in error and 'Invalid' not in error and len(error) <= 300
    # A tool's output or schema is not "these arguments", and a tool that ran must not be retried.
    for purpose in ('output', 'schema'):
        other = await validation.validate_external(_ASSEMBLY, {'procedure': 'main'}, purpose=purpose)
        assert other and other.startswith('External schema validation ') and 'retry the call' not in other


async def test_a_call_the_validator_could_not_check_is_not_called_invalid(monkeypatch):
    """DREAM-513, the dispatcher's half: no verdict is not a wrong argument. The call is not run, and the model
    is told to retry it once, not to rewrite it or re-read the schema."""
    from types import SimpleNamespace
    from dream.core import tool_validation
    from dream.core.backends.openai_compat import OpenAICompatBackend

    class Tool:
        name, description = "srv__probe", ""
        input_schema = {"type": "object", "properties": {"path": {"type": "string"}}}
        ran = 0

        async def handler(self, args):
            Tool.ran += 1
            return {"content": "ok", "is_error": False}

    tool = Tool()
    tool_validation.mark_external_tool(tool)

    async def undecided(schema, value, *, purpose="input", **_):
        return tool_validation._undecided(purpose, "is busy; retry when capacity is available", "")

    monkeypatch.setattr(tool_validation, "validate_external", undecided)
    provider = SimpleNamespace(key="machx", label="MachX", base_url="http://x/v1", multimodal=False,
                               api_key=lambda: "n")

    async def allow(name, args):
        return True

    backend = OpenAICompatBackend(provider=provider, model="m", system_prompt="s", tools=[tool], permission_cb=allow)
    text, is_error = await backend._exec_tool("srv__probe", {"path": "/tmp/a"})
    assert is_error and Tool.ran == 0
    assert text.startswith("srv__probe was not run. Could not check these arguments")
    assert "Invalid arguments" not in text and "tool_schema" not in text and "retry the call once" in text

