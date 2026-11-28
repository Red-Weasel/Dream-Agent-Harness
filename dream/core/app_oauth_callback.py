"""One-attempt, owned numeric-loopback OAuth redirect receiver.

The receiver accepts no application credentials and never logs callback data.
Only a correctly bound state can complete an attempt; malformed requests leave
it available for the browser's genuine redirect.
"""
from __future__ import annotations

import asyncio
import hmac
import math
import re
import secrets
import socket
from urllib.parse import unquote_to_bytes

MAX_HEADERS = 16 * 1024
MAX_FIELDS = 64
MAX_QUERY_FIELDS = 32
MAX_CODE_BYTES = 8192
MAX_PEERS = 16
IO_TIMEOUT = 3.0
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
_BAD_ESCAPE = re.compile(r'%(?![0-9A-Fa-f]{2})')


class CallbackError(ValueError):
    """A fixed, non-reflective callback failure."""


def _safe_text(value: object, maximum: int) -> bool:
    return (isinstance(value, str) and bool(value) and len(value) <= maximum
            and all(ord(c) >= 32 and ord(c) != 127 for c in value))


class AppCallback:
    """Own one listener and all accepted peers until explicit completion/close."""

    def __init__(self, *, state: str, issuer: str, iss_supported: bool):
        if not _safe_text(state, 512) or not _safe_text(issuer, 4096) or type(iss_supported) is not bool:
            raise CallbackError('Invalid callback configuration.')
        try:
            self._state = state.encode('utf-8')
            issuer.encode('utf-8')
        except UnicodeError:
            raise CallbackError('Invalid callback configuration.') from None
        self._issuer = issuer
        self._iss_supported = iss_supported
        self._path = '/oauth/callback/' + secrets.token_urlsafe(24)
        self._host = ''
        self._start_task = None
        self._close_task = None
        self._server = None
        self._result = None
        self._claimed = False
        self._closed = False
        self._wait_started = False
        self._tasks: set[asyncio.Task] = set()
        self._writers: set[asyncio.StreamWriter] = set()

    def __repr__(self):
        return '<AppCallback>'

    async def start(self) -> str:
        if self._closed or self._start_task is not None:
            raise CallbackError('Callback is unavailable.')
        self._result = asyncio.get_running_loop().create_future()
        self._start_task = asyncio.create_task(asyncio.start_server(
            self._accept, host='127.0.0.1', port=0, family=socket.AF_INET,
            limit=MAX_HEADERS + 1, backlog=MAX_PEERS))
        try:
            self._server = await asyncio.shield(self._start_task)
            if self._closed:
                raise CallbackError('Callback is unavailable.')
            port = self._server.sockets[0].getsockname()[1]
            self._host = f'127.0.0.1:{port}'
            return f'http://{self._host}{self._path}'
        except asyncio.CancelledError:
            await self.close()
            raise
        except Exception:
            await self.close()
            raise CallbackError('Callback listener could not start.') from None

    def _accept(self, reader, writer):
        # This callback is synchronous: ownership exists before any task runs.
        if self._closed or self._claimed or len(self._tasks) >= MAX_PEERS or not self._host:
            writer.transport.abort()
            return
        self._writers.add(writer)
        task = asyncio.create_task(self._handle(reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _parse(self, raw: bytes) -> dict[str, str]:
        if len(raw) > MAX_HEADERS or not raw.endswith(b'\r\n\r\n'):
            raise ValueError
        text = raw.decode('ascii')
        lines = text[:-4].split('\r\n')
        if len(lines) < 2 or len(lines) - 1 > MAX_FIELDS:
            raise ValueError
        parts = lines[0].split(' ')
        if len(parts) != 3 or parts[0] != 'GET' or parts[2] != 'HTTP/1.1':
            raise ValueError
        target = parts[1]
        if '#' in target or '?' not in target:
            raise ValueError
        path, query = target.split('?', 1)
        if path != self._path:
            raise ValueError
        headers = {}
        for line in lines[1:]:
            name, sep, value = line.partition(':')
            if not sep or not _TOKEN.fullmatch(name) or name.lower() in headers:
                raise ValueError
            if any((ord(c) < 32 and c != '\t') or ord(c) == 127 for c in value):
                raise ValueError
            headers[name.lower()] = value.strip(' \t')
        if headers.get('host') != self._host or any(k in headers for k in ('content-length', 'transfer-encoding', 'expect')):
            raise ValueError
        fields = query.split('&')
        if len(fields) > MAX_QUERY_FIELDS:
            raise ValueError
        params = {}
        for field in fields:
            name, sep, value = field.partition('=')
            if not sep or not name:
                raise ValueError
            decoded = []
            for item in (name, value):
                if _BAD_ESCAPE.search(item):
                    raise ValueError
                item = unquote_to_bytes(item.replace('+', ' ')).decode('utf-8', 'strict')
                if any(ord(c) < 32 or ord(c) == 127 for c in item):
                    raise ValueError
                decoded.append(item)
            name, value = decoded
            if not name or name in params:
                raise ValueError
            params[name] = value
        return params

    def _outcome(self, params):
        state = params.get('state', '').encode('utf-8')
        if not hmac.compare_digest(state, self._state):
            return None
        issuer = params.get('iss')
        if (self._iss_supported and issuer is None) or (issuer is not None and issuer != self._issuer):
            return (None, 'Authorization issuer did not match.')
        code = params.get('code')
        if ('code' in params) == ('error' in params) or not code or len(code.encode('utf-8')) > MAX_CODE_BYTES:
            return (None, 'Authorization callback was not successful.')
        return (code, None)

    async def _handle(self, reader, writer):
        outcome = None
        try:
            async with asyncio.timeout(IO_TIMEOUT):
                try:
                    params = self._parse(await reader.readuntil(b'\r\n\r\n'))
                    outcome = self._outcome(params)
                except (ValueError, UnicodeError, asyncio.LimitOverrunError, asyncio.IncompleteReadError):
                    outcome = None
                if self._closed or self._claimed:
                    outcome = None
                    status = '409 Conflict'
                elif outcome is None:
                    status = '400 Bad Request'
                else:
                    self._claimed = True
                    if self._server is not None:
                        self._server.close()
                    status = '200 OK' if outcome[1] is None else '400 Bad Request'
                body = b'Authorization response received. You may close this window.' if status == '200 OK' else b'Authorization response was not accepted.'
                writer.write((f'HTTP/1.1 {status}\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: {len(body)}\r\nConnection: close\r\nCache-Control: no-store\r\nReferrer-Policy: no-referrer\r\n\r\n').encode('ascii') + body)
                await writer.drain()
        except (TimeoutError, ConnectionError, OSError):
            pass
        finally:
            writer.close()
            # Aborting after drain owns the socket even under cancellation.
            writer.transport.abort()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass
            finally:
                self._writers.discard(writer)
                if not self._closed and outcome is not None and self._result is not None and not self._result.done():
                    self._result.set_result(outcome)

    async def wait(self, timeout: float) -> str:
        if (self._result is None or self._wait_started or self._closed
                or type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 600):
            raise CallbackError('Callback is unavailable.')
        self._wait_started = True
        try:
            try:
                async with asyncio.timeout(timeout):
                    code, error = await asyncio.shield(self._result)
            except TimeoutError:
                raise CallbackError('Authorization callback timed out.') from None
            if error:
                raise CallbackError(error)
            return code
        finally:
            await self.close()

    async def _shutdown(self):
        if self._start_task is not None:
            try:
                self._server = await asyncio.shield(self._start_task)
            except Exception:
                pass
        if self._server is not None:
            self._server.close()
        writers = tuple(self._writers)
        for writer in writers:
            writer.transport.abort()
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
            self._tasks.difference_update(tasks)
        # A task cancelled before its first instruction cannot run its finally.
        # The accept callback's independent writer ownership covers that case.
        if writers:
            await asyncio.gather(*(writer.wait_closed() for writer in writers), return_exceptions=True)
            self._writers.difference_update(writers)
        if self._server is not None:
            await self._server.wait_closed()
        if self._result is not None and not self._result.done():
            self._result.set_result((None, 'Callback was closed.'))

    async def close(self) -> None:
        self._closed = True
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._shutdown())
        cancelled = False
        while True:
            try:
                await asyncio.shield(self._close_task)
                break
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError
