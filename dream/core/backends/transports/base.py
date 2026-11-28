"""The transport seam: Dream's loop speaks chat completions; a transport speaks the vendor's API underneath.

The backend (openai_compat.py) builds a chat-completions request and reads chat-completions SSE chunks: "data: {json}"
lines carrying `id`, `usage`, `choices[0].finish_reason` and `choices[0].delta.{content, reasoning_content, tool_calls}`,
an {"error": …} chunk for a failure the model reported, and "data: [DONE]" at the end. A Transport turns that request
into the vendor's and the vendor's stream back into those chunks, so the loop, the tools, steering, compaction and
the workers do not change. A non-2xx answer is a StreamResponse with that status whose body (aread) is a chat-completions
error JSON {"error": {"code", "message"}}, so the backend's retry rules apply unchanged.
"""

from __future__ import annotations

import json
from contextlib import AbstractAsyncContextManager
from typing import Any, AsyncIterator, Mapping, Protocol

import anyio
import httpx

from ...frontier_runtime import read_error_body

TRANSPORT: httpx.AsyncBaseTransport | None = None   # tests set a loopback-only transport here (vision_helper.py's pattern); None means the network

# message["_provider"] = {"<api>": {"response_id", "model", "effort", "digest", "items": [...]}}: the provider-opaque items
# of the reply that produced the message (reasoning items, message and function_call item ids), replayed only by the
# transport whose api wrote them, for the same model, while the message's content and tool calls hash the same.
PROVIDER_KEY = "_provider"

# DREAM-613: chunk["error"]["_limit_wait"] = seconds until the usage limit that error reports ends, put there by the
# transport that read the provider's own reset time from an error inside the stream (the same figure a refused
# request carries as `limit_wait` on its response). Named as Dream's own, apart from the provider's fields beside it.
LIMIT_WAIT_KEY = "_limit_wait"

try:
    from ...signin.credentials import SignedOut            # P1's class, once the sign-in package exists (Q2 unifies)
except Exception:                                           # noqa: BLE001 - absent or half-built: the local class until then
    class SignedOut(RuntimeError):
        """No usable sign-in for the provider; the message says what to do."""


class StreamResponse(Protocol):
    status_code: int
    headers: Mapping[str, str]

    def aiter_lines(self) -> AsyncIterator[str]: ...        # chat-completions SSE lines: "data: {json}" …, "data: [DONE]"

    async def aread(self) -> bytes: ...                     # the error body of a non-2xx (chat-completions error JSON)

    async def aclose(self) -> None: ...


class PostResponse(Protocol):
    status_code: int
    text: str

    def json(self) -> dict: ...


async def post_plain(client: Any, url: str, **request: Any) -> Any:
    """DREAM-613: one non-streamed POST that a refusal cannot hold for ever. httpx's own `post` reads the whole body
    before the status can be seen, under the client's read timeout, and that is unlimited by default for generation:
    a provider that answered with an error status and then left the body open held the caller for good. With
    httpx's own client the request is therefore sent streamed: a 200's body is read as before, any other answer's
    under read_error_body's short deadline, and one that stalls becomes that function's note with the response's
    own status and headers (Retry-After among them). Every other client -- a stand-in that only has `post`, or one
    whose `post` was replaced -- is called exactly as before."""
    if getattr(getattr(client, "post", None), "__func__", None) is not httpx.AsyncClient.post:
        return await client.post(url, **request)
    response = await client.send(client.build_request("POST", url, **request), stream=True)
    try:
        if response.status_code == 200:
            await response.aread()
            return response
        raw = await read_error_body(response)
    finally:
        with anyio.CancelScope(shield=True):
            await response.aclose()
    try:
        response.content
    except httpx.ResponseNotRead:
        # The body stalled and was cut: the note stands in for it. The headers that described the cut body go.
        kept = [(name, value) for name, value in response.headers.multi_items()
                if name.lower() not in ("content-encoding", "content-length", "transfer-encoding")]
        return httpx.Response(response.status_code, headers=kept, content=raw, request=response.request)
    return response


class Posted:
    """A PostResponse assembled from a stream (what a non-streaming POST would have answered)."""

    def __init__(self, status_code: int, text: str, headers: Mapping[str, str], *, recover_auth=None):
        self.status_code, self.text, self.headers = status_code, text, headers
        self.recover_auth = recover_auth

    def json(self) -> Any:
        return json.loads(self.text)


