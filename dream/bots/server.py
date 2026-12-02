"""The web server behind the Bots page (DREAM-300): the page, its state and actions, and the live socket.

It is the Studio rule applied to the bot runner: loopback only (not a parameter), a per-process token, and the
browser-side boundary of dream/gui/server.py on every request, so a leaked token is still unusable from a web
page. The page itself is the Phase 0 page served from ``static/`` with its sample script swapped for the live one
(plan D5); the state and the actions come from providers the host wires in (B2, B4), empty until it does.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import secrets
import sqlite3
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import quote

from anyio import CancelScope
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.websockets import WebSocket, WebSocketDisconnect

import dream
from ..core import sandbox_net
from ..gui import server as studio
from ..gui.server import _Boundary, _this_server, from_another_page

STATIC = Path(__file__).with_name("static")
ASSETS = Path(studio.__file__).with_name("static")
MARKER = '<script src="bots-sample.js"></script>\n<script src="bots.js"></script>'
LIVE = '<script src="bots-live.js"></script>'
# A socket hears something at least this often: a ping when no snapshot was due.
PING_SECONDS = 20.0
# Snapshots waiting for one slow page; the oldest goes first when it is full.
QUEUE_SIZE = 64
BODY_LIMIT = 100_000
UPLOAD_LIMIT = 70_000_000  # 50 MiB file plus base64 and the action envelope.
PING = json.dumps({"kind": "ping"})
EMPTY_BRIEF = {"needs": 0, "bots": 0, "running": 0}
UNAUTHORIZED = "Missing or wrong token. Open the Bots page from Dream or run `dream bots open`."


class _BotsBoundary(_Boundary):
    @staticmethod
    def _with_page_headers(scope, send):
        # Only our capability-checked, fixed-code desktop viewer is embeddable.
        # Keep the Bots page and every other served HTML document unframeable.
        if re.fullmatch(r"/api/computer/[A-Za-z0-9_-]+/view/[A-Za-z0-9_-]+/", scope["path"]):
            return _Boundary._with_page_headers({**scope, "path": "/ua/"}, send)
        return _Boundary._with_page_headers(scope, send)


def client_queue() -> asyncio.Queue:
    return asyncio.Queue(maxsize=QUEUE_SIZE)


async def _bounded_json(request: Any) -> dict:
    raw = bytearray()
    if hasattr(request, "stream"):
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > UPLOAD_LIMIT:
                raise ValueError("Upload exceeds 50 MiB.")
    else:
        raw.extend(await request.body())
        if len(raw) > UPLOAD_LIMIT:
            raise ValueError("Upload exceeds 50 MiB.")
    if len(raw) > BODY_LIMIT and b'"file-add"' not in raw[:1024]:
        raise ValueError("Request exceeds 100 KiB.")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Request must be an object.")
    if len(raw) > BODY_LIMIT and data.get("type") != "file-add":
        raise ValueError("Request exceeds 100 KiB.")
    return data


class BotsServer:
    """One Starlette app for the Bots page, on the running event loop."""

    # Not a parameter: binding anything else would publish bots with shell access to the network.
    host = "127.0.0.1"

    def __init__(self, *, state_provider: Callable[[], dict], brief_provider: Callable[[], dict] | None = None,
                 on_act: Callable[[dict], Awaitable[dict] | dict] | None = None, port: int = 0) -> None:
        # Read at each request, so the host can wire them in after the server is up.
        self.state_provider = state_provider
        self.brief_provider = brief_provider
        self.on_act = on_act
        self.signin = None  # Initialized only when the owner opens a sign-in action.
        self.refresh_auth = None
        self.resources_store = None  # Host injects its BotStore; no bound-method introspection.
        self.usage_provider = None  # Host-owned durable observations; injectable for fixtures.
        self.computers = None  # Host-owned membership and agent/human handoff.
        self.port = port
        self.token = secrets.token_urlsafe(32)
        self._clients: dict[WebSocket, asyncio.Queue] = {}
        self._ready = False
        self._server: Any = None
        self._task: asyncio.Task | None = None
        self.app = self._build_app()

    # --- routes ---------------------------------------------------------------

    def _build_app(self) -> Starlette:
        routes = [
            Route("/", self.index),
            Route("/api/state", self._state),
            Route("/api/model-catalog", self._model_catalog, methods=["GET", "POST"]),
            Route("/api/files", self._files),
            Route("/api/file", self._file),
            Route("/api/artifacts", self._artifacts),
            Route("/api/artifact", self._artifact),
            Route("/api/usage", self._usage),
            Route("/api/act", self._act, methods=["POST"]),
            Route("/api/computer/{bot_id}", self._computer, methods=["POST"]),
            Route("/api/computer/{bot_id}/screen", self._computer_screen),
            Route("/api/computer/{bot_id}/view/{capability}/", self._computer_viewer),
            WebSocketRoute("/api/computer/{bot_id}/ws", self._computer_socket),
            WebSocketRoute("/ws", self._websocket),
            Mount("/assets", StaticFiles(directory=ASSETS)),
            Mount("/", StaticFiles(directory=STATIC)),
        ]
        return Starlette(routes=routes, middleware=[Middleware(_BotsBoundary)])

    def authorized(self, request: Any, *, query: bool = False) -> bool:
        """The X-Dream-Token header. ``query`` admits ``?token=`` too, only for the GET routes a link reaches, and
        only from this page or from no page; a write never takes the token from a URL (the Studio rule)."""
        supplied = request.headers.get("x-dream-token")
        if not supplied and query and from_another_page(request.headers, _this_server(request.scope)) is None:
            supplied = request.query_params.get("token")
        return secrets.compare_digest(supplied or "", self.token)

    async def index(self, request: Any) -> Response:
        try:
            template = (STATIC / "bots.html").read_text(encoding="utf-8")
        except OSError:
            return JSONResponse({"error": "the Bots page is missing; dream/bots/static/bots.html was not found"},
                                status_code=500)
        if template.count(MARKER) != 1:
            return JSONResponse({"error": "page template changed; the Bots page needs bots-sample.js and bots.js "
                                          "in bots.html"}, status_code=500)
        # The page headers (no referrer, no framing) come from the boundary middleware.
        return Response(template.replace(MARKER, LIVE), media_type="text/html")

    async def _state(self, request: Any) -> Response:
        if not self.authorized(request):
            return JSONResponse({"error": UNAUTHORIZED}, status_code=401)
        if request.query_params.get("brief") == "1":
            data = self.brief_provider() if self.brief_provider is not None else dict(EMPTY_BRIEF)
        else:
            data = self.state_provider()
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    async def _model_catalog(self, request: Any) -> Response:
        if not self.authorized(request):
            return JSONResponse({'error': UNAUTHORIZED}, status_code=401)
        from ..core.model_picker import respond
        return await respond(request)

    async def _act(self, request: Any) -> Response:
        if not self.authorized(request):
            return JSONResponse({"error": UNAUTHORIZED}, status_code=401)
        if self.on_act is None:
            return JSONResponse({"error": "Bots is still starting. Try again in a moment."}, status_code=503)
        try:
            body = await _bounded_json(request)
            if body.get("type") in {"signin-start", "signin-status", "signin-submit", "signin-cancel", "signin-refresh", "signout"}:
                result = self._signin_action(body)
            else:
                result = self.on_act(body)
            if inspect.isawaitable(result):
                result = await result
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True, **(result or {})})

    async def _computer(self, request: Any) -> Response:
        from .computers import ComputerConflict
        from .computer_runtime import ComputerError
        headers = {"Cache-Control": "no-store"}
        if not self.authorized(request):
            return JSONResponse({"error": UNAUTHORIZED}, status_code=401, headers=headers)
        if self.computers is None:
            return JSONResponse({"error": "Computers are still starting. Try again shortly."},
                                status_code=503, headers=headers)
        try:
            raw = bytearray()
            async with asyncio.timeout(35):
                async for chunk in request.stream():
                    raw.extend(chunk)
                    if len(raw) > 6_000_000:
                        raise ValueError("Computer uploads must be at most 4 MiB.")
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError("Computer action must be an object.")
            if len(raw) > BODY_LIMIT and payload.get("op") != "write":
                raise ValueError("Computer action exceeds 100 KiB.")
            data = await self.computers.action(request.path_params["bot_id"], payload)
            if payload.get("op") == "session":
                data["viewer"] = (f"/api/computer/{quote(request.path_params['bot_id'], safe='')}/view/"
                                  f"{quote(data['capability'], safe='')}/")
            return JSONResponse(data, headers=headers)
        except ComputerConflict as exc:
            return JSONResponse({"error": str(exc)}, status_code=409, headers=headers)
        except (ValueError, UnicodeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400, headers=headers)
        except ComputerError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503, headers=headers)
        except (OSError, RuntimeError, TimeoutError):
            logging.getLogger(__name__).warning("Computer operation failed; no automatic retry was made.")
            return JSONResponse({"error": "The computer operation could not finish. Check its state before retrying."},
                                status_code=503, headers=headers)

    async def _computer_viewer(self, request):
        from .computer_proxy import viewer
        return await viewer(self, request)

    async def _computer_socket(self, websocket):
        from .computer_proxy import socket
        return await socket(self, websocket)

    async def _computer_screen(self, request: Any) -> Response:
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        if not self.authorized(request):
            return JSONResponse({"error": UNAUTHORIZED}, status_code=401, headers=headers)
        if self.computers is None:
            return JSONResponse({"error": "Computers are still starting."}, status_code=503, headers=headers)
        try:
            data = await self.computers.screen(request.path_params["bot_id"],
                                               request.query_params.get("capability"))
            return Response(data, media_type="image/png", headers=headers)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400, headers=headers)
        except (OSError, RuntimeError, TimeoutError):
            return JSONResponse({"error": "The screen could not be read. Reopen this computer."},
                                status_code=503, headers=headers)

    async def _resource(self, request: Any, *, listing: bool) -> Response:
        from . import resources
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                   "Content-Security-Policy": "sandbox; default-src 'none'"}
        if not self.authorized(request):
            return JSONResponse({"error": UNAUTHORIZED}, status_code=401, headers=headers)
        if from_another_page(request.headers, _this_server(request.scope)) is not None:
            return JSONResponse({"error": "Open this file from the Bots page."}, status_code=403, headers=headers)
        if self.resources_store is None:
            return JSONResponse({"error": "Bots is still starting. Try again in a moment."},
                                status_code=503, headers=headers)
        try:
            # Opening and reading bounded files can involve disk IO; do not stall bot turns.
            bot = await asyncio.to_thread(resources.resource_bot, self.resources_store, request.query_params.get("bot"))
            if listing:
                data = await asyncio.to_thread(resources.list_files, bot)
            else:
                download = request.query_params.get("download") == "1"
                data = await asyncio.to_thread(resources.read_file, bot, request.query_params.get("area"),
                                               request.query_params.get("path"), download=download)
                if download:
                    row, content = data
                    headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(row["name"], safe="")
                    return Response(content, media_type="application/octet-stream", headers=headers)
            return JSONResponse(data, headers=headers)
        except (FileNotFoundError, KeyError):
            return JSONResponse({"error": "That bot or file no longer exists."}, status_code=404, headers=headers)
        except (OSError, ValueError):
            return JSONResponse({"error": "That file is protected, invalid, or exceeds the size limit."},
                                status_code=400, headers=headers)

    async def _files(self, request: Any) -> Response:
        return await self._resource(request, listing=True)

    async def _file(self, request: Any) -> Response:
        return await self._resource(request, listing=False)

    async def _artifact_data(self, request, *, listing):
        from . import artifacts, resources
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                   "Content-Security-Policy": "sandbox; default-src 'none'"}
        if not self.authorized(request):
            return JSONResponse({"error": UNAUTHORIZED}, status_code=401, headers=headers)
        if from_another_page(request.headers, _this_server(request.scope)) is not None:
            return JSONResponse({"error": "Open artifacts from the Bots page."}, status_code=403, headers=headers)
        if self.resources_store is None:
            return JSONResponse({"error": "Bots is still starting. Try again shortly."}, status_code=503, headers=headers)
        try:
            if listing:
                data = await asyncio.to_thread(artifacts.list_artifacts, self.resources_store)
            else:
                bot = await asyncio.to_thread(resources.resource_bot, self.resources_store, request.query_params.get("bot"))
                data = await asyncio.to_thread(artifacts.read_artifact, bot, request.query_params.get("path"))
            return JSONResponse(data, headers=headers)
        except (FileNotFoundError, KeyError):
            return JSONResponse({"error": "That bot or artifact no longer exists."}, status_code=404, headers=headers)
        except (OSError, ValueError):
            return JSONResponse({"error": "That artifact is protected, invalid, or unavailable."}, status_code=400, headers=headers)

    async def _artifacts(self, request):
        return await self._artifact_data(request, listing=True)

    async def _artifact(self, request):
        return await self._artifact_data(request, listing=False)

    async def _usage(self, request):
        headers = {"Cache-Control": "no-store"}
        if not self.authorized(request):
            return JSONResponse({"error": UNAUTHORIZED}, status_code=401, headers=headers)
        if from_another_page(request.headers, _this_server(request.scope)) is not None:
            return JSONResponse({"error": "Open usage from the Bots page."}, status_code=403, headers=headers)
        if self.usage_provider is None:
            return JSONResponse({"error": "Usage observations are unavailable."}, status_code=503, headers=headers)
        try:
            data = await asyncio.to_thread(self.usage_provider)
            return JSONResponse(data, headers=headers)
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            return JSONResponse({"error": "Usage observations could not be read. Existing data was left unchanged."},
                                status_code=503, headers=headers)

    async def _signin_action(self, body: dict) -> dict:
        from ..core.signin import FLOWS, GOOGLE, GOOGLE_MANAGED, flow_for, resolve_provider
        from ..core.signin.manager import SignIn
        from ..core.signin.oauth import plain_error
        from ..core.signin.store import default_store
        payload = body.get("p", {})
        if not isinstance(payload, dict):
            raise ValueError("Invalid sign-in action.")
        kind = body["type"]
        if kind == 'signin-refresh':
            if set(body) - {'type', 'p', 'sel'} or set(payload) != {'engine'} or payload['engine'] != 'codex':
                raise ValueError('Choose ChatGPT to refresh its sign-in.')
        if kind in ('signin-start', 'signout'):
            # DREAM-834: Gemini signs in inside Google's own Antigravity program. Refused before any sign-in
            # manager, flow, keyring or request; an unknown name is left to the existing answer below.
            try:
                named = resolve_provider(payload.get("engine"))
            except ValueError:
                named = None
            if named == GOOGLE:
                raise ValueError(GOOGLE_MANAGED)
        if self.signin is None:
            self.signin = SignIn(default_store(), {name: flow_for(name) for name in FLOWS})
        try:
            if kind == 'signin-refresh':
                try:
                    return await self.signin.refresh('codex')
                finally:
                    # A terminal refresh refusal can retire the saved entry.
                    if self.refresh_auth is not None:
                        await self.refresh_auth()
            if kind == "signin-start":
                provider = resolve_provider(payload.get("engine"))
                return await self.signin.start(provider, method=payload.get("method"))
            if kind == "signin-status":
                result = self.signin.status(payload.get("id"))
                if result.get("state") == "connected" and self.refresh_auth is not None:
                    await self.refresh_auth()
                return result
            if kind == "signin-submit":
                await self.signin.submit(payload.get("id"), payload.get("text", ""))
            elif kind == "signin-cancel":
                await self.signin.cancel(payload.get("id"))
            elif kind == "signout":
                await self.signin.sign_out(resolve_provider(payload.get("engine")))
                if self.refresh_auth is not None:
                    await self.refresh_auth()
        except Exception as exc:
            raise ValueError(plain_error(exc, "provider")) from None
        return {}

    async def _websocket(self, ws: WebSocket) -> None:
        supplied = ws.query_params.get("token") or ""
        if not secrets.compare_digest(supplied, self.token):
            await ws.close(code=4401)
            return
        await ws.accept()
        queue = client_queue()
        self._clients[ws] = queue
        tasks: list[asyncio.Task] = []
        cancelled: asyncio.CancelledError | None = None
        failures: list[BaseException] = []
        try:
            await ws.send_text(json.dumps({"kind": "hello",
                                           "data": {"runner": {"pid": os.getpid(), "version": dream.__version__}}}))
            await ws.send_text(json.dumps({"kind": "snapshot", "data": self.state_provider()}))

            async def send_queued() -> None:
                while True:
                    try:
                        message = await asyncio.wait_for(queue.get(), PING_SECONDS)
                    except asyncio.TimeoutError:
                        message = PING
                    await ws.send_text(message)

            async def receive_disconnect() -> None:
                # ASGI delivers an idle close only through receive().
                while (await ws.receive())["type"] != "websocket.disconnect":
                    pass

            tasks = [asyncio.create_task(send_queued()), asyncio.create_task(receive_disconnect())]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except (WebSocketDisconnect, RuntimeError):
            pass  # the page closed during the opening replay
        except asyncio.CancelledError as exc:
            cancelled = exc
        except BaseException as exc:
            failures.append(exc)
        finally:
            # Join both workers whatever cancelled the handler: a socket must never leave a sender behind. A worker's
            # own failure is raised below, so the server logs it instead of dropping the page silently (the Studio
            # block, dream/gui/server.py).
            try:
                # AnyIO cancels again at each checkpoint and a direct Task.cancel() bypasses its shield: keep joining
                # the same protected gather through either, keeping the first reason.
                with CancelScope(shield=True):
                    finished = {task for task in tasks if task.done()}
                    for task in tasks:
                        if task not in finished:
                            task.cancel()
                    settled = asyncio.gather(*tasks, return_exceptions=True)
                    while not settled.done():
                        try:
                            await asyncio.shield(settled)
                        except asyncio.CancelledError as exc:
                            if cancelled is None:
                                cancelled = exc
                    for task, result in zip(tasks, settled.result()):
                        if not isinstance(result, BaseException) or isinstance(result, asyncio.CancelledError):
                            continue
                        if task in finished and isinstance(result, (WebSocketDisconnect, RuntimeError)):
                            continue  # the page closed: the ordinary end of a send or a receive
                        failures.append(result)
            finally:
                self._clients.pop(ws, None)
        if cancelled is not None:
            failures.insert(0, cancelled)
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise BaseExceptionGroup("WebSocket handler and worker failures", failures)

    def push(self, snapshot: dict) -> None:
        """Queue a snapshot for every connected page; a page that cannot keep up loses the oldest ones. Serialized
        once, here: a snapshot json cannot encode fails in the caller, not inside every socket's sender."""
        message = json.dumps({"kind": "snapshot", "data": snapshot})
        for queue in list(self._clients.values()):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(message)

    @property
    def client_count(self) -> int:
        return len(self._clients)

    # --- lifecycle ------------------------------------------------------------

    @property
    def url(self) -> str:
        # The token travels in the fragment: never sent to a server, never in a Referer.
        return f"http://{self.host}:{self.port}/#token={self.token}"

    async def start(self, *, timeout: float = 3.0) -> str:
        """Bring the server up on the current event loop and return its URL."""
        import uvicorn

        if self._ready:
            return self.url
        if self._task is not None:
            raise RuntimeError("the Bots server is already starting or needs to be stopped")
        config = uvicorn.Config(self.app, host=self.host, port=self.port, log_level="warning", access_log=False)
        self._server = uvicorn.Server(config)
        # A guest on the runner's loop: it must not take the signals the runner handles itself.
        self._server.install_signal_handlers = lambda: None
        self._server.capture_signals = nullcontext

        async def serve() -> None:
            try:
                await self._server.serve()
            except SystemExit as exc:
                # Uvicorn exits on a bind failure; as a task it must never end the loop.
                raise RuntimeError(f"the Bots server exited during startup ({exc.code})") from exc

        self._task = asyncio.create_task(serve())
        self._task.add_done_callback(self._server_finished)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        try:
            while True:
                if self._task.done():
                    self._task.result()  # observe the actual startup exception
                    raise RuntimeError("the Bots server exited before becoming ready")
                servers = getattr(self._server, "servers", None)
                if getattr(self._server, "started", False) and servers:
                    socks = getattr(servers[0], "sockets", None)
                    if socks:
                        # Wait for the socket, so `port=0` is a real port before anyone is told the URL.
                        self.port = socks[0].getsockname()[1]
                        self._ready = True
                        # One of Dream's own listeners: the controlled browser refuses it by name.
                        sandbox_net.OWN_SERVICES[self.port] = "Bots"
                        return self.url
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError(f"the Bots server did not become ready within {timeout:g}s")
                await asyncio.sleep(min(0.01, remaining))
        except BaseException:
            self._task.cancel()
            await self.stop()
            raise

    def _server_finished(self, task: asyncio.Task) -> None:
        self._ready = False
        if sandbox_net.OWN_SERVICES.get(self.port) == "Bots":
            del sandbox_net.OWN_SERVICES[self.port]
        if not task.cancelled():
            exc = task.exception()  # never leave an unobserved task failure
            if exc is not None:
                logging.getLogger(__name__).warning("the Bots server stopped: %s: %s", type(exc).__name__, exc)

    async def stop(self) -> None:
        """Shut the server down. Bounded: a page holding a socket open must not stall the runner's exit."""
        self._ready = False
        if self.signin is not None:
            await self.signin.close()
            self.signin = None
        if sandbox_net.OWN_SERVICES.get(self.port) == "Bots":
            del sandbox_net.OWN_SERVICES[self.port]
        if self._server is not None:
            self._server.should_exit = True
        task = self._task
        self._task = None
        if task is None:
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=3.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            task.cancel()  # a wedged connection loses; the runner leaves on time
        except Exception:
            pass
        finally:
            await asyncio.gather(task, return_exceptions=True)
            # A cancelled startup or shutdown may not reach Uvicorn's socket close.
            for server in getattr(self._server, "servers", ()):
                server.close()
            self._server = None
