"""Gemini GenerateContent API transport. Dream executes all returned function calls.

References (2026-10-16): https://ai.google.dev/api/generate-content and
https://ai.google.dev/gemini-api/docs/generate-content/thought-signatures
"""
from __future__ import annotations

import json
import uuid
from copy import deepcopy
from typing import AsyncIterator
from urllib.parse import quote

from .native import NativeTransport, chunk, error, replay
from .responses import _text_of, stored_items, _token_count


THINKING_LEVELS = {
    "gemini-3.8-flash": ("low", "medium", "high"),
    "gemini-3.5-flash-lite": ("minimal", "low", "medium", "high"),
    "gemini-3.1-pro-preview": ("low", "medium", "high"),
}


def content_parts(content) -> list[dict]:
    if isinstance(content, str):
        return [{"text": content}] if content else []
    result = []
    for part in content if isinstance(content, list) else []:
        if part.get("type") == "text":
            result.append({"text": part.get("text", "")})
        elif part.get("type") == "image_url":
            url = part.get("image_url", {})
            url = url.get("url", "") if isinstance(url, dict) else url
            if url.startswith("data:") and ";base64," in url:
                mime, data = url[5:].split(";base64,", 1)
                result.append({"inlineData": {"mimeType": mime, "data": data}})
            else:
                raise ValueError("Gemini image input requires a base64 data URL.")
    return result


