"""One stateless Gemini model request over Antigravity's consumer subscription API.

agy 1.3.0 native streamGenerateContentFromCCPA and embedded v1internal descriptors
establish the envelope, endpoint and response wrapper (static inspection 2026-10-16).
Dream owns history and tool execution. No Antigravity agent process is launched.
"""
from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from typing import AsyncIterator

import re

import anyio
import httpx

from ...frontier_runtime import read_error_body, generation_timeout

from .... import __version__
from ...signin.antigravity import BASE_URL, user_agents
from ...signin.oauth import check_url
from .gemini import GeminiTransport
from .responses import _Streamed, _nothing, chat_error_body, sse_events


# DREAM-549: a 403 that states a licence denial (the word, or the service's numbered code) is about the account,
# which another client identity cannot change. Any other 403 may be about who is asking and keeps the fallback.
_ACCOUNT_DENIAL = re.compile(r"licen[sc]e|\(#\d{3,6}\)", re.IGNORECASE)


class AntigravityTransport(GeminiTransport):
    api = "google-antigravity"

    def __init__(self, *, credentials, session_id: str, base_url: str = BASE_URL,
                 timeout: httpx.Timeout | None = None):
        check_url(base_url)
        super().__init__(api_key="", base_url=base_url,
                         timeout=timeout if timeout is not None else generation_timeout())
        self.credentials = credentials
        self.session_id = session_id or uuid.uuid4().hex

    def url(self, model: str) -> str:
        return self.base_url + "/v1internal:streamGenerateContent?alt=sse"

    def build(self, payload: dict) -> dict:
        request = super().build(payload)
        request["sessionId"] = self.session_id
        return {"model": str(payload["model"]), "requestId": "dream-" + uuid.uuid4().hex,
                "userAgent": "dream/" + __version__, "request": request}

    async def translate(self, events: AsyncIterator[dict], model: str) -> AsyncIterator[str]:
        async def unwrap():
            async for event in events:
                if "error" in event or event.get("type") == "error":
                    yield event
                elif isinstance(event.get("response"), dict):
                    yield event["response"]
                else:
                    yield {"error": {"status": "invalid_response", "message": "Google returned an invalid model response."}}
                    return
        async for line in super().translate(unwrap(), model):
            yield line

    @asynccontextmanager
    async def stream(self, payload: dict):
        # Credential, project and decoding state belong to the request, so concurrent
        # workers cannot overwrite each other's account or response state.
        credential = await self.credentials.current()
        model = str(payload["model"])
        body = self.build(payload)
        # Native consumer requests omit an absent project after verified account
        # onboarding; the subscription flow establishes eligibility before saving.
        if credential.project is not None:
            body["project"] = credential.project
        headers = {"authorization": "Bearer " + credential.access, "content-type": "application/json",
                   "accept": "text/event-stream"}
        if not self.opened:
            await self.open()
        # DREAM-502: the same identity that lists the models runs them -- the installed Antigravity release first.
        # If the service refuses that identity outright, Dream's own (accepted since DREAM-309) is tried once, so
        # this is never worse than before. Nothing has been generated when a 403 comes back, so nothing repeats.
        identities = user_agents(__version__)
        denied = None
        for index, identity in enumerate(identities):
            request = self._client.build_request("POST", self.url(model), headers={**headers, "user-agent": identity},
                                                 json=body)
            response = await self._client.send(request, stream=True)
            if response.status_code == 403 and index + 1 < len(identities):
                # DREAM-549: read the refusal before trying the other identity. One that names the ACCOUNT
                # (a licence, eligibility, a subscription, a numbered denial) is not about who is asking.
                try:
                    denied = await read_error_body(response)
                except BaseException:
                    # DREAM-553: a read that fails or is cancelled must not strand the open response.
                    with anyio.CancelScope(shield=True):
                        await response.aclose()
                    raise
                if _ACCOUNT_DENIAL.search(denied.decode("utf-8", "replace")):
                    break
                denied = None
                with anyio.CancelScope(shield=True):
                    await response.aclose()
                continue
            break
        try:
            if response.status_code // 100 == 2:
                yield _Streamed(response, response.status_code,
                               self.translate(sse_events(response.aiter_lines()), model))
            else:
                raw = denied if denied is not None else await read_error_body(response)
                yield _Streamed(response, response.status_code, _nothing(),
                               json.dumps(chat_error_body(response.status_code, raw)).encode())
        finally:
            with anyio.CancelScope(shield=True):
                await response.aclose()