class Transport:
    api: str = ""                     # chat-completions | openai-codex-responses | openai-responses | …
    cache_sensitive: bool = False     # True for every hosted prefix cache
    timeout: httpx.Timeout            # what the backend's transport_status/_failure_info report
    opened: bool = False              # True between open() and aclose(): the backend's connected check

    async def open(self) -> None:
        self.opened = True

    async def aclose(self) -> None:
        self.opened = False

    def stream(self, payload: dict) -> AbstractAsyncContextManager[StreamResponse]:
        raise NotImplementedError

    async def post(self, payload: dict, *, retry_headers=None) -> PostResponse:
        """One body from the stream, in the shape of a non-streaming chat completion (openai_compat.py:5321-5322)."""
        context = self.stream(payload, retry_headers=retry_headers) if retry_headers is not None else self.stream(payload)
        async with context as resp:
            headers = dict(resp.headers)
            if resp.status_code // 100 != 2:
                return Posted(resp.status_code, (await resp.aread()).decode("utf-8", "replace"), headers,
                              recover_auth=getattr(resp, 'recover_auth', None))
            body = await assemble_body(resp.aiter_lines())
        return Posted(200, json.dumps(body, ensure_ascii=False), headers)

    def last_items(self) -> dict | None:
        """The provider-opaque items of the last reply, for PROVIDER_KEY; None when there are none."""
        return None


async def assemble_body(lines: AsyncIterator[str]) -> dict:
    """Chat-completions SSE chunk lines → one non-streaming body: the text, reasoning and tool calls joined, the last
    finish_reason and usage; an {"error": …} chunk is returned as the whole body (the backend raises on it)."""
    text: list[str] = []
    refusals: list[str] = []
    reasoning: list[str] = []
    calls: dict[int, dict[str, str]] = {}
    provider_items = {}
    finish = usage = response_id = model = None
    async for line in lines:
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            break
        try:
            chunk = json.loads(data)
        except ValueError:
            continue
        if not isinstance(chunk, dict):
            continue
        if chunk.get("error") is not None:
            return {"error": chunk["error"]}
        response_id = chunk.get("id") or response_id
        model = chunk.get("model") or model
        if chunk.get("usage"):
            usage = chunk["usage"]
        for choice in chunk.get("choices") or []:
            if not isinstance(choice, dict) or choice.get("index", 0) != 0:
                continue
            if choice.get("finish_reason"):
                finish = choice["finish_reason"]
            delta = choice.get("delta") or {}
            if delta.get("function_call") is not None:
                # This transport uses tool_calls. Never silently turn legacy
                # function-call output into a successful text-only response.
                return {"error": {"code": "protocol_error", "message": "Legacy function calls are unsupported."}}
            if delta.get("refusal") is not None:
                if not isinstance(delta["refusal"], str):
                    return {"error": {"code": "protocol_error", "message": "Invalid refusal field."}}
                refusals.append(delta["refusal"])
            if isinstance(delta.get(PROVIDER_KEY), dict):
                provider_items = delta[PROVIDER_KEY]
            if delta.get("content"):
                text.append(delta["content"])
            if delta.get("reasoning_content"):
                reasoning.append(delta["reasoning_content"])
            for call in delta.get("tool_calls") or []:
                slot = calls.setdefault(call.get("index", 0), {"id": "", "name": "", "arguments": ""})
                if call.get("id"):
                    slot["id"] = call["id"]
                function = call.get("function") or {}
                if function.get("name"):
                    slot["name"] += function["name"]
                if function.get("arguments"):
                    slot["arguments"] += function["arguments"]
    message: dict[str, Any] = {"role": "assistant", "content": "".join(text) or None}
    if refusals:
        message["refusal"] = "".join(refusals)
    if provider_items:
        message[PROVIDER_KEY] = provider_items
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if calls:
        message["tool_calls"] = [{"id": slot["id"], "type": "function",
                                  "function": {"name": slot["name"], "arguments": slot["arguments"]}}
                                 for _, slot in sorted(calls.items())]
    return {"id": response_id, "model": model, "usage": usage,
            "choices": [{"index": 0, "finish_reason": finish, "message": message}]}
