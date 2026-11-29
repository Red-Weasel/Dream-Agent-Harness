"""DREAM-791: what Dream's MCP servers put on the wire, through the paths their callers use.

The in-process servers are driven the way the Claude Agent SDK drives them (its bridge feeds raw
JSON-RPC to ``Server.run`` over a memory transport); the stdio servers are real child processes
spoken to in raw JSON-RPC lines, in the handshake era old CLIs use and in the 2026-07-28 era.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest
from claude_agent_sdk import SdkMcpTool, ToolAnnotations
from claude_agent_sdk._internal.sdk_mcp_bridge import SdkMcpBridge

from dream.core.backends.anthropic import ALWAYS_LOAD_META, always_load
from dream.core.sdk_mcp_server import create_sdk_mcp_server

ROOT = Path(__file__).resolve().parents[1]
LEGACY = "2025-06-18"
MODERN = "2026-07-28"


def _initialize(version=LEGACY, request_id=0):
    return {"jsonrpc": "2.0", "id": request_id, "method": "initialize", "params": {
        "protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "probe", "version": "0"}}}


class InProcess:
    """One SDK bridge session over a server instance: raw JSON-RPC in, raw JSON-RPC out."""

    def __init__(self, server):
        self.bridge = SdkMcpBridge("probe", server)
        self.next_id = 0

    async def __aenter__(self):
        self.initialized = await self.bridge.handle(_initialize())
        await self.bridge.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return self

    async def __aexit__(self, *exc):
        await self.bridge.aclose()

    async def request(self, method, params=None):
        self.next_id += 1
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None:
            message["params"] = params
        return await asyncio.wait_for(self.bridge.handle(message), 20)


def _tools():
    calls = []

    async def plain(args):
        calls.append(args)
        return {"content": [{"type": "text", "text": "hello"},
                            {"type": "image", "data": "YWJj", "mimeType": "image/png"}]}

    async def refuses(args):
        return {"content": [{"type": "text", "text": "refused"}], "is_error": True}

    async def raises(args):
        raise ValueError("handler failed")

    schema = {"type": "object", "properties": {"count": {"type": "integer", "minimum": 0}}, "required": ["count"],
              "additionalProperties": False, "$defs": {"unused": {"type": "string"}}}
    return calls, [
        SdkMcpTool("plain", "Plain tool", schema, plain,
                   annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, maxResultSizeChars=321)),
        SdkMcpTool("refuses", "Refusing tool", {"text": str}, refuses),
        SdkMcpTool("raises", "Raising tool", {}, raises, annotations=ToolAnnotations(title="Raises")),
        SdkMcpTool("remote__later", "Deferred external tool", {"type": "object", "properties": {}}, plain),
    ]


async def test_in_process_server_wire():
    calls, tools = _tools()
    server = always_load(create_sdk_mcp_server("probe", "9.9.9", tools), ["plain", "refuses", "raises"])
    async with InProcess(server["instance"]) as session:
        assert session.initialized["result"]["serverInfo"] == {"name": "probe", "version": "9.9.9"}
        assert session.initialized["result"]["protocolVersion"] == LEGACY
        assert session.initialized["result"]["capabilities"]["tools"] == {"listChanged": False}
        listing = (await session.request("tools/list"))["result"]
        assert listing == {"tools": [
            {"name": "plain", "description": "Plain tool", "inputSchema": tools[0].input_schema,
             "annotations": {"readOnlyHint": True, "destructiveHint": False},
             "_meta": {"anthropic/maxResultSizeChars": 321, ALWAYS_LOAD_META: True}},
            {"name": "refuses", "description": "Refusing tool", "_meta": {ALWAYS_LOAD_META: True},
             "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
            {"name": "raises", "description": "Raising tool", "annotations": {"title": "Raises"},
             "_meta": {ALWAYS_LOAD_META: True},
             "inputSchema": {"type": "object", "properties": {}, "required": []}},
            {"name": "remote__later", "description": "Deferred external tool",
             "inputSchema": {"type": "object", "properties": {}}},
        ]}
        # A second listing is the same listing: the stamp does not accumulate.
        assert (await session.request("tools/list"))["result"] == listing

        results = {}
        for label, name, arguments in (("ok", "plain", {"count": 1}), ("invalid", "plain", {"count": -1}),
                                       ("refused", "refuses", {"text": "x"}), ("raised", "raises", {}),
                                       ("unknown", "missing", {}), ("no_arguments", "raises", None)):
            params = {"name": name} if arguments is None else {"name": name, "arguments": arguments}
            results[label] = await session.request("tools/call", params)
        assert all("error" not in answer for answer in results.values()), results
        assert results["ok"]["result"] == {"isError": False, "content": [
            {"type": "text", "text": "hello"}, {"type": "image", "data": "YWJj", "mimeType": "image/png"}]}
        assert results["refused"]["result"] == {"isError": True, "content": [{"type": "text", "text": "refused"}]}
        assert results["raised"]["result"] == {"isError": True, "content": [{"type": "text", "text": "handler failed"}]}
        assert results["no_arguments"]["result"] == results["raised"]["result"]
        assert results["unknown"]["result"] == {
            "isError": True, "content": [{"type": "text", "text": "Tool 'missing' not found"}]}
        assert results["invalid"]["result"]["isError"] and calls == [{"count": 1}]


async def test_registry_server_lists_every_dream_tool_as_defined():
    from dream.tools import registry

    built = registry.build()
    by_name = {tool.name: tool for tool in built["tools"]}
    async with InProcess(built["server"]["instance"]) as session:
        listing = (await session.request("tools/list"))["result"]
    assert [tool["name"] for tool in listing["tools"]] == [tool.name for tool in built["tools"]]
    for wire in listing["tools"]:
        tool = by_name[wire["name"]]
        assert wire["description"] == tool.description
        if isinstance(tool.input_schema, dict) and isinstance(tool.input_schema.get("type"), str) \
                and "properties" in tool.input_schema:
            assert wire["inputSchema"] == tool.input_schema
        assert wire["_meta"][ALWAYS_LOAD_META] is True
        assert set(wire) <= {"name", "description", "inputSchema", "annotations", "_meta"}


async def test_a_cancelled_call_ends_once_and_the_server_keeps_serving():
    entered, released = asyncio.Event(), asyncio.Event()

    async def slow(args):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            released.set()
            # A middleware layer can finish while its request scope is cancelled.
            return {"content": [{"type": "text", "text": "late"}]}

    async def quick(args):
        return {"content": [{"type": "text", "text": "still here"}]}

    server = create_sdk_mcp_server("probe", tools=[SdkMcpTool("slow", "slow", {}, slow),
                                                   SdkMcpTool("quick", "quick", {}, quick)])
    async with InProcess(server["instance"]) as session:
        pending = asyncio.create_task(session.bridge.handle(
            {"jsonrpc": "2.0", "id": 77, "method": "tools/call", "params": {"name": "slow", "arguments": {}}}))
        await asyncio.wait_for(entered.wait(), 5)
        await session.bridge.handle({"jsonrpc": "2.0", "method": "notifications/cancelled",
                                     "params": {"requestId": 77, "reason": "stop"}})
        answer = await asyncio.wait_for(pending, 5)
        assert released.is_set()
        # Exactly one answer for the id, and it is the cancellation, never the late result.
        assert "result" not in answer and answer["id"] == 77 and "cancel" in answer["error"]["message"].lower()
        again = await session.request("tools/call", {"name": "quick", "arguments": {}})
        assert again["result"]["content"] == [{"type": "text", "text": "still here"}]


class Stdio:
    """A stdio MCP server as a child process, spoken to in raw newline-delimited JSON-RPC."""

    def __init__(self, module, env):
        self.module, self.env, self.next_id = module, env, 0

    async def __aenter__(self):
        self.process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", self.module, cwd=str(ROOT), env={**os.environ, **self.env},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=16 * 1024 * 1024)
        return self

    async def __aexit__(self, *exc):
        self.process.stdin.close()
        try:
            await asyncio.wait_for(self.process.wait(), 10)
        except asyncio.TimeoutError:
            self.process.kill()
            await self.process.wait()

    async def send(self, message):
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        await self.process.stdin.drain()

    async def request(self, method, params=None, meta=None):
        self.next_id += 1
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None or meta is not None:
            message["params"] = {**(params or {}), **({"_meta": meta} if meta else {})}
        await self.send(message)
        while True:
            line = await asyncio.wait_for(self.process.stdout.readline(), 30)
            if not line:
                raise AssertionError((await self.process.stderr.read()).decode(errors="replace")[-2000:])
            answer = json.loads(line)
            if answer.get("id") == self.next_id:
                return answer


_ENVELOPE = {"io.modelcontextprotocol/protocolVersion": MODERN,
             "io.modelcontextprotocol/clientInfo": {"name": "probe", "version": "0"},
             "io.modelcontextprotocol/clientCapabilities": {}}


@pytest.fixture
def child_env(tmp_path, monkeypatch):
    for name in ("DREAM_PARENT_BRIDGE_FILE", "DREAM_REQUIRE_PARENT_BRIDGE", "DREAM_DEEPSLEEP_BRIDGE_FILE"):
        monkeypatch.delenv(name, raising=False)
    return {"DREAM_SESSION_ID": "wire-791", "DREAM_DB": str(tmp_path / "wire.db"), "DREAM_WORKSPACE": str(tmp_path)}


@pytest.mark.parametrize("version", ["2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"])
async def test_standalone_stdio_server_serves_handshake_clients(child_env, version):
    from dream import __version__
    from dream.mcp import server as standalone

    async with Stdio("dream.mcp", child_env) as child:
        hello = await child.request("initialize", _initialize(version)["params"])
        assert hello["result"]["protocolVersion"] == version
        assert hello["result"]["serverInfo"]["name"] == "dream"
        assert hello["result"]["serverInfo"]["version"] == __version__
        assert hello["result"]["capabilities"]["tools"] == {"listChanged": False}
        await child.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        listing = (await child.request("tools/list"))["result"]
        assert listing == {"tools": [
            {"name": tool.name, "description": tool.description, "inputSchema": tool.input_schema}
            for tool in standalone._EXPOSED]}
        notes = (await child.request("tools/call", {"name": "read_notes", "arguments": {}}))["result"]
        unknown = (await child.request("tools/call", {"name": "nope", "arguments": {}}))["result"]
        assert notes == {"isError": False, "content": [{"type": "text", "text": "No working notes this session."}]}
        assert unknown["isError"] is False and unknown["content"][0]["text"].startswith(
            "Error: unknown Dream tool 'nope'.")
        # Arguments are still checked against the listed schema before the tool runs, as MCP SDK 1 did.
        refused = (await child.request("tools/call", {"name": "note", "arguments": {}}))["result"]
        assert refused == {"isError": True, "content": [
            {"type": "text", "text": "Input validation error: 'text' is a required property"}]}


@pytest.mark.parametrize("version", ["2024-11-05", "2025-11-25"])
async def test_deepsleep_stdio_server_serves_handshake_clients(child_env, version):
    from dream.mcp import deepsleep

    async with Stdio("dream.mcp.deepsleep", child_env) as child:
        hello = await child.request("initialize", _initialize(version)["params"])
        assert hello["result"]["protocolVersion"] == version
        assert hello["result"]["serverInfo"]["name"] == "dream_deepsleep"
        await child.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        listing = (await child.request("tools/list"))["result"]
        assert [tool["name"] for tool in listing["tools"]] == [tool.name for tool in deepsleep.TOOLS]
        links = (await child.request("tools/call", {"name": "links", "arguments": {}}))["result"]
        unknown = (await child.request("tools/call", {"name": "nope"}))["result"]
        assert links == {"isError": True, "content": [{"type": "text", "text": (
            "This is not a DeepSleep terminal: no board key was passed to these tools. Nothing was sent.")}]}
        assert unknown == {"isError": True, "content": [{"type": "text", "text": "Unknown tool nope."}]}


@pytest.mark.parametrize("module", ["dream.mcp", "dream.mcp.deepsleep"])
async def test_stdio_servers_serve_the_2026_07_28_protocol_without_a_handshake(child_env, module):
    from dream.mcp import deepsleep
    from dream.mcp import server as standalone

    expected = standalone._EXPOSED if module == "dream.mcp" else deepsleep.TOOLS
    async with Stdio(module, child_env) as child:
        found = (await child.request("server/discover", meta=_ENVELOPE))["result"]
        assert MODERN in found["supportedVersions"] and "tools" in found["capabilities"]
        listing = (await child.request("tools/list", meta=_ENVELOPE))["result"]
        assert listing["resultType"] == "complete"
        assert [tool["name"] for tool in listing["tools"]] == [tool.name for tool in expected]
        for wire, tool in zip(listing["tools"], expected):
            assert wire["description"] == tool.description and wire["inputSchema"] == tool.input_schema
        unknown = (await child.request("tools/call", {"name": "nope", "arguments": {}}, meta=_ENVELOPE))["result"]
        assert unknown["content"][0]["type"] == "text" and unknown["resultType"] == "complete"
        # The era is the connection's: a handshake after it is refused, and the server goes on serving.
        refused = await child.request("initialize", _initialize(LEGACY)["params"])
        assert "error" in refused
        assert "tools" in (await child.request("tools/list", meta=_ENVELOPE))["result"]


@pytest.mark.parametrize("mode", ["legacy", "auto"])
@pytest.mark.parametrize("module", ["dream.mcp", "dream.mcp.deepsleep"])
async def test_the_sdk_client_round_trips_each_stdio_server(child_env, module, mode):
    """The SDK's own client, as an old CLI connects (initialize handshake) and as a new one does."""
    from mcp import Client, StdioServerParameters

    from dream.mcp import deepsleep
    from dream.mcp import server as standalone

    standalone_server = module == "dream.mcp"
    expected = standalone._EXPOSED if standalone_server else deepsleep.TOOLS
    parameters = StdioServerParameters(command=sys.executable, args=["-m", module], env=child_env, cwd=str(ROOT))
    async with Client(parameters, mode=mode) as client:
        assert client.protocol_version == (MODERN if mode == "auto" else "2025-11-25")
        listing = await client.list_tools()
        assert [tool.name for tool in listing.tools] == [tool.name for tool in expected]
        assert [tool.input_schema for tool in listing.tools] == [tool.input_schema for tool in expected]
        name = "read_notes" if standalone_server else "links"
        result = await client.call_tool(name, {})
        assert result.is_error is (not standalone_server) and result.content[0].type == "text"
        refused = await client.call_tool("note" if standalone_server else "board_post", {})
        assert refused.is_error and refused.content[0].text == "Input validation error: 'text' is a required property"


