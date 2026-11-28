"""DREAM-748 (asked by the engine session for the owner's training, 2026-11-23: "one command that writes the system
page plus the exact `tools` array Dream would send for a given local model to a file"): the first request of a session
is taken as it leaves and nothing is sent. Model-free: the backend is a real one, its connection a stand-in."""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from lease_isolation import isolated_lease_dir  # noqa: F401  (leases under tmp_path, never the live folder)

from dream import request_sample
from test_backend_resilience import _backend, _tool


class Connection:
    """The backend's real connection, as far as this test goes: it must never be asked to generate."""

    def __init__(self):
        self.asked = []
        self.timeout = "the real timeout"

    def stream(self, *args, **kwargs):
        self.asked.append((args, kwargs))
        raise AssertionError("a sampled request must not reach the model")

    async def get(self, url, **kwargs):
        return SimpleNamespace(status_code=200, json=lambda: {"ok": True})


async def ran(args):
    return {"content": [{"type": "text", "text": "ran"}]}


@pytest.mark.asyncio
async def test_the_first_request_is_taken_whole_and_nothing_reaches_the_model():
    backend = _backend(tools=[_tool("read_file", ran), _tool("write_file", ran)])
    real = backend._client = Connection()
    taken = await request_sample.sample(backend, "Add a test for the importer.")
    payload = taken["payload"]
    assert taken["url"].endswith("/chat/completions") and real.asked == []           # kept here, not sent
    assert payload["messages"][0] == {"role": "system", "content": "s"}              # the system page as the session built it
    assert payload["messages"][-1]["role"] == "user" and "Add a test for the importer." in payload["messages"][-1]["content"]
    names = [tool["function"]["name"] for tool in payload["tools"]]
    assert "read_file" in names and "write_file" in names and payload["tool_choice"] == "auto" and payload["stream"] is True
    json.dumps(payload)                                                               # the whole body is plain JSON
    assert backend._client is real                                                    # the connection is put back
    assert backend.messages[-1]["role"] == "assistant" and backend.messages[-1]["content"] == "ok"    # the turn ended normally


@pytest.mark.asyncio
async def test_the_rest_of_the_connection_still_goes_to_the_engine_and_a_failed_turn_puts_it_back():
    real = Connection()
    capture = request_sample.Capture(real)
    assert capture.timeout == "the real timeout" and (await capture.get("/health")).status_code == 200
    backend = _backend()
    backend._client = real

    async def breaks(prompt):
        raise RuntimeError("the turn broke")
        yield
    backend.ask = breaks
    with pytest.raises(RuntimeError, match="the turn broke"):
        await request_sample.sample(backend, "hello")
    assert backend._client is real
    backend._client = None
    with pytest.raises(ValueError, match="no connection to take a request from"):
        await request_sample.sample(backend, "hello")


def test_a_sample_runs_in_a_dream_and_a_workspace_of_its_own_and_loads_no_other_model(tmp_path, monkeypatch):
    for key in ("DREAM_ROOT", "DREAM_SEMANTIC_MEMORY", "DREAM_RERANK", "DREAM_AUTO_FILE", "DREAM_GUI", "DREAM_DISCOVERY_MODE",
                "DREAM_MCP_CONFIG", "DREAM_PLUGINS_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DREAM_DB", "/somewhere/the/owners.db")
    args = request_sample._arguments(["--out", str(tmp_path / "out" / "sample.json"), "--discovery", "default"])
    assert (args.provider, args.model, args.prompt) == ("machx", None, "Hello.")
    out, workspace = request_sample._environment(args)
    try:
        assert out == tmp_path / "out" / "sample.json" and workspace == tmp_path / "out" / "sample.workspace" and workspace.is_dir()
        assert os.environ["DREAM_ROOT"] == str(tmp_path / "out" / "sample.dream-root") and "DREAM_DB" not in os.environ
        assert [os.environ[key] for key in ("DREAM_SEMANTIC_MEMORY", "DREAM_RERANK", "DREAM_AUTO_FILE", "DREAM_GUI")] == ["0"] * 4
        assert os.environ["DREAM_DISCOVERY_MODE"] == "default"
        assert list(workspace.iterdir()) == []                                        # nothing of the owner's is in it
    finally:
        for key in ("DREAM_ROOT", "DREAM_SEMANTIC_MEMORY", "DREAM_RERANK", "DREAM_AUTO_FILE", "DREAM_GUI", "DREAM_DISCOVERY_MODE",
                    "DREAM_MCP_CONFIG", "DREAM_PLUGINS_DIR"):
            os.environ.pop(key, None)
