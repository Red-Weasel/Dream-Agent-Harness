"""Bounded pinned-address transport for explicit Apps OAuth discovery/exchange.

Each request owns a fresh numeric TCP connection. DNS is isolated in an owned
process, every answer is checked, and the original host is retained for TLS and
HTTP. No ambient proxies, cookies, authentication, retries, or redirects exist.
Test injection is a Python constructor seam; configuration cannot select it.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import socket
import ssl
import sys
from urllib.parse import unquote_to_bytes, urlencode, urlsplit

import certifi
import httpcore
import h11

from ..mcp_limits import OWNED_TRANSPORT

REQUEST_TIMEOUT = 5.0
DNS_TIMEOUT = 2.0
MAX_URL = 4096
MAX_HEADERS = 16384
MAX_FIELDS = 64
MAX_BODY = 65536
MAX_WIRE = 131072
MAX_ACTIVE = 4
MAX_PENDING = 20
_SPECIAL = tuple(ipaddress.ip_network(s) for s in (
    '192.0.0.0/24', '192.88.99.0/24', '64:ff9b::/96', '64:ff9b:1::/48',
    '2001::/23', '2002::/16', '::/96', '::ffff:0:0/96',
))


class OAuthDiscoveryError(ValueError):
    """Only fixed, secret-free messages cross the discovery boundary."""


@dataclass(frozen=True, repr=False)
class HTTPResult:
    status: int
    headers: tuple[tuple[str, str], ...]
    body: bytes = b''


def _parts(url):
    if (not isinstance(url, str) or not 1 <= len(url) <= MAX_URL or not url.isascii()
            or any(ord(c) <= 32 or ord(c) >= 127 for c in url) or '\\' in url
            or '#' in url or '?' in url):
        raise OAuthDiscoveryError('OAuth URL is unsafe or unsupported; query-bearing URLs are not supported.')
    # Prevent parser/proxy/server disagreement about separators, dot segments,
    # controls, double encoding, and UTF-8 host interpretation.
    if re.search(r'%(?![0-9a-fA-F]{2})|%(?:0[0-9a-f]|1[0-9a-f]|7f|2[3ef5]|3[f]|5c)', url, re.I):
        raise OAuthDiscoveryError('OAuth URL encoding is unsafe or unsupported.')
    try:
        parts = urlsplit(url)
        unquote_to_bytes(parts.path).decode('utf-8', errors='strict')
        if (parts.scheme not in ('http', 'https') or not parts.hostname or parts.username is not None
                or parts.password is not None or parts.port == 0 or '%' in parts.netloc
                or parts.netloc.endswith(':') or parts.hostname.endswith('.')
                or any(p in ('.', '..') for p in parts.path.split('/'))):
            raise ValueError
        host = parts.hostname
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if (len(host) > 253 or any(not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', p)
                                     for p in host.split('.'))):
                raise ValueError
        return parts
    except (ValueError, UnicodeError):
        raise OAuthDiscoveryError('OAuth URL is unsafe or unsupported.') from None


def _loopback(host):
    if host == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _origin(parts):
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == 'https' else 80)


def _local_resource_origin(parts, resource):
    # The configured loopback resource authorizes only its own origin, including
    # OAuth metadata and exchange endpoints hosted by that same local server.
    return _loopback(resource.hostname) and _origin(parts) == _origin(resource)


def validate_url(url, *, role, resource_url):
    parts = _parts(url)
    resource = _parts(resource_url)
    exception = _local_resource_origin(parts, resource)
    if role not in ('resource', 'resource_metadata', 'authorization_metadata'):
        raise OAuthDiscoveryError('OAuth destination role is unsupported.')
    if parts.scheme != 'https' and not exception:
        raise OAuthDiscoveryError('OAuth destinations require HTTPS.')
    if _loopback(parts.hostname) and not exception:
        raise OAuthDiscoveryError('OAuth destination is not a public address.')
    try:
        ip = ipaddress.ip_address(parts.hostname)
    except ValueError:
        if parts.hostname.lower().endswith(('.localhost', '.local')):
            raise OAuthDiscoveryError('OAuth destination is not a public address.')
    else:
        validate_addresses([str(ip)], loopback=exception)
    return parts


def validate_addresses(addresses, *, loopback):
    if not isinstance(addresses, (tuple, list)) or not 1 <= len(addresses) <= 32:
        raise OAuthDiscoveryError('OAuth DNS response is invalid.')
    accepted = []
    for value in addresses:
        try:
            if not isinstance(value, str) or '%' in value:
                raise ValueError
            ip = ipaddress.ip_address(value)
        except ValueError:
            raise OAuthDiscoveryError('OAuth DNS response is invalid.') from None
        if loopback:
            safe = ip.is_loopback
        else:
            safe = (ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified)
                    and not any(ip.version == net.version and ip in net for net in _SPECIAL)
                    and not (isinstance(ip, ipaddress.IPv6Address) and
                             (ip.ipv4_mapped is not None or ip.sixtofour is not None or ip.teredo is not None)))
        if not safe:
            raise OAuthDiscoveryError('OAuth destination is not a public address.')
        accepted.append(str(ip))
    return tuple(dict.fromkeys(accepted))


class _Gate:
    def __init__(self):
        self.slots = asyncio.Semaphore(MAX_ACTIVE)
        self.pending = 0


@asynccontextmanager
async def _lease():
    loop = asyncio.get_running_loop()
    gate = getattr(loop, '_dream_app_oauth_http_gate', None)
    if gate is None:
        gate = _Gate()
        setattr(loop, '_dream_app_oauth_http_gate', gate)
    if gate.pending >= MAX_PENDING:
        raise OAuthDiscoveryError('OAuth discovery is busy. Retry shortly.')
    gate.pending += 1
    try:
        async with gate.slots:
            yield
    finally:
        gate.pending -= 1


async def _finish(task):
    """Retain ownership/capacity until cleanup, including repeated cancellation."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    task.result()
    if cancelled:
        raise asyncio.CancelledError


