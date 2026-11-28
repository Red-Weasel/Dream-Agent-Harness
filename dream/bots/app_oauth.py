"""Explicit, host-owned Apps authorization and connection mutation coordination."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import hashlib
import re

_FIELDS = {
    'server-oauth-discover': {'id', 'expected_revision', 'issuer_id'},
    'server-oauth-start': {'id', 'expected_revision', 'issuer_id', 'client_id', 'registration'},
    'server-oauth-current': {'id', 'expected_revision'},
    'server-oauth-status': {'attempt_id'},
    'server-oauth-cancel': {'attempt_id'},
    'server-oauth-disconnect': {'id', 'expected_revision'},
    'server-oauth-cleanup': set(),
}
_TERMINAL = {'connected', 'error', 'cancelled', 'choose-issuer'}
_WORK_TIMEOUT = 30
_CLEANUP_WARNING = 'Settings were saved; some existing connections could not finish closing.'
_PUBLIC = {'id', 'state', 'message', 'authorization_url', 'expires_in', 'resource_host',
           'authorization_host', 'scopes', 'issuer_choices', 'requires_issuer_choice',
           'registration', 'cleanup_pending', 'connection_cleanup_pending', 'cleanup_warning', 'publication_revision'}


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


def validate_action(kind, payload):
    if kind not in _FIELDS or not isinstance(payload, dict) or set(payload) - _FIELDS[kind]:
        raise ValueError('Invalid authorization action fields.')
    if kind == 'server-oauth-cleanup':
        return
    if kind in ('server-oauth-status', 'server-oauth-cancel'):
        if not isinstance(payload.get('attempt_id'), str) or not re.fullmatch('[a-f0-9]{32}', payload['attempt_id']):
            raise ValueError('Choose an existing authorization attempt.')
        return
    if (not isinstance(payload.get('id'), str) or not re.fullmatch('[A-Za-z0-9_-]{1,64}', payload['id'])
            or not isinstance(payload.get('expected_revision'), str) or not 1 <= len(payload['expected_revision']) <= 128):
        raise ValueError('Choose a connection and its current revision.')
    if 'issuer_id' in payload and (not isinstance(payload['issuer_id'], str) or not re.fullmatch('[a-f0-9]{64}', payload['issuer_id'])):
        raise ValueError('Choose an advertised authorization server.')
    if kind == 'server-oauth-start':
        method = payload.get('registration', 'preregistered')
        value = payload.get('client_id')
        if method not in ('preregistered', 'dynamic'):
            raise ValueError('Choose a public client registration method.')
        if method == 'preregistered' and (not isinstance(value, str) or not 1 <= len(value) <= 4096
                or any(ord(char) < 32 or ord(char) >= 127 for char in value)):
            raise ValueError('Enter the registered public client ID.')
        if method == 'dynamic' and value is not None:
            raise ValueError('Choose one public client registration method.')


class AppAuthorizations:
    def __init__(self, *, changed, grants=None, http=None, discover=None):
        self._changed = changed
        self._grants = grants
        self._http = http
        self._discover = discover
        self._broker = None
        self._attempts = OrderedDict()
        self._locks = [asyncio.Lock() for _ in range(32)]
        self._work = set()
        self._slots = asyncio.Semaphore(4)
        self._closed = False
        self._close_task = None

    def __repr__(self):
        return '<AppAuthorizations>'

    def _lock(self, name):
        if not isinstance(name, str) or not 1 <= len(name) <= 128:
            raise ValueError('Choose a configured connection.')
        return self._locks[int.from_bytes(hashlib.sha256(name.encode()).digest()[:2], 'big') % len(self._locks)]

    def _open(self):
        if self._closed:
            raise ValueError('App authorization is shutting down.')

    async def _snapshot(self, name, revision):
        from ..mcp_registry import snapshot_connection
        from ..core.app_oauth_discovery import _root_origin
        bound = await snapshot_connection(name, revision)
        if not await asyncio.to_thread(_root_origin, bound):
            raise ValueError('Choose a managed HTTP or SSE connection.')
        return bound

    def _ensure(self):
        if self._broker is None:
            from ..core.app_oauth_runtime import default_grant_store
            from ..core.app_oauth_broker import AppOAuthBroker
            from ..core.app_oauth_connections import publish_authorization
            from ..mcp_registry import PublicationUncertain
            if self._grants is None:
                self._grants = default_grant_store()
            async def publish(preparation, bound, current):
                try:
                    result = await publish_authorization(preparation, bound, current, store=self._grants)
                except (asyncio.CancelledError, PublicationUncertain):
                    await _complete(asyncio.create_task(self._changed()))
                    raise
                # A root-file incarnation changes every cached sibling origin.
                if await _complete(asyncio.create_task(self._changed())):
                    result['connection_cleanup_pending'] = True
                    result['cleanup_warning'] = _CLEANUP_WARNING
                return result
            self._broker = AppOAuthBroker(self._grants, publish, http=self._http, discover=self._discover)
        return self._broker

    async def _owned(self, coroutine):
        # Reserve before creating tasks or performing any snapshot/disk work.
        if len(self._work) >= 20:
            coroutine.close()
            raise ValueError('App authorization capacity reached. Finish or cancel an existing action.')
        deadline = asyncio.get_running_loop().time() + _WORK_TIMEOUT
        async def run():
            try:
                async with asyncio.timeout_at(deadline):
                    async with self._slots:
                        return await coroutine
            except TimeoutError:
                raise ValueError('App authorization action timed out. Reload the connection settings and try again.') from None
        task = asyncio.create_task(run())
        self._work.add(task)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            task.cancel()
            try:
                await _complete(task)
            except asyncio.CancelledError:
                pass
            raise
        finally:
            # A queued runner can be cancelled before it ever awaits its work.
            coroutine.close()
            self._work.discard(task)

    def _prune(self):
        if self._broker is None:
            return
        while len(self._attempts) > 32:
            old = next((key for key in self._attempts if self._broker.status(key)['state'] in _TERMINAL), None)
            if old is None:
                break
            del self._attempts[old]

    def _public(self, identifier, *, broadcast=False):
        if self._broker is None or identifier not in self._attempts:
            raise ValueError('Authorization attempt is unavailable. Start again.')
        name, revision = self._attempts[identifier]
        status = {key: value for key, value in self._broker.status(identifier).items() if key in _PUBLIC}
        status.update(id=identifier, connection_id=name, revision=revision)
        if broadcast:
            status.pop('authorization_url', None)
        return status

    def latest(self, name, revision):
        identifier = next((key for key in reversed(self._attempts)
                           if self._attempts[key] == (name, revision)), None)
        return self._public(identifier, broadcast=True) if identifier else None

    async def status(self, identifier):
        return self._public(identifier)

    async def cancel(self, identifier):
        self._public(identifier)
        try:
            await self._broker.cancel(identifier)
        except ValueError:
            raise ValueError('Authorization cleanup is incomplete. Retry Cancel to finish revoking access.') from None
        return self._public(identifier)

    async def action(self, kind, payload):
        validate_action(kind, payload)
        if kind == 'server-oauth-status':
            return await self.status(payload['attempt_id'])
        if kind == 'server-oauth-cancel':
            return await self.cancel(payload['attempt_id'])
        self._open()
        if kind == 'server-oauth-cleanup':
            async def cleanup():
                result = await self._ensure().grants.cleanup()
                return {'retired': result['retired'], 'message':
                    'Known retired token cleanup completed. Unresolved writes may still require storage recovery.'}
            try:
                return await self._owned(cleanup())
            except Exception:
                raise ValueError('Credential cleanup could not finish. Retry after resolving the storage failure.') from None
        name, revision = payload['id'], payload['expected_revision']
        async def execute():
            if kind == 'server-oauth-discover':
                await self._snapshot(name, revision)
                from ..core.app_oauth_discovery import discover_connection
                result = await (self._discover or discover_connection)(name, revision, issuer_id=payload.get('issuer_id'))
                self._open()
                # Also covers an injected discovery implementation: source identity
                # is independently rechecked before disclosing the result.
                await self._snapshot(name, revision)
                return result.public()
            async with self._lock(name):
                self._open()
                await self._snapshot(name, revision)
                if kind == 'server-oauth-current':
                    identifier = next((key for key in reversed(self._attempts)
                                       if self._attempts[key] == (name, revision)), None)
                    return self._public(identifier) if identifier else {
                        'state': 'idle', 'authorization_url': None, 'connection_id': name, 'revision': revision}
                result = await self._ensure().start(name, revision, issuer_id=payload.get('issuer_id'),
                    client_id=payload.get('client_id'), registration=payload.get('registration', 'preregistered'))
                self._attempts[result['id']] = (name, revision)
                self._prune()
                return self._public(result['id'])
        try:
            return await self._owned(execute())
        except Exception:
            raise ValueError('App authorization could not proceed. Reload the connection settings and try again.') from None

    async def mutate(self, name, revision, function):
        """Serialize owner mutation with new attempts and settle old cleanup first."""
        self._open()
        async def execute():
            async with self._lock(name):
                self._open()
                active = [key for key, (connection, _) in self._attempts.items()
                          if connection == name and self._broker.status(key)['state'] not in _TERMINAL]
                if active:
                    # A stale owner action must not cancel a replacement attempt.
                    await self._snapshot(name, revision)
                    for identifier in active:
                        await self.cancel(identifier)
                self._open()
                return await function()
        return await self._owned(execute())

    async def _shutdown(self):
        tasks = tuple(self._work)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._broker is not None:
            await self._broker.close()

    async def close(self):
        self._closed = True
        if self._close_task is None or self._close_task.done() and self._close_task.exception() is not None:
            self._close_task = asyncio.create_task(self._shutdown())
        try:
            await _complete(self._close_task)
        except Exception:
            raise ValueError('App authorization cleanup is incomplete. Retry closing after resolving the storage failure.') from None
