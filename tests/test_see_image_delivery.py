"""Real see results must reach the next request without silently losing images.

These are serialization fixtures, not proof that a live model interpreted pixels.
No credentials, model loads or network are used.
"""
import base64
import json
from dataclasses import replace

import httpx
import pytest
from PIL import Image

from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.core.backends.transports.anthropic import AnthropicMessagesTransport
from dream.core.backends.transports.antigravity import AntigravityTransport
from dream.core.backends.transports.chat import ChatCompletionsTransport
from dream.core.backends.transports.codex import CodexResponsesTransport
from dream.core.providers import get_provider
from dream.tools.context import ToolContext, bind_context
from dream.tools.vision import view_image
from test_compaction import _FakeClient, _text_round, _tool_round


async def image_turn(tmp_path, count):
    names, encoded = [], []
    for index in range(count):
        path = tmp_path / f"image-{index}.png"
        Image.new("RGB", (2, 2), (index * 30, 20, 40)).save(path)
        names.append(path.name)
        encoded.append(base64.b64encode(path.read_bytes()).decode("ascii"))
    backend = OpenAICompatBackend(
        provider=replace(get_provider("machx"), multimodal=True),
        model="fixture", system_prompt="Fixture", tools=[view_image], permission_cb=None)
    backend._client = _FakeClient([
        _tool_round("view_image", json.dumps({"paths": names})), _text_round()])
    with bind_context(ToolContext(None, None, None, "fixture", workspace=tmp_path, multimodal=True)):
        events = [event async for event in backend.ask("Inspect these images")]
    return backend._client.payloads[1], encoded, events


def chat_images(payload):
    return [part["image_url"]["url"] for message in payload["messages"]
            if isinstance(message.get("content"), list) for part in message["content"]
            if part.get("type") == "image_url"]


@pytest.mark.parametrize("count", [1, 4, 5, 6])
async def test_every_accepted_image_reaches_next_request(tmp_path, count):
    payload, encoded, events = await image_turn(tmp_path, count)
    assert chat_images(payload) == ["data:image/png;base64," + data for data in encoded]
    assert not any(event.data.get("is_error") for event in events if event.kind == "tool_result")


async def test_seventh_image_is_refused_without_forwarding_partial_set(tmp_path):
    payload, _, events = await image_turn(tmp_path, 7)
    assert chat_images(payload) == []
    assert any(event.data.get("is_error") for event in events if event.kind == "tool_result")


@pytest.mark.parametrize("route", ["local", "grok", "claude", "codex", "gemini"])
async def test_actual_six_image_observation_survives_provider_serialization(tmp_path, route):
    payload, encoded, _ = await image_turn(tmp_path, 6)
    # Gemini's real replay metadata belongs to the provider's tool-call reply.
    # This fixture checks the image observation itself after shared-loop delivery.
    evidence = next(message for message in payload["messages"]
                    if message.get("name") == "dream_visual_evidence")
    request = {"model": "fixture", "messages": [evidence], "max_tokens": 1024}
    if route in {"local", "grok"}:
        body = ChatCompletionsTransport._wire(request)
        actual = [url.split(",", 1)[1] for url in chat_images(body)]
    elif route == "claude":
        transport = AnthropicMessagesTransport(timeout=httpx.Timeout(10))
        body = transport.build(request)
        actual = [part["source"]["data"] for message in body["messages"]
                  for part in message["content"] if part.get("type") == "image"]
    elif route == "codex":
        transport = CodexResponsesTransport(credentials=None, session_id="fixture", model_card={"images": True})
        body = transport.build(request)
        actual = [part["image_url"].split(",", 1)[1] for message in body["input"]
                  for part in message.get("content", []) if part.get("type") == "input_image"]
    else:
        transport = AntigravityTransport(credentials=None, session_id="fixture")
        body = transport.build(request)
        actual = [part["inlineData"]["data"] for message in body["request"]["contents"]
                  for part in message["parts"] if "inlineData" in part]
    assert actual == encoded
