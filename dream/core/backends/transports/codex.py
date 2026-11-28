"""The ChatGPT transport: the Codex models over the Responses API at chatgpt.com, with the owner's ChatGPT sign-in.

Dream identifies as itself (originator "dream", user-agent "dream/<version>"; the owner's P0 decision, plan §10.1).
Written from pi-ai 0.87.1 dist/api/openai-codex-responses.js (:20 the URL, :373-431 the body, :414-429 the reasoning
rule, :526-557 the event normalisation, :1224-1246 the usage-limit text, :1265-1291 the headers) and Rakazo
(pi-oauth.ts:500-540 the residency claim, pi-runtime.ts:2222-2272 its header, pi-runtime-limits.ts:4-11 the
optional header/idle watchdogs). Generation is unlimited by default; explicit
operator deadlines remain supported. SSE only, no zstd.
"""

from __future__ import annotations

import base64
import json
import math
import re
import time
from typing import Any, AsyncIterator

import httpx

from .... import __version__
from .base import LIMIT_WAIT_KEY, SignedOut
from ...frontier_runtime import generation_timeout
from ...signin.scrub import scrub
from .responses import OpenAIResponsesTransport, chat_error_body, chat_to_responses_input, reasoning_param, \
    responses_tools, sse_events, system_text

DEFAULT_BASE_URL = "https://chatgpt.com/backend-api"
USER_AGENT = f"dream/{__version__}"
JWT_CLAIMS = "https://api.openai.com/auth"                   # the namespace of the account claims in the access token
RESIDENCY_HEADER = "x-openai-internal-codex-residency"
USAGE_LIMIT = re.compile(r"usage_limit_reached|usage_not_included", re.IGNORECASE)
DEFAULT_INSTRUCTIONS = "You are a helpful assistant."       # pi's fallback when the history has no system text


def codex_url(base_url: str) -> str:
    """The responses endpoint under a base URL (pi resolveCodexUrl :458-466)."""
    url = (base_url or DEFAULT_BASE_URL).strip().rstrip("/") or DEFAULT_BASE_URL
    if url.endswith("/codex/responses"):
        return url
    if url.endswith("/codex"):
        return url + "/responses"
    return url + "/codex/responses"


def jwt_claims(token: Any) -> dict:
    """The account claims of an access token (chatgpt_account_id, chatgpt_compute_residency): the namespaced ones
    over the top-level ones. Never raises; a token that is not a JWT gives {}. The token is never logged."""
    try:
        payload = str(token).split(".")[1]
        record = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except Exception:                                      # noqa: BLE001 - any malformed token: no claims
        return {}
    if not isinstance(record, dict):
        return {}
    claims = {key: value for key, value in record.items() if isinstance(value, str)}
    namespaced = record.get(JWT_CLAIMS)
    if isinstance(namespaced, dict):
        claims.update({key: value for key, value in namespaced.items() if isinstance(value, str)})
    return claims


def _stated_number(value: Any) -> float | None:
    """A reset field that says something: a positive, finite number. A missing field, a zero, a negative, a NaN
    or a word states nothing (pi reads a zero resets_at the same way)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        return None
    return float(value)


def usage_limit_wait(error: dict, *, now: float | None = None) -> float | None:
    """DREAM-604: seconds until the usage limit ends, from ChatGPT's own fields and nothing else: resets_in_seconds
    (a duration, so no clock has to agree with theirs), else resets_at (unix seconds) minus now, 0 when that time
    is already past. None when the answer states neither: no wait is made up here."""
    stated = _stated_number(error.get("resets_in_seconds"))
    if stated is not None:
        return stated
    at = _stated_number(error.get("resets_at"))
    if at is None:
        return None
    return max(0.0, at - (time.time() if now is None else now))


def usage_limit_text(error: dict, *, now: float | None = None) -> str:
    """pi's wording (:1234-1240): the plan from plan_type, the wait from the limit's own reset (usage_limit_wait)."""
    plan = f" ({str(error['plan_type']).lower()} plan)" if error.get("plan_type") else ""
    wait = usage_limit_wait(error, now=now)
    when = "" if wait is None else f" Try again in ~{round(wait / 60)} min."
    return f"You have hit your ChatGPT usage limit{plan}.{when}".strip()


def _is_usage_limit(error: dict) -> bool:
    return bool(USAGE_LIMIT.search(str(error.get("code") or error.get("type") or "")))


def _wire_error(raw: bytes) -> dict | None:
    """The `error` object of a non-2xx answer's JSON body; None when there is none."""
    try:
        error = json.loads(raw.decode("utf-8", "replace")).get("error")
    except (ValueError, AttributeError):
        return None
    return error if isinstance(error, dict) else None


