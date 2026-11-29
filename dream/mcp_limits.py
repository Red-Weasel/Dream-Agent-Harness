"""Bounds for untrusted MCP documents and wire frames (before SDK parsing).

SSE limits apply to individual events, never the lifetime of a connection.
HTTP compression is deliberately unsupported: accepting it would let HTTPX
allocate decoded bodies before these guards can inspect them.

DREAM-791: the MCP library (2.x) drives its HTTP traffic with ``httpx2``, so everything handed to it from here is
an ``httpx2`` object. Dream's other HTTP traffic stays on ``httpx``; the two are not interchangeable.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
from urllib.parse import urljoin

import httpx2

from ._mcp_wire_json import (MAX_DEPTH as MAX_DEPTH, MAX_NODES as MAX_NODES, MAX_RECEIVE_NODES, MAX_FRAME_BYTES, MAX_REQUEST_BYTES,
                             MAX_SCHEMA_BYTES as MAX_SCHEMA_BYTES, MAX_CATALOG_BYTES as MAX_CATALOG_BYTES,
                             ProtocolLimitError, decode_json, validate_tree)

MAX_CONFIG_BYTES = 2_000_000
MAX_SERVERS = 32
MAX_TOOLS = 512
MAX_PAGES = 64
MAX_DESCRIPTION_CHARS = 8192
MAX_NAME_CHARS = 128
MAX_TEXT_CHARS = 256 * 1024
SHUTDOWN_TIMEOUT_S = 5.0
FRAME_TIMEOUT_S = 120.0
OWNED_TRANSPORT = contextvars.ContextVar('dream_mcp_owned_transport', default=False)



def encode_json(value, limit: int):
    validate_tree(value)
    # Iterencode avoids allocating an arbitrarily large serialized document.
    chunks = []
    size = 0
    try:
        for part in json.JSONEncoder(ensure_ascii=False, allow_nan=False).iterencode(value):
            size += len(part.encode('utf-8'))
            if size > limit:
                raise ProtocolLimitError('JSON document exceeds the byte limit.')
            chunks.append(part)
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise ProtocolLimitError('JSON document is invalid or exceeds the byte limit.') from None
    return ''.join(chunks).encode('utf-8')


def bound_text(text):
    suffix = "\n[output truncated at MCP text limit]"
    return text if len(text) <= MAX_TEXT_CHARS else text[:MAX_TEXT_CHARS - len(suffix)] + suffix


def origin(url):
    parsed = httpx2.URL(str(url))
    return parsed.scheme, parsed.host, parsed.port


class _OwnedLogFilter(logging.Filter):
    def filter(self, record):
        if OWNED_TRANSPORT.get():
            # SDK debug logs include full messages, HTTPX logs include query URLs,
            # and traceback text can contain server bodies. Suppress only their
            # payload in our task context; leave unrelated clients untouched.
            record.msg = 'External MCP transport event (%s)'
            record.args = (record.levelname,)
            record.exc_info = record.exc_text = record.stack_info = None
        return True


class _LibraryHttpFilter(logging.Filter):
    """httpx2 and httpcore2 are used in Dream by the MCP library alone, and their records carry request URLs.
    The library sends a request from whichever task called it, so these are scrubbed whatever the context
    (DREAM-791); `_OwnedLogFilter` covers the names other code may share."""

    def filter(self, record):
        record.msg = 'External MCP transport event (%s)'
        record.args = (record.levelname,)
        record.exc_info = record.exc_text = record.stack_info = None
        return True


_filter = _OwnedLogFilter()
# DREAM-791: the 2.x library logs under these names ("client" is its session's own logger name), and its HTTP
# traffic under httpx2/httpcore2. The 1.x names stay: a filter on a logger nobody uses costs nothing.
for _logger in ('httpx', 'mcp.client.sse', 'mcp.client.stdio',
                'mcp.client.streamable_http', 'mcp.shared.session', 'mcp.client.session',
                'httpcore.connection', 'httpcore.http11', 'httpcore.http2', 'httpcore.proxy', 'httpcore.socks',
                'httpx2', 'httpcore2.connection', 'httpcore2.http11', 'httpcore2.http2', 'httpcore2.proxy',
                'httpcore2.socks', 'client', 'mcp.client.client', 'mcp.client.caching', 'mcp.client.auth.oauth2',
                'mcp.shared.dispatcher', 'mcp.shared.jsonrpc_dispatcher', 'mcp.shared.direct_dispatcher',
                'mcp.os.posix.utilities', 'mcp.os.win32.utilities'):
    logging.getLogger(_logger).addFilter(_filter)
_http_filter = _LibraryHttpFilter()
for _logger in ('httpx2', 'httpcore2.connection', 'httpcore2.http11', 'httpcore2.http2', 'httpcore2.proxy',
                'httpcore2.socks'):
    logging.getLogger(_logger).addFilter(_http_filter)


def modern_request(request) -> bool:
    """Whether a request was made under the 2026-07-28 protocol revision or later (DREAM-791).

    That revision keeps no session: each request stands alone and names its revision in a header, the
    ``server/discover`` probe included. A handshake-era request carries an older revision there, or none."""
    from mcp_types.version import MODERN_PROTOCOL_VERSIONS
    return request.headers.get('mcp-protocol-version', '') in MODERN_PROTOCOL_VERSIONS


def version_question(request) -> bool:
    """Whether a request is the 2026-07-28 version question, `server/discover` (DREAM-791).

    It is the first thing sent to every server, the ones built years before it existed included, and what such a
    server or the gateway in front of it answers to a method it has never heard of is not Dream's to predict: 400,
    404, 405, and for some gateways 401 or 403. No answer to it may end the connection or cost the owner a saved
    sign-in. Whatever it is, the `initialize` handshake follows, and a credential that is really refused is refused
    there, where the existing handling applies."""
    return request.headers.get('mcp-method', '') == 'server/discover'


class GuardedStream(httpx2.AsyncByteStream):
    def __init__(self, stream, *, sse: bool, url: str, limit=MAX_FRAME_BYTES, json_body=True, on_error=None):
        self.stream, self.sse, self.url, self.limit = stream, sse, url, limit
        self.json_body = json_body
        self.on_error = on_error

    def _event(self, event: bytes):
        kind = b'message'
        data = []
        for line in event.replace(b'\r\n', b'\n').replace(b'\r', b'\n').split(b'\n'):
            field, _, value = line.partition(b':')
            if value.startswith(b' '):
                value = value[1:]
            if field == b'event':
                kind = value
            elif field == b'data':
                data.append(value)
        payload = b'\n'.join(data)
        if kind == b'endpoint' and data:
            try:
                endpoint = urljoin(self.url, payload.decode('utf-8'))
                parsed = httpx2.URL(endpoint)
                if parsed.userinfo or parsed.fragment or origin(endpoint) != origin(self.url):
                    raise ValueError
            except (ValueError, UnicodeError):
                raise ProtocolLimitError('SSE message endpoint must use the configured origin.') from None
        elif kind == b'message' and payload:
            decode_json(payload, self.limit, max_nodes=MAX_RECEIVE_NODES)

    async def __aiter__(self):
        try:
            async for part in self._iterate():
                yield part
        except Exception as exc:
            if self.on_error is not None:
                self.on_error(exc)
            raise

    async def _iterate(self):
        iterator = self.stream.__aiter__()
        buffer = bytearray()
        event = bytearray()
        deadline = None
        after_cr = False
        while True:
            try:
                if deadline is None:
                    chunk = await anext(iterator)
                else:
                    async with asyncio.timeout(max(0, deadline - asyncio.get_running_loop().time())):
                        chunk = await anext(iterator)
            except StopAsyncIteration:
                break
            if not chunk:
                continue
            if deadline is None:
                deadline = asyncio.get_running_loop().time() + FRAME_TIMEOUT_S
            if not self.sse:
                if len(buffer) + len(chunk) > self.limit:
                    raise ProtocolLimitError('MCP JSON response exceeds the frame limit.')
                buffer.extend(chunk)
                continue
            # Scan bounded chunks without copying an unbounded incomplete line.
            for byte in chunk:
                if after_cr:
                    after_cr = False
                    if byte == 10:
                        continue
                if len(buffer) + len(event) >= self.limit:
                    raise ProtocolLimitError('MCP SSE event exceeds the frame limit.')
                after_cr = byte == 13
                buffer.append(10 if after_cr else byte)
                if byte in (10, 13):
                    line = bytes(buffer)
                    buffer.clear()
                    event.extend(line)
                    if line in (b'\n', b'\r\n'):
                        self._event(bytes(event))
                        yield bytes(event)
                        event.clear()
                        deadline = None
            if (buffer or event) and deadline is None:
                deadline = asyncio.get_running_loop().time() + FRAME_TIMEOUT_S
        if self.sse:
            if buffer or event:
                raise ProtocolLimitError('Incomplete MCP SSE event.')
        elif buffer:
            if self.json_body:
                decode_json(bytes(buffer), self.limit, max_nodes=MAX_RECEIVE_NODES)
            yield bytes(buffer)

    async def aclose(self):
        async with asyncio.timeout(SHUTDOWN_TIMEOUT_S / 2):
            await self.stream.aclose()


class GuardedTransport(httpx2.AsyncBaseTransport):
    def __init__(self, url: str, inner=None, on_error=None, authorize=None):
        self.url = url
        self.on_error = on_error
        self.authorize = authorize
        self.inner = inner if inner is not None else httpx2.AsyncHTTPTransport(trust_env=False)

    async def handle_async_request(self, request):
        try:
            return await self._handle_async_request(request)
        except Exception as exc:
            if self.on_error is not None and request.method != 'DELETE':
                self.on_error(exc)
            raise

    async def _handle_async_request(self, request):
        if request.url.userinfo or origin(request.url) != origin(self.url):
            raise ProtocolLimitError('MCP request destination differs from the configured origin.')
        request.headers['accept-encoding'] = 'identity'
        body = bytearray()
        async for chunk in request.stream:
            if len(body) + len(chunk) > MAX_REQUEST_BYTES:
                raise ProtocolLimitError('MCP request exceeds the byte limit.')
            body.extend(chunk)
        request.stream = httpx2.ByteStream(bytes(body))
        if self.authorize is not None:
            await self.authorize()
        if request.method == 'DELETE':
            async with asyncio.timeout(SHUTDOWN_TIMEOUT_S / 2):
                response = await self.inner.handle_async_request(request)
        else:
            response = await self.inner.handle_async_request(request)
        try:
            if 300 <= response.status_code < 400:
                raise httpx2.HTTPStatusError('MCP redirects are not supported.', request=request, response=response)
            # DREAM-791: a refused POST still ends a handshake-era connection, whose session it belongs to, and a
            # refused credential ends any connection. Under the 2026-07-28 revision there is no session and a
            # server may answer one request with an error at a non-2xx status: the library turns that into that
            # request's own error, and it is how the version probe learns that an older server does not know it.
            # The version question itself is refused by nothing (see version_question).
            if request.method == 'POST' and response.status_code >= 400 and not version_question(request) and (
                    response.status_code in (401, 403) or not modern_request(request)):
                raise httpx2.HTTPStatusError('MCP POST was refused.', request=request, response=response)
            if response.headers.get('content-encoding', 'identity').strip().lower() not in ('', 'identity'):
                raise ProtocolLimitError('Compressed MCP responses are not supported; use identity encoding.')
            content_type = response.headers.get("content-type", "").split(";")[0].strip()
            sse = content_type == "text/event-stream"
            return httpx2.Response(response.status_code, headers=response.headers,
                                  stream=GuardedStream(response.stream, sse=sse, url=self.url,
                                                      json_body=content_type == "application/json",
                                                      on_error=self.on_error if request.method != "DELETE" else None),
                                  extensions=response.extensions)
        except BaseException:
            async with asyncio.timeout(SHUTDOWN_TIMEOUT_S / 2):
                await response.aclose()
            raise

    async def aclose(self):
        async with asyncio.timeout(SHUTDOWN_TIMEOUT_S / 2):
            await self.inner.aclose()
