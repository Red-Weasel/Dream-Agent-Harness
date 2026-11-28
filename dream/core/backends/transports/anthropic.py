"""Claude subscription Messages wire adapter; Dream owns the agent loop.

Protocol source: pi-ai 0.87.1 api/anthropic-messages.js, Q1/Q1c final run-2
ruling and provider plan section 10.1. Identity constants below implement the
owner's approved personal subscription route; they are not used elsewhere.
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from copy import deepcopy
from typing import Any, AsyncIterator

import anyio
import httpx

from ...frontier_runtime import read_error_body

from ...signin.scrub import register, scrub
from .base import PROVIDER_KEY, SignedOut
from .native import NativeTransport, chunk, error, replay
from .tool_schema import object_tool_schema
from .responses import _Streamed, _nothing, _text_of, chat_error_body, sse_events, stored_items, _token_count

# DREAM-713 (the owner, 2026-11-21): the Claude Code installed on his computer that day. The server refuses newer
# models below a floor it moves (2.1.290 for Fable 5.2 then), so this is raised by hand when it says so.
CLIENT_VERSION = "2.1.330"
SYSTEM_PREFIX = "You are Claude Code, Anthropic's official CLI for Claude."
OAUTH_BETAS = ("claude-code-20250219", "oauth-2025-04-20")
MANAGED_BETAS = ("mid-conversation-output-config-2026-07-01", "thinking-binding-controls-2026-08-01")
INTERLEAVED_BETA = "interleaved-thinking-2025-05-14"
TOOL_NAMES = ("Read", "Write", "Edit", "Bash", "Grep", "Glob", "AskUserQuestion", "EnterPlanMode",
              "ExitPlanMode", "KillShell", "NotebookEdit", "Skill", "Task", "TaskOutput", "TodoWrite",
              "WebFetch", "WebSearch")
_TOOL_NAMES = {name.lower(): name for name in TOOL_NAMES}
EFFORTS = {"low", "medium", "high", "xhigh", "max"}
CACHE_CONTROL = {"type": "ephemeral"}


def to_claude_code_name(name: str) -> str:
    return _TOOL_NAMES.get(name.lower(), name)


def from_claude_code_name(name: str, tools: list[dict]) -> str:
    return next((tool["function"]["name"] for tool in tools
                 if tool["function"]["name"].lower() == name.lower()), name)


def content_parts(content) -> list[dict]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    result = []
    for part in content if isinstance(content, list) else []:
        if part.get("type") == "text":
            result.append({"type": "text", "text": part.get("text", "")})
        elif part.get("type") == "image_url":
            url = part.get("image_url", {})
            url = url.get("url", "") if isinstance(url, dict) else url
            if url.startswith("data:") and ";base64," in url:
                mime, data = url[5:].split(";base64,", 1)
                source = {"type": "base64", "media_type": mime, "data": data}
            else:
                source = {"type": "url", "url": url}
            result.append({"type": "image", "source": source})
    return result


class AnthropicMessagesTransport(NativeTransport):
    api = "anthropic-messages"

    def __init__(self, *, credentials: Any = None, model_card: dict | None = None, session_id: str = "",
                 base_url: str = "https://api.anthropic.com", client_version: str = CLIENT_VERSION,
                 timeout: httpx.Timeout, api_key: str | None = None, model_card_resolver=None):
        # api_key is an explicitly constructed legacy API transport, never a fallback
        # for the subscription factory. OAuth always wins when credentials are supplied.
        super().__init__(api_key=api_key or "", base_url=base_url, timeout=timeout)
        self.credentials, self.model_card = credentials, dict(model_card or {})
        self.session_id, self.client_version = session_id, client_version
        self._items: dict = {}
        self.model_card_resolver = model_card_resolver

    async def headers(self, betas: list[str] | None = None) -> dict[str, str]:
        headers = {"anthropic-version": "2023-06-01", "content-type": "application/json", "accept": "application/json"}
        if self.credentials is not None:
            credential = await self.credentials.current()
            register(credential.access, getattr(credential, "refresh", None))
            headers.update({"Authorization": f"Bearer {credential.access}",
                            "anthropic-dangerous-direct-browser-access": "true",
                            "user-agent": f"claude-cli/{self.client_version}", "x-app": "cli"})
        elif self.api_key:
            headers["x-api-key"] = self.api_key
        else:
            raise SignedOut("Sign in to Claude first (Settings > Models).")
        if betas:
            headers["anthropic-beta"] = ",".join(betas)
        return headers

    def url(self, model: str) -> str:
        root = self.base_url.removesuffix("/v1")
        return root + "/v1/messages?beta=true"

    def last_items(self) -> dict | None:
        return deepcopy(self._items) if self._items else None

    def card_for(self, model: str) -> dict:
        if model == self.model_card.get("id") or self.model_card_resolver is None:
            return self.model_card
        return self.model_card_resolver(model)

    def output_token_limit(self, model: str) -> int | None:
        """Only a positive ceiling from this model's verified card is authoritative."""
        card = self.card_for(model)
        value = card.get("max_output")
        if card.get("id") == model and type(value) is int and value > 0:
            return value
        return None

    def _thinking(self, payload: dict) -> tuple[dict, list[str], str | None]:
        card = self.card_for(str(payload.get("model") or self.model_card.get("id") or ""))
        kind, effort = card.get("thinking", "budget"), payload.get("reasoning_effort")
        betas = list(OAUTH_BETAS) if self.credentials is not None else []
        if kind is None:
            return {}, betas, None
        if effort in {"none", "off"}:
            if kind == "managed":
                raise ValueError("Managed Claude models cannot disable thinking.")
            return {"thinking": {"type": "disabled"}}, betas, None
        if effort and effort not in EFFORTS:
            raise ValueError("Unsupported Claude effort level.")
        if kind == "managed":
            active = effort or "high"
            return {"thinking": {"type": "adaptive", "display": "summarized",
                                 "block_binding": {"prefix_mismatch_behavior": "drop_block"}},
                    "output_config": {"effort": "high"}}, betas + list(MANAGED_BETAS), active
        if kind == "adaptive":
            body = {"thinking": {"type": "adaptive", "display": "summarized"}}
            if effort:
                body["output_config"] = {"effort": effort}
            return body, betas, effort
        if effort:
            from ...effort import for_anthropic
            budget = 1024 if effort == "low" else for_anthropic(effort)["thinking_budget_tokens"]
            return {"thinking": {"type": "enabled", "budget_tokens": budget, "display": "summarized"}}, betas + [INTERLEAVED_BETA], effort
        return {}, betas, None

    def build(self, payload: dict) -> dict:
        model = str(payload["model"])
        card = self.card_for(model)
        thinking, betas, active_effort = self._thinking(payload)
        managed = card.get("thinking") == "managed"
        oauth = self.credentials is not None
        messages, system, historical = [], [], {}
        for message in payload.get("messages", []):
            role = message.get("role")
            if role == "system":
                system.append(_text_of(message.get("content")))
                continue
            parts = content_parts(message.get("content"))
            saved = None
            if role == "tool":
                role = "user"
                result = {"type": "tool_result", "tool_use_id": message["tool_call_id"],
                          "content": parts or [{"type": "text", "text": "(no tool output)"}]}
                if message.get("is_error"):
                    result["is_error"] = True
                parts = [result]
            elif role == "assistant":
                saved = stored_items(message, api=self.api, model=model)
                if saved is not None:
                    parts = deepcopy(saved)
                    for index, block in enumerate(parts):
                        if block.get("type") == "thinking" and not str(block.get("signature") or "").strip():
                            parts[index] = {"type": "text", "text": block.get("thinking", "")}
                        elif block.get("type") == "tool_use" and oauth:
                            block["name"] = to_claude_code_name(block["name"])
                else:
                    for call in message.get("tool_calls", []):
                        function = call["function"]
                        name = to_claude_code_name(function["name"]) if oauth else function["name"]
                        parts.append({"type": "tool_use", "id": call["id"], "name": name,
                                      "input": json.loads(function.get("arguments") or "{}")})
            if role not in {"user", "assistant"}:
                raise ValueError("Unsupported Messages history role.")
            if not parts:
                continue
            level = None
            if managed and saved is not None:
                level = message[PROVIDER_KEY][self.api].get("effort")
                level = level if level in EFFORTS else None
            # Preserve an effort boundary when two adjacent assistant replies used
            # different settings; otherwise merge Dream's verifier/report messages.
            merge = bool(messages and messages[-1]["role"] == role)
            if merge and level is not None and historical.get(len(messages) - 1) not in (None, level):
                merge = False
            if merge:
                messages[-1]["content"].extend(parts)
            else:
                messages.append({"role": role, "content": parts})
            if level is not None:
                historical[len(messages) - 1] = level
        if messages and messages[-1]["role"] == "user":
            messages[-1]["content"][-1]["cache_control"] = dict(CACHE_CONTROL)
        if managed:
            converted = []
            for index, message in enumerate(messages):
                if index in historical:
                    converted.append({"role": "system", "content": [], "output_config": {"effort": historical[index]}})
                converted.append(message)
            converted.append({"role": "system", "content": [], "output_config": {"effort": active_effort}})
            messages = converted
        max_tokens = int(payload.get("max_tokens") or card.get("max_output") or 4096)
        output_limit = self.output_token_limit(model)
        if output_limit is not None:
            max_tokens = min(max_tokens, output_limit)
        budget = thinking.get("thinking", {}).get("budget_tokens")
        if budget:
            if output_limit is not None and budget + 1024 > output_limit:
                raise ValueError("Claude thinking cannot fit the model card output limit; lower thinking.")
            if getattr(self, "enforce_output_limit", False) and max_tokens < budget + 1024:
                raise ValueError("Claude thinking cannot fit the admitted output limit; lower thinking or increase the token limits.")
            max_tokens = max(max_tokens, budget + 1024)
        body = {"model": model, "stream": True, "max_tokens": max_tokens, "messages": messages, **thinking}
        if betas:
            body["betas"] = betas
        system_blocks = [{"type": "text", "text": SYSTEM_PREFIX, "cache_control": dict(CACHE_CONTROL)}] if oauth else []
        if system:
            system_blocks.append({"type": "text", "text": "\n\n".join(system), "cache_control": dict(CACHE_CONTROL)})
        if system_blocks:
            body["system"] = system_blocks
        if payload.get("tools"):
            body["tools"] = [{"name": to_claude_code_name(t["function"]["name"]) if oauth else t["function"]["name"],
                              "description": t["function"].get("description", ""),
                              "input_schema": object_tool_schema(t["function"].get("parameters", {"type": "object"}),
                                                                 name=t["function"]["name"]),
                              "eager_input_streaming": True} for t in payload["tools"]]
            body["tools"][-1]["cache_control"] = dict(CACHE_CONTROL)
        if "tool_choice" in payload:
            choice = payload["tool_choice"]
            if isinstance(choice, dict):
                name = choice["function"]["name"]
                body["tool_choice"] = {"type": "tool", "name": to_claude_code_name(name) if oauth else name}
            else:
                body["tool_choice"] = {"type": "any" if choice == "required" else choice}
        if "temperature" in payload and card.get("temperature", True) and not thinking.get("thinking"):
            body["temperature"] = payload["temperature"]
        return body

    @asynccontextmanager
    async def stream(self, payload: dict):
        body = self.build(payload)
        headers = await self.headers(body.pop("betas", None))
        model, effort = str(payload["model"]), self._thinking(payload)[2]
        items: dict = {}
        self._items = items  # compatibility accessor only; backend replay travels in the response
        if not self.opened:
            await self.open()
        async with self._client.stream("POST", self.url(model), headers=headers, json=body) as response:
            try:
                if response.status_code // 100 == 2:
                    yield _Streamed(response, response.status_code,
                        self.translate(sse_events(response.aiter_lines()), model, tools=payload.get("tools", []),
                                       effort=effort, items=items))
                else:
                    raw = scrub((await read_error_body(response)).decode("utf-8", "replace")).encode()
                    yield _Streamed(response, response.status_code, _nothing(),
                                   json.dumps(chat_error_body(response.status_code, raw)).encode())
            finally:
                with anyio.CancelScope(shield=True):
                    await response.aclose()

    async def translate(self, events: AsyncIterator[dict], model: str, *, tools: list[dict] | None = None,
                        effort: str | None = None, items: dict | None = None) -> AsyncIterator[str]:
        blocks, arguments, calls = {}, {}, []
        text, usage, finish, response_id = "", {}, None, None
        reported = None                     # DREAM-640: the model the provider's message_start names
        def emit(delta=None, *, finish=None, usage=None):
            body = json.loads(chunk(delta, finish=finish, usage=usage, model=reported)[6:])
            body.update({"id": response_id, "model": model})
            return "data: " + json.dumps(body)

        async for event in events:
            kind, index = event.get("type"), event.get("index")
            if kind == "error":
                failure = event.get("error") or event
                yield error(failure.get("type", "provider_error"), scrub(failure.get("message", "Claude failed.")))
                return
            if kind == "message_start":
                usage.update((event.get("message") or {}).get("usage") or {})
                response_id = (event.get("message") or {}).get("id")
                said = (event.get("message") or {}).get("model")
                reported = said if isinstance(said, str) and said else reported
            elif kind == "content_block_start":
                block = deepcopy(event["content_block"])
                blocks[index] = block
                if block["type"] == "tool_use":
                    arguments[index] = ""
                    call = {"id": block["id"], "type": "function", "function": {"name": from_claude_code_name(block["name"], tools or []) if self.credentials is not None else block["name"], "arguments": ""}}
                    calls.append(call)
                    yield emit({"tool_calls": [{"index": index, **deepcopy(call)}]})
                elif block["type"] == "text" and block.get("text"):
                    text += block["text"]
                    yield emit({"content": block["text"]})
            elif kind == "content_block_delta":
                block, delta = blocks[index], event["delta"]
                dtype = delta["type"]
                if dtype == "text_delta":
                    block["text"] = block.get("text", "") + delta["text"]
                    text += delta["text"]
                    yield emit({"content": delta["text"]})
                elif dtype == "input_json_delta":
                    arguments[index] += delta["partial_json"]
                    call = next(call for call in calls if call["id"] == block["id"])
                    call["function"]["arguments"] += delta["partial_json"]
                    yield emit({"tool_calls": [{"index": index, "function": {"arguments": delta["partial_json"]}}]})
                elif dtype == "thinking_delta":
                    block["thinking"] = block.get("thinking", "") + delta["thinking"]
                    yield emit({"reasoning_content": delta["thinking"]})
                elif dtype == "signature_delta":
                    block["signature"] = block.get("signature", "") + delta["signature"]
            elif kind == "content_block_stop" and index in arguments:
                try:
                    blocks[index]["input"] = json.loads(arguments[index] or "{}")
                except ValueError:
                    # A max_tokens stop may cut JSON. The shared loop refuses unfinished calls.
                    blocks[index]["input"] = None
                if not arguments[index]:
                    call = next(call for call in calls if call["id"] == blocks[index]["id"])
                    call["function"]["arguments"] = "{}"
                    yield emit({"tool_calls": [{"index": index, "function": {"arguments": "{}"}}]})
            elif kind == "message_delta":
                usage.update(event.get("usage") or {})
                finish = event.get("delta", {}).get("stop_reason") or finish
            elif kind == "message_stop":
                mapped = {"end_turn": "stop", "stop_sequence": "stop", "tool_use": "tool_calls",
                          "max_tokens": "length", "refusal": "content_filter", "sensitive": "content_filter", "pause_turn": "stop"}.get(finish)
                if mapped is None:
                    yield error("incomplete_response", f"Claude ended with unsupported stop reason: {finish}.")
                    return
                # Preserve absence: unknown cache/input/output is never a reported zero.
                normalized = {key: value for key in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
                              if (value := _token_count(usage.get(key))) is not None}
                inputs = [normalized[k] for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens") if k in normalized]
                if inputs:
                    normalized["prompt_tokens"] = sum(inputs)
                    if len(inputs) < 3:
                        normalized["input_tokens_partial"] = True
                if "output_tokens" in normalized:
                    normalized["completion_tokens"] = normalized["output_tokens"]
                if "cache_read_input_tokens" in normalized:
                    normalized["prompt_tokens_details"] = {"cached_tokens": normalized["cache_read_input_tokens"]}
                if all(k in normalized for k in ("prompt_tokens", "completion_tokens")) and not normalized.get("input_tokens_partial"):
                    normalized["total_tokens"] = normalized["prompt_tokens"] + normalized["completion_tokens"]
                metadata = replay(self.api, model, text, calls, list(blocks.values())) if mapped != "length" else {}
                if metadata:
                    entry = metadata[PROVIDER_KEY][self.api]
                    entry.update({"response_id": response_id, "effort": effort, "stop_reason": finish})
                    if items is not None:
                        items.update(deepcopy(entry))
                yield emit(metadata, finish=mapped, usage=normalized)
                yield "data: [DONE]"
                return
        yield error("incomplete_stream", "Claude stream ended before message_stop.")
