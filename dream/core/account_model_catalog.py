"""Bounded model discovery using the credentials of Dream's shared HTTP transport.

An authenticated listing establishes advertised availability, not a successful
generation or tool capability. No native CLI caches or bundled model lists are
consulted. Unsupported metadata leaves effort controls empty.

Wire references: Anthropic /v1/models and OpenAI/xAI Models API references;
OpenAI codex-rs/codex-api/src/endpoint/models.rs (models + client_version);
Antigravity fetchAvailableModels qualification recorded in the project's
2026-10-16-antigravity-desktop-comparison handoff. Copilot uses its existing
account catalog and capability admission unchanged.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from pathlib import Path
from copy import deepcopy
from datetime import datetime, timezone

import httpx

from dream import __version__
from .backends.transports import base
from .signin.credentials import SignedOut, credentials_for
from .signin.scrub import register

MAX_BYTES = 1024 * 1024
MAX_MODELS = 1024
MAX_PAGES = 10
MAX_AGE = 60.0
REQUEST_TIMEOUT = 15.0
_PROVIDERS = frozenset({'anthropic', 'codex', 'grok', 'gemini', 'antigravity', 'copilot', 'openai', 'xai'})
_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:/-]{0,199}\Z')
_EFFORTS = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra')
# The endpoint filters by Codex protocol compatibility, not Dream's app release.
# Qualified read-only against the installed 0.166.0 client on 2026-11-05.
# Dream remains the explicit originator/User-Agent; no native client identity.
CODEX_CATALOG_PROTOCOL_VERSION = '0.166.0'


def codex_catalog_protocol_version():
    """Read only installed protocol version metadata, never its model catalog.

    Account model rows still come from the authenticated HTTP endpoint. This
    query parameter is compatibility filtering; identity headers remain Dream.
    """
    from .native_model_catalog import _read_cache, MAX_CACHE_BYTES
    try:
        home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
        raw = _read_cache(home / 'models_cache.json')
        if len(raw) > MAX_CACHE_BYTES:
            return CODEX_CATALOG_PROTOCOL_VERSION
        value = json.loads(raw).get('client_version')
        if isinstance(value, str) and re.fullmatch(r'[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}(?:-[A-Za-z0-9.-]{1,32})?', value):
            return value
    except (OSError, ValueError, AttributeError, RecursionError):
        pass
    return CODEX_CATALOG_PROTOCOL_VERSION


class CatalogUnavailable(ValueError):
    """Catalog data is absent, refused, malformed, or no longer account-bound."""


def _identifier(value):
    return isinstance(value, str) and bool(_ID.fullmatch(value)) and '://' not in value


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate catalog field.')
        result[key] = value
    return result


def _capacity(value):
    """A provider-listed context size, when it is a sane whole number of tokens (DREAM-663)."""
    return value if type(value) is int and 2048 <= value <= 4_000_000 else None


def _row(identifier, label=None, efforts=(), context_window=None):
    if not _identifier(identifier):
        raise CatalogUnavailable('The provider returned an invalid model identifier.')
    if not isinstance(label, str) or not 0 < len(label) <= 200 or not label.isprintable():
        label = identifier
    row = {'id': identifier, 'label': label, 'efforts': list(efforts),
           'catalog_source': 'account', 'catalog_freshness': 'current',
           'availability_checked': True, 'capability_status': 'verified' if efforts else 'unknown',
           'catalog_note': 'Advertised by this shared account; generation and tool support are not tested.'}
    if _capacity(context_window) is not None:
        row['context_window'] = context_window        # the provider's own number for this model
    return row


def _gemini_offered(data: dict, entries: list) -> list:
    """DREAM-639: of everything Google's service knows, the Gemini models it offers this account.

    The answer lists every model the service can route to: other makers' models reachable on the same plan,
    tab-completion and image helpers, old aliases, and models the plan does not include (marked disabled). It
    also says which models its own picker shows (`agentModelSorts`). The list is that picker's, in its order,
    kept to Google's own models that are not disabled. Without a picker in the answer: Google's own models that
    carry a display name and are neither helpers nor disabled. An entry that is not an object is passed on, so
    the caller refuses the whole answer as it always did."""
    if any(not isinstance(entry, dict) for entry in entries):
        return entries
    def own(entry):
        maker = entry.get('modelProvider')
        mine = maker == 'MODEL_PROVIDER_GOOGLE' if isinstance(maker, str) else str(entry.get('id', '')).startswith('gemini-')
        return mine and entry.get('disabled') is not True
    by_id = {entry.get('id'): entry for entry in entries}
    picked, sorts = [], data.get('agentModelSorts')
    for sort in sorts if isinstance(sorts, list) else []:
        for group in (sort.get('groups') if isinstance(sort, dict) and isinstance(sort.get('groups'), list) else []):
            for identifier in (group.get('modelIds') if isinstance(group, dict) and isinstance(group.get('modelIds'), list) else []):
                entry = by_id.get(identifier) if isinstance(identifier, str) else None
                if entry is not None and own(entry) and entry not in picked:
                    picked.append(entry)
    if picked:
        return picked
    helpers = {identifier for key, value in data.items() if key.endswith('ModelIds') and isinstance(value, list)
               for identifier in value if isinstance(identifier, str)}
    def named(entry):
        return isinstance(entry.get('displayName'), str) and bool(entry.get('displayName').strip())
    names_given = any(named(entry) for entry in entries)      # an answer that names none of its models hides none
    return [entry for entry in entries
            if own(entry) and (named(entry) or not names_given)
            and entry.get('id') not in helpers and not str(entry.get('id', '')).startswith('tab_')]


def with_known_efforts(provider: str, rows: list[dict]) -> list[dict]:
    """DREAM-709: a provider's list names its models and may say nothing about effort (Claude's and Grok's do).
    Where it gave none and Dream's own table knows the model's efforts, the row carries the table's, and says so.
    A row the provider described, and a model the table does not know, are left as they are."""
    try:
        from .backends.direct import table_model_choices
        table = {choice['id']: choice for choice in table_model_choices(provider)}
    except Exception:
        return rows
    for row in rows:
        known = table.get(row.get('id'))
        if (not row.get('efforts') and row.get('capability_status') != 'verified' and known
                and known.get('efforts') and known.get('capability_status') != 'unknown'):
            row['efforts'] = list(known['efforts'])
            row['capability_status'] = 'known'
            row['capability_note'] = "Effort levels from Dream's model table; this account's list does not state them."
    return rows


def parse_models(provider: str, data: object) -> list[dict]:
    """Extract only public model fields; fail closed on ambiguous or partial lists."""
    if not isinstance(data, dict) or 'error' in data:
        raise CatalogUnavailable('The provider returned an invalid model catalog.')
    entries = data.get('models' if provider in {'codex', 'gemini'} else 'data')
    if provider == 'gemini' and isinstance(entries, dict):
        entries = [dict(value, id=key) if isinstance(value, dict) else None for key, value in entries.items()]
        entries = _gemini_offered(data, entries)
    if not isinstance(entries, list) or len(entries) > MAX_MODELS:
        raise CatalogUnavailable('The provider returned an invalid model catalog.')
    rows, seen = [], set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise CatalogUnavailable('The provider returned an invalid model entry.')
        identifier = entry.get('slug' if provider == 'codex' else 'id')
        if not _identifier(identifier) or identifier in seen:
            raise CatalogUnavailable('The provider returned ambiguous model identifiers.')
        seen.add(identifier)
        if entry.get('lifecycle') == 'retired':
            continue
        if provider == 'codex' and entry.get('visibility') != 'list':
            continue
        efforts = []
        if provider == 'gemini':
            from .backends.transports.gemini import THINKING_LEVELS
            efforts = list(THINKING_LEVELS.get(identifier, ()))
        if provider == 'codex':
            levels = entry.get('supported_reasoning_levels')
            if isinstance(levels, list) and levels and all(
                isinstance(item, dict) and item.get('effort') in _EFFORTS for item in levels
            ):
                efforts = [v for v in _EFFORTS if any(item['effort'] == v for item in levels)]
        if provider == 'codex':
            from .model_catalog import codex_context
        listed = entry.get('maxTokens') if provider == 'gemini' else codex_context(entry) if provider == 'codex' else None
        rows.append(_row(identifier, entry.get('display_name') or entry.get('displayName') or entry.get('name'), efforts,
                         listed))
    return rows


class AccountModelCatalog:
    """One bounded cache slot per provider; account changes invalidate its results.

    Concurrent refresh callers share the completed attempt (including failures).
    Cancellation cancels the active read and leaves no stale successful cache.
    Explicit refresh bypasses a completed attempt, with no automatic HTTP retry.
    """

    def __init__(self, *, credentials_factory=None, api_key_resolver=None,
                 clock=time.monotonic, wall_clock=time.time, copilot_catalog=None):
        self._credentials_factory = credentials_factory or credentials_for
        self._api_key_resolver = api_key_resolver
        self._clock, self._wall_clock = clock, wall_clock
        self._copilot = copilot_catalog
        self._locks = {key: asyncio.Lock() for key in _PROVIDERS}
        self._cache = {}
        self._capabilities = {}
        self._revision = {key: 0 for key in _PROVIDERS}

    def _status(self, provider, state, models=None, error=None):
        return {'provider': provider, 'transport': 'shared', 'state': state,
                'models': models or [], 'error': error,
                'checked_at': datetime.fromtimestamp(self._wall_clock(), timezone.utc).isoformat(),
                'custom_allowed': provider != 'copilot'}

    def known_capabilities(self, provider: str) -> list[dict]:
        """Capability facts only, never evidence of the current account's access.

        Safe for synchronous transport validation. Account discovery is still
        required for all pickers. No credentials, cache age, or availability
        fields cross this boundary; unknown controls remain empty.
        """
        key = 'gemini' if provider == 'antigravity' else provider
        return deepcopy(self._capabilities.get(key, []))

    async def _auth(self, provider):
        if provider in {'openai', 'xai'}:
            from .providers import get_provider
            configured = get_provider(provider)
            # Do not send saved keys to an unverified custom discovery origin.
            expected = 'https://api.openai.com/v1' if provider == 'openai' else 'https://api.x.ai/v1'
            if (configured.base_url or '').rstrip('/') != expected:
                raise CatalogUnavailable('Model discovery is unavailable for this custom API endpoint.')
            key = self._api_key_resolver(provider) if self._api_key_resolver else configured.api_key()
            if not isinstance(key, str) or not key:
                raise SignedOut('The explicit API provider has no configured key.')
            register(key)
            identity = hashlib.sha256((provider + '\0' + expected + '\0' + key).encode()).hexdigest()
            return identity, None, None, key
        credentials = self._credentials_factory(provider)
        epoch = await credentials.auth_epoch() if callable(getattr(credentials, 'auth_epoch', None)) else None
        credential = await credentials.current()
        if getattr(credential, 'provider', None) != provider or not isinstance(credential.access, str) or not credential.access:
            raise SignedOut('A matching shared provider sign-in is required.')
        if callable(getattr(credentials, 'check_auth_epoch', None)):
            await credentials.check_auth_epoch(epoch)
        # Ephemeral digest only. Never persist account IDs, keys, or tokens.
        material = [provider, epoch, credential.access, getattr(credential, 'refresh', None),
                    getattr(credential, 'account', None), getattr(credential, 'project', None),
                    getattr(credential, 'api_base', None)]
        identity = hashlib.sha256(json.dumps(material).encode()).hexdigest()
        register(credential.access, getattr(credential, 'refresh', None))
        return identity, credentials, credential, credential.access

    async def _gemini_from_its_program(self, requested: str, force: bool) -> dict:
        """DREAM-833: Gemini's models are the ones Google's own Antigravity program lists (`agy models`). Dream
        does not read the Google sign-in or ask Google itself. Without the program, or when it lists nothing,
        Dream's own table of that program's models is shown, marked as not checked."""
        from .backends.transports import antigravity_cli
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT * 3):
                listed = await antigravity_cli.listed_models(force=force)
        except asyncio.CancelledError:
            raise
        except antigravity_cli.NotInstalled:
            return self._status(requested, 'signed_out',
                                error="Install Google's Antigravity program (agy) and sign in with it, then refresh.")
        except Exception:
            listed = []
        # The program also lists other makers' models it can reach (Claude, read 2026-12-02). This row is Gemini,
        # as the account list was before (_gemini_offered kept Google's own).
        listed = [(identifier, label) for identifier, label in listed if identifier.startswith('gemini-')]
        if listed:
            rows = [_row(identifier, label) for identifier, label in listed]
            for row in rows:
                row['catalog_note'] = "Listed by Google's Antigravity program for this account."
            self._capabilities['gemini'] = [
                {key: row[key] for key in ('id', 'label', 'efforts', 'capability_status')} for row in rows]
            return self._status(requested, 'ready', rows)
        from .model_catalog import model_choices
        rows = []
        for choice in model_choices('antigravity'):
            row = _row(choice['id'], choice.get('label'))
            row.update(catalog_source='table', catalog_freshness='unknown', availability_checked=False,
                       catalog_note="Dream's own list; Google's Antigravity program did not list its models.")
            rows.append(row)
        return self._status(requested, 'ready' if rows else 'empty', rows)

    async def discover(self, provider: str, *, force: bool = False) -> dict:
        if not isinstance(provider, str) or provider not in _PROVIDERS:
            raise ValueError('Unknown shared model provider.')
        if type(force) is not bool:
            raise ValueError('Refresh must be a boolean.')
        requested = provider
        provider = 'gemini' if provider == 'antigravity' else provider
        if provider == 'gemini':
            return await self._gemini_from_its_program(requested, force)
        revision = self._revision[provider]
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                async with self._locks[provider]:
                    auth = await self._auth(provider)
                    identity = auth[0]
                    cached = self._cache.get(provider)
                    if cached and cached[0] == identity and cached[1] > self._clock() and (
                        not force or revision != self._revision[provider]
                    ):
                        result = deepcopy(cached[2])
                        result['provider'] = requested
                        return result
                    self._cache.pop(provider, None)
                    try:
                        rows = with_known_efforts(provider, await self._fetch(provider, auth))
                        if (await self._auth(provider))[0] != identity:
                            raise SignedOut('The shared account changed during model discovery.')
                        # Even a successful provider payload must not echo credentials.
                        secrets = [auth[3], getattr(auth[2], 'refresh', None),
                                   getattr(auth[2], 'account', None), getattr(auth[2], 'project', None)]
                        for row in rows:
                            if any(value and value in json.dumps(row) for value in secrets):
                                raise CatalogUnavailable('The provider returned unsafe model metadata.')
                        self._capabilities[provider] = [
                            {key: row[key] for key in ('id', 'label', 'efforts', 'capability_status')}
                            for row in rows]
                        result = self._status(provider, 'ready' if rows else 'empty', rows)
                    except asyncio.CancelledError:
                        raise
                    except SignedOut:
                        result = self._status(provider, 'signed_out', error='The shared sign-in is absent or changed. Refresh sign-in and retry.')
                    except Exception:
                        # Provider bodies and exception strings may contain credentials or PII.
                        result = self._status(provider, 'unavailable', error='Shared-account model discovery failed or is unsupported. Refresh to retry; custom models remain unverified.')
                    self._revision[provider] += 1
                    self._cache[provider] = (identity, self._clock() + (MAX_AGE if result['state'] in {'ready', 'empty'} else 5.0), result)
                    result = deepcopy(result)
                    result['provider'] = requested
                    return result
        except asyncio.CancelledError:
            raise
        except SignedOut:
            self._cache.pop(provider, None)
            return self._status(requested, 'signed_out', error='The shared provider has no usable sign-in or API key.')
        except Exception:
            self._cache.pop(provider, None)
            return self._status(requested, 'unavailable', error='Shared-account model discovery is unavailable. Refresh to retry.')

    async def _fetch(self, provider, auth):
        _, credentials, credential, token = auth
        if provider == 'copilot':
            from .copilot_catalog import catalog
            cards = await (self._copilot or catalog).refresh(credentials, force=True)
            return [{**_row(card['id'], card['label'], card['efforts']), 'capability_status': 'verified'} for card in cards]
        headers = {'Authorization': 'Bearer ' + token, 'Accept': 'application/json', 'Accept-Encoding': 'identity'}
        params, body, method = {}, None, 'GET'
        if provider == 'anthropic':
            from .backends.transports.anthropic import CLIENT_VERSION, OAUTH_BETAS
            url = 'https://api.anthropic.com/v1/models'
            headers.update({'anthropic-version': '2023-06-01', 'anthropic-beta': ','.join(OAUTH_BETAS),
                            'anthropic-dangerous-direct-browser-access': 'true', 'x-app': 'cli',
                            'user-agent': 'claude-cli/' + CLIENT_VERSION})
            params = {'limit': '100'}
        elif provider == 'codex':
            from .backends.transports.codex import jwt_claims, RESIDENCY_HEADER
            url = 'https://chatgpt.com/backend-api/codex/models'
            params = {'client_version': codex_catalog_protocol_version()}
            headers.update({'originator': 'dream', 'User-Agent': 'dream/' + __version__})
            claims = jwt_claims(token)
            account = credential.account or claims.get('chatgpt_account_id')
            if account:
                headers['chatgpt-account-id'] = account
            residency = claims.get('chatgpt_compute_residency')
            if residency and residency != 'no_constraint':
                headers[RESIDENCY_HEADER] = residency
        elif provider == 'gemini':
            from .signin.antigravity import BASE_URL, user_agents
            url = BASE_URL + '/v1internal:fetchAvailableModels'
            method, body = 'POST', {}
            if credential.project:
                body['project'] = credential.project
            # DREAM-502 (owner-approved): ask as the installed Antigravity release, which is what returns the
            # current model list; Dream's own identity is the fallback if that is refused.
            identities = list(user_agents(__version__))
            headers['User-Agent'] = identities.pop(0)
        else:
            url = 'https://api.openai.com/v1/models' if provider == 'openai' else 'https://api.x.ai/v1/models'
            if provider == 'grok':
                headers['referrer'] = 'dream'
        rows, seen, cursors, total = [], set(), set(), 0
        if provider != 'gemini':
            identities = []
        async with httpx.AsyncClient(timeout=httpx.Timeout(5), trust_env=False, follow_redirects=False,
                                     transport=base.TRANSPORT) as client:
            for _ in range(MAX_PAGES):
                async with client.stream(method, url, headers=headers, params=params, json=body) as response:
                    if response.status_code == 403 and identities:
                        headers['User-Agent'] = identities.pop(0)    # the next identity, once
                        continue
                    if response.status_code != 200 or response.headers.get('content-encoding', 'identity') != 'identity':
                        raise CatalogUnavailable('The model catalog request was refused.')
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > MAX_BYTES:
                            raise CatalogUnavailable('Model catalog response limit exceeded.')
                        content.extend(chunk)
                data = json.loads(content, object_pairs_hook=_object,
                                  parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Nonfinite JSON.')))
                page = parse_models(provider, data)
                if any(row['id'] in seen for row in page) or len(rows) + len(page) > MAX_MODELS:
                    raise CatalogUnavailable('Model catalog size or duplicate limit exceeded.')
                rows.extend(page)
                seen.update(row['id'] for row in page)
                more = data.get('has_more', False)
                if type(more) is not bool:
                    raise CatalogUnavailable('Invalid model catalog pagination.')
                if not more:
                    return rows
                cursor = data.get('last_id')
                if provider != 'anthropic' or not _identifier(cursor) or cursor in cursors:
                    raise CatalogUnavailable('Unsupported model catalog pagination.')
                cursors.add(cursor)
                params['after_id'] = cursor
        raise CatalogUnavailable('Model catalog page limit exceeded.')


catalog = AccountModelCatalog()


async def discover(provider: str, *, force: bool = False) -> dict:
    return await catalog.discover(provider, force=force)


def known_capabilities(provider: str) -> list[dict]:
    return catalog.known_capabilities(provider)