async def _reap(spawn):
    try:
        proc = await spawn
    except (Exception, asyncio.CancelledError):
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    # Drain only after killing the entire group. This releases asyncio's paused
    # pipe before waiting; a malicious helper cannot strand wait() with full IO.
    if proc.stdout:
        while await proc.stdout.read(8192):
            pass
    await proc.wait()


async def _resolve(host, port):
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        sys.executable, '-I', str(Path(__file__).with_name('_oauth_dns.py')),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, env={}, start_new_session=True, limit=8193))
    try:
        async with asyncio.timeout(DNS_TIMEOUT):
            proc = await asyncio.shield(spawn)
            proc.stdin.write(json.dumps({'host': host, 'port': port}).encode('ascii'))
            await proc.stdin.drain()
            proc.stdin.close()
            try:
                await proc.stdout.readexactly(8193)
                raise OAuthDiscoveryError('OAuth DNS response is invalid.')
            except asyncio.IncompleteReadError as exc:
                raw = exc.partial
            if await proc.wait() != 0:
                raise OAuthDiscoveryError('OAuth DNS resolution failed.')
            try:
                return json.loads(raw)
            except (ValueError, UnicodeError):
                raise OAuthDiscoveryError('OAuth DNS response is invalid.') from None
    except TimeoutError:
        raise OAuthDiscoveryError('OAuth DNS resolution timed out.') from None
    finally:
        await _finish(asyncio.create_task(_reap(spawn)))


async def _close(writer):
    writer.close()
    try:
        async with asyncio.timeout(.25):
            await writer.wait_closed()
    except (Exception, asyncio.CancelledError):
        writer.transport.abort()


async def _connect_numeric(ip, port, hostname, tls):
    address = ipaddress.ip_address(ip)
    sock = socket.socket(socket.AF_INET6 if address.version == 6 else socket.AF_INET, socket.SOCK_STREAM)
    sock.setblocking(False)
    writer = None
    try:
        # sock_connect recognizes a numeric inet_pton address without calling
        # getaddrinfo. Passing an already connected socket to open_connection
        # likewise cannot perform a second DNS lookup.
        await asyncio.get_running_loop().sock_connect(sock, (str(address), port))
        reader, writer = await asyncio.open_connection(sock=sock, limit=MAX_HEADERS + 1)
        if tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_verify_locations(cafile=certifi.where())
            context.set_alpn_protocols(['http/1.1'])
            await writer.start_tls(context, server_hostname=hostname, ssl_handshake_timeout=REQUEST_TIMEOUT)
        return reader, writer
    except BaseException:
        if writer is not None:
            await _finish(asyncio.create_task(_close(writer)))
        else:
            sock.close()
        raise


