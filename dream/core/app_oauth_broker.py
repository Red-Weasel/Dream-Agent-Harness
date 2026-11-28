"""Explicit host-owned Apps authorization. Tool dispatch never starts this broker.

The publisher is a host Python callback, not a configuration or wire field. It
must CAS the captured source and call the supplied current guard inside its
short transaction. The store independently verifies actual publication before
activation. UI/runtime wiring is deliberately outside this module.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import secrets
import time
from urllib.parse import urlencode

from .. import mcp_registry
from .app_oauth_discovery import discover_connection, decode_metadata, OAuthDescriptor, _root_origin
from .app_oauth_callback import AppCallback, CallbackError
from .app_oauth_http import DiscoveryHTTP, HTTPResult, MAX_BODY, MAX_FIELDS, MAX_HEADERS
from .app_oauth_tokens import scopes
from .signin.oauth import pkce, random_state

ATTEMPT_TIMEOUT = 600.0
MAX_ACTIVE = 4
MAX_HISTORY = 32
_TERMINAL = {'connected', 'error', 'cancelled', 'choose-issuer'}


class _BrokerError(ValueError):
    """Only fixed local messages are eligible for public status."""


@dataclass(repr=False)
class _Attempt:
    id: str
    connection: str
    revision: str
    deadline: float
    state: str = 'discovering'
    message: str = 'Checking connection authorization.'
    url: str | None = None
    metadata: dict = field(default_factory=dict)
    invalid: bool = False
    cancel_requested: bool = False
    task: asyncio.Task | None = None
    cleanup: asyncio.Task | None = None
    fencing: asyncio.Task | None = None
    listener: object = None
    preparation: object = None
    activated: bool = False
    cleanup_failed: bool = False


async def _complete(task):
    """Keep ownership and capture a result even when its caller is cancelled."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    return task.result(), cancelled


def _client_id(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 4096
            or any(ord(c) < 32 or ord(c) >= 127 for c in value)):
        raise ValueError('Enter a public client ID registered with this authorization server.')
    return value


def _json_response(response, *, registration=False):
    if (not isinstance(response, HTTPResult) or response.status not in ((200, 201) if registration else (200,))
            or len(response.body) > MAX_BODY or len(response.headers) > MAX_FIELDS
            or sum(len(k) + len(v) + 4 for k, v in response.headers) > MAX_HEADERS):
        raise ValueError('The authorization server did not complete the request.')
    content_types = [v for k, v in response.headers if k.lower() == 'content-type']
    if len(content_types) != 1 or content_types[0].split(';', 1)[0].strip().lower() != 'application/json':
        raise ValueError('The authorization server returned an unsupported response.')
    if any(k.lower() == 'content-encoding' and v.lower() != 'identity' for k, v in response.headers):
        raise ValueError('The authorization server returned an unsupported response.')
    return decode_metadata(response.body)


