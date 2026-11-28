"""The OpenAI Responses API as a transport, and the pieces the ChatGPT (Codex) transport shares with it.

The translation is pure: chat history → Responses input items, chat tools → Responses tools, Responses events →
chat-completions chunks; dicts and strings in and out, tested directly. The wire is httpx with trust_env=False and
transport=base.TRANSPORT. Nothing here logs a request body, a token or a response body; a vendor error's message is
kept to 400 characters.

Written from pi-ai 0.87.1 dist/api/openai-responses-shared.js (:37-59 tool results, :63-267 messages, :271-304 tools,
:320-659 the stream, :660-688 stop reasons) and dist/api/openai-responses.js:208-272 (the request; the xAI hooks that
Q3 pins: `include` always for an xAI reasoning model, the off level without an effort).
"""

from __future__ import annotations

import hashlib
import json
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import anyio
import httpx

from ... import frontier_runtime
from ...signin.scrub import register, scrub
from . import base
from .base import PROVIDER_KEY, Transport
from .tool_schema import object_tool_schema

MIN_OUTPUT_TOKENS = 16              # the Responses API's floor for max_output_tokens (openai-responses.js:209)
CACHE_KEY_CHARS = 64                # prompt_cache_key, session-id: the API's limit (openai-prompt-cache.js)
ERROR_MESSAGE_CHARS = 400
ENCRYPTED_REASONING = ["reasoning.encrypted_content"]


# --- chat history → Responses input --------------------------------------------------------------------------------

def system_text(messages: list[dict]) -> str:
    """The leading system message's text ("" when the history has none)."""
    if messages and isinstance(messages[0], dict) and messages[0].get("role") == "system":
        return _text_of(messages[0].get("content"))
    return ""


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(part.get("text") or "") for part in content
                         if isinstance(part, dict) and part.get("type") == "text")
    return "" if content is None else str(content)


def _image_url(part: dict) -> str | None:
    url = part.get("image_url")
    if isinstance(url, dict):
        url = url.get("url")
    return url if isinstance(url, str) and url else None


def _input_parts(content: Any, images: bool) -> list[dict]:
    """A user message's content as input_text / input_image parts (an image is dropped when the card takes none)."""
    if isinstance(content, str):
        return [{"type": "input_text", "text": content}]
    parts = []
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text":
            parts.append({"type": "input_text", "text": str(part.get("text") or "")})
        elif part.get("type") == "image_url" and images and (url := _image_url(part)):
            parts.append({"type": "input_image", "detail": "auto", "image_url": url})
    return parts


def _tool_output(content: Any, images: bool) -> str | list[dict]:
    """A tool result as the function_call_output's output: text, or parts when it carries images the card takes."""
    if not isinstance(content, list):
        return (content if isinstance(content, str) else "" if content is None else str(content)) or "(no tool output)"
    text = _text_of(content)
    urls = [url for part in content if isinstance(part, dict) and part.get("type") == "image_url"
            and (url := _image_url(part))]
    if not urls or not images:
        return text or ("(see attached image)" if urls else "(no tool output)")
    parts: list[dict] = [{"type": "input_text", "text": text}] if text else []
    parts.extend({"type": "input_image", "detail": "auto", "image_url": url} for url in urls)
    return parts


