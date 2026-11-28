"""Copilot HTTP protocols selected by account metadata, sharing Dream's tool loop.

Wire identity and dynamic headers: pi-ai 0.87.1 github-copilot-headers.js and
auth/oauth/github-copilot.js; generic protocol bodies follow its Messages,
Responses and Completions implementations. Copilot never receives Claude OAuth
identity, Codex instructions, foreign credentials, or a guessed model route.
"""
from __future__ import annotations

import asyncio
import codecs
import json
from contextlib import asynccontextmanager
from copy import deepcopy

import anyio
import httpx

from ... import frontier_runtime
from ...copilot_catalog import Catalog, catalog as default_catalog
from ...context_budget import admit
from ...signin.copilot import COPILOT_HEADERS, COPILOT_API_VERSION, trusted_api_base
from ...signin.scrub import register, scrub
from . import base
from .anthropic import AnthropicMessagesTransport
from .base import Transport
from .native import error
from .responses import (_Streamed, _nothing, chat_error_body, chat_to_responses_input,
                        responses_tools, responses_stream_to_chunks, sse_events)

MAX_STREAM_BYTES = 32 * 1024 * 1024
MAX_LINE_BYTES = 1024 * 1024
MAX_ERROR_BYTES = 64 * 1024
TOTAL_TIMEOUT = None
IDLE_TIMEOUT = None


def has_images(messages: list[dict]) -> bool:
    return any(m.get("role") in ("user", "tool") and isinstance(m.get("content"), list)
               and any(isinstance(p, dict) and p.get("type") == "image_url" for p in m["content"])
               for m in messages)


class _Messages(AnthropicMessagesTransport):
    """Use the generic encoder/decoder without its subscription-only behavior."""
    api = "copilot-messages"

    def _thinking(self, payload):
        effort = payload.get("reasoning_effort")
        if not effort:
            return {}, [], None
        if effort in ("none", "off"):
            return {"thinking": {"type": "disabled"}}, [], effort
        if self.model_card.get("thinking") == "adaptive":
            return {"thinking": {"type": "adaptive"}, "output_config": {"effort": effort}}, [], effort
        budgets = self.model_card.get("thinking_budgets") or {}
        budget = budgets.get(effort)
        if type(budget) is not int or budget < 1024:
            raise ValueError("Copilot did not advertise a supported thinking budget for this model.")
        return {"thinking": {"type": "enabled", "budget_tokens": budget}}, [], effort

    def build(self, payload):
        self.enforce_output_limit = True
        body = super().build(payload)
        for tool in body.get("tools", []):
            tool.pop("eager_input_streaming", None)
        return body


