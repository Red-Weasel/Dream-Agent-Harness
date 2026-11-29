"""The actual in-process MCP request boundary, without a CLI or model."""
from __future__ import annotations

import asyncio
import time
from typing import Annotated, NotRequired, TypedDict

import pytest
from claude_agent_sdk import SdkMcpTool, ToolAnnotations
from mcp import types

from dream.core import tool_validation
from dream.tools import registry


SCHEMA = {"type": "object", "properties": {"count": {"type": "integer"}}, "required": ["count"]}


async def call(server, name="remote__count", arguments=None):
    # MCP SDK 2 (DREAM-791): the server's registered tools/call handler, given the request's typed params as
    # the SDK's runner gives them. It returns the CallToolResult itself.
    entry = server["instance"].get_request_handler("tools/call")
    assert entry.params_type is types.CallToolRequestParams
    return await entry.handler(None, types.CallToolRequestParams(name=name, arguments=arguments or {}))


async def test_sdk_dispatch_delegates_external_validation_before_handler(monkeypatch):
    validations, executions = [], []

    async def validate(schema, value, *, purpose="input"):
        validations.append((schema, value, purpose))
        return "External schema refused. Nothing ran."

    async def handler(arguments):
        executions.append(arguments)
        return {"content": []}

    tool = SdkMcpTool("remote__count", "count", SCHEMA, handler)
    monkeypatch.setattr(tool_validation, "is_external_tool", lambda candidate: candidate is tool, raising=False)
    monkeypatch.setattr(tool_validation, "validate_external", validate, raising=False)
    server = registry.create_sdk_mcp_server("test", tools=[tool])
    result = await call(server, arguments={"count": 1})
    assert validations == [(SCHEMA, {"count": 1}, "input")]
    assert result.is_error and not executions
    assert result.content[0].text == "External schema refused. Nothing ran."


def make_tool(schema=SCHEMA, *, external=False, name="remote__count", result=None, annotations=None):
    executions = []

    async def handler(arguments):
        executions.append(arguments)
        return result if result is not None else {"content": [{"type": "text", "text": "worked"}]}

    tool = SdkMcpTool(name, "Count values", schema, handler, annotations=annotations)
    if external:
        tool_validation.mark_external_tool(tool)
    return tool, executions


async def listed(server):
    entry = server["instance"].get_request_handler("tools/list")
    return (await entry.handler(None, entry.params_type())).tools


@pytest.mark.parametrize("external", [False, True])
async def test_real_dispatch_validates_local_defs_and_keeps_argument_values_private(external):
    schema = {
        "type": "object", "$defs": {"count": {"type": "integer", "minimum": 0}},
        "properties": {"count": {"$ref": "#/$defs/count"}}, "required": ["count"],
    }
    tool, executions = make_tool(schema, external=external)
    server = registry.create_sdk_mcp_server("test", tools=[tool])
    assert not (await call(server, arguments={"count": 0})).is_error
    for args in ({}, {"count": "private-input-value"}, {"count": -1}):
        result = await call(server, arguments=args)
        assert result.is_error
        assert "private-input-value" not in result.content[0].text
    assert executions == [{"count": 0}]


async def test_external_schema_without_properties_is_not_reinterpreted():
    schema = {"type": "object", "required": ["count"], "additionalProperties": True}
    tool, executions = make_tool(schema, external=True)
    server = registry.create_sdk_mcp_server("test", tools=[tool])
    assert (await listed(server))[0].input_schema == schema
    assert (await call(server)).is_error
    assert not (await call(server, arguments={"count": 2})).is_error
    assert executions == [{"count": 2}]


NativeArguments = TypedDict("NativeArguments", {
    "count": Annotated[int, "How many values"], "note": NotRequired[str],
})


