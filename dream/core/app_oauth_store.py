"""Durable, exact-bound OAuth grant heads. No config writes or provider calls.

Lock order is refresh mutex -> short metadata lock. Fencing takes only the
short lock. Keyring IO and the host exchange callback never run under that lock.
Every token write has a durable cleanup record before it can reach the keyring.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import threading
import time

from .. import config, mcp_registry
from .._mcp_wire_json import decode_json
from ..projects.workspace import _directory
from .app_oauth_discovery import OAuthDescriptor
from .app_oauth_tokens import TokenData, TokenError, KeyringTokens, envelope, unpack, validate_tokens, scopes, operation, finish

MAX_RECORDS = 128
MAX_ACTIVE = 32
MAX_METADATA = 4 * 1024 * 1024
MAX_RECORD = 64 * 1024
LOCK_TIMEOUT = 2.0
KEYRING_TIMEOUT = 5.0
_SEAL = object()
_ID = re.compile(r'[a-f0-9]{32}\Z')
_STATES = {'preparing', 'staging', 'staged', 'active', 'refreshing', 'reauthorize', 'revoked'}


class StoreError(ValueError):
    pass


class StoreUncertain(StoreError):
    pass


def _copy(value):
    return json.loads(json.dumps(value, ensure_ascii=True, allow_nan=False))


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False).encode()).hexdigest()


@dataclass(frozen=True, repr=False)
class Preparation:
    oauth_ref: str
    attempt: str
    _entry: str
    _namespace: str
    _seal: object = field(compare=False)

    @property
    def proposed_entry(self):
        return json.loads(self._entry)


@dataclass(frozen=True, repr=False)
class PublicationReceipt:
    oauth_ref: str
    _binding: str
    _source: tuple
    _namespace: str
    _seal: object = field(compare=False)


@dataclass(frozen=True, repr=False)
class GrantBinding:
    issuer: str
    resource: str
    client_id: str
    authorization_endpoint: str
    token_endpoint: str
    supports_refresh: bool
    approved_scopes: tuple[str, ...]
    connection_id: str
    transport: str
    endpoint: str
    oauth_ref: str
    _seal: object = field(compare=False)


def _binding_view(grant):
    value = grant['binding']
    return GrantBinding(value['issuer'], value['resource'], value['client_id'],
        value['authorization_endpoint'], value['token_endpoint'], value['refresh_supported'],
        tuple(value['approved_scopes']), value['connection_id'], value['transport'],
        value['endpoint'], value['oauth_ref'], _SEAL)


@dataclass(frozen=True, repr=False)
class TokenLease:
    access_token: str
    refresh_token: str | None
    scopes: tuple[str, ...]
    expires_at: float | None
    oauth_ref: str
    token_ref: str
    head_version: int
    fence: int
    _binding: str
    _source: tuple
    _namespace: str
    binding: GrantBinding
    _attempt: str | None
    _seal: object = field(compare=False)

    @property
    def expiry_unknown(self):
        return self.expires_at is None


def _private(fd):
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_nlink != 1):
        raise StoreError('OAuth state must be an owner-private regular file.')


def _acquire(fd, cancelled, deadline):
    while True:
        if cancelled.is_set():
            raise asyncio.CancelledError
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise StoreError('OAuth state is busy. Retry shortly.') from None
            time.sleep(.01)


class GrantStore:
    def __init__(self, path, *, keyring=None):
        self.path = Path(os.path.abspath(path))
        self.root = str(Path(os.path.abspath(config.MCP_CONFIG_PATH)))
        self.canonical = str(Path(self.root).resolve())
        self.namespace = _digest({'owner': os.getuid(), 'source': self.canonical,
                                  'store': str(self.path.resolve())})
        self.keyring = keyring if keyring is not None else KeyringTokens()

    def _empty(self):
        return {'version': 1, 'namespace': self.namespace, 'records': {}}

    def _validate(self, data):
        if (not isinstance(data, dict) or set(data) != {'version', 'namespace', 'records'}
                or data['version'] != 1 or data['namespace'] != self.namespace
                or not isinstance(data['records'], dict) or len(data['records']) > MAX_RECORDS):
            raise StoreError('OAuth state is malformed or belongs to another source.')
        active = 0
        for reference, row in data['records'].items():
            if not isinstance(reference, str) or not _ID.fullmatch(reference) or not isinstance(row, dict):
                raise StoreError('OAuth state is malformed.')
            if len(json.dumps(row, ensure_ascii=True, allow_nan=False).encode()) > MAX_RECORD:
                raise StoreError('OAuth state record exceeds its limit.')
            if row.get('kind') == 'grant':
                if (set(row) != {'kind', 'binding', 'entry', 'original', 'intent', 'state', 'head', 'attempt', 'fence', 'generation'}
                        or row['state'] not in _STATES or not isinstance(row['binding'], dict)
                        or not isinstance(row['entry'], dict) or not isinstance(row['original'], dict) or not isinstance(row['intent'], list)
                        or not isinstance(row['attempt'], str) or not _ID.fullmatch(row['attempt'])
                        or type(row['fence']) is not int or not 0 <= row['fence'] < 2**63
                        or type(row['generation']) is not int or not 0 <= row['generation'] < 2**63
                        or row['head'] is not None and not _ID.fullmatch(row['head'])):
                    raise StoreError('OAuth grant state is malformed.')
                binding = row['binding']
                if (binding.get('namespace') != self.namespace or binding.get('owner') != os.getuid()
                        or binding.get('source') != self.canonical or binding.get('oauth_ref') != reference
                        or binding.get('proposed_digest') != _digest(row['entry'])
                        or row['entry'].get('oauth_ref') != reference):
                    raise StoreError('OAuth grant binding is invalid.')
                expected_keys = {'namespace', 'owner', 'source', 'connection_id', 'transport', 'endpoint',
                    'issuer', 'resource', 'client_id', 'authorization_endpoint', 'token_endpoint',
                    'refresh_supported', 'approved_scopes', 'oauth_ref', 'proposed_digest'}
                original, entry = row['original'], row['entry']
                if (set(binding) != expected_keys or type(binding['owner']) is not int
                        or binding['transport'] not in ('http', 'sse')
                        or type(binding['refresh_supported']) is not bool
                        or any(not isinstance(binding[key], str) or not 1 <= len(binding[key]) <= 4096
                               for key in ('issuer', 'resource', 'client_id', 'authorization_endpoint', 'token_endpoint', 'endpoint'))
                        or not isinstance(binding['connection_id'], str) or not _ID.fullmatch(binding['connection_id'])
                        or entry.get('connection_id') != binding['connection_id']
                        or entry.get('transport', 'http') != binding['transport'] or entry.get('url') != binding['endpoint']
                        or not isinstance(entry.get('revision'), str) or not _ID.fullmatch(entry['revision'])
                        or not isinstance(original.get('revision'), str) or not _ID.fullmatch(original['revision'])
                        or entry['revision'] == original['revision']
                        or 'oauth_ref' in original or original.get('headers') or original.get('credential_ref')
                        or dict(original, oauth_ref=reference, revision=entry['revision']) != entry
                        or len(row['intent']) != 3 or row['intent'][0] != self.canonical
                        or not isinstance(row['intent'][1], list) or len(row['intent'][1]) != 5
                        or any(type(part) is not int for part in row['intent'][1])
                        or not isinstance(row['intent'][2], str) or not re.fullmatch(r'[a-f0-9]{64}', row['intent'][2])
                        or (row['state'] in ('staged', 'active', 'refreshing')) != (row['head'] is not None)):
                    raise StoreError('OAuth grant binding is malformed.')
                scopes(binding.get('approved_scopes'))
                active += row['state'] in ('active', 'refreshing')
            elif row.get('kind') == 'token':
                if (set(row) != {'kind', 'oauth_ref', 'attempt', 'state', 'retired', 'scopes', 'expires_at'}
                        or not isinstance(row['oauth_ref'], str) or not _ID.fullmatch(row['oauth_ref'])
                        or not isinstance(row['attempt'], str) or not _ID.fullmatch(row['attempt'])
                        or row['state'] not in ('writing', 'known', 'unknown', 'absent')
                        or type(row['retired']) is not bool):
                    raise StoreError('OAuth cleanup state is malformed.')
                scopes(row['scopes'])
                expiry = row['expires_at']
                if expiry is not None and (type(expiry) not in (int, float) or not math.isfinite(expiry) or expiry <= 0):
                    raise StoreError('OAuth cleanup state is malformed.')
            else:
                raise StoreError('OAuth record type is unsupported.')
        if active > MAX_ACTIVE:
            raise StoreError('OAuth active grant limit is exceeded.')
        for ref, row in data['records'].items():
            if row['kind'] == 'token':
                grant = data['records'].get(row['oauth_ref'])
                if not grant or grant['kind'] != 'grant':
                    raise StoreError('OAuth cleanup ownership is missing.')
            elif row['head'] is not None:
                token = data['records'].get(row['head'])
                if (not token or token['kind'] != 'token' or token['oauth_ref'] != ref
                        or token['state'] != 'known' or token['retired']
                        or not set(token['scopes']) <= set(row['binding']['approved_scopes'])):
                    raise StoreError('OAuth token head is missing or invalid.')

    def _load(self, directory):
        try:
            pending = os.open(self.path.name + '.pending', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            pass
        else:
            os.close(pending)
            raise StoreUncertain('OAuth state publication is uncertain; preserve it for recovery.')
        try:
            fd = os.open(self.path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            return self._empty()
        with os.fdopen(fd, 'rb') as source:
            _private(source.fileno())
            if os.fstat(source.fileno()).st_size > MAX_METADATA:
                raise StoreError('OAuth state exceeds its byte limit.')
            raw = source.read(MAX_METADATA + 1)
        try:
            data = decode_json(raw, MAX_METADATA)
            self._validate(data)
            return data
        except (ValueError, TypeError, KeyError, OverflowError):
            raise StoreError('OAuth state is malformed; preserve it for recovery.') from None

    def _save(self, directory, data, cancelled):
        self._validate(data)
        payload = json.dumps(data, ensure_ascii=True, allow_nan=False, separators=(',', ':')).encode()
        if len(payload) > MAX_METADATA:
            raise StoreError('OAuth state exceeds its byte limit.')
        if cancelled.is_set():
            raise asyncio.CancelledError
        marker = self.path.name + '.pending'
        temporary = '.oauth-' + secrets.token_hex(16)
        # A durable dirty marker makes uncertain publication fail closed on
        # restart rather than silently reconstructing an earlier grant head.
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            try:
                os.write(fd, b'pending\n')
                os.fsync(fd)
            finally:
                os.close(fd)
            os.fsync(directory)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            with os.fdopen(fd, 'wb') as target:
                target.write(payload)
                target.flush()
                os.fsync(target.fileno())
            if cancelled.is_set():
                os.unlink(marker, dir_fd=directory)
                os.fsync(directory)
                raise asyncio.CancelledError
            os.replace(temporary, self.path.name, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
            os.unlink(marker, dir_fd=directory)
            # Metadata itself is already durable. A failed marker-removal fsync
            # can only leave a conservative recovery marker after restart.
            try:
                os.fsync(directory)
            except OSError:
                pass
        except OSError:
            raise StoreUncertain('OAuth state publication is uncertain; preserve it for recovery.') from None
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass

    def _transaction(self, mutate, cancelled, write):
        try:
            with _directory(self.path.parent, create=True) as directory:
                info = os.fstat(directory)
                if info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise StoreError('OAuth state directory must be owner-private.')
                lock = os.open(self.path.name + '.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
                try:
                    _private(lock)
                    _acquire(lock, cancelled, time.monotonic() + LOCK_TIMEOUT)
                    data = self._load(directory)
                    result = mutate(data)
                    if write:
                        self._save(directory, data, cancelled)
                    return result
                finally:
                    os.close(lock)
        except OSError:
            raise StoreError('OAuth state could not be accessed safely.') from None

    async def _tx(self, mutate, *, write=True):
        event = threading.Event()
        task = asyncio.create_task(asyncio.to_thread(self._transaction, mutate, event, write))
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
                event.set()
        result = task.result()
        if cancelled:
            raise asyncio.CancelledError
        return result

    def _grant(self, data, reference):
        if not isinstance(reference, str) or not _ID.fullmatch(reference):
            raise StoreError('OAuth grant is unavailable.')
        grant = data['records'].get(reference)
        if not grant or grant['kind'] != 'grant':
            raise StoreError('OAuth grant is unavailable.')
        return grant

    def _original(self, bound):
        data, origin = mcp_registry.read_document(self.root)
        if (origin.canonical, origin.generation, origin.content) != (bound._origin.canonical, bound._origin.generation, bound._origin.content):
            raise StoreError('OAuth connection source changed.')
        rows = [row for row in data.get('servers', []) if isinstance(row, dict)
                and row.get('connection_id') == dict.get(bound, 'connection_id')]
        if len(rows) != 1 or dict(mcp_registry.effective(rows[0])) != dict(bound):
            raise StoreError('OAuth connection entry changed.')
        return _copy(rows[0])

    def _source(self, entry):
        if str(Path(os.path.abspath(config.MCP_CONFIG_PATH))) != self.root or str(Path(self.root).resolve()) != self.canonical:
            raise StoreError('OAuth connection source changed.')
        data, origin = mcp_registry.read_document(self.root)
        rows = data.get('servers') if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise StoreError('OAuth connection source is invalid.')
        matches = [r for r in rows if isinstance(r, dict) and r.get('connection_id') == entry['connection_id']]
        if len(matches) != 1 or matches[0] != entry:
            raise StoreError('OAuth connection entry changed.')
        return origin.canonical, tuple(origin.generation), origin.content

    def _proof(self, preparation):
        if (not isinstance(preparation, Preparation) or preparation._seal is not _SEAL
                or preparation._namespace != self.namespace):
            raise StoreError('OAuth preparation proof is invalid.')

    def _prepared(self, data, preparation):
        self._proof(preparation)
        grant = self._grant(data, preparation.oauth_ref)
        if grant['attempt'] != preparation.attempt or grant['entry'] != preparation.proposed_entry:
            raise StoreError('OAuth preparation changed.')
        return grant

    def _reserve(self, data, grant_ref, attempt):
        if len(data['records']) >= MAX_RECORDS or len(json.dumps(data).encode()) > MAX_METADATA - 16384:
            raise StoreError('OAuth cleanup capacity is full; finish cleanup before authorizing.')
        reference = secrets.token_hex(16)
        while reference in data['records']:
            reference = secrets.token_hex(16)
        data['records'][reference] = {'kind': 'token', 'oauth_ref': grant_ref, 'attempt': attempt,
                                     'state': 'writing', 'retired': True, 'scopes': [], 'expires_at': None}
        return reference

    async def prepare(self, bound, descriptor, client_id, approved_scopes=None):
        from .app_oauth_discovery import _root_origin
        if (not isinstance(descriptor, OAuthDescriptor) or not isinstance(bound, mcp_registry.BoundConfig)
                or not await asyncio.to_thread(_root_origin, bound) or not await mcp_registry.check_current(bound)
                or descriptor._bound._origin != bound._origin or dict(descriptor._bound) != dict(bound)):
            raise StoreError('OAuth preparation requires current verified discovery.')
        if not isinstance(client_id, str) or not 1 <= len(client_id) <= 4096 or any(ord(c) < 32 or ord(c) >= 127 for c in client_id):
            raise StoreError('OAuth client identity is invalid.')
        approved = scopes(descriptor.scopes if approved_scopes is None else approved_scopes)
        if not set(approved) <= set(descriptor.scopes):
            raise StoreError('OAuth scopes exceed discovered approval.')
        before = await asyncio.to_thread(self._original, bound)
        source = await asyncio.to_thread(self._source, before)
        if before.get('headers') or before.get('credential_ref') or 'oauth_ref' in before:
            raise StoreError('Existing connection authentication must be explicitly replaced first.')
        reference, attempt = secrets.token_hex(16), secrets.token_hex(16)
        proposed = dict(before, oauth_ref=reference, revision=secrets.token_hex(16))
        binding = {'namespace': self.namespace, 'owner': os.getuid(), 'source': self.canonical,
                   'connection_id': before['connection_id'], 'transport': before.get('transport', 'http'), 'endpoint': before['url'],
                   'issuer': descriptor.issuer, 'resource': descriptor.resource, 'client_id': client_id,
                   'authorization_endpoint': descriptor.authorization_endpoint, 'token_endpoint': descriptor.token_endpoint,
                   'refresh_supported': descriptor.supports_refresh, 'approved_scopes': list(approved),
                   'oauth_ref': reference, 'proposed_digest': _digest(proposed)}
        def save(data):
            if len(data['records']) >= MAX_RECORDS or reference in data['records']:
                raise StoreError('OAuth state capacity is full.')
            if self._source(before) != source:
                raise StoreError('OAuth connection source changed.')
            row = {'kind': 'grant', 'binding': binding, 'entry': proposed, 'original': before, 'intent': _copy(source),
                   'state': 'preparing', 'head': None, 'attempt': attempt, 'fence': 0, 'generation': 0}
            if len(json.dumps(row).encode()) > MAX_RECORD - 1024 or len(json.dumps(data).encode()) + len(json.dumps(row).encode()) > MAX_METADATA - 16384:
                raise StoreError('OAuth state capacity is full.')
            data['records'][reference] = row
        await self._tx(save)
        return Preparation(reference, attempt, json.dumps(proposed), self.namespace, _SEAL)

    async def _keyring(self, name, *args):
        try:
            async with asyncio.timeout(KEYRING_TIMEOUT):
                return await getattr(self.keyring, name)(*args)
        except asyncio.CancelledError:
            raise
        except Exception:
            raise StoreError('OAuth keyring operation is unavailable or uncertain.') from None

    def _check_tokens(self, data, reference, tokens):
        grant = self._grant(data, reference)
        token = data['records'].get(grant['head'])
        if (not token or tuple(token['scopes']) != tokens.scopes
                or token['expires_at'] != tokens.expires_at):
            raise StoreError('Stored OAuth token disagrees with its durable head.')

    async def _failed(self, grant_ref, attempt, token_ref, *, outcome):
        def fail(data):
            grant = self._grant(data, grant_ref)
            token = data['records'].get(token_ref)
            if token and token['kind'] == 'token':
                token['state'] = outcome
                token['retired'] = True
            if grant['attempt'] == attempt and grant['state'] not in ('revoked', 'reauthorize'):
                grant['state'] = 'reauthorize'
                grant['fence'] += 1
                if grant['head']:
                    data['records'][grant['head']]['retired'] = True
                grant['head'] = None
        await finish(asyncio.create_task(self._tx(fail)))

    async def stage(self, preparation, response):
        async with operation():
            def reserve(data):
                grant = self._prepared(data, preparation)
                if grant['state'] != 'preparing':
                    raise StoreError('OAuth preparation cannot be staged again.')
                if _copy(self._source(grant['original'])) != grant['intent']:
                    raise StoreError('OAuth connection changed before staging.')
                token = validate_tokens(response, grant['binding']['approved_scopes'])
                reference = self._reserve(data, preparation.oauth_ref, preparation.attempt)
                grant['state'] = 'staging'
                return _copy(grant['binding']), reference, token
            binding, reference, tokens = await self._tx(reserve)
            outcome = 'unknown'
            try:
                await self._keyring('write', binding, reference, envelope(binding, reference, tokens))
                outcome = 'known'
                def staged(data):
                    grant = self._prepared(data, preparation)
                    row = data['records'][reference]
                    row.update(state='known', scopes=list(tokens.scopes), expires_at=tokens.expires_at)
                    if grant['state'] != 'staging' or _copy(self._source(grant['original'])) != grant['intent']:
                        return False
                    row['retired'] = False
                    grant.update(state='staged', head=reference)
                    return True
                if not await self._tx(staged):
                    raise StoreError('OAuth preparation was fenced before activation.')
            except BaseException as error:
                await self._failed(preparation.oauth_ref, preparation.attempt, reference, outcome=outcome)
                if isinstance(error, (asyncio.CancelledError, StoreError, TokenError)):
                    raise
                raise StoreError('OAuth token staging failed; authorization may be required.') from None

    async def publication_candidate(self, preparation):
        """Host-only prepublication proof; never writes configuration or reads secrets."""
        def candidate(data):
            grant = self._prepared(data, preparation)
            token = data['records'].get(grant['head'])
            if (grant['state'] != 'staged' or not token or token['state'] != 'known'
                    or token['retired'] or token['expires_at'] is not None and token['expires_at'] <= time.time()
                    or _copy(self._source(grant['original'])) != grant['intent']):
                raise StoreError('OAuth publication candidate is stale or unavailable.')
            return _copy(grant['entry'])
        return await self._tx(candidate, write=False)

    async def publication_receipt(self, preparation):
        def receipt(data):
            grant = self._prepared(data, preparation)
            if grant['state'] != 'staged':
                raise StoreError('OAuth preparation has no staged token.')
            source = self._source(grant['entry'])
            return PublicationReceipt(preparation.oauth_ref, _digest(grant['binding']), source, self.namespace, _SEAL)
        return await self._tx(receipt, write=False)

    async def activate(self, preparation, receipt):
        if (not isinstance(receipt, PublicationReceipt) or receipt._seal is not _SEAL
                or receipt._namespace != self.namespace or receipt.oauth_ref != preparation.oauth_ref):
            raise StoreError('OAuth publication proof is invalid.')
        def activate(data):
            grant = self._prepared(data, preparation)
            token = data['records'].get(grant['head'])
            if (grant['state'] != 'staged' or receipt._binding != _digest(grant['binding'])
                    or self._source(grant['entry']) != receipt._source or not token
                    or token['state'] != 'known' or token['retired']
                    or token['expires_at'] is not None and token['expires_at'] <= time.time()):
                raise StoreError('OAuth activation proof is stale or unavailable.')
            if sum(r['kind'] == 'grant' and r['state'] in ('active', 'refreshing') for r in data['records'].values()) >= MAX_ACTIVE:
                raise StoreError('OAuth active grant capacity is full.')
            grant.update(state='active', generation=grant['generation'] + 1)
        await self._tx(activate)
        return await self.read_tokens(preparation.oauth_ref)

    def _head(self, data, reference, *, allow_refreshing=False):
        grant = self._grant(data, reference)
        if grant['state'] not in (('active', 'refreshing') if allow_refreshing else ('active',)):
            raise StoreError('OAuth grant requires fresh authorization.')
        token = data['records'].get(grant['head'])
        if not token or token['kind'] != 'token' or token['state'] != 'known' or token['retired']:
            raise StoreError('OAuth token head is unavailable.')
        source = self._source(grant['entry'])
        return _copy(grant), source

    def _lease(self, grant, source, tokens):
        return TokenLease(tokens.access_token, tokens.refresh_token, tokens.scopes, tokens.expires_at,
            grant['binding']['oauth_ref'], grant['head'], grant['generation'], grant['fence'],
            _digest(grant['binding']), source, self.namespace, _binding_view(grant),
            grant['attempt'] if grant['state'] == 'refreshing' else None, _SEAL)

    async def read_tokens(self, reference, *, for_renewal=False):
        if type(for_renewal) is not bool:
            raise StoreError('OAuth renewal mode is invalid.')
        async with operation():
            grant, source = await self._tx(lambda data: self._head(data, reference), write=False)
            raw = await self._keyring('read', grant['binding'], grant['head'])
            tokens = unpack(raw, grant['binding'], grant['head'])
            await self._tx(lambda data: self._check_tokens(data, reference, tokens), write=False)
            lease = self._lease(grant, source, tokens)
            if not await self._lease_current(lease, allow_expired=for_renewal):
                raise StoreError('OAuth token lease changed or expired.')
            return lease

    def _valid_lease(self, lease):
        return (isinstance(lease, TokenLease) and lease._seal is _SEAL
                and lease._namespace == self.namespace and isinstance(lease.binding, GrantBinding)
                and lease.binding._seal is _SEAL)

    def _matches(self, grant, lease):
        return (grant['head'] == lease.token_ref and grant['generation'] == lease.head_version
                and grant['fence'] == lease.fence and _digest(grant['binding']) == lease._binding
                and _binding_view(grant) == lease.binding)

    async def lease_current(self, lease):
        return await self._lease_current(lease)

    async def _lease_current(self, lease, *, allow_expired=False):
        if not self._valid_lease(lease):
            return False
        try:
            def current(data):
                grant, source = self._head(data, lease.oauth_ref)
                token = data['records'][grant['head']]
                return (self._matches(grant, lease) and lease._attempt is None
                        and tuple(token['scopes']) == lease.scopes and token['expires_at'] == lease.expires_at
                        and source == lease._source and (allow_expired or lease.expires_at is None or lease.expires_at > time.time()))
            return await self._tx(current, write=False)
        except (ValueError, OSError):
            return False

    async def exchange_current(self, lease):
        """Authorize only the owned refreshing attempt, never resource dispatch."""
        if not self._valid_lease(lease) or lease._attempt is None:
            return False
        try:
            def current(data):
                grant, source = self._head(data, lease.oauth_ref, allow_refreshing=True)
                return (grant['state'] == 'refreshing' and grant['attempt'] == lease._attempt
                        and self._matches(grant, lease) and source == lease._source)
            return await self._tx(current, write=False)
        except (ValueError, OSError):
            return False

    async def reject_lease(self, lease):
        """Retire the rejected response head without fencing a newer token."""
        if not self._valid_lease(lease):
            return False
        def reject(data):
            grant = self._grant(data, lease.oauth_ref)
            if grant['state'] not in ('active', 'refreshing') or not self._matches(grant, lease):
                return False
            grant.update(state='reauthorize', head=None, fence=grant['fence'] + 1)
            for token in data['records'].values():
                if token['kind'] == 'token' and token['oauth_ref'] == lease.oauth_ref:
                    token['retired'] = True
                    if token['state'] == 'writing':
                        token['state'] = 'unknown'
            return True
        return await self._tx(reject)

    @asynccontextmanager
    async def _refresh_lock(self, reference):
        if not isinstance(reference, str) or not _ID.fullmatch(reference):
            raise StoreError('OAuth grant is unavailable.')
        event = threading.Event()
        def acquire():
            with _directory(self.path.parent, create=True) as directory:
                # Fixed shards bound lock-file growth while still serializing every grant.
                # Collisions only delay another refresh; fences never take these locks.
                shard = str(int(reference[:8], 16) % 32)
                fd = os.open(self.path.name + '.refresh-' + shard + '.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
                try:
                    _private(fd)
                    _acquire(fd, event, time.monotonic() + 30.0)
                    return fd
                except BaseException:
                    os.close(fd)
                    raise
        task = asyncio.create_task(asyncio.to_thread(acquire))
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
                event.set()
        fd = task.result()
        try:
            if cancelled:
                raise asyncio.CancelledError
            yield
        finally:
            os.close(fd)

    async def refresh(self, reference, exchange_callback):
        async with operation():
            initial, initial_source = await self._tx(lambda data: self._head(data, reference, allow_refreshing=True), write=False)
            async with self._refresh_lock(reference):
                def begin(data):
                    grant = self._grant(data, reference)
                    source = self._source(grant['entry'])
                    if source != initial_source:
                        raise StoreError('OAuth connection changed during refresh admission.')
                    if grant['state'] == 'active' and grant['generation'] != initial['generation']:
                        return None
                    if grant['state'] == 'refreshing':
                        grant.update(state='reauthorize', fence=grant['fence'] + 1)
                        for token in data['records'].values():
                            if token['kind'] == 'token' and token['oauth_ref'] == reference:
                                token['retired'] = True
                                if token['state'] == 'writing':
                                    token['state'] = 'unknown'
                        grant['head'] = None
                        return 'abandoned'
                    if grant['state'] != 'active' or not grant['binding']['refresh_supported']:
                        raise StoreError('OAuth grant cannot refresh; authorize again.')
                    attempt = secrets.token_hex(16)
                    candidate = self._reserve(data, reference, attempt)
                    grant.update(state='refreshing', attempt=attempt)
                    return _copy(grant), source, candidate
                started = await self._tx(begin)
                if started is None:
                    return await self.read_tokens(reference)
                if started == 'abandoned':
                    raise StoreError('Interrupted OAuth refresh requires fresh authorization.')
                grant, source, candidate = started
                outcome = 'absent'
                try:
                    raw = await self._keyring('read', grant['binding'], grant['head'])
                    old = unpack(raw, grant['binding'], grant['head'])
                    await self._tx(lambda data: self._check_tokens(data, reference, old), write=False)
                    if not old.refresh_token:
                        raise StoreError('OAuth refresh token is unavailable; authorize again.')
                    def still_current(data):
                        latest = self._grant(data, reference)
                        if (latest['state'] != 'refreshing' or latest['head'] != grant['head']
                                or latest['attempt'] != grant['attempt'] or latest['fence'] != grant['fence']
                                or latest['generation'] != grant['generation'] or self._source(latest['entry']) != source):
                            raise StoreError('OAuth grant changed during refresh.')
                    await self._tx(still_current, write=False)
                    response = await exchange_callback(self._lease(grant, source, old))
                    tokens = validate_tokens(response, old.scopes, previous=old)
                    if await asyncio.to_thread(self._source, grant['entry']) != source:
                        raise StoreError('OAuth connection changed during refresh.')
                    outcome = 'unknown'
                    await self._keyring('write', grant['binding'], candidate, envelope(grant['binding'], candidate, tokens))
                    outcome = 'known'
                    def commit(data):
                        latest = self._grant(data, reference)
                        token = data['records'][candidate]
                        token.update(state='known', scopes=list(tokens.scopes), expires_at=tokens.expires_at)
                        if (latest['state'] != 'refreshing' or latest['head'] != grant['head']
                                or latest['attempt'] != grant['attempt'] or latest['fence'] != grant['fence']
                                or latest['generation'] != grant['generation'] or self._source(latest['entry']) != source):
                            return False
                        data['records'][latest['head']]['retired'] = True
                        token['retired'] = False
                        latest.update(state='active', head=candidate, generation=latest['generation'] + 1)
                        return True
                    if not await self._tx(commit):
                        raise StoreError('OAuth refresh was fenced; the new token was not activated.')
                except BaseException as error:
                    await self._failed(reference, grant['attempt'], candidate, outcome=outcome)
                    if isinstance(error, (asyncio.CancelledError, StoreError, TokenError)):
                        raise
                    raise StoreError('OAuth refresh failed; fresh authorization is required.') from None
                return await self.read_tokens(reference)

    async def fence(self, reference, *, missing_ok=False):
        if (type(missing_ok) is not bool or not isinstance(reference, str)
                or not _ID.fullmatch(reference)):
            raise StoreError('OAuth grant is unavailable.')
        def fence(data):
            # Owner cleanup may already have retired an earlier successful
            # fence while a failed settings write retained its old reference.
            # _tx validates the entire durable document before this lookup.
            if missing_ok and reference not in data['records']:
                return {'state': 'revoked'}
            grant = self._grant(data, reference)
            grant.update(state='revoked', head=None, fence=grant['fence'] + 1, generation=grant['generation'] + 1)
            for token in data['records'].values():
                if token['kind'] == 'token' and token['oauth_ref'] == reference:
                    token['retired'] = True
                    if token['state'] == 'writing':
                        token['state'] = 'unknown'
            return {'state': 'revoked'}
        return await self._tx(fence)

    async def status(self, reference):
        def status(data):
            grant = self._grant(data, reference)
            related = [r for r in data['records'].values() if r['kind'] == 'token' and r['oauth_ref'] == reference]
            return {'state': grant['state'], 'head_version': grant['generation'], 'fence': grant['fence'],
                    'cleanup_pending': sum(t['retired'] for t in related),
                    'cleanup_unknown': sum(t['retired'] and t['state'] in ('unknown', 'writing') for t in related)}
        return await self._tx(status, write=False)

    async def cleanup(self):
        async with operation():
            return await self._cleanup()

    async def _cleanup(self):
        def candidates(data):
            return [(ref, _copy(row), _copy(data['records'][row['oauth_ref']]['binding']))
                    for ref, row in data['records'].items()
                    if row['kind'] == 'token' and row['retired'] and row['state'] in ('known', 'absent')]
        retired = 0
        for reference, row, binding in await self._tx(candidates, write=False):
            if row['state'] == 'known':
                async with operation():
                    await self._keyring('delete', binding, reference)
            def remove(data):
                current = data['records'].get(reference)
                if current != row:
                    return False
                grant = data['records'][row['oauth_ref']]
                if grant['head'] == reference:
                    return False
                del data['records'][reference]
                return True
            retired += bool(await self._tx(remove))
        def completed(data):
            referenced = {row['oauth_ref'] for row in data['records'].values() if row['kind'] == 'token'}
            for ref, row in list(data['records'].items()):
                if row['kind'] == 'grant' and row['state'] in ('revoked', 'reauthorize') and row['head'] is None and ref not in referenced:
                    del data['records'][ref]
        await self._tx(completed)
        return {'retired': retired}