class CopilotTransport(Transport):
    api = "github-copilot"
    cache_sensitive = True

    def __init__(self, *, credentials, timeout: httpx.Timeout, catalog: Catalog = default_catalog,
                 session_id: str = "", total_timeout: float | None = TOTAL_TIMEOUT,
                 idle_timeout: float | None = IDLE_TIMEOUT):
        self.credentials, self.catalog, self.timeout = credentials, catalog, timeout
        self.session_id = session_id
        self.total_timeout = TOTAL_TIMEOUT if total_timeout is None else total_timeout
        self.idle_timeout = IDLE_TIMEOUT if idle_timeout is None else idle_timeout
        self._client: httpx.AsyncClient | None = None

    async def open(self):
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=self.timeout, trust_env=False,
                                           follow_redirects=False, transport=base.TRANSPORT)
            from ...raw_trace import install_http_capture
            install_http_capture(self._client, provider=self.api)
        self.opened = True

    async def aclose(self):
        self.opened = False
        if self._client is not None:
            await self._client.aclose()

    @staticmethod
    def build(payload: dict, card: dict) -> tuple[dict, _Messages | None]:
        output = payload.get("max_tokens", min(4096, card["max_output"]))
        if type(output) is not int or not 16 <= output <= min(card["max_output"], card["context_window"] - 1024):
            raise ValueError("Requested output exceeds this Copilot model's admitted token limits.")
        effort = payload.get("reasoning_effort")
        if effort and effort not in card["efforts"]:
            raise ValueError("This thinking level is unavailable for the selected Copilot model.")
        messages = payload.get("messages")
        if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
            raise ValueError("Invalid Copilot conversation.")
        if has_images(messages) and not card["images"]:
            raise ValueError("The selected Copilot model does not accept images.")
        # Reuse Dream's explicitly estimated admission; a catalog refresh can
        # lower the limit after the backend constructed its instance profile.
        output = admit(messages, payload.get("tools", []), card["context_window"], output,
                       minimum_output=16).output
        normalized = {**payload, "max_tokens": output}
        if card["endpoint"] == "/v1/messages":
            translator = _Messages(model_card=card, timeout=httpx.Timeout(1))
            return translator.build(normalized), translator
        if card["endpoint"] == "/responses":
            body = {"model": payload["model"], "stream": True, "store": False,
                    "max_output_tokens": output,
                    "input": chat_to_responses_input(messages, provider_items={"api": "copilot-responses",
                        "model": payload["model"], "images": card["images"]}, instructions_role="developer")}
            if payload.get("tools"):
                body["tools"] = responses_tools(payload["tools"])
            if "tool_choice" in payload:
                choice = payload["tool_choice"]
                body["tool_choice"] = ({"type": "function", "name": choice["function"]["name"]}
                                       if isinstance(choice, dict) else choice)
            if effort:
                body["reasoning"] = {"effort": effort, "summary": "auto"}
                body["include"] = ["reasoning.encrypted_content"]
            if "temperature" in payload and card["temperature"]:
                body["temperature"] = payload["temperature"]
            return body, None
        # Deliberately whitelist public chat fields; backend-private controls and
        # another transport's replay data cannot become provider parameters.
        body = {"model": payload["model"], "stream": True, "store": False,
                "max_completion_tokens": output, "stream_options": {"include_usage": True},
                "messages": [{k: deepcopy(v) for k, v in m.items()
                              if k in ("role", "content", "tool_calls", "tool_call_id", "name")}
                             for m in messages]}
        for key in ("tools", "tool_choice"):
            if key in payload:
                body[key] = deepcopy(payload[key])
        if effort:
            body["reasoning_effort"] = effort
        if "temperature" in payload and card["temperature"]:
            body["temperature"] = payload["temperature"]
        return body, None

    @asynccontextmanager
    async def stream(self, payload: dict):
        await self.catalog.refresh(self.credentials)
        credential = await self.credentials.current()
        origin = trusted_api_base(credential.api_base)
        card = self.catalog.card(payload.get("model"), credential)
        body, translator = self.build(payload, card)
        messages = payload["messages"]
        register(credential.access, credential.refresh)
        headers = {**COPILOT_HEADERS, "X-GitHub-Api-Version": COPILOT_API_VERSION,
                   "Authorization": f"Bearer {credential.access}", "Content-Type": "application/json",
                   "Accept": "text/event-stream", "Accept-Encoding": "identity",
                   "X-Initiator": "agent" if messages and messages[-1].get("role") != "user" else "user",
                   "Openai-Intent": "conversation-edits"}
        if has_images(messages):
            headers["Copilot-Vision-Request"] = "true"
        if translator:
            headers["anthropic-version"] = "2023-06-01"
        if not self.opened:
            await self.open()
        async with asyncio.timeout(self.total_timeout):
            async with self._client.stream("POST", origin + card["endpoint"], headers=headers, json=body) as response:
                try:
                    if response.headers.get("content-encoding", "identity") != "identity":
                        yield _Streamed(response, 502, _nothing(), json.dumps({"error": {
                            "code": "protocol_error", "message": "Copilot returned an unsupported encoded response."}}).encode())
                    elif response.status_code // 100 != 2:
                        if response.status_code in (401, 403, 404):
                            self.catalog.clear("GitHub Copilot refused this account or model. Refresh models or sign in again.")
                        raw = await _bounded_error(response)
                        failure = chat_error_body(response.status_code, scrub(raw.decode("utf-8", "replace")).encode())
                        yield _Streamed(response, response.status_code, _nothing(), json.dumps(failure).encode())
                    else:
                        yield _Streamed(response, response.status_code, self._chunks(response, payload, card, translator))
                finally:
                    with anyio.CancelScope(shield=True):
                        await response.aclose()

    async def _chunks(self, response, payload, card, translator):
        lines = _bounded_lines(response, idle_timeout=self.idle_timeout)
        try:
            if translator:
                chunks = translator.translate(sse_events(lines), payload["model"], tools=payload.get("tools"),
                                               effort=payload.get("reasoning_effort"))
            elif card["endpoint"] == "/responses":
                chunks = responses_stream_to_chunks(sse_events(lines), model=payload["model"],
                                                    api="copilot-responses", effort=payload.get("reasoning_effort"))
            else:
                chunks = _chat_chunks(lines)
            async for line in chunks:
                # Provider errors can echo Authorization. Successful content is
                # untouched, so user-authored text is not silently rewritten.
                if line.startswith("data:") and line[5:].strip() != "[DONE]":
                    data = json.loads(line[5:])
                    if isinstance(data, dict) and data.get("error") is not None:
                        line = "data: " + scrub(json.dumps(data))
                yield line
        except (TimeoutError, httpx.TimeoutException):
            # DREAM-592: a stall or a dropped connection is not bad content. Both are named as the backend's retry
            # rule names them (openai_compat._PASSING_CODES), so one that happens before any output is asked again
            # instead of ending the turn; the backend still refuses to repeat a reply it has begun to receive.
            yield error("timeout", "Copilot's response stalled.")
        except httpx.TransportError:
            yield error("transport_error", "The connection to Copilot failed before its response was complete.")
        except (ValueError, KeyError, TypeError, IndexError, httpx.HTTPError):
            yield error("protocol_error", "Copilot's response was incomplete, malformed or too large.")