@pytest.mark.parametrize("schema,args", [({"count": int}, {"count": 1}), (NativeArguments, {"count": 2})])
async def test_native_shorthand_and_typed_dict_keep_sdk_wire_semantics_without_external_work(monkeypatch, schema, args):
    from claude_agent_sdk import create_sdk_mcp_server as sdk_factory

    async def forbidden(*args, **kwargs):
        pytest.fail("native tool entered external subprocess validation")

    monkeypatch.setattr(tool_validation, "validate_external", forbidden)
    tool, executions = make_tool(schema, name="native")
    server = registry.create_sdk_mcp_server("test", tools=[tool])
    expected = await listed(sdk_factory("reference", tools=[tool]))
    assert (await listed(server))[0].model_dump() == expected[0].model_dump()
    assert not (await call(server, "native", args)).is_error
    assert executions == [args]


async def test_wire_annotations_and_always_load_survive_but_host_identity_is_absent():
    from dream.core.backends.anthropic import ALWAYS_LOAD_META, always_load

    annotations = ToolAnnotations(readOnlyHint=True, destructiveHint=False, maxResultSizeChars=321)
    tool, _ = make_tool(external=True, annotations=annotations)
    server = always_load(registry.create_sdk_mcp_server("test", tools=[tool]), [tool.name])
    wire = (await listed(server))[0]
    assert wire.annotations.read_only_hint and not wire.annotations.destructive_hint
    assert wire.meta == {"anthropic/maxResultSizeChars": 321, ALWAYS_LOAD_META: True}
    assert "_dream_" not in wire.model_dump_json()


@pytest.mark.parametrize("flag", ["isError", "is_error"])
async def test_image_text_resource_and_error_conversion(flag):
    result = {flag: True, "content": [
        {"type": "text", "text": "hello"},
        {"type": "image", "data": "YWJj", "mimeType": "image/png"},
        {"type": "resource_link", "name": "Example", "uri": "file:///example", "description": "resource"},
        {"type": "resource", "resource": {"text": "embedded"}},
        {"type": "resource", "resource": {"blob": "YWJj"}},
        {"type": "unknown"},
    ]}
    tool, executions = make_tool(result=result)
    answer = await call(registry.create_sdk_mcp_server("test", tools=[tool]), arguments={"count": 1})
    assert answer.is_error
    assert [item.type for item in answer.content] == ["text", "image", "text", "text"]
    assert answer.content[1].data == "YWJj" and answer.content[1].mime_type == "image/png"
    assert answer.content[2].text == "Example\nfile:///example\nresource"
    assert answer.content[3].text == "embedded"
    assert len(executions) == 1


async def test_unknown_tool_handler_exception_and_cancellation():
    async def broken(args):
        raise ValueError("handler failed")

    tool = SdkMcpTool("broken", "broken", {}, broken)
    server = registry.create_sdk_mcp_server("test", tools=[tool])
    unknown = await call(server, "missing")
    assert unknown.is_error and "not found" in unknown.content[0].text
    failed = await call(server, "broken")
    assert failed.is_error and failed.content[0].text == "handler failed"

    async def cancelled(args):
        raise asyncio.CancelledError

    tool.handler = cancelled
    with pytest.raises(asyncio.CancelledError):
        await call(server, "broken")


async def test_guards_checkpoint_and_custom_registry_wrappers_preserve_host_marker(monkeypatch):
    from dream import extensions
    from dream.tools import session_tools

    tool, executions = make_tool(external=True)
    monkeypatch.setattr(registry, "_BASE_TOOLS", [])
    monkeypatch.setattr(registry, "_load_custom_tools", lambda: ([], []))
    monkeypatch.setattr(session_tools, "enabled", lambda: False)
    guarded = extensions.guard_tool(tool)
    assert tool_validation.is_external_tool(guarded)

    def wrap(inner):
        async def handler(args):
            return await inner.handler(args)
        return SdkMcpTool(inner.name, inner.description, inner.input_schema, handler)

    built = registry.build(extra_tools=[tool], wrap_tool=wrap)
    wrapped = built["tools"][0]
    assert tool_validation.is_external_tool(wrapped)
    calls = []

    async def refused(schema, args, **kwargs):
        calls.append(args)
        return "External input refused. Nothing ran."

    monkeypatch.setattr(tool_validation, "validate_external", refused)
    result = await call(built["server"], arguments={"count": 3})
    assert result.is_error and calls == [{"count": 3}] and not executions