class _Stream(httpcore.AsyncNetworkStream):
    """Budget plaintext before h11 sees it; h11 retains framing authority."""
    def __init__(self, reader, writer, authorize, hostname):
        self.reader, self.writer = reader, writer
        self.authorize, self.hostname = authorize, hostname
        self.header = bytearray()
        self.header_bytes = self.fields = self.wire = 0
        self.headers_done = False
        # A maintained parser inspects trailer events before httpcore gets the
        # bytes. It owns no IO and never replaces httpcore's request lifecycle.
        self.framing = h11.Connection(h11.CLIENT, max_incomplete_event_size=MAX_HEADERS)
        self.framing.send(h11.Request(method='GET', target='/', headers=[('Host', hostname)]))
        self.framing.send(h11.EndOfMessage())
        self.message_done = False

    async def read(self, max_bytes, timeout=None):
        data = await self.reader.read(min(max_bytes, 4096))
        self.wire += len(data)
        if self.wire > MAX_WIRE:
            raise OAuthDiscoveryError('OAuth response exceeds its framing limit.')
        if not self.headers_done:
            pending = data
            while pending:
                # Only retain a bounded prefix, even when a complete header and
                # a large body arrive together. Check before returning to h11.
                room = MAX_HEADERS - self.header_bytes - len(self.header)
                self.header.extend(pending[:room + 1])
                boundary = self.header.find(b'\r\n\r\n')
                prefix = self.header if boundary < 0 else self.header[:boundary + 4]
                if any(byte == 10 and (i == 0 or prefix[i - 1] != 13) for i, byte in enumerate(prefix)):
                    raise OAuthDiscoveryError('OAuth HTTP headers require CRLF framing.')
                if boundary < 0:
                    if len(self.header) + self.header_bytes > MAX_HEADERS:
                        raise OAuthDiscoveryError('OAuth response headers exceed their limit.')
                    break
                end = boundary + 4
                header = bytes(self.header[:end])
                if not re.match(rb'HTTP/1\.[01] [0-9]{3}(?: |\r\n)', header):
                    raise OAuthDiscoveryError('OAuth HTTP version is unsupported.')
                self.header_bytes += end
                self.fields += header.count(b'\r\n') - 2
                if self.header_bytes > MAX_HEADERS or self.fields > MAX_FIELDS:
                    raise OAuthDiscoveryError('OAuth response headers exceed their limit.')
                informational = re.match(rb'HTTP/1\.[01] 1[0-9]{2}(?: |\r\n)', header)
                if informational:
                    # Reconstruct only the unread portion of this bounded read.
                    consumed = end - (len(self.header) - min(len(pending), room + 1))
                    pending = pending[consumed:]
                    self.header.clear()
                else:
                    self.headers_done = True
                    self.header.clear()
                    break
            if not data and not self.headers_done:
                raise OAuthDiscoveryError('OAuth response headers are incomplete.')
        if not self.message_done:
            self.framing.receive_data(data)
            while True:
                event = self.framing.next_event()
                if event is h11.NEED_DATA or event is h11.PAUSED:
                    break
                if isinstance(event, h11.EndOfMessage):
                    if event.headers:
                        raise OAuthDiscoveryError('OAuth HTTP trailers are unsupported.')
                    self.message_done = True
                    break
                if isinstance(event, h11.ConnectionClosed):
                    break
        return data

    async def write(self, buffer, timeout=None):
        if await self.authorize() is False:
            raise OAuthDiscoveryError('Connection changed. Restart OAuth discovery.')
        self.writer.write(buffer)
        await self.writer.drain()

    async def aclose(self):
        await _finish(asyncio.create_task(_close(self.writer)))

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        # The owned connector already completed TLS with the original hostname
        # before returning. The pool still owns its original HTTPS origin.
        if server_hostname != self.hostname:
            raise OAuthDiscoveryError('OAuth TLS hostname is invalid.')
        return self

    def get_extra_info(self, info):
        if info == 'ssl_object' and hasattr(self.writer, 'get_extra_info'):
            return self.writer.get_extra_info('ssl_object')
        return None


class _Backend(httpcore.AsyncNetworkBackend):
    def __init__(self, owner, parts, loopback, authorize):
        self.owner, self.parts = owner, parts
        self.loopback, self.authorize = loopback, authorize

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        if (host, port) != (self.parts.hostname, self.parts.port or (443 if self.parts.scheme == 'https' else 80)):
            raise OAuthDiscoveryError('OAuth connection origin is invalid.')
        try:
            literal = str(ipaddress.ip_address(host))
        except ValueError:
            async with asyncio.timeout(DNS_TIMEOUT):
                answers = await self.owner._resolver(host, port)
        else:
            answers = [literal]
        ips = validate_addresses(answers, loopback=self.loopback)
        for ip in ips:
            if await self.authorize() is False:
                raise OAuthDiscoveryError('Connection changed. Restart OAuth discovery.')
            try:
                # Only TCP/TLS establishment can move to another validated IP.
                # No HTTP bytes exist yet; any response/read failure is final.
                async with asyncio.timeout(REQUEST_TIMEOUT / min(len(ips), 4)):
                    reader, writer = await self.owner._connector(ip, port, host, self.parts.scheme == 'https')
            except (OSError, TimeoutError):
                continue
            try:
                return _Stream(reader, writer, self.authorize, host)
            except BaseException:
                await _finish(asyncio.create_task(_close(writer)))
                raise
        raise OAuthDiscoveryError('OAuth connection failed.')


