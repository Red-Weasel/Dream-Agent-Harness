"""Bots provider readiness and direct-model choices.

Local probes are passive. Cloud readiness reads Dream's credential state
for the selected provider. No coding CLI, credential-file import or model load.
All providers run Dream's shared tool loop and permission policy.
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import Callable

from .. import config, extensions, plugins
from ..core.backends.direct import direct_model_choices as model_choices
from ..local import machx
from ..skills.loader import discover

ENGINE_IDS = ("local", "claude", "codex", "grok", "gemini", "copilot")
CLOUD = ENGINE_IDS[1:]
# Engine -> Dream provider (dream/core/providers.py; the model catalog's keys).
PROVIDER = {"local": "machx", "claude": "anthropic", "codex": "codex", "grok": "grok", "gemini": "gemini", "copilot": "copilot"}
LABEL = {"local": "Local", "claude": "Claude", "codex": "Codex", "grok": "Grok", "gemini": "Gemini", "copilot": "GitHub Copilot"}
MARK = {"local": None, "claude": "claude", "codex": "codex", "grok": "grok", "gemini": "gemini", "copilot": None}
# What each engine may do without asking: [value, full wording, short wording]; byte-equal to bots-sample.js:15-21
# (tests/test_bots_engines.py parses the page's table and compares). The first entry is a new bot's level.
PERMISSIONS = {engine: [["accept-edits", "Asks before running commands", "Asks first"],
                        ["auto", "Runs commands without asking", "Runs without asking"],
                        ["plan", "Read-only", "Read-only"]] for engine in ENGINE_IDS}
CONFIRM = {(engine, "auto") for engine in ENGINE_IDS}



def sign_in_state(engine: str) -> dict:
    """Read Dream's subscription credentials, never a coding CLI's token files."""
    from ..core.signin.store import state, StoreLocked, StoreUnavailable
    provider = PROVIDER[engine]
    if provider == "gemini":
        # DREAM-834: Gemini signs in inside Google's own Antigravity program. Dream keeps no Google sign-in, so the
        # keyring is not read: whether the program is on this computer is what Dream can know. Nothing is started.
        from ..core.backends.transports import antigravity_cli
        ready = antigravity_cli.installed() is not None
        return {"signed": ready, "account": "Signed in" if ready else "Not signed in", "reason": "" if ready else
                "Install Google's Antigravity and sign in there. Dream uses Antigravity's own program."}
    try:
        signed = state(provider)["signed"]
    except StoreLocked:
        return {"signed": False, "account": "Keyring locked", "reason": "Keyring locked. Unlock it to use your saved sign-in, or sign in explicitly in Models."}
    except StoreUnavailable:
        return {"signed": False, "account": "Sign-in unavailable", "reason": "Unlock the system keyring, then sign in in Bots Settings > Models."}
    label = "ChatGPT" if engine == "codex" else LABEL[engine]
    return {"signed": signed, "account": "Signed in" if signed else "Not signed in",
            "reason": "" if signed else f"Sign in to {label} in Bots Settings > Models."}


class Engines:
    """Readiness and sign-in of the engines. Every probe is injectable; the real ones are the passive machx readers
    and `sign_in_state`. `refresh()` is the only method that probes anything, and only the host calls it (M11)."""

    def __init__(self, *, sign_in: Callable[[str], dict] = sign_in_state, serving: Callable[[], bool] = machx.is_serving,
                 loaded: Callable[[], bool] = machx.model_loaded, served: Callable[[], str | None] = machx.served_model_id,
                 now: Callable[[], float] = time.monotonic, copilot_catalog=None, copilot_credentials=None):
        self._sign_in, self._serving, self._loaded, self._served, self._now = sign_in, serving, loaded, served, now
        self._local = {"ready": False, "reason": "Local: not checked yet", "model": None}
        self._cloud = {e: {"signed": False, "account": "Sign-in not checked", "reason": f"{LABEL[e]}: sign-in not checked"}
                       for e in CLOUD}
        self._checked_at: float | None = None
        if copilot_catalog is None:
            from ..core.copilot_catalog import catalog
            copilot_catalog = catalog
        self._copilot_catalog = copilot_catalog
        if copilot_credentials is None:
            from ..core.signin.credentials import credentials_for
            copilot_credentials = lambda: credentials_for('copilot')
        self._copilot_credentials = copilot_credentials

    async def refresh(self, *, max_age: float = 10.0, force_catalog: bool = False,
                      include_copilot: bool = False) -> None:
        """Probe the local engine (every call) and the cloud sign-ins (at most every `max_age` seconds), in a thread: the
        local probes have bounded timeouts. Copilot model discovery is separate and
        explicitly requested for its own work/authentication, never by passive state or Local sends."""
        now = self._now()
        check = self._checked_at is None or now - self._checked_at >= max_age
        local, cloud = await asyncio.to_thread(self._probe, check)
        self._local = local
        if cloud is not None:
            self._cloud, self._checked_at = cloud, now
        if self._cloud['copilot']['signed'] and (include_copilot or force_catalog):
            await self._refresh_copilot_catalog(force=force_catalog)
        elif not self._cloud['copilot']['signed']:
            self._copilot_catalog.clear('Sign in to GitHub Copilot to load eligible models.')

    async def _refresh_copilot_catalog(self, *, force=False):
        try:
            await self._copilot_catalog.refresh(self._copilot_credentials(), force=force)
        except (OSError, ValueError, RuntimeError):
            # The catalog owns bounded/redacted failure detail. Never turn a
            # successful GitHub sign-in into an invented inference entitlement.
            if not self._copilot_catalog.problem:
                self._copilot_catalog.clear('Copilot models are unavailable. Try Refresh Copilot models.')

    async def refresh_copilot(self):
        await self.refresh(max_age=0, force_catalog=True)

    def _probe(self, check_sign_in: bool) -> tuple[dict, dict | None]:
        if not self._serving():
            local = {"ready": False, "reason": "Local: the engine is not running", "model": None}
        elif not self._loaded():
            local = {"ready": False, "reason": "Local: no model loaded", "model": None}
        else:
            local = {"ready": True, "reason": "", "model": self._served()}
        if not check_sign_in:
            return local, None
        return local, {e: self._sign_in_of(e) for e in CLOUD}

    def _sign_in_of(self, engine: str) -> dict:
        try:
            state = self._sign_in(engine)
            signed = bool(state["signed"])
            return {"signed": signed, "account": str(state["account"]),
                    "reason": "" if signed else str(state.get("reason") or f"{LABEL[engine]}: not signed in")}
        except Exception as e:   # a failing check is a reason on the page, never the end of the runner
            return {"signed": False, "account": "Sign-in check failed", "reason": f"{LABEL[engine]}: the sign-in check failed ({e})"}

    def ready(self, engine: str) -> tuple[bool, str]:
        """(ready, reason); the reason is "" when ready."""
        if engine == "local":
            return self._local["ready"], self._local["reason"]
        if engine in self._cloud:
            state = self._cloud[engine]
            if engine == 'copilot' and state['signed'] and not self._copilot_catalog.choices():
                return False, self._copilot_catalog.problem or 'No eligible Copilot models are available. Refresh Copilot models.'
            return state["signed"], state["reason"]
        raise ValueError(f"Bots does not know the engine '{engine}'.")

    def engines(self) -> list[dict]:
        """The page's ENGINES: [{"id", "label", "mark", "ready", "reason"?}], the reason only when not ready."""
        out = []
        for engine in ENGINE_IDS:
            ready, reason = self.ready(engine)
            row = {"id": engine, "label": LABEL[engine], "mark": MARK[engine], "ready": ready}
            if not ready:
                row["reason"] = reason
            out.append(row)
        return out

    def models(self, defaults: dict) -> dict:
        """The page's MODELS, with `defaults` = the runner settings' `engines` ({engine: {"model", "effort"}}): each cloud
        engine's choices from the catalog as [id, label, efforts], its default model (the saved one, else the first
        choice) and thinking level. Catalog provenance is keyed separately by model ID so existing
        tuple consumers remain compatible; Local has no choices and shows the served model."""
        out = {"local": {"signed": True, "choices": [], "model": self._local["model"], "effort": None}}
        for engine in CLOUD:
            catalog_rows = self._copilot_catalog.choices() if engine == 'copilot' else model_choices(PROVIDER[engine])
            choices = [[c["id"], c["label"], c["efforts"]] for c in catalog_rows]
            saved = defaults.get(engine) or {}
            state = self._cloud[engine]
            out[engine] = {"signed": state["signed"], "account": state["account"], "effort": saved.get("effort"),
                           "model": saved.get("model") or (choices[0][0] if choices else None), "choices": choices,
                           "catalog_metadata": {c["id"]: {key: c[key] for key in (
                               "catalog_source", "catalog_freshness", "catalog_fetched_at", "availability_checked",
                               "catalog_note", "capability_note") if key in c} for c in catalog_rows}}
            if engine == 'copilot':
                # Eligible choices come from an expiring account-catalog snapshot,
                # not an inference request or a permanent entitlement guarantee.
                for metadata in out[engine]['catalog_metadata'].values():
                    metadata.update(catalog_source='account', catalog_freshness='current', availability_checked=True,
                                    catalog_note='Account catalog snapshot; request-time access may change.')
                out[engine]['catalog_problem'] = self._copilot_catalog.problem or (
                    'Refresh Copilot models to load current eligible choices.' if state['signed'] and not choices else '')
        from .settings import limit_capabilities
        for engine, row in out.items():
            saved = defaults.get(engine) or {}
            caps = limit_capabilities(engine, row.get("model"))
            row.update(context_window=saved.get("context_window"), max_output_tokens=saved.get("max_output_tokens"),
                       output_limit_supported=caps.pop("output_limit_supported"), limits=caps)
        return out


def apps() -> dict:
    """Configured Apps, including disabled parent/plugin rows; never a connection probe."""
    from .apps import listing
    return {**listing(), "skills": len(discover(config.skill_dirs())[0])}