async def test_one_tool_the_protocol_refuses_does_not_hide_the_others(caplog):
    """MCP SDK 2 answers a whole tools/list with an error when one tool's definition fails the protocol's schema
    (SDK 1 sent it as it was). Dream's servers leave that tool out, say so in the log, and serve the rest."""
    import mcp.types as types

    from dream.core import tool_validation
    from dream.mcp.server import tool_server

    async def handler(args):
        return {"content": [{"type": "text", "text": "ran"}]}

    good = SdkMcpTool("good", "Good", {"type": "object", "properties": {}}, handler)
    bad = SdkMcpTool("remote__bad", "No object type", {"properties": {"a": {"type": "string"}}}, handler)
    tool_validation.mark_external_tool(bad)   # an external tool's schema is served as its server gave it
    with caplog.at_level("WARNING"):
        async with InProcess(create_sdk_mcp_server("probe", tools=[good, bad])["instance"]) as session:
            listing = await session.request("tools/list")
            assert [tool["name"] for tool in listing["result"]["tools"]] == ["good"]
            assert (await session.request("tools/call", {"name": "good", "arguments": {}}))["result"]["isError"] is False
    assert "'remote__bad' is left out of the tool list" in caplog.text and "'good'" not in caplog.text

    async def list_tools():
        return [types.Tool(name="good", input_schema={"type": "object"}), types.Tool(name="bad", input_schema={})]

    async def call_tool(name, arguments):
        return types.CallToolResult(content=[types.TextContent(type="text", text=name)])

    async with InProcess(tool_server("probe", "1", list_tools, call_tool)) as session:
        assert [tool["name"] for tool in (await session.request("tools/list"))["result"]["tools"]] == ["good"]
        assert (await session.request("tools/call", {"name": "good", "arguments": {}}))["result"]["content"] == [
            {"type": "text", "text": "good"}]


