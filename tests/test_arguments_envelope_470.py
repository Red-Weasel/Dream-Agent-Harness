"""DREAM-470: a direct tool call that re-wraps its arguments in a redundant `arguments` envelope is unwrapped,
a genuine missing field still fails, and a tool that really has an `arguments` field is left untouched."""
from types import SimpleNamespace

import pytest

from test_description_discovery_http import _backend, _tool


@pytest.mark.asyncio
async def test_direct_call_arguments_envelope_is_unwrapped():
    calls = []
    tool = _tool('test_write', calls, required=('path',))
    b = _backend([tool], mode='descriptions')
    out, failed = await b._exec_tool('test_write', {'arguments': {'path': 'a.txt'}})
    assert not failed and calls[-1][1].get('path') == 'a.txt'
    # the full tool_call envelope shape (name beside arguments) reaching a direct call is also unwrapped
    out, failed = await b._exec_tool('test_write', {'name': 'test_write', 'arguments': {'path': 'b.txt'}})
    assert not failed and calls[-1][1].get('path') == 'b.txt'


@pytest.mark.asyncio
async def test_genuine_missing_field_still_fails():
    calls = []
    tool = _tool('test_write', calls, required=('path',))
    b = _backend([tool], mode='descriptions')
    out, failed = await b._exec_tool('test_write', {})
    assert failed and 'Invalid arguments' in out and not calls


@pytest.mark.asyncio
async def test_tool_with_a_real_arguments_field_is_not_unwrapped():
    calls = []

    async def handler(args):
        calls.append(args)
        return {"content": [{"type": "text", "text": "ran"}]}

    tool = SimpleNamespace(
        name='envelope_taker', description='Takes an arguments object. ' + 'prose ' * 20,
        input_schema={'type': 'object', 'properties': {'arguments': {'type': 'object'}}, 'required': ['arguments']},
        handler=handler)
    b = _backend([tool], mode='descriptions')
    out, failed = await b._exec_tool('envelope_taker', {'arguments': {'k': 'v'}})
    assert not failed and calls[-1] == {'arguments': {'k': 'v'}}   # NOT unwrapped: `arguments` is a real field


@pytest.mark.asyncio
async def test_external_tool_arguments_envelope_is_not_unwrapped():
    # DREAM-470 F1 hardening: an external/MCP tool may legitimately take an object field named `arguments`
    # (declared via a combinator/$ref/free-form schema the top-level check cannot see), so its call is NEVER
    # unwrapped -- the envelope mistake is a local-model confusion over Dream's own tools only.
    from dream.core.tool_validation import _EXTERNAL
    calls = []

    async def handler(args):
        calls.append(args)
        return {"content": [{"type": "text", "text": "ran"}]}

    tool = SimpleNamespace(name="ext__probe", description="[ext MCP] probes things. " + "prose " * 20,
                           input_schema={"type": "object"}, handler=handler)
    tool._dream_external_schema = _EXTERNAL
    b = _backend([tool], mode="descriptions")
    out, failed = await b._exec_tool("ext__probe", {"arguments": {"k": "v"}})
    assert not failed and calls[-1] == {"arguments": {"k": "v"}}


@pytest.mark.asyncio
async def test_another_tools_name_beside_arguments_is_not_an_envelope():
    # DREAM-508: {"name": X, "arguments": {...}} is this tool's own redundant envelope only when X IS this tool.
    # Naming a different tool, it is real input for a tool that takes those fields, or a mistake to report --
    # never something to unwrap and run with other arguments.
    calls = []
    tool = _tool('test_write', calls, required=('path',))
    b = _backend([tool], mode='descriptions')
    out, failed = await b._exec_tool('test_write', {'name': 'run_bash', 'arguments': {'path': 'c.txt'}})
    assert failed and not calls

