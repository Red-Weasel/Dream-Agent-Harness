"""Opt-in private inference bytes and events, before presentation/translation.

Capture failures warn without changing HTTP delivery. Nothing drains a stream in
advance, records headers/queries, retries requests, or uses a global ToolContext.
Request bodies may contain sensitive conversation data: this is deliberately a
local, owner-only diagnostic archive, disabled unless explicitly enabled.
"""
from __future__ import annotations

import time
import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import stat
import sys
import uuid
import weakref

import httpx

from .. import config

_LOG = logging.getLogger(__name__)
_EXTENSION = "dream.private_raw_capture"
_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | _FLAGS


def _warn(error: Exception) -> None:
    # Never put exceptions' text (possibly credentials or private paths) in logs.
    try:
        _LOG.warning("Private raw trace capture failed (%s); model delivery is unchanged.", type(error).__name__)
    except Exception:
        pass  # A broken log sink must not turn diagnostic failure into inference failure.


def _stamp() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def _absolute_directory(path: Path):
    """Pin each component, including workspace ancestors; reject all symlinks."""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("An absolute workspace is required")
    fd = os.open(path.anchor, _DIR_FLAGS)
    try:
        for part in path.parts[1:]:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _private(info, *, directory=False):
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    mode = 0o700 if directory else 0o600
    if (not expected(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != mode or (not directory and info.st_nlink != 1)):
        raise PermissionError("Raw trace storage must be private and unlinked")


# DREAM-571: (data dir, the preference file's stat signature) -> the answer it gave. Every streamed piece of text
# asked; opening each folder of the data directory for each one cost about a second per 100,000 pieces. One
# stat decides whether the file changed; a change is still seen by the very next call.
_PREFERENCE: tuple[str, tuple | None, bool, float] | None = None
# DREAM-585: the remembered answer is read again in full at least this often, so a change the quick look cannot
# see (a folder above the file becoming a link, which the full reader refuses) is noticed within it.
_PREFERENCE_SECONDS = 2.0


def _enabled() -> bool:
    global _PREFERENCE
    if os.environ.get("DREAM_RAW_TRACE") == "1":
        return True
    root = str(config.DATA_DIR)
    try:
        # DREAM-582: the file itself, never what a link points at, and everything the full reader's safety
        # check looks at -- a file that becomes a link, gains a second name or changes owner is read again.
        info = os.lstat(os.path.join(root, "raw-trace.json"))
        signature: tuple | None = (info.st_ino, info.st_dev, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
                                   info.st_mode, info.st_nlink, info.st_uid, info.st_gid)
    except OSError:
        signature = None
    known = _PREFERENCE
    now = time.monotonic()
    if (known is not None and known[0] == root and known[1] == signature
            and now - known[3] < _PREFERENCE_SECONDS):
        return known[2]
    _PREFERENCE = None                      # a full read that raises leaves nothing remembered
    answer = _read_preference()
    _PREFERENCE = (root, signature, answer, now)
    return answer


def _read_preference() -> bool:
    try:
        with _absolute_directory(Path(config.DATA_DIR)) as directory:
            fd = os.open("raw-trace.json", os.O_RDONLY | _FLAGS, dir_fd=directory)
            try:
                info = os.fstat(fd)
                _private(info)
                if info.st_size > 65536:
                    raise ValueError("Invalid raw trace preference")
                body = os.read(fd, 65537)
            finally:
                os.close(fd)
        value = json.loads(body)
        return isinstance(value, dict) and value.get("enabled") is True
    except FileNotFoundError:
        return False


def _session(context) -> str:
    value = getattr(context, "session_id", None)
    if not isinstance(value, str) or not value:
        raise ValueError("An explicit session is required")
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}", value):
        return value
    return "session-" + hashlib.sha256(value.encode()).hexdigest()