class DiscoveryHTTP:
    def __init__(self, *, resolver=None, connector=None):
        self._resolver = resolver or _resolve
        self._connector = connector or _connect_numeric

    async def get(self, url, *, role, resource_url, authorize, headers_only=False):
        return await self._request('GET', url, role=role, resource_url=resource_url,
                                   authorize=authorize, headers_only=headers_only)

    async def post(self, url, *, role, resource_url, authorize, fields=None, json_body=None):
        if role == 'token' and isinstance(fields, dict) and json_body is None:
            if any(not isinstance(k, str) or not isinstance(v, str) for k, v in fields.items()):
                raise OAuthDiscoveryError('OAuth exchange fields are invalid.')
            body = urlencode(fields).encode('ascii')
            content_type = 'application/x-www-form-urlencoded'
        elif role == 'registration' and isinstance(json_body, dict) and fields is None:
            try:
                body = json.dumps(json_body, ensure_ascii=True, allow_nan=False, separators=(',', ':')).encode()
            except (ValueError, TypeError, OverflowError):
                raise OAuthDiscoveryError('OAuth registration fields are invalid.') from None
            content_type = 'application/json'
        else:
            raise OAuthDiscoveryError('OAuth POST operation is unsupported.')
        if len(body) > MAX_BODY:
            raise OAuthDiscoveryError('OAuth exchange request exceeds its limit.')
        return await self._request('POST', url, role='authorization_metadata', resource_url=resource_url,
                                   authorize=authorize, body=body, content_type=content_type)

    async def _request(self, method, url, *, role, resource_url, authorize,
                       headers_only=False, body=None, content_type=None):
        parts = validate_url(url, role=role, resource_url=resource_url)
        resource = _parts(resource_url)
        loopback = _local_resource_origin(parts, resource)
        token = OWNED_TRANSPORT.set(True)
        try:
            # Deadline includes queue admission, DNS, connect, TLS, and body.
            async with asyncio.timeout(REQUEST_TIMEOUT):
                async with _lease():
                    pool = httpcore.AsyncConnectionPool(network_backend=_Backend(self, parts, loopback, authorize),
                        max_connections=1, max_keepalive_connections=0, http1=True, http2=False, retries=0)
                    try:
                        if await authorize() is False:
                            raise OAuthDiscoveryError('Connection changed. Restart OAuth discovery.')
                        headers = {
                            'Host': parts.netloc,
                            'Accept': 'application/json, text/event-stream', 'Accept-Encoding': 'identity',
                            'Connection': 'close'}
                        if content_type is not None:
                            headers['Content-Type'] = content_type
                        async with pool.stream(method, url, headers=headers, content=body, extensions={'timeout': {
                                'connect': REQUEST_TIMEOUT, 'read': REQUEST_TIMEOUT,
                                'write': REQUEST_TIMEOUT, 'pool': REQUEST_TIMEOUT}}) as response:
                            if 300 <= response.status < 400:
                                raise OAuthDiscoveryError('OAuth discovery does not follow redirects.')
                            if (len(response.headers) > MAX_FIELDS or
                                    sum(len(k) + len(v) + 4 for k, v in response.headers) > MAX_HEADERS):
                                raise OAuthDiscoveryError('OAuth response headers exceed their limit.')
                            headers = tuple((k.decode('ascii').lower(), v.decode('ascii')) for k, v in response.headers)
                            encoding = [v.lower() for k, v in headers if k == 'content-encoding']
                            if encoding and encoding != ['identity']:
                                raise OAuthDiscoveryError('Compressed OAuth metadata is unsupported.')
                            body = bytearray()
                            if not headers_only:
                                lengths = [v for k, v in headers if k == 'content-length']
                                if lengths and (not re.fullmatch(r'[0-9]{1,10}', lengths[0]) or int(lengths[0]) > MAX_BODY):
                                    raise OAuthDiscoveryError('OAuth metadata exceeds its byte limit.')
                                async for chunk in response.aiter_stream():
                                    if len(body) + len(chunk) > MAX_BODY:
                                        raise OAuthDiscoveryError('OAuth metadata exceeds its byte limit.')
                                    body.extend(chunk)
                            if await authorize() is False:
                                raise OAuthDiscoveryError('Connection changed. Restart OAuth discovery.')
                            return HTTPResult(response.status, headers, bytes(body))
                    finally:
                        await _finish(asyncio.create_task(pool.aclose()))
        except asyncio.CancelledError:
            raise
        except OAuthDiscoveryError:
            raise
        except TimeoutError:
            raise OAuthDiscoveryError('OAuth discovery request timed out.') from None
        except Exception:
            raise OAuthDiscoveryError('OAuth discovery request failed.') from None
        finally:
            OWNED_TRANSPORT.reset(token)
