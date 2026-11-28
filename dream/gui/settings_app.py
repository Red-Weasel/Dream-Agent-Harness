"""Home and Settings before a conversation, without an Engine lifecycle.

The native window explicitly owns this child process and its private address
file. Only settings writes and read-only settings/analytics routes are served.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
from pathlib import Path
import signal
import stat
import tempfile

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from ..core import settings
from . import settings_panel
from .bus import EventBus
from .server import StudioServer

_ALLOWED = {'/', '/assets', '/ws', '/api/session', '/api/runtime', '/api/control',
            '/api/accounts', '/api/analytics', '/api/extensions', '/api/extensions/{identifier:path}/source'}


class SettingsServer(StudioServer):
    """Reuse Studio authentication and static UI, expose no launch routes."""
    def __init__(self, workspace, *, startup=False):
        self.settings_workspace = Path(workspace).expanduser().resolve(strict=True)
        if not self.settings_workspace.is_dir():
            raise ValueError('Choose an existing workspace directory')
        self._settings_startup_id = "startup:" + secrets.token_hex(16)
        settings.set_workspace(self.settings_workspace)
        super().__init__(EventBus(), session={
            'session_id': None, 'workspace': str(self.settings_workspace), 'provider': '', 'model': '',
            'settings_only': not startup, 'startup_only': startup,
            'vision': {'state': 'unreported', 'enabled': False,
                                            'source': 'No active conversation'}},
            runtime=lambda: {'available': False, 'active': False, 'settings_only': True,
                             'warning': 'No active conversation. Saved settings apply when a conversation starts.'})
        # This is a separate window-owned helper, never the active Studio identity.
        self._discovery.path = None
        self.app.router.routes = [route for route in self.app.router.routes
                                  if getattr(route, 'path', None) in _ALLOWED]

    async def _start_pages(self):
        # No workspace file-serving listener is needed by Settings.
        pass

    def settings_action(self, payload):
        if not isinstance(payload, dict):
            raise ValueError('Expected a settings action object')
        captured_workspace = self.settings_workspace
        session_id = self._settings_startup_id
        with settings.bind_workspace(captured_workspace):
            action = payload.get('action')
            if action == 'settings_get':
                if set(payload) != {'action'}:
                    raise ValueError('Unknown settings request fields')
                saved = None
            elif action == 'settings_save':
                settings.validate_save_identity(payload, workspace=captured_workspace, session_id=session_id)
                saved = settings_panel.save(payload['key'], payload['value'], scope=payload.get('scope', 'global'))
            elif action == 'profile':
                saved = settings_panel.save_profile(payload)
            else:
                raise ValueError('Start a conversation to use runtime or agent controls')
            view = settings_panel.view(provider='machx', model=None, include_engine_layout=False)
        view.update(workspace=str(captured_workspace), session_id=session_id, settings_session_kind='startup',
                    session_active=False,
                    notice='No active conversation. Saved settings apply when a conversation starts.')
        return {**saved, 'settings': view} if saved is not None else view

    async def _control(self, request):
        headers = {'Cache-Control': 'no-store'}
        if not self._authorized(request):
            return JSONResponse({'error': 'unauthorized'}, status_code=401, headers=headers)
        origin = request.headers.get('origin')
        if origin and origin.rstrip('/') != str(request.base_url).rstrip('/'):
            return JSONResponse({'error': 'origin does not match this Settings window'}, status_code=403, headers=headers)
        try:
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > 32768:
                    return JSONResponse({'error': 'Settings request is too large'}, status_code=413, headers=headers)
            result = await run_in_threadpool(self.settings_action, json.loads(body))
            return JSONResponse({'ok': True, 'result': result}, headers=headers)
        except (ValueError, TypeError, KeyError, OSError) as exc:
            return JSONResponse({'error': str(exc)}, status_code=400, headers=headers)


def publish_address(path: Path, server: StudioServer) -> dict:
    parent = path.parent.stat()
    if parent.st_uid != os.getuid() or stat.S_IMODE(parent.st_mode) & 0o077:
        raise ValueError('The Settings address directory must be private to its owner')
    payload = {'url': server.url.split('#', 1)[0].rstrip('/'), 'token': server.token, 'pid': os.getpid()}
    fd, temporary = tempfile.mkstemp(prefix='.settings-address-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(payload, stream)
            stream.flush()
            os.fsync(stream.fileno())
        # Atomic publication with no overwrite of another child's discovery file.
        os.link(temporary, path)
    finally:
        os.unlink(temporary)
    return payload


def clear_address(path: Path, expected: dict):
    try:
        with path.open('rb') as stream:
            raw = stream.read(8193)
        if len(raw) <= 8192 and json.loads(raw) == expected:
            path.unlink()
    except (ValueError, OSError):
        pass


async def serve(address: Path, workspace: Path, *, startup=False):
    server = SettingsServer(workspace, startup=startup)
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stopped.set)
    published = None
    waiter = None
    try:
        await server.start()
        published = publish_address(address, server)
        waiter = asyncio.create_task(stopped.wait())
        await asyncio.wait([waiter, server._task], return_when=asyncio.FIRST_COMPLETED)
    finally:
        if waiter is not None:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
        await server.stop()
        if published is not None:
            clear_address(address, published)
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(signum)


def main():
    parser = argparse.ArgumentParser(description='Open Dream settings without starting a conversation')
    parser.add_argument('--address', required=True, type=Path)
    parser.add_argument('--workspace', required=True, type=Path)
    parser.add_argument('--startup', action='store_true', help='Show model-free Home, Chat and Settings')
    args = parser.parse_args()
    try:
        # DREAM-456: a window that is killed cannot stop this server, and five were left running in three days.
        # The kernel now ends it with its window (PR_SET_PDEATHSIG, SIGTERM).
        import ctypes
        owner = os.getppid()
        ctypes.CDLL(None, use_errno=True).prctl(1, int(signal.SIGTERM), 0, 0, 0)
        if os.getppid() != owner:
            return
    except Exception:
        pass
    asyncio.run(serve(args.address, args.workspace, startup=args.startup))


if __name__ == '__main__':
    main()
