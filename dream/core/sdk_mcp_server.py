# MIT License
#
# Copyright (c) 2025 Anthropic, PBC
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Dream-owned SDK MCP dispatch with bounded validation for external schemas.

Schema and result compatibility helpers adapted from claude-agent-sdk 0.2.152.
The registered handler keeps Dream's existing middleware and permission context.
"""
from __future__ import annotations

import logging
import types as builtin_types
from typing import Annotated, Any, Union, get_args, get_origin, is_typeddict
from typing import get_type_hints as _get_type_hints

from anyio.lowlevel import checkpoint_if_cancelled
from claude_agent_sdk import McpSdkServerConfig, SdkMcpTool
from claude_agent_sdk import create_sdk_mcp_server as _empty_sdk_server
from mcp.types import CallToolResult, Tool

from . import tool_validation

logger = logging.getLogger(__name__)


def _python_type_to_json_schema(py_type: Any) -> dict[str, Any]:
    """Convert a Python type annotation to a JSON Schema dict."""
    origin = get_origin(py_type)

    # NotRequired/Required/ReadOnly survive include_extras=True; unwrap them
    if getattr(origin, "_name", None) in ("NotRequired", "Required", "ReadOnly"):
        return _python_type_to_json_schema(get_args(py_type)[0])

    if origin is Annotated:
        args = get_args(py_type)
        schema = _python_type_to_json_schema(args[0])
        for meta in args[1:]:
            if isinstance(meta, str):
                schema["description"] = meta
                break
        return schema

    if py_type is str:
        return {"type": "string"}
    if py_type is int:
        return {"type": "integer"}
    if py_type is float:
        return {"type": "number"}
    if py_type is bool:
        return {"type": "boolean"}

    origin = getattr(py_type, "__origin__", None)

    if origin is Union or isinstance(py_type, builtin_types.UnionType):
        args = py_type.__args__
        non_none = [a for a in args if a is not builtin_types.NoneType]
        if len(non_none) == 1:
            return _python_type_to_json_schema(non_none[0])
        return {"anyOf": [_python_type_to_json_schema(a) for a in non_none]}

    if origin is list:
        item_args = getattr(py_type, "__args__", None)
        if item_args:
            return {"type": "array", "items": _python_type_to_json_schema(item_args[0])}
        return {"type": "array"}
    if origin is dict:
        return {"type": "object"}

    if py_type is list:
        return {"type": "array"}
    if py_type is dict:
        return {"type": "object"}

    if is_typeddict(py_type):
        return _typeddict_to_json_schema(py_type)

    return {"type": "string"}


def _typeddict_to_json_schema(td_class: type) -> dict[str, Any]:
    """Convert a TypedDict class to a JSON Schema dict."""
    hints = _get_type_hints(td_class, include_extras=True)

    properties: dict[str, Any] = {}
    for field_name, field_type in hints.items():
        properties[field_name] = _python_type_to_json_schema(field_type)

    required_keys = getattr(td_class, "__required_keys__", set(properties.keys()))
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
    }
    if required_keys:
        schema["required"] = sorted(required_keys)
    return schema


def _build_input_schema(tool_def: SdkMcpTool[Any]) -> dict[str, Any]:
    """Turn a tool's declared input_schema into the JSON Schema sent on the wire."""
    if isinstance(tool_def.input_schema, dict):
        if (
            "type" in tool_def.input_schema
            and "properties" in tool_def.input_schema
            and isinstance(tool_def.input_schema["type"], str)
        ):
            return tool_def.input_schema
        properties = {
            param_name: _python_type_to_json_schema(param_type)
            for param_name, param_type in tool_def.input_schema.items()
        }
        return {
            "type": "object",
            "properties": properties,
            "required": list(properties.keys()),
        }
    if is_typeddict(tool_def.input_schema):
        return _typeddict_to_json_schema(tool_def.input_schema)
    return {"type": "object", "properties": {}}