class CodexResponsesTransport(OpenAIResponsesTransport):
    api = "openai-codex-responses"
    cache_sensitive = True
    label = "ChatGPT"

    def __init__(self, *, credentials: Any, session_id: str, model_card: dict, base_url: str = DEFAULT_BASE_URL,
                 originator: str = "dream", verbosity: str = "medium", idle_timeout: float | None = None,
                 header_timeout: float | None = None, timeout: httpx.Timeout | None = None,
                 model_card_resolver=None):
        # Explicit watchdogs remain available independently from the HTTP read limit.
        # Defaults wait for generation until completion or owner cancellation.
        super().__init__(credentials=credentials, base_url=base_url, session_id=session_id, model_card=model_card,
                         instructions_role=None, timeout=timeout if timeout is not None else generation_timeout(),
                         model_card_resolver=model_card_resolver)
        self.url = codex_url(base_url)
        self.originator, self.verbosity = originator, verbosity
        self.idle_timeout, self.header_timeout = idle_timeout, header_timeout

    async def headers(self) -> dict[str, str]:
        """pi :1265-1291 with Dream's identity; the account id from the credential (the token's claim when it has
        none); Rakazo's residency header only when the token carries the claim."""
        credential = await self.credentials.current()         # SignedOut propagates
        token = credential.access
        claims = jwt_claims(token)
        headers = {"Authorization": f"Bearer {token}", "originator": self.originator, "User-Agent": USER_AGENT,
                   "OpenAI-Beta": "responses=experimental", "accept": "text/event-stream",
                   "content-type": "application/json"}
        account = getattr(credential, "account", None) or claims.get("chatgpt_account_id")
        if account:
            headers["chatgpt-account-id"] = str(account)
        if self.cache_key:
            headers["session-id"] = headers["x-client-request-id"] = self.cache_key
        residency = claims.get("chatgpt_compute_residency")
        if residency and residency != "no_constraint":
            headers[RESIDENCY_HEADER] = residency
        return headers

    async def request_headers(self):
        epoch = getattr(self.credentials, 'auth_epoch', None)
        context = await epoch() if callable(epoch) else None
        headers = await self.headers()
        if callable(epoch):
            await self.credentials.check_auth_epoch(context)
        return headers, context

    def auth_recovery(self, headers: dict, status: int, error: dict, context=None):
        """Offer recovery only for an unaccepted request whose exact bearer expired.

        Capture this attempt's identity, never transport-global last headers. A
        second send must still pass the backend budget/Stop/inspection loop and
        recheck the account after a concurrent sign-in or sign-out.
        """
        detail = error.get('error')
        account = headers.get('chatgpt-account-id')
        refresh = getattr(self.credentials, 'refresh_rejected', None)
        if (status != 401 or not isinstance(detail, dict) or detail.get('code') != 'token_expired'
                or not account or not callable(refresh)):
            return None
        rejected = headers['Authorization'].removeprefix('Bearer ')

        async def retry_headers():
            await self.credentials.check_auth_epoch(context)
            current = await self.headers()
            await self.credentials.check_auth_epoch(context)
            if current.get('chatgpt-account-id') != account:
                raise SignedOut("The ChatGPT account changed. Send the request again to use the current account.")
            if current['Authorization'] == headers['Authorization']:
                raise SignedOut("ChatGPT still has the rejected token. Refresh sign-in or sign in again.")
            return current

        async def recover():
            await self.credentials.check_auth_epoch(context)
            fresh = await refresh(rejected)
            await self.credentials.check_auth_epoch(context)
            fresh_account = fresh.account or jwt_claims(fresh.access).get('chatgpt_account_id')
            if fresh_account != account:
                raise SignedOut("The ChatGPT account changed. Send the request again to use the current account.")
            return retry_headers if fresh.access != rejected else None

        return recover

    def build(self, payload: dict) -> dict:
        """The Codex body (pi :373-431): never `temperature`, never `max_output_tokens`."""
        model = str(payload.get("model") or self.model_card.get("id") or "")
        self.model = model
        messages = payload.get("messages") or []
        body: dict[str, Any] = {
            "model": model, "store": False, "stream": True,
            "instructions": system_text(messages) or DEFAULT_INSTRUCTIONS,
            "input": chat_to_responses_input(messages, provider_items=self.provider_items(model)),
            "text": {"verbosity": self.verbosity},
            "include": ["reasoning.encrypted_content"],
            "tool_choice": payload.get("tool_choice") or "auto",
            "parallel_tool_calls": True,
        }
        if self.cache_key:
            body["prompt_cache_key"] = self.cache_key
        if tools := responses_tools(payload.get("tools")):
            body["tools"] = tools
        reasoning = reasoning_param(self.card_for(model).get("thinking_levels"), payload.get("reasoning_effort"))
        if reasoning is not None:
            body["reasoning"] = reasoning
        self._effort = reasoning.get("effort") if reasoning else None
        return body

    def error_body(self, status: int, raw: bytes) -> tuple[int, dict]:
        """A usage-limit answer is never retried: it goes to the backend as a 400 (not in its retryable statuses)
        with the friendly text and the wire's status in the body; any other error keeps its status."""
        raw = scrub(raw.decode("utf-8", "replace")).encode()
        body = chat_error_body(status, raw)
        error = _wire_error(raw)
        if error is not None and _is_usage_limit(error):
            body["error"]["message"] = usage_limit_text(error)
            return 400, body
        return status, body

    def limit_wait(self, raw: bytes) -> float | None:
        """DREAM-604: when a usage-limit answer says when the limit ends, that many seconds. The answer is still a
        400 and is still never retried at once; the backend's turn waits until then for the conversation's own
        request and asks again (the owner's decision). The body it shows is unchanged."""
        error = _wire_error(raw)
        return usage_limit_wait(error) if error is not None and _is_usage_limit(error) else None

    def events(self, lines: AsyncIterator[str]) -> AsyncIterator[dict]:
        return _reworded(sse_events(lines))


