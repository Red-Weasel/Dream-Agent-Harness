"""DREAM-468: a local stdio MCP tool's error is surfaced (redacted) so the model can recover;
a remote HTTP tool's error stays generic because it can echo transport auth secrets."""
from types import SimpleNamespace

import pytest

from dream import mcp_client


def _tool():
    return SimpleNamespace(name="list_documents",
                           input_schema={"type": "object", "properties": {}},
                           description="List provider documents.")


def _session(text):
    async def call_tool(remote, args):
        return SimpleNamespace(is_error=True, content=[SimpleNamespace(type="text", text=text)])
    return SimpleNamespace(call_tool=call_tool)


REA_ERROR = ("No app is open. Ask the user which app to investigate, then call open_binary "
             "with its local path. token=supersecretvalue")


@pytest.mark.asyncio
async def test_local_stdio_error_is_surfaced_and_redacted():
    clients = mcp_client.McpClients()
    wrapped = clients._wrap("rea", _session(REA_ERROR), _tool(), http=False)
    res = await wrapped.handler({})
    text = res["content"][0]["text"]
    assert res["is_error"]
    assert "No app is open" in text and "open_binary" in text   # the actionable guidance reaches the model
    assert "supersecretvalue" not in text                        # a token-shaped secret in args is still redacted


@pytest.mark.asyncio
async def test_remote_http_error_stays_generic():
    clients = mcp_client.McpClients()
    wrapped = clients._wrap("remote", _session("Bearer secret-token-value"), _tool(), http=True)
    res = await wrapped.handler({})
    text = res["content"][0]["text"]
    assert res["is_error"]
    assert "secret-token-value" not in text and "Bearer" not in text   # remote error content never surfaced
    assert "hidden for safety" in text                                 # but the model gets a recovery nudge
