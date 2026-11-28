"""HTTP lifecycle shared by native Messages and GenerateContent wire translators."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import AsyncIterator

import anyio
import httpx

from ...frontier_runtime import read_error_body

from . import base
from .base import PROVIDER_KEY, Transport
from .responses import _Streamed, _nothing, chat_error_body, reply_digest, sse_events


REPORTED_MODEL = "dream_reported_model"     # DREAM-640: what the PROVIDER's answer says answered, never the name Dream asked for


def chunk(delta: dict | None = None, *, finish: str | None = None, usage: dict | None = None,
          model: str | None = None) -> str:
    body = {"choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}]}
    if isinstance(model, str) and model:
        body[REPORTED_MODEL] = model
    if usage is not None:
        body["usage"] = usage
    return "data: " + json.dumps(body)


def error(code: str, message: str) -> str:
    return "data: " + json.dumps({"error": {"code": code, "message": message[:400]}})


def replay(api: str, model: str, text: str, calls: list[dict], items: list[dict]) -> dict:
    return {PROVIDER_KEY: {api: {"model": model, "digest": reply_digest(text, calls), "items": items}}}


class NativeTransport(Transport):
    cache_sensitive = True

    def __init__(self, *, api_key: str, base_url: str, timeout: httpx.Timeout):
        self.api_key, self.base_url, self.timeout = api_key, base_url.rstrip("/"), timeout
        self._client: httpx.AsyncClient | None = None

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

    def headers(self) -> dict[str, str]:
        raise NotImplementedError

    def url(self, model: str) -> str:
        raise NotImplementedError

    def build(self, payload: dict) -> dict:
        raise NotImplementedError

    def translate(self, events: AsyncIterator[dict], model: str) -> AsyncIterator[str]:
        raise NotImplementedError

    @asynccontextmanager
    async def stream(self, payload: dict):
        # All mutable decoding state belongs to this request, including worker requests.
        model = str(payload["model"])
        body = self.build(payload)
        if not self.opened:
            await self.open()
        async with self._client.stream("POST", self.url(model), headers=self.headers(), json=body) as response:
            try:
                if response.status_code // 100 == 2:
                    yield _Streamed(response, response.status_code,
                                   self.translate(sse_events(response.aiter_lines()), model))
                else:
                    raw = await read_error_body(response)
                    yield _Streamed(response, response.status_code, _nothing(),
                                   json.dumps(chat_error_body(response.status_code, raw)).encode())
            finally:
                with anyio.CancelScope(shield=True):
                    await response.aclose()
