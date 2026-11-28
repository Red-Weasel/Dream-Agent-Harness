"""Private prepared-operation HTTP boundary; no configuration or credentials store.

Only the caller can authorize an operation and provide its approved destination.
Each request owns one numeric connection, with no retry or redirect machinery.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import ipaddress
import re
from urllib.parse import unquote_to_bytes, urlsplit

import h11

from dream.core.app_oauth_http import _resolve, _connect_numeric, _close, _finish

MAX_ACTIVE = 4
MAX_TOTAL = 20
IMPORT_TIMEOUT = 15.0
OPERATION_TIMEOUT = 30.0
MAX_URL = 8192
MAX_HEADERS = 16384
MAX_FIELDS = 64
MAX_REQUEST = 1024 * 1024
MAX_OPERATION_RESPONSE = 1024 * 1024
MAX_IMPORT_RESPONSE = 2 * 1024 * 1024
# Aggregate encoded overhead (headers, status lines, chunk delimiters/extensions).
MAX_OVERHEAD = 65536
MAX_INFORMATIONAL = 8
_METHODS = frozenset(('GET', 'POST', 'PUT', 'PATCH', 'DELETE'))
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
_CHUNK_TOKEN = rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+"
_CHUNK_QUOTED = rb'"(?:[\x09\x20-\x21\x23-\x5b\x5d-\x7e\x80-\xff]|\\[\x09\x20-\x7e\x80-\xff])*"'
_CHUNK_LINE = re.compile(
    rb'[0-9A-Fa-f]+(?:[ \t]*;[ \t]*' + _CHUNK_TOKEN +
    rb'(?:[ \t]*=[ \t]*(?:' + _CHUNK_TOKEN + rb'|' + _CHUNK_QUOTED + rb'))?)*[ \t]*\Z')
_FORBIDDEN_HEADERS = frozenset((
    'host', 'content-length', 'transfer-encoding', 'connection', 'keep-alive',
    'proxy-authorization', 'proxy-connection', 'proxy-authenticate', 'te',
    'trailer', 'upgrade', 'expect', 'accept-encoding', 'content-encoding',
    'cookie', 'cookie2', 'set-cookie', 'forwarded', 'via',
    'x-http-method-override', 'x-http-method', 'x-method-override',
))
_PRIVATE = tuple(ipaddress.ip_network(n) for n in (
    '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', 'fc00::/7',
))
_FORBIDDEN_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    '192.0.0.0/24', '192.88.99.0/24', 'fec0::/10', '64:ff9b::/96', '64:ff9b:1::/48',
    '2001::/23', '2002::/16', '::/96', '::ffff:0:0/96',
    '168.63.129.16/32',  # Azure host virtual address, although global.
    'fd00:ec2::254/128', 'fd00:ec2::23/128',  # AWS metadata/credentials over IPv6.
))
_MESSAGES = {
    'invalid': 'HTTP request is invalid or unsupported.',
    'destination': 'HTTP destination is outside the approved boundary.',
    'address': 'HTTP destination address is prohibited.',
    'unauthorized': 'HTTP operation authorization is no longer valid.',
    'busy': 'HTTP operation capacity is exhausted.',
    'timeout': 'HTTP operation deadline expired.',
    'framing': 'HTTP response framing is invalid or unsupported.',
    'limit': 'HTTP message exceeds its byte or field limit.',
    'redirect': 'HTTP redirects are unsupported.',
    'compression': 'HTTP compression is unsupported.',
    'failed': 'HTTP operation failed.',
}


class OperationsHTTPError(ValueError):
    """Fixed public error plus conservative attempted-write commitment."""
    def __init__(self, code='failed', *, dispatch_possible=False):
        self.code = code if code in _MESSAGES else 'failed'
        self.dispatch_possible = dispatch_possible is True
        suffix = (' The request may have been dispatched; do not replay automatically.'
                  if self.dispatch_possible else ' No HTTP request write was attempted.')
        super().__init__(_MESSAGES[self.code] + suffix)


class _Rejected(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, repr=False)
class HTTPResult:
    status: int
    headers: tuple[tuple[str, str], ...]
    body: bytes


def _parts(url, *, base=False):
    if (type(url) is not str or not 1 <= len(url) <= MAX_URL or not url.isascii()
            or any(ord(c) <= 32 or ord(c) >= 127 for c in url)
            or '\\' in url or '#' in url or (base and '?' in url)
            or re.search(r'%(?![0-9a-fA-F]{2})', url)):
        raise _Rejected('invalid')
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if (parts.scheme not in ('http', 'https') or not host or parts.username is not None
                or parts.password is not None or parts.port == 0 or '%' in parts.netloc
                or parts.netloc.endswith(':') or host.endswith('.')):
            raise ValueError
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if len(host) > 253 or any(not re.fullmatch(
                    r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', s) for s in host.split('.')):
                raise ValueError
        path = parts.path or '/'
        # Fail closed on server-dependent path normalization and double decoding.
        if ('//' in path or ';' in path or any(s in ('.', '..') for s in path.split('/'))
                or re.search(r'%(?:2e|2f|3b|5c|25|3f|23)', path, re.I)
                or re.search(r'%(?:0[0-9a-f]|1[0-9a-f]|7f)', path, re.I)):
            raise ValueError
        unquote_to_bytes(path).decode('utf-8', 'strict')
        unquote_to_bytes(parts.query).decode('utf-8', 'strict')
        return parts
    except (ValueError, UnicodeError):
        raise _Rejected('invalid') from None


def _origin(parts):
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == 'https' else 80)


def _loopback(host):
    if host == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _destination(url, approved_base, allow_private):
    if type(allow_private) is not bool:
        raise _Rejected('invalid')
    parts, base = _parts(url), _parts(approved_base, base=True)
    prefix = (base.path or '/').rstrip('/')
    path = parts.path or '/'
    if _origin(parts) != _origin(base) or (prefix and path != prefix and not path.startswith(prefix + '/')):
        raise _Rejected('destination')
    loopback_http = parts.scheme == 'http' and _loopback(base.hostname)
    if parts.scheme != 'https' and not loopback_http:
        raise _Rejected('destination')
    if parts.hostname.endswith(('.local', '.localhost')):
        raise _Rejected('address')
    return parts, loopback_http


def _addresses(answers, *, loopback_http, allow_private):
    if type(answers) not in (tuple, list) or not 1 <= len(answers) <= 32:
        raise _Rejected('address')
    accepted, categories = [], set()
    for value in answers:
        if type(value) is not str or '%' in value:
            raise _Rejected('address')
        try:
            ip = ipaddress.ip_address(value)
        except ValueError:
            raise _Rejected('address') from None
        # ::1 is the sole approved address inside the otherwise forbidden ::/96.
        forbidden = (ip.is_link_local or ip.is_multicast or ip.is_unspecified
                     or (ip.is_reserved and not ip.is_loopback)
                     or (not ip.is_loopback and any(ip.version == n.version and ip in n for n in _FORBIDDEN_NETWORKS))
                     or (ip.version == 6 and (ip.ipv4_mapped is not None or ip.sixtofour is not None or ip.teredo is not None)))
        private = ip.is_loopback or any(ip.version == n.version and ip in n for n in _PRIVATE)
        public = ip.is_global and not forbidden
        if forbidden or (loopback_http and not ip.is_loopback) or not (public or (private and (allow_private or loopback_http))):
            raise _Rejected('address')
        categories.add('private' if private else 'public')
        accepted.append(str(ip))
    if len(categories) != 1:
        raise _Rejected('address')
    return tuple(dict.fromkeys(accepted))


def _headers(headers, parts, body):
    if headers is None:
        items = []
    elif type(headers) is dict:
        if len(headers) > MAX_FIELDS - 4:
            raise _Rejected('limit')
        items = list(headers.items())
    elif type(headers) in (tuple, list):
        items = headers
    else:
        raise _Rejected('invalid')
    if len(items) > MAX_FIELDS - 4:
        raise _Rejected('limit')
    result, names = [], set()
    for item in items:
        if type(item) not in (tuple, list) or len(item) != 2:
            raise _Rejected('invalid')
        name, value = item
        if type(name) is str and type(value) is str and len(name) + len(value) + 4 > MAX_HEADERS:
            raise _Rejected('limit')
        if (type(name) is not str or type(value) is not str or not _TOKEN.fullmatch(name)
                or not value.isascii() or any(ord(c) < 32 or ord(c) == 127 for c in value)):
            raise _Rejected('invalid')
        lower = name.lower()
        if (lower in names or lower in _FORBIDDEN_HEADERS or lower.startswith(('proxy-', 'sec-', 'x-forwarded-'))):
            raise _Rejected('invalid')
        names.add(lower)
        result.append((name.encode('ascii'), value.encode('ascii')))
    host = parts.hostname
    if ':' in host:
        host = '[' + host + ']'
    if parts.port is not None:
        host += ':' + str(parts.port)
    result.extend([(b'Host', host.encode('ascii')), (b'Connection', b'close'),
                   (b'Accept-Encoding', b'identity'), (b'Content-Length', str(len(body)).encode('ascii'))])
    if sum(len(k) + len(v) + 4 for k, v in result) + 2 > MAX_HEADERS:
        raise _Rejected('limit')
    return result


class _Gate:
    def __init__(self):
        self.slots = asyncio.Semaphore(MAX_ACTIVE)
        self.total = 0


@asynccontextmanager
async def _lease():
    loop = asyncio.get_running_loop()
    gate = getattr(loop, '_dream_app_operations_http_gate', None)
    if gate is None:
        gate = _Gate()
        setattr(loop, '_dream_app_operations_http_gate', gate)
    if gate.total >= MAX_TOTAL:
        raise _Rejected('busy')
    gate.total += 1
    try:
        async with gate.slots:
            yield
    finally:
        gate.total -= 1


async def _authorized(authorize):
    if await authorize() is not True:
        raise _Rejected('unauthorized')


class OperationsHTTP:
    """Python-only injection seams are never deserialized from configuration."""
    def __init__(self, *, resolver=None, connector=None):
        self._resolver = resolver if resolver is not None else _resolve
        self._connector = connector if connector is not None else _connect_numeric

    async def request(self, method, url, *, approved_base, authorize, headers=None,
                      body=b'', purpose='operation', allow_private=False):
        dispatched = False
        writer = None
        try:
            if (type(method) is not str or method not in _METHODS
                    or purpose not in ('import', 'operation') or type(body) is not bytes
                    or not callable(authorize) or (method == 'GET' and body)
                    or (purpose == 'import' and (method != 'GET' or body))):
                raise _Rejected('invalid')
            if len(body) > MAX_REQUEST:
                raise _Rejected('limit')
            timeout = IMPORT_TIMEOUT if purpose == 'import' else OPERATION_TIMEOUT
            limit = MAX_IMPORT_RESPONSE if purpose == 'import' else MAX_OPERATION_RESPONSE
            async with asyncio.timeout(timeout):
                parts, loopback_http = _destination(url, approved_base, allow_private)
                prepared_headers = _headers(headers, parts, body)
                target = (parts.path or '/') + (('?' + parts.query) if parts.query else '')
                framing = h11.Connection(h11.CLIENT, max_incomplete_event_size=MAX_HEADERS)
                # h11 uses the real method for both outbound and inbound framing.
                head = framing.send(h11.Request(method=method, target=target, headers=prepared_headers))
                async with _lease():
                    await _authorized(authorize)  # Admission may have queued.
                    host, port = parts.hostname, _origin(parts)[2]
                    try:
                        answers = [str(ipaddress.ip_address(host))]
                    except ValueError:
                        answers = await self._resolver(host, port)
                        await _authorized(authorize)
                    ips = _addresses(answers, loopback_http=loopback_http, allow_private=allow_private)
                    # Exactly one connection attempt; no transparent replay/failover.
                    await _authorized(authorize)
                    reader, writer = await self._connector(ips[0], port, host, parts.scheme == 'https')
                    try:
                        await _authorized(authorize)
                        async def write(data):
                            nonlocal dispatched
                            if data:
                                await _authorized(authorize)
                                dispatched = True  # write() itself may partially commit then raise.
                                writer.write(data)
                                await writer.drain()
                                await _authorized(authorize)
                        await write(head)
                        if body:
                            await write(framing.send(h11.Data(data=body)))
                        await write(framing.send(h11.EndOfMessage()))
                        result = await _response(framing, reader, authorize, limit)
                    finally:
                        await _finish(asyncio.create_task(_close(writer)))
                        writer = None
                    # Cleanup also awaited; revocation there must fence publication.
                    await _authorized(authorize)
                await _authorized(authorize)
                return result
        except asyncio.CancelledError as exc:
            exc.dispatch_possible = dispatched
            exc.add_note('HTTP request may have been dispatched; do not replay automatically.' if dispatched
                         else 'No HTTP request write was attempted.')
            raise
        except _Rejected as exc:
            raise OperationsHTTPError(exc.code, dispatch_possible=dispatched) from None
        except TimeoutError:
            raise OperationsHTTPError('timeout', dispatch_possible=dispatched) from None
        except Exception:
            raise OperationsHTTPError('failed', dispatch_possible=dispatched) from None


class _FramingBytes:
    """Check h11-consumed framing without interpreting binary body payloads."""
    def __init__(self):
        self.chunked = False
        self.pending_cr = False
        self.line = bytearray()

    def feed(self, data):
        for value in data:
            if self.pending_cr:
                if value != 10:
                    raise _Rejected('framing')
                self.pending_cr = False
                if self.chunked and self.line and not _CHUNK_LINE.fullmatch(self.line):
                    raise _Rejected('framing')
                self.line.clear()
            elif value == 13:
                self.pending_cr = True
            elif value == 10 or (value < 32 and value != 9) or value == 127:
                raise _Rejected('framing')
            else:
                self.line.append(value)
                if len(self.line) > MAX_HEADERS:
                    raise _Rejected('limit')

    def finish(self):
        if self.pending_cr or self.line:
            raise _Rejected('framing')


async def _response(framing, reader, authorize, limit):
    wire = header_bytes = fields = infos = consumed_total = 0
    body = bytearray()
    response = None
    strict = _FramingBytes()
    while True:
        before = framing.trailing_data[0]
        event = framing.next_event()
        consumed = len(before) - len(framing.trailing_data[0])
        consumed_total += consumed
        # Data has been consumed by h11 but is appended below. Its payload is
        # body bytes, not framing overhead; terminal framing still counts here.
        payload_bytes = len(event.data) if isinstance(event, h11.Data) else 0
        if consumed_total - len(body) - payload_bytes > MAX_OVERHEAD:
            raise _Rejected('limit')
        raw = before[:consumed]
        if payload_bytes:
            if payload_bytes > len(raw) or raw[-payload_bytes:] != event.data:
                raise _Rejected('framing')
            raw = raw[:-payload_bytes]
        strict.feed(raw)
        if event is h11.NEED_DATA:
            data = await reader.read(4096)
            await _authorized(authorize)
            wire += len(data)
            if wire > limit + MAX_OVERHEAD:
                raise _Rejected('limit')
            framing.receive_data(data)
            continue
        if isinstance(event, (h11.Response, h11.InformationalResponse)):
            header_bytes += consumed
            raw = before[:consumed]
            fields += raw.count(b'\r\n') - 2
            if (header_bytes > MAX_HEADERS or fields > MAX_FIELDS
                    or len(event.reason) > MAX_HEADERS):
                raise _Rejected('limit')
            # h11 owns parsing. This stricter policy rejects LF and obs-fold that
            # h11 intentionally accepts for general interoperability.
            if (b'\n' in raw.replace(b'\r\n', b'') or b'\r' in raw.replace(b'\r\n', b'')
                    or re.search(rb'\r\n[ \t]', raw) or event.http_version not in (b'1.0', b'1.1')):
                raise _Rejected('framing')
            values = {}
            for k, v in event.headers:
                if any(b < 32 or b >= 127 for b in v):
                    raise _Rejected('framing')
                values.setdefault(k, []).append(v.lower())
            if b'upgrade' in values or event.status_code == 101:
                raise _Rejected('framing')
            if b'content-length' in values and b'transfer-encoding' in values:
                raise _Rejected('framing')
            if values.get(b'content-encoding', [b'identity']) != [b'identity']:
                raise _Rejected('compression')
            if b'trailer' in values:
                raise _Rejected('framing')
            if isinstance(event, h11.InformationalResponse):
                infos += 1
                if infos > MAX_INFORMATIONAL:
                    raise _Rejected('limit')
                continue
            if not 200 <= event.status_code <= 599:
                raise _Rejected('framing')
            if 300 <= event.status_code < 400:
                raise _Rejected('redirect')
            length = values.get(b'content-length')
            if length and (len(length) != 1 or not re.fullmatch(rb'[0-9]{1,10}', length[0]) or int(length[0]) > limit):
                raise _Rejected('limit')
            response = event
            strict.chunked = b'transfer-encoding' in values
        elif isinstance(event, h11.Data):
            if len(body) + len(event.data) > limit:
                raise _Rejected('limit')
            body.extend(event.data)
        elif isinstance(event, h11.EndOfMessage):
            if event.headers or response is None or framing.trailing_data[0]:
                raise _Rejected('framing')
            strict.finish()
            await _authorized(authorize)
            return HTTPResult(response.status_code, tuple((k.decode('ascii'), v.decode('ascii'))
                              for k, v in response.headers), bytes(body))
        else:
            raise _Rejected('framing')
        if consumed_total - len(body) > MAX_OVERHEAD:
            raise _Rejected('limit')