def _load_blender_bridge(monkeypatch):
    from dream.media import blender_live

    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    monkeypatch.syspath_prepend(str(blender_live.RUNTIME))
    monkeypatch.delitem(sys.modules, "scene_snapshots", raising=False)
    spec = importlib.util.spec_from_file_location("dream791_bridge", blender_live.RUNTIME / "bridge.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_blender_bridge_wire(monkeypatch, tmp_path):
    bridge = _load_blender_bridge(monkeypatch)
    monkeypatch.chdir(tmp_path)
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 16

    class Fake:
        def send_command(self, kind, params=None):
            if kind == "get_viewport_screenshot":
                Path(params["filepath"]).write_bytes(png)
                return {"width": 4, "height": 4}
            raise Exception(f"{kind} broke")

    monkeypatch.setattr(bridge, "get_blender_connection", lambda: Fake())
    lowlevel = getattr(bridge.mcp, "_lowlevel_server", None) or bridge.mcp._mcp_server
    async with InProcess(lowlevel) as session:
        listing = (await session.request("tools/list"))["result"]
        shot = await session.request("tools/call", {"name": "get_viewport_screenshot", "arguments": {}})
        listed = await session.request("tools/call", {"name": "list_scene_snapshots", "arguments": {}})
        failed = await session.request("tools/call", {"name": "get_object_info", "arguments": {"object_name": "x"}})
    assert session.initialized["result"]["serverInfo"]["name"] == "BlenderMCP"
    assert [tool["name"] for tool in listing["tools"]] == [
        "list_scene_snapshots", "restore_scene_snapshot", "get_scene_info", "get_object_info",
        "get_viewport_screenshot", "execute_blender_code", "describe_node_type", "bpy_api_lookup", "export_scene"]
    image = next(block for block in shot["result"]["content"] if block["type"] == "image")
    assert image["mimeType"] == "image/png" and shot["result"]["isError"] is False
    assert listed["result"]["isError"] is False and "No scene snapshots yet" in listed["result"]["content"][0]["text"]
