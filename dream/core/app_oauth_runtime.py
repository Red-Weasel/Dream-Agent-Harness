"""Host-bound per-request OAuth for existing MCP transports; never opens a browser.

Auth yields exactly once. The inner dispatch wrapper runs after the outer MCP
transport's body await, and denies stale authority immediately before sending.
"""
from __future__ import annotations

import asyncio
import time
import weakref

import httpx
import httpx2

from .. import config, mcp_registry, mcp_limits
from .app_oauth_discovery import _root_origin
from .app_oauth_http import DiscoveryHTTP
from .app_oauth_store import GrantStore
from .app_oauth_tokens import operation


def default_grant_store():
    """Construction performs no filesystem or keyring mutation."""
    return GrantStore(config.DATA_DIR / 'apps-oauth' / 'grants.json')


def _failure():
    return mcp_limits.ProtocolLimitError(
        'App authorization is unavailable or changed. Reconnect explicitly in Apps. No request was replayed.')


async def _complete(task):
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


class RuntimeOAuth(httpx2.Auth):
    # DREAM-791: the MCP library's HTTP client is httpx2, so the auth and the transport handed to it are httpx2
    # types. The refresh exchange runs on Dream's own DiscoveryHTTP, which is httpx: both error families are caught.
    def __init__(self, bound, grants, *, http=None):
        self._bound = bound
        self._grants = grants
        self._http = http if http is not None else DiscoveryHTTP()
        self._failed = False
        self._leases = weakref.WeakKeyDictionary()
        self._admission = asyncio.Lock()
        self.endpoint = bound.get('url', '')

    def __repr__(self):
        return '<RuntimeOAuth>'

    async def check_source(self):
        if (self._failed or not isinstance(self._bound, mcp_registry.BoundConfig)
                or not await asyncio.to_thread(_root_origin, self._bound)
                or not await mcp_registry.check_current(self._bound)
                or not isinstance(dict.get(self._bound, 'oauth_ref'), str)
                or self._bound.get('headers') or 'credential_ref' in self._bound
                or self._bound.get('_dream_plugin')):
            raise _failure()

    def _binding_matches(self, lease):
        binding = lease.binding
        return (binding.oauth_ref == self._bound['oauth_ref']
                and binding.connection_id == dict.get(self._bound, 'connection_id')
                and binding.endpoint == self.endpoint
                and binding.transport == self._bound['transport'])

    async def _exchange(self, lease):
        async def authorize():
            await self.check_source()
            if not self._binding_matches(lease) or not await self._grants.exchange_current(lease):
                raise _failure()
        await authorize()
        binding = lease.binding
        if not binding.supports_refresh or not lease.refresh_token:
            raise _failure()
        response = await self._http.post(binding.token_endpoint, role='token',
            resource_url=binding.resource, authorize=authorize,
            fields={'grant_type': 'refresh_token', 'refresh_token': lease.refresh_token,
                    'client_id': binding.client_id, 'resource': binding.resource})
        await authorize()
        # Same bounded response contract as the explicit broker exchange.
        from .app_oauth_broker import _json_response
        return _json_response(response)

    async def async_auth_flow(self, request):
        log_token = mcp_limits.OWNED_TRANSPORT.set(True)
        try:
            # Include source checks and local refresh serialization in the existing
            # four-active/twenty-admitted, 30s work plus owned-cleanup budget.
            async with operation():
                await self.check_source()
                if request.url.userinfo or mcp_limits.origin(request.url) != mcp_limits.origin(self.endpoint):
                    raise _failure()
                async with self._admission:
                    await self.check_source()
                    lease = await self._grants.read_tokens(self._bound['oauth_ref'], for_renewal=True)
                    if not self._binding_matches(lease):
                        raise _failure()
                    if lease.expires_at is not None and lease.expires_at <= time.time():
                        lease = await self._grants.refresh(self._bound['oauth_ref'], self._exchange)
                    if not await self._grants.lease_current(lease):
                        raise _failure()
            request.headers['authorization'] = 'Bearer ' + lease.access_token
            self._leases[request] = lease
            yield request
        except (ValueError, OSError, httpx.HTTPError, httpx2.HTTPError):
            raise _failure() from None
        finally:
            self._leases.pop(request, None)
            mcp_limits.OWNED_TRANSPORT.reset(log_token)

    def wrap_transport(self, inner=None):
        return OAuthDispatchTransport(self, inner)


class OAuthDispatchTransport(httpx2.AsyncBaseTransport):
    """Must sit inside GuardedTransport, immediately outside actual network IO."""
    def __init__(self, auth, inner=None):
        self._auth = auth
        self._inner = inner if inner is not None else httpx2.AsyncHTTPTransport(trust_env=False)

    async def handle_async_request(self, request):
        auth = self._auth
        lease = auth._leases.get(request)
        try:
            await auth.check_source()
            if (lease is None or not auth._binding_matches(lease)
                    or request.url.userinfo or mcp_limits.origin(request.url) != mcp_limits.origin(auth.endpoint)
                    or request.headers.get('authorization') != 'Bearer ' + lease.access_token
                    or not await auth._grants.lease_current(lease)):
                raise _failure()
            # No intervening body/DNS/auth awaits outside the owned transport.
            # Another response can reject the session during lease validation.
            # Read the latch after that last await, immediately before dispatch.
            if auth._failed:
                raise _failure()
            response = await self._inner.handle_async_request(request)
            # DREAM-791: a refusal of the 2026 version question is not a refusal of the grant. An older server or
            # its gateway may answer a method it has never heard of with 401 or 403; rejecting the lease for that
            # would cost the owner a sign-in on the day Dream was upgraded. The handshake that follows decides.
            if response.status_code in (401, 403) and not mcp_limits.version_question(request):
                auth._failed = True
                try:
                    async with asyncio.timeout(mcp_limits.SHUTDOWN_TIMEOUT_S / 2):
                        await response.aclose()
                finally:
                    await _complete(asyncio.create_task(auth._grants.reject_lease(lease)))
                raise _failure()
            return response
        except (ValueError, OSError, httpx.HTTPError, httpx2.HTTPError):
            raise _failure() from None

    async def aclose(self):
        await self._inner.aclose()