async def _bounded_error(response):
    body = bytearray()
    try:
        async with asyncio.timeout(frontier_runtime.ERROR_BODY_TIMEOUT_S):
            async for part in response.aiter_bytes():
                body.extend(part[:MAX_ERROR_BYTES - len(body)])
                if len(body) >= MAX_ERROR_BYTES:
                    break
    except TimeoutError:
        # DREAM-592: a refusal whose body stalls is still that refusal. The timeout used to leave here as an
        # exception, which lost the status and Retry-After and ended the turn; this note keeps both, so the
        # backend retries or reports it as any other refusal (as the other transports' read_error_body does).
        return json.dumps({"error": {"code": "idle_timeout", "message":
            f"Copilot answered HTTP {response.status_code} but its error body stalled."}}).encode()
    return bytes(body)


async def _bounded_lines(response, *, idle_timeout: float | None = None):
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    pending, count = "", 0
    iterator = response.aiter_bytes().__aiter__()
    while True:
        try:
            async with asyncio.timeout(idle_timeout):
                part = await anext(iterator)
        except StopAsyncIteration:
            pending += decoder.decode(b"", final=True)
            if pending:
                yield pending.rstrip("\r")
            return
        count += len(part)
        if count > MAX_STREAM_BYTES:
            raise ValueError("stream limit")
        pending += decoder.decode(part)
        while "\n" in pending:
            line, pending = pending.split("\n", 1)
            if len(line) > MAX_LINE_BYTES:
                raise ValueError("line limit")
            yield line.rstrip("\r")
        if len(pending) > MAX_LINE_BYTES:
            raise ValueError("line limit")


async def _chat_chunks(lines):
    terminal = False
    async for line in lines:
        if not line.startswith("data:"):
            continue
        raw = line[5:].strip()
        if raw == "[DONE]":
            if terminal:
                yield "data: [DONE]"
            else:
                yield error("incomplete_stream", "Copilot ended before a completion finish reason.")
            return
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("non-object stream")
        if data.get("error") is not None:
            yield "data: " + json.dumps(data)
            return
        choices = data.get("choices", [])
        if not isinstance(choices, list):
            raise ValueError("invalid choices")
        for choice in choices:
            if not isinstance(choice, dict):
                raise ValueError("invalid choice")
            delta = choice.get("delta", {})
            if not isinstance(delta, dict):
                raise ValueError("invalid completion delta")
            for key in ("content", "reasoning_content"):
                if delta.get(key) is not None and not isinstance(delta[key], str):
                    raise ValueError("invalid completion text")
            calls = delta.get("tool_calls", [])
            if not isinstance(calls, list):
                raise ValueError("invalid completion calls")
            for call in calls:
                if not isinstance(call, dict) or type(call.get("index", 0)) is not int or call.get("index", 0) < 0:
                    raise ValueError("invalid completion call")
                function = call.get("function", {})
                if not isinstance(function, dict) or any(function.get(k) is not None and not isinstance(function[k], str)
                                                         for k in ("name", "arguments")):
                    raise ValueError("invalid completion function")
            if choice.get("index", 0) == 0 and choice.get("finish_reason") is not None:
                if choice["finish_reason"] not in ("stop", "tool_calls", "length", "content_filter"):
                    raise ValueError("unsupported finish reason")
                terminal = True
        yield "data: " + json.dumps(data)
    yield error("incomplete_stream", "Copilot's completion stream ended before its terminal marker.")
