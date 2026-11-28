"""Bot startup through real direct transport serialization, with all I/O synthetic.

This does not run a model turn or execute tools. Browser, computer, MCP connection,
sandbox probing and credentials are fixtures; catalog assembly, Engine backend
selection and provider wire adapters are production code.
"""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

from claude_agent_sdk import SdkMcpTool
import httpx
from jsonschema import Draft202012Validator
import pytest

from dream import mcp_client
from dream.bots import engine as bot_engine
from dream.bots.computer_tools import COMPUTER_TOOLS
from dream.bots.mode import BotMode
from dream.bots.store import BotStore
from dream.core import engine as engine_module, execution
from dream.core.backends import cli_agent, direct
from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.core.backends.transports import anthropic, base, responses
from dream.core.engine import Engine


FIXTURES = Path(__file__).parent / "transport_fixtures"


@pytest.mark.parametrize("provider, model", [
    ("anthropic", "claude-opus-5-5"),
    ("grok", "grok-4.7"),
])
@pytest.mark.parametrize("normalize", [True, False], ids=["current-wire", "rejection-control"])
async def test_started_bot_catalog_reaches_direct_frontier_wire(
    tmp_path, monkeypatch, provider, model, normalize,
):
    captures, credential_requests, mcp_starts = [], [], []
    schema = {
        "type": "object",
        "oneOf": [
            {"type": "object", "properties": {"query": {"type": "string"}},
             "required": ["query"], "additionalProperties": False},
            {"type": "object", "properties": {"record_id": {"type": "integer"}},
             "required": ["record_id"], "additionalProperties": False},
        ],
    }
    original_schema = deepcopy(schema)

    async def never_execute(_args):
        raise AssertionError("Schema negotiation must not execute a tool")

    selected_tool = SdkMcpTool(
        name="fixture_app__lookup", description="Synthetic selected app",
        input_schema=schema, handler=never_execute,
    )
    selected_config = {"name": "fixture_app", "command": "never-start-this"}

    class Clients:
        async def start(self, configs):
            mcp_starts.append(deepcopy(configs))
            return [selected_tool], []

    class Credentials:
        async def current(self):
            return SimpleNamespace(access="fixture-token", refresh=None)

        async def bearer(self):
            return "fixture-token"

    def credentials_for(key):
        credential_requests.append(key)
        return Credentials()

    async def no_sandbox_probe(_scope):
        return None

    def no_fallback(*args, **kwargs):
        raise AssertionError("A Bot must never start an SDK or CLI backend")

    def receive(request):
        body = json.loads(request.content)
        captures.append(body)
        assert request.headers["authorization"] == "Bearer fixture-token"
        assert "x-api-key" not in request.headers
        assert body["model"] == model
        key = "input_schema" if provider == "anthropic" else "parameters"
        for tool in body["tools"]:
            tool_schema = tool[key]
            if (tool_schema.get("type") != "object"
                    or any(k in tool_schema for k in ("oneOf", "anyOf", "allOf"))):
                return httpx.Response(400, json={"error": {
                    "message": f"{tool['name']}: unsupported root schema",
                }})
            Draft202012Validator.check_schema(tool_schema)
        fixture = "anthropic_text.sse" if provider == "anthropic" else "responses_text.sse"
        return httpx.Response(200, text=(FIXTURES / fixture).read_text())

    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(receive))
    monkeypatch.setattr(direct, "credentials_for", credentials_for)
    monkeypatch.setattr(engine_module, "AnthropicBackend", no_fallback)
    monkeypatch.setattr(cli_agent, "CliAgentBackend", no_fallback)
    monkeypatch.setattr(bot_engine, "Browser", lambda: None)
    monkeypatch.setattr(bot_engine, "bot_skills", lambda bot: ([], []))
    monkeypatch.setattr(bot_engine, "selected_mcp_configs", lambda record, bot: ([selected_config], []))
    monkeypatch.setattr(mcp_client, "McpClients", Clients)
    monkeypatch.setattr(execution, "probe_sandbox", no_sandbox_probe)
    # Limits/prompt content are independent of the catalog-to-wire regression.
    monkeypatch.setattr(bot_engine, "configure_bot_limits", lambda engine: {})
    monkeypatch.setattr(Engine, "_system_prompt", lambda self: "Synthetic Bot schema fixture")
    monkeypatch.setattr(Engine, "_adopt_server_vision", lambda self: None)
    if not normalize:
        # Negative control: removing the boundary projection must reproduce 400.
        adapter = anthropic if provider == "anthropic" else responses
        monkeypatch.setattr(adapter, "object_tool_schema", lambda value, **kwargs: deepcopy(value))

    record = BotStore(tmp_path / "bots").create("Schema fixture", "", "claude" if provider == "anthropic" else "grok")
    bot = BotMode.from_home(record.home())
    engine = Engine(provider=provider, model=model, workspace=bot.work(), bot=bot)
    # A sentinel exposes the real computer tool catalog without a computer factory.
    engine._bot_computer = object()
    try:
        async with asyncio.timeout(5):
            await bot_engine.start_bot_engine(engine)
            backend = engine.backend
            assert isinstance(backend, OpenAICompatBackend)
            assert engine.provider.kind == "openai" and engine.provider.cli_cmd is None
            expected_transport = (anthropic.AnthropicMessagesTransport if provider == "anthropic"
                                  else responses.OpenAIResponsesTransport)
            assert isinstance(backend._transport, expected_transport)
            if provider == "grok":
                assert backend._transport.provider_key == "xai"
            assert credential_requests == [provider]
            assert mcp_starts == [[selected_config]]
            names = {tool["function"]["name"] for tool in backend.tool_schemas}
            assert {"str_replace_edit", "fixture_app__lookup", "view_image"} <= names
            assert {tool.name for tool in COMPUTER_TOOLS} <= names
            canonical = deepcopy(backend.tool_schemas)
            # Submit the complete startup catalog. Discovery/turn scheduling is
            # tested separately; this check must not silently defer the bad tool.
            payload = {"model": backend.model, "messages": [
                {"role": "user", "content": "Are you available?"},
            ], "tools": backend.tool_schemas}
            response = await backend._transport.post(payload)
            assert response.status_code == (200 if normalize else 400), response.text
            assert len(captures) == 1
            assert {t["name"].lower() for t in captures[0]["tools"]} == {n.lower() for n in names}
            assert backend.tool_schemas == canonical
            assert selected_tool.input_schema == original_schema
            assert engine._session_tools[selected_tool.name].input_schema == original_schema
            if normalize:
                assert response.json()["choices"][0]["message"]["content"]
            else:
                assert "unsupported root schema" in response.text
    finally:
        if engine.backend is not None:
            await engine.backend.disconnect()
        if engine.store is not None:
            engine.store.close()
