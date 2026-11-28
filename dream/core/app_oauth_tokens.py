"""Private OAuth token values and a bounded, separate immutable keyring namespace.

An unsuccessful write is ALWAYS uncertain: killing the helper does not prove
that the external keyring service stopped processing its request. The grant
store journals that obligation before invoking this module.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import contextvars
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import signal
import sys
import time

if __package__:
    from .._mcp_wire_json import decode_json as _bounded_json
else:
    # The isolated helper imports no application package or user Python path.
    # This sibling is a pure standard-library guard shipped in the same wheel.
    import runpy
    _bounded_json = runpy.run_path(str(Path(__file__).resolve().parents[1] / '_mcp_wire_json.py'))['decode_json']


def _decode(raw):
    if isinstance(raw, str):
        raw = raw.encode('utf-8')
    if len(raw) > MAX_ENVELOPE or b'\x00' in raw:
        raise TokenError('OAuth keyring data is invalid or exceeds its limit.')
    raw.decode('utf-8', errors='strict')
    return _bounded_json(raw, MAX_ENVELOPE)


SERVICE = 'dream-app-oauth'
MAX_ENVELOPE = 128 * 1024
KEYRING_TIMEOUT = 5.0
WORK_TIMEOUT = 30.0
CLEANUP_TIMEOUT = 5.0
_ACTIVE = contextvars.ContextVar('dream_oauth_token_operation', default=None)
_ALLOWED = ('keyring.backends.SecretService', 'keyring.backends.kwallet', 'keyring.backends.macOS', 'keyring.backends.Windows')


class TokenError(ValueError):
    pass


@dataclass(frozen=True, repr=False)
class TokenData:
    access_token: str
    refresh_token: str | None
    scopes: tuple[str, ...]
    expires_at: float | None

    @property
    def expiry_unknown(self):
        return self.expires_at is None


def scopes(value):
    if not isinstance(value, (tuple, list)) or len(value) > 128:
        raise TokenError('OAuth scopes exceed their limit.')
    result = []
    for item in value:
        if (not isinstance(item, str) or not 1 <= len(item) <= 256
                or any(ord(c) < 33 or ord(c) > 126 or c in ('"', '\\') for c in item)):
            raise TokenError('OAuth scopes are invalid.')
        if item not in result:
            result.append(item)
    return tuple(result)


def _token(value, limit):
    if (not isinstance(value, str) or not 1 <= len(value) <= limit
            or any(ord(c) < 32 or ord(c) >= 127 for c in value)):
        raise TokenError('OAuth token value is invalid or exceeds its limit.')
    return value


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def validate_tokens(response, approved_scopes, *, previous=None, now=None):
    if not isinstance(response, dict) or not isinstance(response.get('token_type'), str) or response['token_type'].lower() != 'bearer':
        raise TokenError('Only a successful Bearer token response is supported.')
    if 'error' in response:
        raise TokenError('OAuth token exchange failed.')
    approved = scopes(approved_scopes)
    if previous is not None:
        if not isinstance(previous, TokenData) or not set(scopes(previous.scopes)) <= set(approved):
            raise TokenError('OAuth previous scopes are invalid.')
        approved = scopes(previous.scopes)
    effective = approved
    if 'scope' in response:
        scope = response['scope']
        if not isinstance(scope, str) or len(scope) > 128 * 257:
            raise TokenError('OAuth returned scopes are invalid.')
        effective = scopes(scope.split(' ') if scope else [])
        if not set(effective) <= set(approved):
            raise TokenError('OAuth returned scopes exceed the approved scope.')
    access = _token(response.get('access_token'), 8185)
    refresh = response.get('refresh_token')
    if 'refresh_token' in response:
        refresh = _token(refresh, 8192)
    expiry = None
    if 'expires_in' in response:
        ttl = response['expires_in']
        if not _finite(ttl) or ttl <= 0:
            raise TokenError('OAuth token expiry is invalid.')
        current = time.time() if now is None else now
        if not _finite(current):
            raise TokenError('OAuth token expiry is invalid.')
        try:
            expiry = current + ttl
        except OverflowError:
            raise TokenError('OAuth token expiry is invalid.') from None
        if not _finite(expiry) or expiry <= current:
            raise TokenError('OAuth token expiry is invalid.')
    # No predecessor value is inherited until the entire response is valid.
    if 'refresh_token' not in response and previous is not None:
        refresh = None if previous.refresh_token is None else _token(previous.refresh_token, 8192)
    return TokenData(access, refresh, effective, expiry)


def envelope(binding, reference, tokens):
    value = {'version': 1, 'binding': binding, 'reference': reference, 'tokens': {
        'access_token': tokens.access_token, 'refresh_token': tokens.refresh_token,
        'scopes': list(tokens.scopes), 'expires_at': tokens.expires_at}}
    if len(json.dumps(value, ensure_ascii=True, allow_nan=False).encode()) > MAX_ENVELOPE:
        raise TokenError('OAuth token envelope exceeds its limit.')
    return value


def unpack(value, binding, reference):
    try:
        if (not isinstance(value, dict) or set(value) != {'version', 'binding', 'reference', 'tokens'}
                or value['version'] != 1 or value['binding'] != binding or value['reference'] != reference
                or len(json.dumps(value, ensure_ascii=True, allow_nan=False).encode()) > MAX_ENVELOPE):
            raise ValueError
        token = value['tokens']
        if not isinstance(token, dict) or set(token) != {'access_token', 'refresh_token', 'scopes', 'expires_at'}:
            raise ValueError
        access = _token(token['access_token'], 8185)
        refresh = None if token['refresh_token'] is None else _token(token['refresh_token'], 8192)
        expiry = token['expires_at']
        if expiry is not None and (type(expiry) not in (int, float) or not math.isfinite(expiry) or expiry <= 0):
            raise ValueError
        effective = scopes(token['scopes'])
        if not set(effective) <= set(binding['approved_scopes']):
            raise ValueError
        return TokenData(access, refresh, effective, expiry)
    except (ValueError, TypeError, KeyError, OverflowError):
        raise TokenError('Stored OAuth token does not match its grant.') from None


class _Gate:
    def __init__(self):
        self.slots = asyncio.Semaphore(4)
        self.pending = 0
        self.retiring = set()


class _Lease:
    def __init__(self):
        self.owner = asyncio.current_task()
        self.cleanups = set()
        self.deadline = asyncio.get_running_loop().time() + WORK_TIMEOUT + CLEANUP_TIMEOUT
        self.cancel_deadline = None


async def _retire(lease, gate):
    # Retained admission is released only when the already-owned helpers finish.
    # New work cannot bypass four active slots by cancelling and starting again.
    for task in lease.cleanups:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()
    gate.slots.release()
    gate.pending -= 1


@asynccontextmanager
async def operation():
    inherited = _ACTIVE.get()
    if inherited is not None and inherited.owner is asyncio.current_task():
        yield
        return
    loop = asyncio.get_running_loop()
    gate = getattr(loop, '_dream_oauth_token_gate', None)
    if gate is None:
        gate = _Gate()
        setattr(loop, '_dream_oauth_token_gate', gate)
    if gate.pending >= 20:
        raise TokenError('OAuth credential capacity is full. Retry after cleanup.')
    gate.pending += 1
    acquired = False
    lease = _Lease()
    try:
        async with asyncio.timeout(WORK_TIMEOUT):
            await gate.slots.acquire()
            acquired = True
            token = _ACTIVE.set(lease)
            try:
                yield
            finally:
                _ACTIVE.reset(token)
    except TimeoutError:
        raise TokenError('OAuth credential work timed out; authorization may be required.') from None
    finally:
        if acquired and any(not task.done() for task in lease.cleanups):
            retiring = asyncio.create_task(_retire(lease, gate))
            gate.retiring.add(retiring)
            retiring.add_done_callback(gate.retiring.discard)
        else:
            for cleanup in lease.cleanups:
                if not cleanup.cancelled():
                    cleanup.exception()
            if acquired:
                gate.slots.release()
            gate.pending -= 1


async def finish(task):
    """Finish owned persistence cleanup within the same operation allowance."""
    return await _finish_helper(task)


class _HelperProtocol(asyncio.SubprocessProtocol):
    """Bounded reply bytes and independently owned subprocess/pipe lifetimes."""
    def __init__(self):
        loop = asyncio.get_running_loop()
        self.reply = loop.create_future()
        self.exited = loop.create_future()
        self.closed = loop.create_future()
        self.data = bytearray()

    def pipe_data_received(self, fd, data):
        if fd != 1 or self.reply.done():
            return
        if len(self.data) + len(data) > MAX_ENVELOPE:
            self.reply.set_exception(TokenError('OAuth keyring response exceeds its limit.'))
            return
        self.data.extend(data)

    def pipe_connection_lost(self, fd, exc):
        if fd == 1 and not self.reply.done():
            if exc is not None:
                self.reply.set_exception(TokenError('OAuth keyring reply is unavailable.'))
            else:
                self.reply.set_result(bytes(self.data))

    def process_exited(self):
        if not self.exited.done():
            self.exited.set_result(None)

    def connection_lost(self, exc):
        if not self.reply.done():
            self.reply.set_exception(TokenError('OAuth keyring reply is unavailable.'))
        if not self.closed.done():
            self.closed.set_result(None)


async def _reap(spawn, protocol):
    try:
        transport, _ = await spawn
    except (Exception, asyncio.CancelledError):
        return
    kill_failed = False
    try:
        os.killpg(transport.get_pid(), signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        kill_failed = True
    # Public transport.close closes OUR pipe ends immediately, even if an
    # external service retained an inherited stdout descriptor. Its write is
    # still uncertain; closure/reaping never acknowledges daemon completion.
    transport.close()
    for future in (protocol.exited, protocol.closed):
        while not future.done():
            try:
                await asyncio.shield(future)
            except asyncio.CancelledError:
                continue
    if protocol.reply.done() and not protocol.reply.cancelled():
        protocol.reply.exception()  # Consume an unobserved error on cancellation.
    if kill_failed:
        raise TokenError('OAuth helper cleanup could not confirm process-group termination.')


async def _finish_helper(cleanup):
    loop = asyncio.get_running_loop()
    lease = _ACTIVE.get()
    deadline = loop.time() + CLEANUP_TIMEOUT
    if lease is not None:
        deadline = min(deadline, lease.deadline)
        if asyncio.current_task().cancelling() and lease.cancel_deadline is None:
            lease.cancel_deadline = loop.time() + CLEANUP_TIMEOUT
        if lease.cancel_deadline is not None:
            deadline = min(deadline, lease.cancel_deadline)
    cancelled = False
    while not cleanup.done():
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            lease = _ACTIVE.get()
            if lease is not None:
                lease.cleanups.add(cleanup)
            else:
                # Private direct helper callers still retain resource ownership.
                loop = asyncio.get_running_loop()
                pending = getattr(loop, '_dream_oauth_unleased_cleanup', None)
                if pending is None:
                    pending = set()
                    setattr(loop, '_dream_oauth_unleased_cleanup', pending)
                pending.add(cleanup)
                def completed(task):
                    pending.discard(task)
                    if not task.cancelled():
                        task.exception()
                cleanup.add_done_callback(completed)
            raise TokenError('OAuth cleanup remains pending; credential capacity is retained.')
        try:
            await asyncio.wait({cleanup}, timeout=remaining)
        except asyncio.CancelledError:
            cancelled = True
            if lease is not None and lease.cancel_deadline is None:
                lease.cancel_deadline = loop.time() + CLEANUP_TIMEOUT
            if lease is not None:
                deadline = min(deadline, lease.cancel_deadline)
    cleanup.result()
    if cancelled:
        raise asyncio.CancelledError


async def _exchange(request):
    allowed = ('HOME', 'USER', 'LOGNAME', 'DBUS_SESSION_BUS_ADDRESS', 'XDG_RUNTIME_DIR', 'DISPLAY', 'WAYLAND_DISPLAY')
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    env['LANG'] = 'C.UTF-8'
    payload = json.dumps(request, ensure_ascii=True, allow_nan=False).encode()
    if len(payload) > MAX_ENVELOPE:
        raise TokenError('OAuth keyring request exceeds its limit.')
    protocol = _HelperProtocol()
    spawn = asyncio.create_task(asyncio.get_running_loop().subprocess_exec(
        lambda: protocol, sys.executable, '-I', str(Path(__file__).resolve()),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, env=env, start_new_session=True))
    try:
        transport, _ = await asyncio.shield(spawn)
        writer = transport.get_pipe_transport(0)
        writer.write(payload)
        writer.close()
        raw = await protocol.reply
        await asyncio.shield(protocol.exited)
        if transport.get_returncode() != 0:
            raise TokenError('OAuth keyring operation is unavailable or uncertain.')
        result = _decode(raw)
        if not isinstance(result, dict) or set(result) != {'ok', 'value'} or result.get('ok') is not True:
            raise TokenError('OAuth keyring operation is unavailable or uncertain.')
        return result.get('value')
    finally:
        await _finish_helper(asyncio.create_task(_reap(spawn, protocol)))


class KeyringTokens:
    async def _call(self, operation_name, binding, reference, value=None):
        key = 'v1:' + binding['namespace'] + ':' + binding['oauth_ref'] + ':' + reference
        try:
            async with operation():
                async with asyncio.timeout(KEYRING_TIMEOUT):
                    return await _exchange({'op': operation_name, 'key': key, 'value': value})
        except asyncio.CancelledError:
            raise
        except Exception:
            raise TokenError('OAuth keyring operation is unavailable or uncertain.') from None

    async def write(self, binding, reference, value):
        await self._call('write', binding, reference, value)

    async def read(self, binding, reference):
        return await self._call('read', binding, reference)

    async def delete(self, binding, reference):
        await self._call('delete', binding, reference)


def _main():
    try:
        raw = sys.stdin.buffer.read(MAX_ENVELOPE + 1)
        if len(raw) > MAX_ENVELOPE:
            raise ValueError
        request = _decode(raw)
        import keyring
        if not type(keyring.get_keyring()).__module__.startswith(_ALLOWED):
            raise ValueError
        key = request['key']
        if not re.fullmatch(r'v1:[a-f0-9]{64}:[a-f0-9]{32}:[a-f0-9]{32}', key):
            raise ValueError
        result = None
        if request['op'] == 'read':
            raw = keyring.get_password(SERVICE, key)
            if raw is not None:
                if len(raw.encode()) > MAX_ENVELOPE:
                    raise ValueError
                result = _decode(raw)
        elif request['op'] == 'write':
            if keyring.get_password(SERVICE, key) is not None:
                raise ValueError
            raw = json.dumps(request['value'], ensure_ascii=True, allow_nan=False)
            if len(raw.encode()) > MAX_ENVELOPE:
                raise ValueError
            keyring.set_password(SERVICE, key, raw)
        elif request['op'] == 'delete':
            try:
                keyring.delete_password(SERVICE, key)
            except keyring.errors.PasswordDeleteError:
                pass
        else:
            raise ValueError
        raw = json.dumps({'ok': True, 'value': result}, ensure_ascii=True, allow_nan=False)
        if len(raw.encode()) > MAX_ENVELOPE:
            raise ValueError
        sys.stdout.write(raw)
        return 0
    except BaseException:
        sys.stdout.write('{"ok":false}')
        return 1


if __name__ == '__main__':
    raise SystemExit(_main())