class GeminiTransport(NativeTransport):
    api = "google-generate-content"

    def headers(self) -> dict[str, str]:
        return {"x-goog-api-key": self.api_key, "content-type": "application/json", "accept": "text/event-stream"}

    def url(self, model: str) -> str:
        return self.base_url + "/models/" + quote(model.removeprefix("models/"), safe="") + ":streamGenerateContent?alt=sse"

    def build(self, payload: dict) -> dict:
        model, messages, system, names = str(payload["model"]), [], [], {}
        native_ids = {}
        for message in payload.get("messages", []):
            role = message.get("role")
            if role == "system":
                system.append(_text_of(message.get("content")))
                continue
            parts = content_parts(message.get("content"))
            if role == "assistant":
                role = "model"
                calls = message.get("tool_calls", [])
                for call in calls:
                    names[call["id"]] = call["function"]["name"]
                saved = stored_items(message, api=self.api, model=model)
                if saved is not None:
                    parts = deepcopy(saved)
                    native_calls = [p["functionCall"] for p in saved if "functionCall" in p]
                    if len(native_calls) != len(calls):
                        raise ValueError("Gemini tool history does not match its saved function calls.")
                    for call, native in zip(calls, native_calls):
                        if native.get("name") != call["function"]["name"]:
                            raise ValueError("Gemini tool history does not match its saved function calls.")
                        if native.get("id"):
                            native_ids[call["id"]] = native["id"]
                else:
                    if calls and model.startswith(("gemini-3", "gemini-4")):
                        raise ValueError("Gemini tool history has lost its thought signatures; start a new conversation.")
                    parts.extend({"functionCall": {"name": call["function"]["name"],
                                  "args": json.loads(call["function"].get("arguments") or "{}")}} for call in calls)
            elif role == "tool":
                role = "user"
                call_id = message["tool_call_id"]
                if call_id not in names:
                    raise ValueError("Gemini tool result has no matching function call.")
                parts = [{"functionResponse": {"name": names[call_id],
                          "response": {"output": _text_of(message.get("content"))},
                          **({"id": native_ids[call_id]} if call_id in native_ids else {})}}]
            if role not in {"user", "model"}:
                raise ValueError("Unsupported Gemini history role.")
            if not parts:
                continue
            if messages and messages[-1]["role"] == role:
                messages[-1]["parts"].extend(parts)
            else:
                messages.append({"role": role, "parts": parts})
        body = {"contents": messages, "generationConfig": {"maxOutputTokens": payload.get("max_tokens", 4096)}}
        if system:
            body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system)}]}
        if payload.get("tools"):
            body["tools"] = [{"functionDeclarations": [
                {"name": t["function"]["name"], "description": t["function"].get("description", ""),
                 "parametersJsonSchema": t["function"].get("parameters", {"type": "object"})}
                for t in payload["tools"]]}]
            choice = payload.get("tool_choice", "auto")
            if isinstance(choice, dict):
                fc = {"mode": "ANY", "allowedFunctionNames": [choice["function"]["name"]]}
            else:
                fc = {"mode": {"auto": "AUTO", "none": "NONE", "required": "ANY"}[choice]}
            body["toolConfig"] = {"functionCallingConfig": fc}
        effort = payload.get("reasoning_effort")
        if effort:
            if effort in THINKING_LEVELS.get(model, ()):
                body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": effort}
            else:
                raise ValueError("This Gemini model/effort combination is unsupported; use the provider default or a supported thinking level.")
        return body

    async def translate(self, events: AsyncIterator[dict], model: str) -> AsyncIterator[str]:
        text, calls, parts, finish, usage = "", [], [], None, {}
        request_id = uuid.uuid4().hex
        reported = None                     # DREAM-640: Google names the model that answered on every event

        def emit(*args, **kwargs):
            return chunk(*args, model=reported, **kwargs)

        async for event in events:
            if isinstance(event.get("modelVersion"), str) and event["modelVersion"]:
                reported = event["modelVersion"]
            if "error" in event or event.get("type") == "error":
                failure = event.get("error") or event
                yield error(str(failure.get("status") or failure.get("code") or "provider_error"),
                            str(failure.get("message") or "Gemini failed."))
                return
            usage.update(event.get("usageMetadata") or {})
            if (event.get("promptFeedback") or {}).get("blockReason"):
                yield error("content_filter", "Gemini blocked the prompt.")
                return
            candidates = event.get("candidates") or []
            for candidate in candidates:
                if candidate.get("index", 0) != 0:
                    continue
                finish = candidate.get("finishReason") or finish
                for part in (candidate.get("content") or {}).get("parts") or []:
                    parts.append(deepcopy(part))  # preserve every thoughtSignature with its original Part
                    if part.get("text"):
                        if part.get("thought"):
                            yield emit({"reasoning_content": part["text"]})
                        else:
                            text += part["text"]
                            yield emit({"content": part["text"]})
                    if "functionCall" in part:
                        function = part["functionCall"]
                        call = {"id": function.get("id") or f"gemini_{request_id}_{len(calls)}", "type": "function",
                                "function": {"name": function["name"], "arguments": json.dumps(function.get("args") or {})}}
                        calls.append(call)
                        yield emit({"tool_calls": [{"index": len(calls) - 1, **call}]})
        if finish not in {"STOP", "MAX_TOKENS"}:
            yield error("incomplete_stream" if finish is None else "provider_stop",
                        f"Gemini did not complete the response ({finish or 'missing finishReason'}).")
            return
        mapped = "length" if finish == "MAX_TOKENS" else "tool_calls" if calls else "stop"
        normalized = {}
        prompt, cached = _token_count(usage.get("promptTokenCount")), _token_count(usage.get("cachedContentTokenCount"))
        outputs = [_token_count(usage.get(key)) for key in ("candidatesTokenCount", "thoughtsTokenCount")]
        if prompt is not None:
            normalized["prompt_tokens"] = prompt
        if any(value is not None for value in outputs):
            normalized["completion_tokens"] = sum(value for value in outputs if value is not None)
            if any(value is None for value in outputs):
                normalized["output_tokens_partial"] = True
        if cached is not None:
            normalized["prompt_tokens_details"] = {"cached_tokens": cached}
        if prompt is not None and all(value is not None for value in outputs):
            normalized["total_tokens"] = prompt + sum(outputs)
        yield emit(replay(self.api, model, text, calls, parts) if mapped != "length" else {}, finish=mapped,
                    usage=normalized)
        yield "data: [DONE]"
