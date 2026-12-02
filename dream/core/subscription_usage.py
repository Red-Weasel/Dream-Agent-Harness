"""What each signed-in subscription has used and has left (DREAM-641, owner 2026-11-19).

The owner asked for what T3 Code shows: for several subscriptions at once, the real usage, which models it covers
and how much of each limit is left. Each provider answers that for its own signed-in client, and Dream holds the
same sign-ins (they are the ones its model lists use). One read-only request per provider, to the provider's own
host:

- Claude: `GET api.anthropic.com/api/oauth/usage` -- the five-hour and seven-day windows and per-model weekly
  windows, each a percentage used and a reset time;
- ChatGPT (Codex): `GET chatgpt.com/backend-api/wham/usage` -- the plan, the primary and secondary windows (percent
  used, length, reset time) and which models the plan can use now;
- Gemini (Antigravity): `POST <cloudcode host>/v1internal:retrieveUserQuotaSummary` -- per family of models (Gemini,
  the other makers' models on the same plan, a separately metered family), a weekly and a five-hour bucket with the
  fraction left and a reset time. Only Gemini's own groups are kept (DREAM-659): the plan's other makers' models
  are not Gemini's usage;
- Grok: `GET cli-chat-proxy.grok.com/v1/billing?format=credits` (DREAM-659) -- the share of the current
  period's credits used and the period itself (weekly or monthly, with its end).

What comes back is reduced to windows: {id, group, label, used_percent, left_percent, resets_at,
window_minutes, models}; `group` names the family of limits a window belongs to, where a provider has families. Nothing that
identifies the account (user ids, e-mail addresses, account ids, tokens) is kept, returned or logged. A provider
that is signed out, refuses or answers in a shape this does not know is reported as such; nothing is guessed.
"""
from __future__ import annotations

import asyncio
import json
import math
import time
from datetime import datetime, timezone
from typing import Any

import httpx

PROVIDERS = ("anthropic", "codex", "antigravity", "grok")
LABELS = {"anthropic": "Claude", "codex": "ChatGPT · Codex", "antigravity": "Gemini", "grok": "Grok"}
GROK_USAGE_URL = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
GROK_PRIVACY_HINT = "Switch your xAI account to Privacy Mode to show Grok usage limits."
MAX_BYTES = 262_144
MAX_AGE = 60.0                      # seconds a reading is reused; a refresh asks again
_HOSTS = ("https://daily-cloudcode-pa.googleapis.com", "https://cloudcode-pa.googleapis.com")
_WINDOW_MINUTES = {"5h": 300, "weekly": 10080, "five_hour": 300, "seven_day": 10080}