def _build_meta(tool_def: SdkMcpTool[Any]) -> dict[str, Any] | None:
    # Client-specific hints travel in _meta under namespaced keys because MCP
    # clients drop annotation fields they do not know. maxResultSizeChars is
    # the size up to which Claude Code keeps a tool result inline rather than
    # persisting it and showing a preview; it rides on the annotations object
    # as an extra (or subclass-declared) field.
    max_size = getattr(tool_def.annotations, "maxResultSizeChars", None)
    if max_size is None:
        return None
    return {"anthropic/maxResultSizeChars": max_size}


def _tool_error_result(message: str) -> CallToolResult:
    return CallToolResult.model_validate(
        {"content": [{"type": "text", "text": message}], "isError": True}
    )


def _convert_tool_content(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map the content of a tool handler's result dict to MCP content blocks.

    Text and image blocks pass through. Resource links and text resources are
    flattened to text because that is what the CLI renders; binary resources
    and unknown block types are dropped with a warning.
    """
    content: list[dict[str, Any]] = []
    for item in items:
        item_type = item.get("type")
        if item_type == "text":
            content.append({"type": "text", "text": item["text"]})
        elif item_type == "image":
            content.append(
                {"type": "image", "data": item["data"], "mimeType": item["mimeType"]}
            )
        elif item_type == "resource_link":
            parts = [
                str(part)
                for part in (item.get("name"), item.get("uri"), item.get("description"))
                if part
            ]
            content.append(
                {"type": "text", "text": "\n".join(parts) if parts else "Resource link"}
            )
        elif item_type == "resource":
            resource = item.get("resource") or {}
            if "text" in resource:
                content.append({"type": "text", "text": resource["text"]})
            else:
                logger.warning(
                    "Binary embedded resource cannot be converted to text, skipping"
                )
        else:
            logger.warning(
                "Unsupported content type %r in tool result, skipping", item_type
            )
    return content


def create_sdk_mcp_server(
    name: str, version: str = "1.0.0", tools: list[SdkMcpTool[Any]] | None = None,
) -> McpSdkServerConfig:
    """Build the SDK's public server config without inline external validation.

    External identity is assigned by the host when tools are discovered. Names,
    descriptions, annotations and model arguments cannot select this boundary.
    """
    tools = tools or []
    tools_by_name = {tool.name: tool for tool in tools}
    schemas = {
        tool.name: tool.input_schema if tool_validation.is_external_tool(tool)
        else _build_input_schema(tool)
        for tool in tools
    }
    wire_tools = [Tool.model_validate({
        "name": tool.name,
        "description": tool.description,
        "inputSchema": schemas[tool.name],
        "annotations": tool.annotations,
        "_meta": _build_meta(tool),
    }) for tool in tools]
    # The SDK registers this server's identity for cancellation forwarding on
    # MCP 1.x. Its public empty factory preserves that bridge contract without
    # admitting any untrusted schema to the SDK's synchronous validator.
    config = _empty_sdk_server(name=name, version=version, tools=[])
    server = config["instance"]

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return wire_tools

    # MCP's default validation runs synchronous jsonschema before this handler.
    # A typed result also prevents its output-normalization path validating again.
    async def run_tool(tool_name: str, arguments: dict[str, Any]) -> CallToolResult:
        tool = tools_by_name.get(tool_name)
        if tool is None:
            return _tool_error_result(f"Tool '{tool_name}' not found")
        try:
            if tool_validation.is_external_tool(tool):
                error = await tool_validation.validate_external(schemas[tool_name], arguments)
            else:
                error = tool_validation.validate_arguments(schemas[tool_name], arguments)
            if error:
                return _tool_error_result(error)
            result = await tool.handler(arguments)
            return CallToolResult.model_validate({
                "content": _convert_tool_content(result.get("content", [])),
                "isError": bool(result.get("is_error") or result.get("isError")),
            })
        except Exception as exc:
            return _tool_error_result(str(exc))

    @server.call_tool(validate_input=False)
    async def call_tool(tool_name: str, arguments: dict[str, Any]) -> CallToolResult:
        result = await run_tool(tool_name, arguments)
        # MCP 1.x already answers cancellation. Never emit a second response if
        # a middleware layer completed after its inherited scope was cancelled.
        await checkpoint_if_cancelled()
        return result

    return config