class AppOAuthBroker:
    def __init__(self, grants, publish, *, http=None, discover=None, listener_factory=None):
        self.grants = grants
        self._publish = publish
        self._http = http if http is not None else DiscoveryHTTP()
        self._discover = discover if discover is not None else discover_connection
        self._listener_factory = listener_factory
        self._attempts = {}
        self._connections = {}
        self._closed = False

    def _current(self, attempt):
        return (not self._closed and not attempt.invalid
                and self._connections.get(attempt.connection) is attempt
                and time.monotonic() < attempt.deadline)

    def _prune(self, _=None):
        completed = [key for key, value in self._attempts.items()
                     if value.state in _TERMINAL and (value.task is None or value.task.done())]
        for key in completed[:-MAX_HISTORY]:
            del self._attempts[key]

    async def start(self, identifier, expected_revision, *, issuer_id=None,
                    client_id=None, registration='preregistered'):
        if self._closed:
            raise ValueError('App authorization is closed.')
        if (not isinstance(identifier, str) or not 1 <= len(identifier) <= 64
                or not isinstance(expected_revision, str) or not 1 <= len(expected_revision) <= 128
                or issuer_id is not None and (not isinstance(issuer_id, str) or len(issuer_id) != 64)):
            raise ValueError('Choose a current connection before authorizing.')
        if registration not in ('preregistered', 'dynamic'):
            raise ValueError('Choose public client registration or an existing client ID.')
        if registration == 'preregistered':
            _client_id(client_id)
        elif client_id is not None:
            raise ValueError('Choose one public client registration method.')
        if identifier in self._connections:
            raise ValueError('Authorization is already open for this connection. Cancel it first.')
        if len(self._connections) >= MAX_ACTIVE:
            raise ValueError('App authorization capacity reached. Finish or cancel an open attempt.')
        attempt = _Attempt(secrets.token_hex(16), identifier, expected_revision, time.monotonic() + ATTEMPT_TIMEOUT)
        # Reserve before the runner can suspend or a second start can enter.
        self._attempts[attempt.id] = attempt
        self._connections[identifier] = attempt
        attempt.task = asyncio.create_task(self._run(attempt, issuer_id, client_id, registration),
                                           name='app-authorization:' + attempt.id)
        attempt.task.add_done_callback(self._prune)
        self._prune()
        return self.status(attempt.id)

    def status(self, identifier):
        attempt = self._attempts.get(identifier) if isinstance(identifier, str) else None
        if attempt is None:
            return {'state': 'error', 'message': 'Authorization attempt is unavailable. Start again.',
                    'authorization_url': None}
        pending = attempt.state not in _TERMINAL
        return {'id': attempt.id, 'state': attempt.state, 'message': attempt.message,
                'authorization_url': attempt.url if pending and self._current(attempt) else None,
                'expires_in': max(0, int(attempt.deadline - time.monotonic())) if pending else 0,
                **attempt.metadata}

    async def _run(self, attempt, issuer_id, client_id, registration):
        outcome, message = 'error', 'Authorization failed. Check the connection and try again.'
        try:
            async with asyncio.timeout(max(.001, attempt.deadline - time.monotonic())):
                discovered = await self._discover(attempt.connection, attempt.revision, issuer_id=issuer_id)
                if not self._current(attempt):
                    raise asyncio.CancelledError
                attempt.metadata = discovered.public()
                descriptor = discovered.descriptor
                if descriptor is None:
                    outcome, message = 'choose-issuer', 'Choose an advertised authorization server.'
                    return
                if not isinstance(descriptor, OAuthDescriptor):
                    raise ValueError('Authorization discovery is unavailable.')

                async def authorize():
                    if (not self._current(attempt)
                            or not await asyncio.to_thread(_root_origin, descriptor._bound)
                            or not await mcp_registry.check_current(descriptor._bound)):
                        raise ValueError('Connection changed. Start authorization again.')

                await authorize()
                factory = self._listener_factory or AppCallback
                state = random_state()
                verifier, challenge = pkce()
                attempt.listener = factory(state=state, issuer=descriptor.issuer,
                    iss_supported=descriptor.authorization_response_iss_parameter_supported)
                redirect_uri = await attempt.listener.start()
                approved = descriptor.scopes
                if registration == 'dynamic':
                    client_id, approved = await self._register(descriptor, redirect_uri, authorize)
                await authorize()
                preparation, cancelled = await _complete(asyncio.create_task(
                    self.grants.prepare(descriptor._bound, descriptor, client_id, approved)))
                attempt.preparation = preparation
                if cancelled or not self._current(attempt):
                    raise asyncio.CancelledError
                await authorize()
                query = {'response_type': 'code', 'client_id': client_id, 'redirect_uri': redirect_uri,
                         'state': state, 'code_challenge': challenge, 'code_challenge_method': 'S256',
                         'resource': descriptor.resource}
                if approved:
                    query['scope'] = ' '.join(approved)
                attempt.url = descriptor.authorization_endpoint + '?' + urlencode(query)
                attempt.state, attempt.message = 'authorizing', 'Approve access in your browser.'
                code = await attempt.listener.wait(max(.001, attempt.deadline - time.monotonic()))
                await authorize()
                attempt.state, attempt.message, attempt.url = 'finishing', 'Saving the authorized connection.', None
                response = await self._http.post(descriptor.token_endpoint, role='token',
                    resource_url=descriptor.resource, authorize=authorize, fields={
                        'grant_type': 'authorization_code', 'code': code, 'client_id': client_id,
                        'redirect_uri': redirect_uri, 'code_verifier': verifier, 'resource': descriptor.resource})
                await authorize()
                await self.grants.stage(preparation, _json_response(response))
                await authorize()
                published, cancelled = await _complete(asyncio.create_task(self._publish(
                    preparation, descriptor._bound, lambda: self._current(attempt))))
                if isinstance(published, dict) and published.get('cleanup_warning'):
                    attempt.metadata.update(connection_cleanup_pending=True,
                        cleanup_warning='Authorization was saved, but some previous app sessions are still closing.')
                if cancelled or not self._current(attempt):
                    raise asyncio.CancelledError
                receipt = await self.grants.publication_receipt(preparation)
                origin = mcp_registry.published_origin(published)
                if receipt._source != (origin.canonical, origin.generation, origin.content):
                    raise _BrokerError('Connection changed after authorization publication. Start again.')
                attempt.metadata['publication_revision'] = mcp_registry.revision(
                    mcp_registry.bind_config(preparation.proposed_entry, origin))
                if not self._current(attempt):
                    raise asyncio.CancelledError
                await self.grants.activate(preparation, receipt)
                if not self._current(attempt):
                    raise asyncio.CancelledError
                attempt.activated = True
                outcome, message = 'connected', 'Connected. Enable and verify the connection before using its tools.'
        except asyncio.CancelledError:
            outcome, message = 'cancelled', 'Authorization cancelled.'
        except TimeoutError:
            message = 'Authorization timed out. Start again.'
        except _BrokerError as exc:
            message = str(exc)
        except CallbackError as exc:
            message = str(exc)
        except Exception:
            # Provider bodies, URLs, codes and exception details are never status.
            pass
        finally:
            attempt.url = None
            await self._finish_cleanup(attempt)
            if attempt.cleanup_failed:
                attempt.state = 'cleanup-required'
                attempt.message = 'Authorization cleanup is incomplete. Retry Cancel to finish closing and revoking access.'
                return
            if attempt.invalid:
                outcome, message = 'cancelled', 'Authorization cancelled.'
            attempt.state, attempt.message = outcome, message
            if self._connections.get(attempt.connection) is attempt:
                del self._connections[attempt.connection]

    async def _register(self, descriptor, redirect_uri, authorize):
        if descriptor.registration_endpoint is None:
            raise _BrokerError('Automatic public client registration is not advertised. Enter a registered client ID.')
        grant_types = ['authorization_code'] + (['refresh_token'] if descriptor.supports_refresh else [])
        request = {'client_name': 'Dream', 'redirect_uris': [redirect_uri], 'response_types': ['code'],
                   'grant_types': grant_types, 'token_endpoint_auth_method': 'none'}
        if descriptor.scopes:
            request['scope'] = ' '.join(descriptor.scopes)
        await authorize()
        response = await self._http.post(descriptor.registration_endpoint, role='registration',
            resource_url=descriptor.resource, authorize=authorize, json_body=request)
        await authorize()
        result = _json_response(response, registration=True)
        if (result.get('token_endpoint_auth_method') != 'none' or 'client_secret' in result
                or result.get('redirect_uris') != [redirect_uri]
                or result.get('response_types', ['code']) != ['code']
                or result.get('grant_types', ['authorization_code']) != grant_types):
            raise _BrokerError('This server did not register the requested public client. Use a registered client ID.')
        approved = descriptor.scopes
        if 'scope' in result:
            if not isinstance(result['scope'], str) or len(result['scope']) > 128 * 257:
                raise ValueError('Registered scopes are invalid.')
            approved = scopes(result['scope'].split(' ') if result['scope'] else [])
            if not set(approved) <= set(descriptor.scopes):
                raise ValueError('Registered scopes exceed the requested access.')
        return _client_id(result.get('client_id')), approved

    def _cleanup(self, attempt, *, retry=False):
        if attempt.cleanup is None or retry and attempt.cleanup.done() and attempt.cleanup_failed:
            attempt.cleanup_failed = False
            attempt.metadata.pop('cleanup_pending', None)
            async def retire():
                work = []
                listener = attempt.listener
                if listener is not None:
                    work.append(listener.close())
                if attempt.preparation is not None and (not attempt.activated or attempt.invalid):
                    work.append(asyncio.shield(self._fence(attempt)))
                results = await asyncio.gather(*work, return_exceptions=True)
                # Cancellation can arrive while a successful runner closes its
                # callback. It still revokes before acknowledging cancellation.
                if attempt.invalid and attempt.preparation is not None:
                    results.extend(await asyncio.gather(asyncio.shield(self._fence(attempt)), return_exceptions=True))
                if listener is not None and not isinstance(results[0], BaseException):
                    attempt.listener = None
                if any(isinstance(value, BaseException) for value in results):
                    attempt.cleanup_failed = True
                    attempt.metadata['cleanup_pending'] = True
            attempt.cleanup = asyncio.create_task(retire(), name='app-authorization-cleanup:' + attempt.id)
        return attempt.cleanup

    def _fence(self, attempt, *, retry=False):
        previous = attempt.fencing
        failed = previous is not None and previous.done() and (previous.cancelled() or previous.exception() is not None)
        if previous is None or retry and failed:
            attempt.fencing = asyncio.create_task(self.grants.fence(attempt.preparation.oauth_ref, missing_ok=True))
        return attempt.fencing

    async def _finish_cleanup(self, attempt, *, retry=False):
        _, cancelled = await _complete(self._cleanup(attempt, retry=retry))
        # A cancellation can require a NEW fence after an earlier callback
        # cleanup has finished. That completed task cannot acknowledge it.
        if attempt.invalid and attempt.preparation is not None:
            try:
                _, interrupted = await _complete(self._fence(attempt))
                cancelled |= interrupted
            except (Exception, asyncio.CancelledError):
                attempt.cleanup_failed = True
                attempt.metadata['cleanup_pending'] = True
        return cancelled

    async def cancel(self, identifier):
        attempt = self._attempts.get(identifier) if isinstance(identifier, str) else None
        if attempt is None or attempt.state in _TERMINAL:
            return
        retrying = attempt.state == 'cleanup-required'
        attempt.invalid = True
        attempt.state, attempt.message, attempt.url = 'stopping', 'Closing authorization.', None
        if attempt.preparation is not None:
            self._fence(attempt, retry=retrying)
        if not attempt.cancel_requested:
            attempt.cancel_requested = True
            attempt.task.cancel()
        try:
            _, cancelled = await _complete(attempt.task)
        except asyncio.CancelledError:
            # A runner cancelled before its first instruction has no finally.
            cancelled = False
        cancelled |= await self._finish_cleanup(attempt, retry=retrying)
        if attempt.cleanup_failed:
            attempt.state = 'cleanup-required'
            attempt.message = 'Authorization cleanup is incomplete. Retry Cancel to finish closing and revoking access.'
            raise _BrokerError(attempt.message)
        attempt.state, attempt.message = 'cancelled', 'Authorization cancelled.'
        if self._connections.get(attempt.connection) is attempt:
            del self._connections[attempt.connection]
        self._prune()
        if cancelled:
            raise asyncio.CancelledError

    async def close(self):
        self._closed = True
        tasks = [asyncio.create_task(self.cancel(attempt.id)) for attempt in list(self._connections.values())]
        if tasks:
            results, cancelled = await _complete(asyncio.ensure_future(asyncio.gather(*tasks, return_exceptions=True)))
            if any(isinstance(value, BaseException) for value in results):
                raise _BrokerError('App authorization cleanup is incomplete. Retry closing after resolving the storage failure.')
            if cancelled:
                raise asyncio.CancelledError