async def _reworded(events: AsyncIterator[dict]) -> AsyncIterator[dict]:
    """A usage limit reported inside the stream (an `error` event or a failed response) gets the friendly text.
    DREAM-613: and when it says when the limit ends, those seconds go with it under Dream's own key. The Responses
    conversion copies an error's fields into the chunk it makes, so the backend reads the reset there as it reads
    `limit_wait` on a refused request's response, and its turn waits for it in the same way."""
    async for event in events:
        kind = event.get("type")
        if kind == "error":
            nested = event.get("error") if isinstance(event.get("error"), dict) else {}
            error = {**nested, "code": event.get("code") or nested.get("code"),
                     "message": event.get("message") or nested.get("message")}
            if _is_usage_limit(error):
                event = {**event, "message": usage_limit_text(error)}
                if (wait := usage_limit_wait(error)) is not None:
                    event["error"] = {**nested, LIMIT_WAIT_KEY: wait}
        elif kind == "response.failed":
            response = event.get("response") if isinstance(event.get("response"), dict) else {}
            error = response.get("error") if isinstance(response.get("error"), dict) else {}
            if _is_usage_limit(error):
                fields = {**error, "message": usage_limit_text(error)}
                if (wait := usage_limit_wait(error)) is not None:
                    fields[LIMIT_WAIT_KEY] = wait
                event = {**event, "response": {**response, "error": fields}}
        yield event