def reply_digest(content: Any, tool_calls: list[dict] | None) -> str:
    """What a reply's text and calls hash to: a stored entry is replayed only while its message still hashes the same."""
    calls = [[call.get("id") or "", (call.get("function") or {}).get("name") or "",
              (call.get("function") or {}).get("arguments") or ""]
             for call in tool_calls or [] if isinstance(call, dict)]
    # DREAM-568: whitespace around the text is not a change to the reply. The backend stores a reply without its
    # trailing whitespace, so "I will inspect it.\n" beside a tool call stopped matching and its signed items
    # were dropped (on Gemini 3 that made the next request impossible).
    if isinstance(content, str):
        content = content.strip()
    raw = json.dumps([content or "", calls], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _exact_digest(content: Any, tool_calls: list[dict] | None) -> str:
    """The digest as it was computed before DREAM-568: over the text exactly as given."""
    calls = [[call.get("id") or "", (call.get("function") or {}).get("name") or "",
              (call.get("function") or {}).get("arguments") or ""]
             for call in tool_calls or [] if isinstance(call, dict)]
    raw = json.dumps([content or "", calls], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _item_texts(items: Any) -> list[str]:
    """The reply text as the provider's own items hold it, in the two ways a transport may have joined it:
    every text part, and the text parts that are not marked as thought."""
    every, said = [], []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        parts = item.get("content") if isinstance(item.get("content"), list) else [item]
        for part in parts:
            text = part.get("text") if isinstance(part, dict) else None
            if isinstance(text, str) and part.get("type") in (None, "text", "output_text"):
                every.append(text)
                if not part.get("thought"):
                    said.append(text)
    return list(dict.fromkeys(("".join(said), "".join(every))))


def _trimmed_since(entry: dict, content: Any, tool_calls: list[dict] | None) -> bool:
    """DREAM-585: a reply saved before DREAM-568 whose text ended in whitespace. The provider hashed the text as
    it sent it; Dream stored it without the trailing whitespace, so neither digest of the STORED text matches.
    It is the same reply when the provider's own copy of the text gives the stored digest and differs from the
    stored text only by that trailing whitespace."""
    # DREAM-588: a reply whose visible text was only whitespace is stored with no text at all.
    stored = "" if content is None else content
    if not isinstance(stored, str):
        return False
    return any(text != stored and text.rstrip() == stored
               and _exact_digest(text, tool_calls) == entry.get("digest")
               for text in _item_texts(entry.get("items")))


def stored_items(message: dict, *, api: str, model: str) -> list[dict] | None:
    """The items the given api stashed on an assistant message, when the model is the same and the message unchanged."""
    entries = message.get(PROVIDER_KEY)
    entry = entries.get(api) if isinstance(entries, dict) else None
    if not isinstance(entry, dict) or entry.get("model") != model:
        return None
    content, calls = message.get("content"), message.get("tool_calls")
    # DREAM-582: a reply saved before DREAM-568 carries the digest of its exact text; one that began with
    # whitespace matches only that form. Either form shows the reply is unchanged.
    if (entry.get("digest") not in (reply_digest(content, calls), _exact_digest(content, calls))
            and not _trimmed_since(entry, content, calls)):
        return None
    items = entry.get("items")
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else None


def _message_item(text: str, item_id: str) -> dict:
    return {"type": "message", "role": "assistant", "status": "completed", "id": item_id,
            "content": [{"type": "output_text", "text": text, "annotations": []}]}


def _call_item(call: dict, item_id: Any) -> dict:
    function = call.get("function") or {}
    item = {"type": "function_call", "call_id": call.get("id") or "", "name": function.get("name") or "",
            "arguments": function.get("arguments") or "{}"}
    if isinstance(item_id, str) and item_id:
        item["id"] = item_id
    return item


def _assistant_items(message: dict, *, api: str, model: str, index: int) -> list[dict]:
    """An assistant message as Responses items, in the order the reply produced them when it is replayed: the stored
    reasoning items, the message item with its id, the function_call items with theirs; otherwise the message item
    (with a made-up id) and the function_call items without ids."""
    text = _text_of(message.get("content"))
    calls = [call for call in message.get("tool_calls") or [] if isinstance(call, dict)]
    by_call = {call.get("id"): call for call in calls}
    items: list[dict] = []
    text_done, calls_done = False, set()
    for stored in stored_items(message, api=api, model=model) or []:
        kind = stored.get("type")
        if kind == "reasoning":
            items.append(dict(stored))
        elif kind == "message":
            if text and not text_done:
                items.append(_message_item(text, stored.get("id") or f"msg_dream_{index}"))
                text_done = True
        elif kind == "function_call":
            call = by_call.get(stored.get("call_id"))
            if call is not None and stored.get("call_id") not in calls_done:
                items.append(_call_item(call, stored.get("id")))
                calls_done.add(stored["call_id"])
    if text and not text_done:
        items.append(_message_item(text, f"msg_dream_{index}"))
    items.extend(_call_item(call, None) for call in calls if call.get("id") not in calls_done)
    return items


def chat_to_responses_input(messages: list[dict], *, provider_items: dict, instructions_role: str | None = None
                            ) -> list[dict]:
    """Dream's chat history as Responses input items. `provider_items`: {"api": the key this transport writes under
    PROVIDER_KEY, "model": the model the request goes to, "images": whether the card takes images (default True)}.
    The leading system message becomes an item of `instructions_role` when one is given (xAI/OpenAI); without one it
    is left out (Codex sends it as `instructions`). A later system message is a developer item."""
    api, model = provider_items["api"], provider_items["model"]
    images = bool(provider_items.get("images", True))
    items: list[dict] = []
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "system":
            text = _text_of(message.get("content"))
            if index == 0:
                if instructions_role and text:
                    items.append({"role": instructions_role, "content": text})
            elif text:
                items.append({"role": "developer", "content": text})
        elif role == "user":
            parts = _input_parts(message.get("content"), images)
            if parts:
                items.append({"role": "user", "content": parts})
        elif role == "assistant":
            items.extend(_assistant_items(message, api=api, model=model, index=index))
        elif role == "tool":
            items.append({"type": "function_call_output", "call_id": message.get("tool_call_id") or "",
                          "output": _tool_output(message.get("content"), images)})
    return items


def responses_tools(tools: list[dict] | None) -> list[dict]:
    """Chat function tools → Responses function tools (strict: false, as pi sends them)."""
    out = []
    for tool in tools or []:
        function = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(function, dict):
            continue
        out.append({"type": "function", "name": function.get("name"), "description": function.get("description") or "",
                    "parameters": function.get("parameters") or {"type": "object", "properties": {}}, "strict": False})
    return out


def reasoning_param(levels: dict | None, effort: str | None) -> dict | None:
    """pi's rule (openai-codex-responses.js:414-429; openai-responses.js:259-263): `levels` is the card's map of
    Dream's level → the vendor's value (None = not offered), None for a model without reasoning. With an effort,
    {effort: levels[effort] ?? effort, summary: "auto"} ("none" takes the map's `off` value; a null value means no
    reasoning at all); without one, {effort: levels.off ?? "none"} unless `off` is null."""
    if not isinstance(levels, dict):
        return None
    if effort:
        value = levels.get("off", "none") if effort == "none" else levels.get(effort)
        if effort != "none" and value is None:
            value = effort
        return None if value is None else {"effort": value, "summary": "auto"}
    if "off" in levels and levels["off"] is None:
        return None
    return {"effort": levels.get("off") or "none"}


# --- Responses events → chat-completions chunks --------------------------------------------------------------------

async def sse_events(lines: AsyncIterator[str]) -> AsyncIterator[dict]:
    """SSE frames → the JSON their `data:` lines carry (pi parseSSE :566-628): a frame's data lines are joined with
    newlines; `event:` lines, comments and `[DONE]` are ignored; EOF ends the last frame. A frame that is not JSON
    becomes an `error` event (code protocol_error) and the end of the stream."""
    data: list[str] = []
    async for line in lines:
        if line == "":
            if data:
                event, data = _frame(data), []
                if event is not None:
                    yield event
                    if event.get("code") == "protocol_error":
                        return
        elif line.startswith("data:"):
            data.append(line[5:].strip())
    if data and (event := _frame(data)) is not None:
        yield event


def _frame(data: list[str]) -> dict | None:
    raw = "\n".join(data).strip()
    if not raw or raw == "[DONE]":
        return None
    try:
        event = json.loads(raw)
    except ValueError:
        return {"type": "error", "code": "protocol_error", "message": "The stream carried a frame that is not JSON."}
    return event if isinstance(event, dict) else None


def _token_count(value):
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def _usage(usage: Any) -> dict | None:
    if not isinstance(usage, dict):
        return None
    result = {}
    for source, target in (("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens"),
                           ("total_tokens", "total_tokens")):
        value = _token_count(usage.get(source))
        if value is not None:
            result[target] = value
    if "total_tokens" not in result and all(k in result for k in ("prompt_tokens", "completion_tokens")):
        result["total_tokens"] = result["prompt_tokens"] + result["completion_tokens"]
    for source, target, key in (("input_tokens_details", "prompt_tokens_details", "cached_tokens"),
                                ("output_tokens_details", "completion_tokens_details", "reasoning_tokens")):
        details = usage.get(source)
        value = _token_count(details.get(key)) if isinstance(details, dict) else None
        if value is not None:
            result[target] = {key: value}
    return result


class _Reply:
    """One reply's translation state: the output slots by index, the tool-call index each got, the text and calls
    as streamed (for the digest), and the items stashed for PROVIDER_KEY in output order."""

    def __init__(self, model: str):
        self.model = model
        self.reported_model: str | None = None      # DREAM-640: what `response.model` says, not what was asked for
        self.response_id: str | None = None
        self.slots: dict[Any, dict] = {}
        self.items: dict[Any, dict] = {}
        self.text: list[str] = []
        self.calls: list[dict] = []          # the start chunks' slots, in index order
        self.ended = False                   # a terminal event or an error was seen
        self.completed = False               # a terminal event ended the reply normally
        self.refused = False                 # refusal text is displayable, never ordinary success

    def chunk(self, delta: dict | None = None, finish: str | None = None, usage: dict | None = None) -> dict:
        chunk = {"id": self.response_id, "object": "chat.completion.chunk", "model": self.model,
                 "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}]}
        if self.reported_model:
            chunk["dream_reported_model"] = self.reported_model
        if usage is not None:
            chunk["usage"] = usage
        return chunk

    def error(self, code: str, message: str, fields: dict | None = None) -> list[dict]:
        self.ended = True
        fields = json.loads(scrub(json.dumps(fields or {})))
        message = scrub(str(message or "The provider failed."))
        error = {key: value for key, value in fields.items() if key not in ("code", "message")}
        error.update({"code": str(code or "error")[:80], "message": str(message or "The provider failed.")[:ERROR_MESSAGE_CHARS]})
        return [{"id": self.response_id, "model": self.model, "error": error}]

    def take(self, event: dict) -> list[dict]:
        kind = event.get("type")
        index = event.get("output_index")
        said = (event.get("response") or {}).get("model") if isinstance(event.get("response"), dict) else None
        if isinstance(said, str) and said:
            self.reported_model = said
        if kind == "response.created":
            self.response_id = (event.get("response") or {}).get("id") or self.response_id
        elif kind == "response.output_item.added":
            return self.added(index, event.get("item") or {})
        elif kind in ("response.output_text.delta", "response.refusal.delta"):
            if kind == "response.refusal.delta":
                self.refused = True
            delta = event.get("delta")
            if delta and self.slot(index) == "text":
                self.text.append(delta)
                return [self.chunk({"content": delta})]
        elif kind in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
            if event.get("delta") and self.slot(index) == "reasoning":
                return [self.chunk({"reasoning_content": event["delta"]})]
        elif kind == "response.reasoning_summary_part.done":
            if self.slot(index) == "reasoning":
                return [self.chunk({"reasoning_content": "\n\n"})]   # pi keeps summary parts apart (:505-514)
        elif kind == "response.function_call_arguments.delta":
            slot = self.slots.get(index)
            if slot is not None and slot["kind"] == "call" and event.get("delta"):
                slot["arguments"] += event["delta"]
                return [self.chunk({"tool_calls": [{"index": slot["n"], "function": {"arguments": event["delta"]}}]})]
        elif kind == "response.function_call_arguments.done":
            return self.complete_arguments(index, event.get("arguments"))
        elif kind == "response.output_item.done":
            return self.done(index, event.get("item") or {})
        elif kind in ("response.completed", "response.done", "response.incomplete"):
            return self.terminal(event.get("response") or {})
        elif kind == "response.failed":
            response = event.get("response") or {}
            self.response_id = response.get("id") or self.response_id
            fields = response.get("error") if isinstance(response.get("error"), dict) else {}
            return self.error(fields.get("code") or "response_failed", fields.get("message") or "The response failed.",
                              fields)
        elif kind == "error":
            fields = event.get("error") if isinstance(event.get("error"), dict) else {}
            return self.error(event.get("code") or fields.get("code") or "error",
                              event.get("message") or fields.get("message") or "The provider reported an error.",
                              fields)
        return []

    def slot(self, index: Any) -> str | None:
        """The kind of output item at an index, or None: a delta for an item that was never added is ignored (pi)."""
        slot = self.slots.get(index)
        return slot["kind"] if slot is not None else None

    def added(self, index: Any, item: dict) -> list[dict]:
        kind = item.get("type")
        if kind == "function_call":
            slot = {"kind": "call", "n": len(self.calls), "id": item.get("call_id") or "",
                    "name": item.get("name") or "", "arguments": item.get("arguments") or ""}
            self.slots[index] = slot
            self.calls.append(slot)
            self.items[index] = {"type": "function_call", "id": item.get("id"), "call_id": item.get("call_id")}
            return [self.chunk({"tool_calls": [{"index": slot["n"], "id": slot["id"], "type": "function",
                                                "function": {"name": slot["name"], "arguments": slot["arguments"]}}]})]
        if kind == "reasoning":
            self.slots[index] = {"kind": "reasoning"}
            self.items[index] = {"type": "reasoning", "id": item.get("id")}
        elif kind == "message":
            self.slots[index] = {"kind": "text"}
            self.items[index] = {"type": "message", "id": item.get("id")}
        return []

    def complete_arguments(self, index: Any, arguments: Any) -> list[dict]:
        """The final arguments extend what was streamed: the rest goes out as one delta (pi :548-556)."""
        slot = self.slots.get(index)
        if slot is None or slot["kind"] != "call" or not isinstance(arguments, str):
            return []
        if not arguments.startswith(slot["arguments"]) or len(arguments) == len(slot["arguments"]):
            return []
        rest = arguments[len(slot["arguments"]):]
        slot["arguments"] = arguments
        return [self.chunk({"tool_calls": [{"index": slot["n"], "function": {"arguments": rest}}]})]

    def done(self, index: Any, item: dict) -> list[dict]:
        chunks = [] if index in self.slots else self.added(index, item)      # a done without its added (pi :576)
        kind = item.get("type")
        self.refused |= self.has_refusal(item)
        if kind == "reasoning":
            self.items[index] = dict(item)                                   # the whole item, encrypted_content included
        elif kind == "message" and item.get("id"):
            self.items[index] = {"type": "message", "id": item["id"]}
        elif kind == "function_call":
            chunks.extend(self.complete_arguments(index, item.get("arguments")))
        return chunks

    @staticmethod
    def has_refusal(item: dict) -> bool:
        content = item.get("content")
        return (item.get("type") == "message" and isinstance(content, list)
                and any(isinstance(part, dict) and part.get("type") == "refusal" for part in content))

    def terminal(self, response: dict) -> list[dict]:
        self.response_id = response.get("id") or self.response_id
        status = response.get("status")
        reason = (response.get("incomplete_details") or {}).get("reason")
        output = response.get("output")
        if isinstance(output, list):
            self.refused |= any(isinstance(item, dict) and self.has_refusal(item) for item in output)
        if status == "incomplete":
            if reason == "max_output_tokens":
                finish = "length"
            elif reason == "content_filter":
                finish = "content_filter"
            else:
                return self.error("incomplete", f"Response incomplete: {reason or 'no reason given'}.")
        elif status in ("failed", "cancelled"):
            fields = response.get("error") if isinstance(response.get("error"), dict) else {}
            return self.error(fields.get("code") or status, fields.get("message") or f"The response was {status}.", fields)
        else:
            finish = "content_filter" if self.refused else "tool_calls" if self.calls else "stop"
        self.ended = self.completed = True
        return [self.chunk(finish=finish, usage=_usage(response.get("usage")))]

    def stash(self) -> dict:
        calls = [{"id": slot["id"], "function": {"name": slot["name"], "arguments": slot["arguments"]}}
                 for slot in self.calls]
        return {"response_id": self.response_id, "model": self.model,
                "digest": reply_digest("".join(self.text), calls),
                "items": list(self.items.values())}          # output order: items are added as the stream adds them


async def responses_stream_to_chunks(events: AsyncIterator[dict], *, model: str, items: dict | None = None,
                                     api: str | None = None, effort: Any = None
                                     ) -> AsyncIterator[str]:
    """Responses events → chat-completions SSE lines ("data: {json}", then "data: [DONE]" after a terminal event;
    an error ends the stream with an {"error": …} chunk and no [DONE]). `items`, when given, receives the reply's
    PROVIDER_KEY entry (response id, model, digest, the items in output order) once the reply completed."""
    reply = _Reply(model)
    async for event in events:
        if not isinstance(event, dict):
            continue
        for chunk in reply.take(event):
            if reply.completed and api:
                chunk["choices"][0]["delta"][PROVIDER_KEY] = {api: {**reply.stash(), "effort": effort}}
            yield "data: " + json.dumps(chunk, ensure_ascii=False)
        if reply.ended:
            break
    if not reply.ended:
        for chunk in reply.error("incomplete_stream", "The stream ended before a terminal response event."):
            yield "data: " + json.dumps(chunk, ensure_ascii=False)
    if items is not None:
        items.clear()
        if reply.completed:
            items.update(reply.stash())
    if reply.completed:
        yield "data: [DONE]"


# --- the wire ------------------------------------------------------------------------------------------------------

def chat_error_body(status: int, raw: bytes) -> dict:
    """A vendor's error answer as the chat-completions error JSON the backend reads (_http_error_fields)."""
    text = raw.decode("utf-8", "replace")
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict):
        code = error.get("code") or error.get("type") or f"http_{status}"
        message = error.get("message") or text.strip() or f"HTTP {status}"
    elif isinstance(error, str) and error.strip():
        code, message = f"http_{status}", error.strip()
    else:
        code, message = f"http_{status}", text.strip() or f"HTTP {status}"
    return {"error": {"code": str(code)[:80], "message": str(message)[:ERROR_MESSAGE_CHARS]}, "status": status}


async def _nothing() -> AsyncIterator[str]:
    return
    yield  # noqa: E501 - an empty async generator


class _Streamed:
    """The StreamResponse over one httpx response: the translated chunk lines for a 2xx, the chat error body for
    anything else (its status may differ from the wire's: a Codex usage limit is reported as a 400)."""

    def __init__(self, response: httpx.Response, status_code: int, lines: AsyncIterator[str], body: bytes = b"",
                 *, recover_auth=None, limit_wait: float | None = None):
        self._response, self.status_code, self._lines, self._body = response, status_code, lines, body
        self.headers = response.headers
        self.recover_auth = recover_auth
        # DREAM-604: seconds until the usage limit this refusal reports ends, when the provider's own answer said
        # when; None for every other answer. Beside the body, so the error text the owner may be shown is unchanged.
        self.limit_wait = limit_wait

    def aiter_lines(self) -> AsyncIterator[str]:
        return self._lines

    async def aread(self) -> bytes:
        return self._body

    async def aclose(self) -> None:
        await self._response.aclose()

    @property
    def is_closed(self) -> bool:
        return self._response.is_closed


class OpenAIResponsesTransport(Transport):
    """POST {base_url}/responses with a Bearer (an API key, or an OAuth credentials object read per request)."""

    api = "openai-responses"
    cache_sensitive = True
    label = "The provider"                  # names the vendor in the transport's own messages
    idle_timeout: float | None = None       # seconds of silence between stream lines before the reply is cut
    header_timeout: float | None = None     # seconds to the response headers (None: the client's timeout)

    def __init__(self, *, credentials: Any = None, api_key: str | None = None, base_url: str, session_id: str,
                 model_card: dict, instructions_role: str | None = "developer", extra_headers: dict | None = None,
                 provider_key: str | None = None, timeout: httpx.Timeout, model_card_resolver=None):
        self.credentials, self.api_key = credentials, api_key
        self.base_url, self.url = base_url, base_url.rstrip("/") + "/responses"
        self.session_id, self.model_card = session_id or "", model_card or {}
        self.instructions_role, self.extra_headers, self.provider_key = instructions_role, dict(extra_headers or {}), provider_key
        self.model_card_resolver = model_card_resolver
        self.timeout = timeout
        self.model: str = str(self.model_card.get("id") or "")
        self._client: httpx.AsyncClient | None = None
        self._items: dict = {}
        self._effort: Any = None

    @property
    def cache_key(self) -> str:
        return self.session_id[:CACHE_KEY_CHARS]

    async def open(self) -> None:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=self.timeout, trust_env=False, transport=base.TRANSPORT)
            from ...raw_trace import install_http_capture
            install_http_capture(self._client, provider=self.api)
        self.opened = True

    async def aclose(self) -> None:
        self.opened = False
        if self._client is not None:
            await self._client.aclose()

    async def bearer(self) -> str:
        if self.credentials is not None:
            token = await self.credentials.bearer()
            register(token)
            return token
        return self.api_key or ""

    async def headers(self) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {await self.bearer()}", "content-type": "application/json",
                   "accept": "text/event-stream"}
        if self.cache_key:
            headers["x-client-request-id"] = self.cache_key
            if self.provider_key == "xai":
                headers["session_id"] = self.cache_key
        headers.update(self.extra_headers)
        return headers

    def card_for(self, model: str) -> dict:
        if model == self.model_card.get("id") or self.model_card_resolver is None:
            return self.model_card
        return self.model_card_resolver(model)

    def provider_items(self, model: str) -> dict:
        return {"api": self.api, "model": model, "images": bool(self.card_for(model).get("images", True))}

    def build(self, payload: dict) -> dict:
        """The Responses request (openai-responses.js:208-272; pure)."""
        model = str(payload.get("model") or self.model_card.get("id") or "")
        self.model = model
        card = self.card_for(model)
        messages = payload.get("messages") or []
        body: dict[str, Any] = {
            "model": model, "store": False, "stream": True,
            "include": list(ENCRYPTED_REASONING),
            "input": chat_to_responses_input(messages, provider_items=self.provider_items(model),
                                             instructions_role=self.instructions_role),
        }
        if self.cache_key:
            body["prompt_cache_key"] = self.cache_key
        if payload.get("max_tokens"):
            body["max_output_tokens"] = max(int(payload["max_tokens"]), MIN_OUTPUT_TOKENS)
        if "temperature" in payload and card.get("temperature", True):
            body["temperature"] = payload["temperature"]
        if tools := responses_tools(payload.get("tools")):
            if self.provider_key == "xai":
                tools = [{**tool, "parameters": object_tool_schema(tool["parameters"], name=tool["name"])}
                         for tool in tools]
            body["tools"] = tools
        if payload.get("tool_choice"):
            body["tool_choice"] = payload["tool_choice"]
        levels = card.get("thinking_levels")
        reasoning = reasoning_param(levels, payload.get("reasoning_effort"))
        if reasoning is not None:
            body["reasoning"] = reasoning
            if payload.get("reasoning_effort"):
                body["include"] = list(ENCRYPTED_REASONING)
        if self.provider_key == "xai" and isinstance(levels, dict):
            body["include"] = list(ENCRYPTED_REASONING)
        self._effort = reasoning.get("effort") if reasoning else None
        return body

    def last_items(self) -> dict | None:
        return {**self._items, "effort": self._effort} if self._items else None

    def error_body(self, status: int, raw: bytes) -> tuple[int, dict]:
        """(the status the backend sees, the chat error body) of a non-2xx answer."""
        return status, chat_error_body(status, scrub(raw.decode("utf-8", "replace")).encode())

    def limit_wait(self, raw: bytes) -> float | None:
        """DREAM-604: seconds until the usage limit a non-2xx answer reports ends, read from the provider's own
        field. None here: this vendor's answer names no such time (its Retry-After header is the backend's)."""
        return None

    def events(self, lines: AsyncIterator[str]) -> AsyncIterator[dict]:
        return sse_events(lines)

    async def request_headers(self):
        """Headers and optional request-local authentication context."""
        return await self.headers(), None

    def auth_recovery(self, headers: dict, status: int, error: dict, context=None):
        """Optional request-local recovery; only the backend may authorize a resend."""
        return None

    @asynccontextmanager
    async def stream(self, payload: dict, *, retry_headers=None):
        if retry_headers is None:
            headers, auth_context = await self.request_headers()
        else:
            headers, auth_context = await retry_headers(), None
        body = self.build(payload)
        items: dict = {}
        model, effort = body["model"], self._effort
        self._items = items
        if self._client is None or self._client.is_closed:
            await self.open()
        request = self._client.build_request("POST", self.url, json=body, headers=headers)
        response = await self._send(request)
        try:
            if response.status_code // 100 == 2:
                yield _Streamed(response, response.status_code, self._chunks(response, model=model, items=items, effort=effort))
            else:
                status, error, limit_wait = await self._error_answer(response)
                yield _Streamed(response, status, _nothing(), json.dumps(error, ensure_ascii=False).encode("utf-8"),
                                recover_auth=(self.auth_recovery(headers, status, error, auth_context)
                                              if retry_headers is None else None), limit_wait=limit_wait)
        finally:
            with anyio.CancelScope(shield=True):
                await response.aclose()

    async def _error_answer(self, response: httpx.Response) -> tuple[int, dict, float | None]:
        """(the status the backend sees, the chat error body) of a non-2xx answer, its body read under the stall
        limit (explicit idle/header timeout, otherwise the bounded diagnostics default). Unlimited generation
        must not leave an already rejected request waiting forever for its error body.
        A cut body closes the response and reports an idle_timeout error with the wire status.
        DREAM-604: the third value is limit_wait's reading of the same body; None for a cut one."""
        limit = self.header_timeout if self.idle_timeout is None else self.idle_timeout
        if limit is None:
            limit = frontier_runtime.ERROR_BODY_TIMEOUT_S
        try:
            with anyio.fail_after(limit):
                raw = await response.aread()
        except TimeoutError:
            with anyio.CancelScope(shield=True):
                await response.aclose()
            status = response.status_code
            return status, {"error": {"code": "idle_timeout",
                                      "message": f"{self.label} answered HTTP {status} but its body stalled for {limit:g} s"},
                            "status": status}, None
        return (*self.error_body(response.status_code, raw), self.limit_wait(raw))

    async def _send(self, request: httpx.Request) -> httpx.Response:
        if self.header_timeout is None:
            return await self._client.send(request, stream=True)
        try:
            with anyio.fail_after(self.header_timeout):
                return await self._client.send(request, stream=True)
        except TimeoutError:
            raise httpx.ReadTimeout(f"{self.label} sent no response headers within {self.header_timeout:g} s",
                                    request=request) from None

    async def _chunks(self, response: httpx.Response, *, model: str, items: dict, effort: Any) -> AsyncIterator[str]:
        lines = response.aiter_lines() if self.idle_timeout is None else self._watched(response)
        async for chunk in responses_stream_to_chunks(self.events(lines), model=model, items=items, api=self.api, effort=effort):
            yield chunk

    async def _watched(self, response: httpx.Response) -> AsyncIterator[str]:
        """The response's lines under the idle watchdog: silence longer than idle_timeout ends the stream with an
        `error` frame (code idle_timeout) and closes the response (Rakazo pi-runtime.ts:2043-2118)."""
        lines = response.aiter_lines().__aiter__()
        while True:
            try:
                with anyio.fail_after(self.idle_timeout):
                    line = await lines.__anext__()
            except StopAsyncIteration:
                return
            except TimeoutError:
                # Closed before the frame goes out: the reader stops at the error event and never resumes this.
                with anyio.CancelScope(shield=True):
                    await response.aclose()
                frame = {"type": "error", "code": "idle_timeout",
                         "message": f"{self.label} stream idle for {self.idle_timeout:g} s"}
                yield "data: " + json.dumps(frame)
                yield ""
                return
            yield line
