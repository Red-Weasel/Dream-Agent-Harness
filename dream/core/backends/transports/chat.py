"""The chat-completions passthrough: the client the backend built in connect() until now, behind the transport seam.

Nothing is translated. The httpx client stays reachable as `.client` for the backend's MachX-only probes. An OAuth
`credentials` object wins over the api key and is read per request, so a refreshed token is used without a reconnect.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

import httpx

from . import base
from .base import PROVIDER_KEY, Transport


class ChatCompletionsTransport(Transport):
    api = "chat-completions"
    cache_sensitive = False
    passes_model = True      # DREAM-640: the endpoint's own chunks pass through, so their `model` is the provider's word

    def __init__(self, *, base_url: str, api_key: str | None = None, credentials: Any = None, timeout: httpx.Timeout):
        self.base_url, self.api_key, self.credentials, self.timeout = base_url, api_key, credentials, timeout
        self.client = self._build()

    def _build(self) -> httpx.AsyncClient:
        # Exactly openai_compat.connect's client (base_url, Bearer, timeout), plus the test seam.
        headers = {} if self.credentials is not None else {"Authorization": f"Bearer {self.api_key or ''}"}
        from ...raw_trace import install_http_capture
        return install_http_capture(httpx.AsyncClient(base_url=self.base_url, headers=headers,
                                    timeout=self.timeout, transport=base.TRANSPORT), provider=self.api)

    async def open(self) -> None:
        if self.client.is_closed:
            self.client = self._build()
        self.opened = True

    async def aclose(self) -> None:
        self.opened = False
        await self.client.aclose()

    async def _headers(self) -> dict[str, str] | None:
        if self.credentials is None:
            return None
        return {"Authorization": f"Bearer {await self.credentials.bearer()}"}

    @staticmethod
    def _wire(payload: dict) -> dict:
        return {**payload, "messages": [
            {key: value for key, value in message.items() if key != PROVIDER_KEY}
            for message in payload.get("messages", [])]}

    @asynccontextmanager
    async def stream(self, payload: dict):
        async with self.client.stream("POST", "/chat/completions", json=self._wire(payload), headers=await self._headers()) as resp:
            yield resp

    async def post(self, payload: dict) -> httpx.Response:
        # DREAM-613: through post_plain, so a refusal whose body never ends cannot hold the caller for ever.
        return await base.post_plain(self.client, "/chat/completions", json=self._wire(payload),
                                     headers=await self._headers())