async def test_names_and_json_cannot_forge_host_marker(monkeypatch):
    tool, executions = make_tool({"type": "object", "properties": {}}, name="external__marked")
    marked, _ = make_tool(external=True)
    # Copy only attacker-representable values into every marker-looking field.
    for key in vars(marked):
        if key.startswith("_dream_"):
            setattr(tool, key, True)
    tool.annotations = ToolAnnotations(**{"_dream_external_tool": True})
    assert not tool_validation.is_external_tool(tool)

    async def forbidden(*args, **kwargs):
        pytest.fail("wire data forged the host marker")

    monkeypatch.setattr(tool_validation, "validate_external", forbidden)
    result = await call(registry.create_sdk_mcp_server("test", tools=[tool]), "external__marked",
                        {"_dream_external_tool": True})
    assert not result.is_error and len(executions) == 1


async def test_external_validation_cancellation_never_enters_handler(monkeypatch):
    entered = asyncio.Event()

    async def validating(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(tool_validation, "validate_external", validating)
    tool, executions = make_tool(external=True)
    task = asyncio.create_task(call(registry.create_sdk_mcp_server("test", tools=[tool]), arguments={"count": 1}))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not executions


async def test_sdk_bridge_recognizes_owned_server_cancellation():
    # This is an SDK bridge assertion, not a production dependency on its internals.
    from claude_agent_sdk._internal._mcp_compat import can_cancel_requests
    server = registry.create_sdk_mcp_server("test", tools=[])
    assert can_cancel_requests(server["instance"])


async def test_cancelled_scope_cannot_publish_late_handler_result():
    import anyio

    entered = anyio.Event()
    returned = []

    async def slow_handler(args):
        entered.set()
        try:
            await anyio.sleep_forever()
        except anyio.get_cancelled_exc_class():
            # A middleware layer can finish while its request scope is cancelled.
            return {"content": [{"type": "text", "text": "late"}]}

    tool = SdkMcpTool("slow", "slow", {}, slow_handler)
    server = registry.create_sdk_mcp_server("test", tools=[tool])

    async def invoke():
        returned.append(await call(server, "slow"))

    async with anyio.create_task_group() as group:
        group.start_soon(invoke)
        await entered.wait()
        group.cancel_scope.cancel()
    assert not returned


async def test_external_validation_never_calls_inline_jsonschema(monkeypatch):
    import jsonschema

    def forbidden(*args, **kwargs):
        pytest.fail("external schema evaluated synchronously in the SDK process")

    monkeypatch.setattr(jsonschema, "validate", forbidden)
    monkeypatch.setattr(tool_validation, "validate_arguments", forbidden)
    tool, executions = make_tool(external=True)
    server = registry.create_sdk_mcp_server("test", tools=[tool])
    assert not (await call(server, arguments={"count": 1})).is_error
    assert executions == [{"count": 1}]


@pytest.mark.parametrize("kind", ["dependencies", "pattern"])
async def test_hostile_external_schema_is_bounded_at_actual_sdk_boundary(kind):
    if kind == "pattern":
        schema = {"type": "object", "properties": {"text": {"type": "string", "pattern": "^(a+)+$"}}}
        args = {"text": "a" * 38 + "!"}
    else:
        definitions = {"level0": {}}
        for level in range(1, 31):
            definitions[f"level{level}"] = {"allOf": [{"$ref": f"#/definitions/level{level - 1}"}] * 2}
        schema = {
            "$schema": "http://json-schema.org/draft-07/schema#", "type": "object", "properties": {},
            "definitions": definitions, "dependencies": {"text": {"$ref": "#/definitions/level30"}},
        }
        args = {"text": "private-input-value"}
    tool, executions = make_tool(schema, external=True)
    server = registry.create_sdk_mcp_server("test", tools=[tool])
    start = time.monotonic()
    result = await asyncio.wait_for(call(server, arguments=args), timeout=8)
    elapsed = time.monotonic() - start
    assert result.is_error and not executions
    assert elapsed < 8
    assert len(result.content[0].text) <= 300
    assert "private-input-value" not in result.content[0].text