def _iso(value: Any) -> str | None:
    """A reset time as ISO-8601 UTC, from an ISO string or epoch seconds; None when it is neither."""
    try:
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)) and math.isfinite(value) and 0 < value < 4_102_444_800:
            return datetime.fromtimestamp(value, timezone.utc).isoformat()
        if isinstance(value, str) and 8 <= len(value) <= 40:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _percent(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return round(max(0.0, min(100.0, float(value))), 1)


def _text(value: Any, limit: int = 120) -> str:
    return " ".join(str(value).split())[:limit] if isinstance(value, str) else ""


def _window(ident: str, label: str, used: Any, resets: Any = None, minutes: Any = None, models: str = "",
            group: str = "") -> dict | None:
    used = _percent(used)
    if used is None:
        return None
    minutes = minutes if type(minutes) is int and 0 < minutes <= 525_600 else None
    return {"id": _text(ident, 64), "group": _text(group, 60), "label": _text(label), "used_percent": used, "left_percent": round(100.0 - used, 1),
            "resets_at": _iso(resets), "window_minutes": minutes, "models": _text(models, 200)}


def parse_anthropic(data: Any) -> dict:
    """Claude's usage answer: named windows, each {utilization: percent used, resets_at}."""
    if not isinstance(data, dict):
        raise ValueError("unknown shape")
    names = {"five_hour": "5-hour", "seven_day": "Weekly", "seven_day_opus": "Weekly · Opus",
             "seven_day_sonnet": "Weekly · Sonnet"}
    windows = []
    for key, label in names.items():
        entry = data.get(key)
        if isinstance(entry, dict):
            row = _window(key, label, entry.get("utilization"), entry.get("resets_at"),
                          _WINDOW_MINUTES["five_hour" if key == "five_hour" else "seven_day"])
            if row:
                windows.append(row)
    return {"plan": None, "windows": windows, "models": []}


def parse_codex(data: Any) -> dict:
    """ChatGPT's usage answer: the plan, a primary and a secondary window, and the models usable now."""
    if not isinstance(data, dict):
        raise ValueError("unknown shape")
    windows = []
    limit = data.get("rate_limit") if isinstance(data.get("rate_limit"), dict) else {}
    for key in ("primary_window", "secondary_window"):
        entry = limit.get(key)
        if not isinstance(entry, dict):
            continue
        seconds = entry.get("limit_window_seconds")
        minutes = seconds // 60 if type(seconds) is int and seconds > 0 else None
        label = ("Weekly" if minutes == 10080 else "5-hour" if minutes == 300 else "Monthly" if minutes and minutes >= 40000
                 else "Limit")
        row = _window(key, label, entry.get("used_percent"), entry.get("reset_at"), minutes)
        if row:
            windows.append(row)
    usable = data.get("model_usage") if isinstance(data.get("model_usage"), dict) else {}
    models = sorted(_text(name, 80) for name, entry in usable.items()
                    if isinstance(name, str) and isinstance(entry, dict) and entry.get("available") is True)[:32]
    reached = limit.get("limit_reached") is True
    return {"plan": _text(data.get("plan_type"), 32) or None, "windows": windows, "models": models,
            "limit_reached": reached}


def parse_antigravity(data: Any) -> dict:
    """Google's quota summary: groups of buckets, each {bucketId, window, remainingFraction, resetTime}."""
    if not isinstance(data, dict):
        raise ValueError("unknown shape")
    groups = data.get("groups") if isinstance(data.get("groups"), list) else [{"buckets": data.get("buckets")}]
    windows = []
    for group in groups[:16]:
        if not isinstance(group, dict):
            continue
        family = _text(group.get("displayName"), 60) or "Gemini"
        covered = _text(group.get("description"), 200)
        covered = covered.split(":", 1)[1].strip() if covered.lower().startswith("models within this group:") else ""
        # DREAM-659: this is Gemini's card. A plan's group for other makers' models (Claude, GPT) is not Gemini's
        # usage and is left out; a kept group names its Gemini models only.
        gemini_models = ", ".join(name.strip() for name in covered.split(",") if "gemini" in name.lower())
        if "gemini" not in family.lower() and not gemini_models:
            continue
        covered = gemini_models
        for bucket in (group.get("buckets") if isinstance(group.get("buckets"), list) else [])[:8]:
            if not isinstance(bucket, dict) or bucket.get("disabled") is True:
                continue
            left = bucket.get("remainingFraction")
            if isinstance(left, bool) or not isinstance(left, (int, float)) or not math.isfinite(left):
                continue
            kind = bucket.get("window")
            label = "Weekly" if kind == "weekly" else "5-hour" if kind == "5h" else "Limit"
            row = _window(_text(bucket.get("bucketId"), 64), label, (1.0 - max(0.0, min(1.0, left))) * 100.0,
                          bucket.get("resetTime"), _WINDOW_MINUTES.get(kind), covered, family)
            if row:
                windows.append(row)
    return {"plan": None, "windows": windows, "models": []}


def parse_grok(data: Any) -> dict:
    """Grok's billing answer (DREAM-659): {config: {creditUsagePercent, currentPeriod: {type, start, end}}}. One
    window. Grok leaves the percentage out when nothing is used yet in a whole weekly or monthly period."""
    if not isinstance(data, dict):
        raise ValueError("unknown shape")
    config = data.get("config") if isinstance(data.get("config"), dict) else {}
    period = config.get("currentPeriod") if isinstance(config.get("currentPeriod"), dict) else {}
    kind = _text(period.get("type"), 60).removeprefix("USAGE_PERIOD_TYPE_").lower()
    label = {"weekly": "Weekly", "monthly": "Monthly"}.get(kind, "Subscription")
    start, end = _iso(period.get("start")), _iso(period.get("end"))
    minutes = None
    if start and end:
        span = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() / 60
        minutes = round(span) if span > 0 else None
    used = config.get("creditUsagePercent")
    if used is None and kind in ("weekly", "monthly") and minutes:
        used = 0
    row = _window("subscription", label, used, period.get("end"), minutes)
    return {"plan": None, "windows": [row] if row else [], "models": []}


class _Hint(ValueError):
    """A refusal whose reason the owner can act on; its text is shown in place of the general message."""


class SubscriptionUsage:
    """One reading per provider, reused for MAX_AGE seconds. Injected pieces let tests run it without a network."""

    def __init__(self, auth=None, transport=None, clock=time.monotonic, wall_clock=time.time):
        self._auth, self._transport, self._clock, self._wall_clock = auth, transport, clock, wall_clock
        self._cache: dict[str, tuple[float, dict]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _status(self, provider: str, state: str, error: str | None = None, **found: Any) -> dict:
        return {"provider": provider, "label": LABELS[provider], "state": state, "error": error,
                "plan": found.get("plan"), "windows": found.get("windows") or [], "models": found.get("models") or [],
                "limit_reached": bool(found.get("limit_reached")),
                "checked_at": datetime.fromtimestamp(self._wall_clock(), timezone.utc).isoformat()}

    async def read(self, provider: str, *, force: bool = False) -> dict:
        if provider not in PROVIDERS:
            raise ValueError("Unknown subscription provider.")
        lock = self._locks.setdefault(provider, asyncio.Lock())
        async with lock:
            held = self._cache.get(provider)
            if not force and held is not None and self._clock() - held[0] < MAX_AGE:
                return json.loads(json.dumps(held[1]))
            result = await self._read(provider)
            self._cache[provider] = (self._clock(), result)
            return json.loads(json.dumps(result))

    async def read_all(self, *, force: bool = False) -> list[dict]:
        return list(await asyncio.gather(*(self.read(provider, force=force) for provider in PROVIDERS)))

    async def _read(self, provider: str) -> dict:
        from .account_model_catalog import SignedOut, catalog
        if provider == "antigravity":
            # DREAM-833: Dream no longer asks Google anything itself with the Antigravity sign-in. Gemini runs
            # through Google's own program, which shows its usage (`agy usage`).
            return self._status(provider, "unavailable",
                                "Gemini runs through Google's Antigravity program; its usage is shown there.")
        try:
            auth = await (self._auth or catalog._auth)("gemini" if provider == "antigravity" else provider)
        except SignedOut:
            return self._status(provider, "signed_out", "Not signed in.")
        except Exception:
            return self._status(provider, "unavailable", "The sign-in could not be read.")
        _, _, credential, token = auth
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(8), trust_env=False, follow_redirects=False,
                                         transport=self._transport) as client:
                if provider == "anthropic":
                    found = parse_anthropic(await self._get(client, *self._anthropic(token)))
                elif provider == "codex":
                    found = parse_codex(await self._get(client, *self._codex(token, credential)))
                elif provider == "grok":
                    found = parse_grok(await self._grok(client, token))
                else:
                    found = await self._antigravity(client, token, credential)
        except _Hint as hint:
            return self._status(provider, "unavailable", str(hint))
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return self._status(provider, "unavailable", "The provider did not return usable usage information.")
        if not found["windows"]:
            return self._status(provider, "empty", "The provider reported no limits for this account.", **found)
        return self._status(provider, "ready", **found)

    @staticmethod
    def _anthropic(token: str):
        from .backends.transports.anthropic import CLIENT_VERSION, OAUTH_BETAS
        betas = OAUTH_BETAS if isinstance(OAUTH_BETAS, str) else ",".join(OAUTH_BETAS)
        return ("GET", "https://api.anthropic.com/api/oauth/usage",
                {"Authorization": "Bearer " + token, "Accept": "application/json", "anthropic-version": "2023-06-01",
                 "anthropic-beta": betas, "user-agent": "claude-cli/" + CLIENT_VERSION}, None)

    @staticmethod
    def _codex(token: str, credential: Any):
        from .. import __version__
        from .backends.transports.codex import jwt_claims
        headers = {"Authorization": "Bearer " + token, "Accept": "application/json", "originator": "dream",
                   "User-Agent": "dream/" + __version__}
        account = getattr(credential, "account", None) or jwt_claims(token).get("chatgpt_account_id")
        if account:
            headers["chatgpt-account-id"] = account
        return "GET", "https://chatgpt.com/backend-api/wham/usage", headers, None

    async def _antigravity(self, client: httpx.AsyncClient, token: str, credential: Any) -> dict:
        from .. import __version__
        from .signin.antigravity import user_agents
        body = {"project": credential.project} if getattr(credential, "project", None) else {}
        headers = {"Authorization": "Bearer " + token, "Accept": "application/json",
                   "User-Agent": user_agents(__version__)[0]}
        merged: dict[str, dict] = {}
        for host in _HOSTS:      # the first host is the one that meters a personal plan; its reading of a bucket wins
            try:
                found = parse_antigravity(await self._get(client, "POST", host + "/v1internal:retrieveUserQuotaSummary",
                                                         headers, body))
            except (httpx.HTTPError, ValueError):
                continue
            for row in found["windows"]:
                merged.setdefault(row["id"], row)
        return {"plan": None, "windows": list(merged.values()), "models": []}

    @staticmethod
    async def _grok(client: httpx.AsyncClient, token: str) -> Any:
        from .. import __version__
        headers = {"Authorization": "Bearer " + token, "Accept": "application/json",
                   "User-Agent": "dream/" + __version__}
        async with client.stream("GET", GROK_USAGE_URL, headers=headers) as response:
            content = bytearray()
            async for chunk in response.aiter_bytes():
                content.extend(chunk)
                if len(content) > MAX_BYTES:
                    raise ValueError("too large")
            if response.status_code == 403 and b"WKE=privacy-mode:" in content:
                raise _Hint(GROK_PRIVACY_HINT)      # xAI refuses while the account is in a legacy privacy mode
            if response.status_code != 200:
                raise ValueError("refused")
        return json.loads(content)

    @staticmethod
    async def _get(client: httpx.AsyncClient, method: str, url: str, headers: dict, body: Any) -> Any:
        async with client.stream(method, url, headers=headers, json=body) as response:
            if response.status_code != 200:
                raise ValueError("refused")
            content = bytearray()
            async for chunk in response.aiter_bytes():
                content.extend(chunk)
                if len(content) > MAX_BYTES:
                    raise ValueError("too large")
        return json.loads(content)


usage = SubscriptionUsage()


async def read_all(*, force: bool = False) -> list[dict]:
    return await usage.read_all(force=force)