@contextmanager
def _directory(context):
    workspace = Path(context.workspace)
    session = _session(context)
    with _absolute_directory(workspace) as root:
        fd = os.dup(root)
        try:
            for name in (".dream", "raw", session):
                try:
                    os.mkdir(name, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(name, _DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
                info = os.fstat(fd)
                if name == ".dream":
                    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o022:
                        raise PermissionError("Raw trace parent must be owner-controlled")
                else:
                    _private(info, directory=True)
                if name == "raw":
                    _ensure_ignore(fd)
            yield fd
        finally:
            os.close(fd)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        wrote = os.write(fd, view)
        if wrote <= 0:
            raise OSError("Raw trace write did not advance")
        view = view[wrote:]


def _ensure_ignore(directory):
    """Keep private traces out of ordinary Git staging in any workspace."""
    try:
        fd = os.open(".gitignore", os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FLAGS, 0o600, dir_fd=directory)
    except FileExistsError:
        fd = os.open(".gitignore", os.O_RDONLY | _FLAGS, dir_fd=directory)
        try:
            _private(os.fstat(fd))
            if os.read(fd, 3) != b"*\n":
                raise PermissionError("Raw trace ignore rule is not private and exact")
        finally:
            os.close(fd)
    else:
        try:
            _private(os.fstat(fd))
            _write_all(fd, b"*\n")
        finally:
            os.close(fd)


def _json(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def _worker():
    # The backend is already loaded for its workers. Do not import it here or
    # create another runtime; capture only identity from this task's ContextVar.
    module = sys.modules.get("dream.core.backends.openai_compat")
    activity = getattr(module, "_AGENT_ACTIVITY", None)
    current = activity.get() if activity is not None else None
    if isinstance(current, dict):
        return {key: current[key] for key in ("run_id", "agent", "model") if key in current}
    return None


def _file_identity(info):
    # Inodes can be immediately reused after unlink; include the observed content
    # generation rather than trusting device/inode alone across reopenings.
    return (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size)


def _close_pins(pins):
    for fd in list(pins.values()):
        try:
            os.close(fd)
        except OSError:
            pass
    pins.clear()


class _Capture:
    def __init__(self, context, body: bytes, provider, endpoint, model=None):
        # Freeze attribution now: the response may be consumed under a different
        # binding or after the owner's mutable context changes workspace/session.
        from types import SimpleNamespace
        self.context = SimpleNamespace(workspace=Path(context.workspace), session_id=context.session_id)
        self.identity = uuid.uuid4().hex
        self.inodes = {}
        self.failed = False
        self.finished = False
        self.meta = {"id": self.identity, "created_at": _stamp(), "status": "pending_response",
                     "provider": provider, "endpoint": endpoint, "model": model,
                     "session_id": context.session_id, "request_bytes": len(body),
                     "response_bytes": 0, "saved_response_bytes": 0, "capture_complete": False,
                     "worker": _worker()}
        self._pins = {}
        # Pins prevent inode reuse even on coarse-timestamp filesystems. The
        # finalizer does not retain self and covers requests without headers.
        self._finalizer = weakref.finalize(self, _close_pins, self._pins)
        try:
            with _directory(self.context) as directory:
                self._pins["directory"] = os.dup(directory)
                for suffix, content in (("request.json", body), ("response.bin", b""), ("meta.json", _json(self.meta))):
                    fd = os.open(self.identity + "." + suffix, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FLAGS,
                                 0o600, dir_fd=directory)
                    try:
                        info = os.fstat(fd)
                        _private(info)
                        self._pins[suffix] = os.dup(fd)
                        _write_all(fd, content)
                        self.inodes[suffix] = _file_identity(os.fstat(fd))
                    finally:
                        os.close(fd)
        except BaseException:
            self._finalizer()
            raise

    def _write(self, suffix, content, *, append=False):
        with _directory(self.context) as directory:
            info = os.fstat(directory)
            pinned = os.fstat(self._pins["directory"])
            if (info.st_dev, info.st_ino) != (pinned.st_dev, pinned.st_ino):
                raise PermissionError("Raw trace directory changed")
            fd = os.open(self.identity + "." + suffix, os.O_WRONLY | _FLAGS | (os.O_APPEND if append else 0),
                         dir_fd=directory)
            try:
                info = os.fstat(fd)
                _private(info)
                pinned = os.fstat(self._pins[suffix])
                if ((info.st_dev, info.st_ino) != (pinned.st_dev, pinned.st_ino)
                        or _file_identity(info) != self.inodes[suffix]):
                    raise PermissionError("Raw trace file changed")
                if not append:
                    os.ftruncate(fd, 0)
                _write_all(fd, content)
                self.inodes[suffix] = _file_identity(os.fstat(fd))
            finally:
                os.close(fd)

    def _failure(self, error):
        if not self.failed:
            _warn(error)
        self.failed = True
        self.meta["capture_error"] = type(error).__name__

    def metadata(self):
        try:
            self._write("meta.json", _json(self.meta))
        except Exception as error:
            self._failure(error)

    def chunk(self, data):
        self.meta["response_bytes"] += len(data)
        if self.failed:
            return
        try:
            self._write("response.bin", data, append=True)
            self.meta["saved_response_bytes"] += len(data)
        except Exception as error:
            self._failure(error)

    def finish(self, status, error=None):
        if self.finished:
            return
        self.finished = True
        self.meta.update(status=status, finished_at=_stamp(), capture_complete=status == "complete" and not self.failed)
        if error is not None:
            self.meta["error_type"] = type(error).__name__
        try:
            self.metadata()
        finally:
            self._finalizer()


class _Tee(httpx.AsyncByteStream):
    def __init__(self, stream, capture):
        self.stream, self.capture = stream, capture

    async def __aiter__(self):
        try:
            async for data in self.stream:
                self.capture.chunk(data)
                yield data
        except BaseException as error:
            self.capture.finish("interrupted" if isinstance(error, (asyncio.CancelledError, GeneratorExit)) else "error", error)
            raise
        else:
            self.capture.finish("complete")

    async def aclose(self):
        try:
            await self.stream.aclose()
        except BaseException as error:
            self.capture.finish("error", error)
            raise
        finally:
            self.capture.finish("interrupted")


def _endpoint(request):
    if request.method != "POST":
        return None
    path = request.url.path
    if re.search(r"(?:^|/)(?:oauth|token|auth|signin|authorize)(?:/|$)", path, re.I):
        return None
    match = re.search(r"(?:^|/)(chat/completions|responses|messages)/?$", path)
    if match:
        return match.group(1)
    match = re.search(r"[:/](generateContent|streamGenerateContent)$", path)
    return match.group(1) if match else None


def install_http_capture(client: httpx.AsyncClient, *, provider: str | None = None) -> httpx.AsyncClient:
    """Install once; resolve the explicit ToolContext at each inference request.

    A request that never receives headers remains `pending_response`; HTTP hooks
    cannot observe send exceptions. This is evidence of a missing response, not
    proof that the provider accepted work. No send method is replaced.
    """
    if getattr(client, "_dream_raw_trace_installed", False):
        return client
    hooks = getattr(client, "event_hooks", None)
    if not (isinstance(hooks, dict) and isinstance(hooks.get("request"), list)
            and isinstance(hooks.get("response"), list)):
        # DREAM-540: a client without httpx's event hooks (a stand-in, an embedder's own) cannot be traced.
        # Tracing is evidence, never a condition of making the request: it is left as it is.
        return client

    async def request_hook(request):
        # Redirects/reused Requests inherit extensions; never carry an earlier
        # inference capture into auth traffic, another session, or an off state.
        request.extensions.pop(_EXTENSION, None)
        try:
            from ..tools.context import bound_context
            context = bound_context()
            endpoint = _endpoint(request)
            if context is None or endpoint is None or not _enabled():
                return
            body = request.content  # Never consume a streaming upload in advance.
            payload = json.loads(body)
            if not isinstance(payload, dict):
                return
            inner = payload.get("request")
            model = payload.get("model") or (inner.get("model") if isinstance(inner, dict) else None)
            if model is None and endpoint in {"generateContent", "streamGenerateContent"}:
                selected = re.search(r"/models/([^/:]+):(?:streamGenerateContent|generateContent)$", request.url.path)
                if selected:
                    model = selected.group(1)
            request.extensions[_EXTENSION] = _Capture(context, body, provider, endpoint, model)
        except Exception as error:
            _warn(error)

    async def response_hook(response):
        capture = response.request.extensions.get(_EXTENSION)
        if not isinstance(capture, _Capture):
            return
        try:
            capture.meta.update(status="streaming", http_status=response.status_code)
            capture.metadata()
            if response.is_stream_consumed:
                capture.chunk(response.content)
                capture.finish("complete")
            else:
                response.stream = _Tee(response.stream, capture)
        except Exception as error:
            capture._failure(error)

    client.event_hooks["request"].append(request_hook)
    client.event_hooks["response"].append(response_hook)
    client._dream_raw_trace_installed = True
    return client


def append_event(context, kind, data) -> None:
    """Append every JSON field, or warn on failure; never silently truncate.

    The caller supplies its owning ToolContext explicitly. This does not consult
    the legacy global context or infer a workspace from the current directory.
    """
    try:
        if context is None or not _enabled():
            return
        import fcntl
        record = _json({"at": _stamp(), "kind": kind, "data": data, "worker": _worker()}) + b"\n"
        with _directory(context) as directory:
            fd = os.open("events.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT | _FLAGS, 0o600, dir_fd=directory)
            try:
                _private(os.fstat(fd))
                # Never let diagnostics block a model behind another process's lock.
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                _write_all(fd, record)
            finally:
                os.close(fd)
    except Exception as error:
        _warn(error)
