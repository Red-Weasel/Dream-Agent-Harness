"""Immutable, source-bound Apps secrets in a separate system-keyring namespace."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import sys

SERVICE = 'dream-apps'
TIMEOUT = 5.0
MAX_BYTES = 32768
_ALLOWED = ('keyring.backends.SecretService', 'keyring.backends.kwallet', 'keyring.backends.macOS', 'keyring.backends.Windows')


class CredentialError(ValueError):
    pass


def binding(source, spec):
    namespace = hashlib.sha256((str(os.getuid()) + '\0' + str(Path(source).resolve())).encode()).hexdigest()
    return {'namespace': namespace, 'connection_id': spec['connection_id'],
            'transport': spec['transport'], 'url': spec['url']}


def envelope(bound, reference, credential):
    if not isinstance(credential, dict):
        raise CredentialError('Enter a supported credential.')
    kind, value = credential.get('kind'), credential.get('value')
    if not isinstance(value, str) or not value or len(value) > 8192 or any(ord(c) < 32 or ord(c) >= 127 for c in value):
        raise CredentialError('Credential values must be bounded ASCII without control characters.')
    if kind == 'bearer' and set(credential) == {'kind', 'value'}:
        header, value = 'Authorization', 'Bearer ' + value
        if len(value) > 8192:
            raise CredentialError('Bearer credential exceeds the header limit.')
    elif kind == 'header' and set(credential) == {'kind', 'name', 'value'}:
        header = credential['name']
        if (not isinstance(header, str) or len(header) > 128 or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", header)
                or header.lower() in {'host', 'content-length', 'transfer-encoding', 'connection', 'accept',
                                     'accept-encoding', 'content-type', 'mcp-session-id', 'mcp-protocol-version'}):
            raise CredentialError('Choose an authentication header, not a transport header.')
    else:
        raise CredentialError('Choose bearer or a named authentication header.')
    return {'version': 1, 'binding': dict(bound), 'reference': reference, 'headers': {header: value}}


def headers(value, bound, reference):
    if (not isinstance(value, dict) or value.get('version') != 1 or value.get('binding') != bound
            or value.get('reference') != reference or not isinstance(value.get('headers'), dict)
            or len(value['headers']) != 1):
        raise CredentialError('Stored credential does not match this connection. Replace it explicitly.')
    name, secret = next(iter(value['headers'].items()))
    # Revalidate stored data without silently changing its contents.
    envelope(bound, reference, {'kind': 'header', 'name': name, 'value': secret})
    return dict(value['headers'])


def _key(bound, reference):
    return 'v1:' + bound['namespace'] + ':' + bound['connection_id'] + ':' + reference


async def _reap(spawn):
    try:
        proc = await spawn
    except (Exception, asyncio.CancelledError):
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    if proc.stdout:
        while await proc.stdout.read(65536):
            pass
    await proc.wait()


async def _exchange(request):
    # The OS keyring needs its user/session bus; no caller-selected module, path,
    # backend configuration, secret, or Python environment is forwarded.
    allowed = ('HOME', 'USER', 'LOGNAME', 'DBUS_SESSION_BUS_ADDRESS', 'XDG_RUNTIME_DIR', 'DISPLAY', 'WAYLAND_DISPLAY')
    env = {k: os.environ[k] for k in allowed if k in os.environ}
    env['LANG'] = 'C.UTF-8'
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        sys.executable, '-I', str(Path(__file__).resolve()), stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=env, start_new_session=True,
        limit=MAX_BYTES + 1))
    try:
        proc = await asyncio.shield(spawn)
        payload = json.dumps(request, ensure_ascii=True, allow_nan=False).encode()
        if len(payload) > MAX_BYTES:
            raise CredentialError('Credential request exceeds its limit.')
        proc.stdin.write(payload)
        await proc.stdin.drain()
        proc.stdin.close()
        try:
            await proc.stdout.readexactly(MAX_BYTES + 1)
            raise CredentialError('System keyring returned an invalid response.')
        except asyncio.IncompleteReadError as exc:
            raw = exc.partial
        if await proc.wait() != 0:
            raise CredentialError('System keyring is unavailable or locked. Unlock it and retry.')
        reply = json.loads(raw)
        if not isinstance(reply, dict) or reply.get('ok') is not True:
            raise CredentialError('System keyring is unavailable or locked. Unlock it and retry.')
        return reply.get('value')
    finally:
        cleanup = asyncio.create_task(_reap(spawn))
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                continue
        cleanup.result()


class _Gate:
    def __init__(self):
        self.slots = asyncio.Semaphore(4)
        self.pending = 0


class KeyringStore:
    async def _call(self, op, bound, reference, value=None):
        loop = asyncio.get_running_loop()
        gate = getattr(loop, '_dream_app_credentials_gate', None)
        if gate is None:
            gate = _Gate()
            setattr(loop, '_dream_app_credentials_gate', gate)
        if gate.pending >= 20:
            raise CredentialError('System keyring operation capacity reached. Retry shortly.')
        gate.pending += 1
        async def execute():
            async with gate.slots:
                return await _exchange({'op': op, 'key': _key(bound, reference), 'value': value})
        try:
            return await asyncio.wait_for(execute(), TIMEOUT)
        except asyncio.CancelledError:
            raise
        except Exception:
            raise CredentialError('System keyring is unavailable, locked, or timed out. No new connection was authorized.') from None
        finally:
            gate.pending -= 1

    async def read(self, bound, reference):
        value = await self._call('read', bound, reference)
        if value is None:
            raise CredentialError('Stored credential is unavailable. Replace it explicitly.')
        return headers(value, bound, reference)

    async def write(self, bound, reference, value):
        await self._call('write', bound, reference, value)

    async def delete(self, bound, reference):
        await self._call('delete', bound, reference)


def default_store():
    return KeyringStore()


def _main():
    try:
        raw = sys.stdin.buffer.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError
        request = json.loads(raw)
        import keyring
        if not type(keyring.get_keyring()).__module__.startswith(_ALLOWED):
            raise ValueError
        op, key = request['op'], request['key']
        if not re.fullmatch(r'v1:[a-f0-9]{64}:[a-f0-9]{32}:[a-f0-9]{32}', key):
            raise ValueError
        result = None
        if op == 'read':
            value = keyring.get_password(SERVICE, key)
            if value is not None:
                if len(value) > MAX_BYTES:
                    raise ValueError
                result = json.loads(value)
        elif op == 'write':
            if keyring.get_password(SERVICE, key) is not None:
                raise ValueError  # immutable reference, never overwrite
            keyring.set_password(SERVICE, key, json.dumps(request['value'], ensure_ascii=True, allow_nan=False))
        elif op == 'delete':
            try:
                keyring.delete_password(SERVICE, key)
            except keyring.errors.PasswordDeleteError:
                pass
        else:
            raise ValueError
        response = json.dumps({'ok': True, 'value': result}, ensure_ascii=True, allow_nan=False)
        if len(response.encode()) > MAX_BYTES:
            raise ValueError
        sys.stdout.write(response)
    except BaseException:
        sys.stdout.write('{"ok":false}')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(_main())
