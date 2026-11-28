"""Large real-world MCP catalogs fit finite receive and per-schema budgets."""
import json

import pytest

from dream import mcp_client, mcp_limits as limits
from dream import _mcp_wire_json as wire
from test_mcp_protocol_limits import protocol, config, tool


def catalog():
    schema = {'type': 'object', 'properties': {'mode': {'enum': list(range(800))}}}
    return [tool(f'entry_{i}', inputSchema=schema) for i in range(139)]


async def test_large_catalog_discovered_without_disabling_structural_checks():
    transport, _ = protocol([{'tools': catalog()}])
    clients = mcp_client.McpClients(http_transport=transport)
    try:
        tools, warnings = await clients.start([config()])
        assert len(tools) == 139, warnings
        assert not warnings
    finally:
        await clients.stop()


@pytest.mark.parametrize('field', ['inputSchema', 'outputSchema'])
async def test_eighty_kilobyte_schema_fits_but_schema_cap_still_applies(field):
    for size, accepted in [(80000, True), (limits.MAX_SCHEMA_BYTES, False)]:
        transport, _ = protocol([{'tools': [tool(**{field: {'type': 'object', 'description': 'x' * size}})]}])
        clients = mcp_client.McpClients(http_transport=transport)
        try:
            tools, warnings = await clients.start([config()])
            assert bool(tools) is accepted, warnings
            assert bool(warnings) is not accepted
        finally:
            await clients.stop()


def test_receive_budget_is_finite_and_does_not_expand_request_budget():
    medium = json.dumps(list(range(110000))).encode()
    with pytest.raises(wire.ProtocolLimitError):
        wire.decode_json(medium)
    assert len(wire.decode_json(medium, max_nodes=wire.MAX_RECEIVE_NODES)) == 110000
    with pytest.raises(wire.ProtocolLimitError):
        limits.encode_json(list(range(110000)), limits.MAX_REQUEST_BYTES)
    too_many = json.dumps([0] * wire.MAX_RECEIVE_NODES).encode()
    with pytest.raises(wire.ProtocolLimitError):
        wire.decode_json(too_many, max_nodes=wire.MAX_RECEIVE_NODES)


async def test_large_schema_reaches_isolated_discovery_and_invocation_validation():
    from dream.core.tool_validation import validate_external_schemas, validate_external
    schema = {'type': 'object', 'description': 'x' * 80000}
    assert await validate_external_schemas([schema]) is None
    assert await validate_external(schema, {}, purpose='input') is None
    assert await validate_external(schema, {}, purpose='output') is None
    unsafe = {'type': 'object', '$ref': 'https://never-fetch.invalid/schema', 'description': 'x' * 80000}
    assert await validate_external_schemas([unsafe]) is not None


async def test_worker_reads_valid_large_output_with_large_schema_without_truncation():
    from dream.core.tool_validation import validate_external
    schema = {'type': 'string', 'description': 'x' * 80000}
    # JSON encoding adds two quote bytes, staying within the unchanged8MiB output cap.
    assert await validate_external(schema, 'x' * (8 * 1024 * 1024 - 2), purpose='output') is None


async def test_catalog_byte_budget_accepts_large_metadata_and_rejects_excess():
    # Different schemas prevent deduplication from hiding aggregate validation.
    from dream.core.tool_validation import validate_external_schemas
    for count, accepted in [(30, True), (55, False)]:
        schemas = [{'type': 'object', 'description': str(i) + 'x' * 80000} for i in range(count)]
        assert (await validate_external_schemas(schemas) is None) is accepted
        transport, _ = protocol([{'tools': [tool(f'entry_{i}', inputSchema=s) for i, s in enumerate(schemas)]}])
        clients = mcp_client.McpClients(http_transport=transport)
        try:
            tools, warnings = await clients.start([config()])
            assert bool(tools) is accepted, warnings
            assert bool(warnings) is not accepted
        finally:
            await clients.stop()


@pytest.mark.parametrize('schema', [
    {'type': 'object', 'properties': {'nested': {'type': 'not-a-type'}}},
    {'type': 'object', '$defs': {'nested': {'$schema': 'https://json-schema.org/draft/2020-12/schema', 'type': 'not-a-type'}}},
    {'const': {'hidden': {'type': 'not-a-type'}}, '$ref': '#/const/hidden'},
    {'type': 'object', 'properties': {'nested': {'$ref': 'https://never-fetch.invalid/schema'}}},
])
async def test_catalog_traversal_still_rejects_invalid_nested_and_reference_targets(schema):
    from dream.core.tool_validation import validate_external_schemas
    assert await validate_external_schemas([schema]) is not None


async def test_only_catalog_validation_gets_startup_cpu_budget(monkeypatch):
    import asyncio
    from dream.core.tool_validation import validate_external_schemas, validate_external
    original = asyncio.create_subprocess_exec
    commands = []

    async def capture(*args, **kwargs):
        commands.append(args)
        return await original(*args, **kwargs)

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', capture)
    assert await validate_external_schemas([{'type': 'object'}]) is None
    assert await validate_external({'type': 'object'}, {}, purpose='input') is None
    assert await validate_external({'type': 'object'}, {}, purpose='output') is None
    assert '--catalog' in commands[0]
    assert all('--catalog' not in command for command in commands[1:])



@pytest.mark.parametrize('item, accepted', [(5, False), ({'type': 'integer'}, True)])
async def test_catalog_checks_mixed_dialect_keywords_ignored_by_parent(item, accepted):
    from dream.core.tool_validation import validate_external_schemas
    schema = {
        '$schema': 'http://json-schema.org/draft-07/schema#',
        'type': 'object',
        'properties': {'nested': {
            '$schema': 'https://json-schema.org/draft/2020-12/schema',
            'type': 'array', 'prefixItems': [item],
        }},
    }
    assert (await validate_external_schemas([schema]) is None) is accepted
