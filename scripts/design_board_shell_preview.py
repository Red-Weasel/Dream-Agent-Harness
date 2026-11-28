"""Shipped Dream frontend over a deliberately inert, isolated preview transport."""
from __future__ import annotations

import hmac
import json
import mimetypes
from pathlib import Path
import re

from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocketDisconnect

PUBLIC_SUFFIXES = {'.js', '.css', '.png', '.jpg', '.jpeg', '.webp', '.svg', '.ico', '.woff', '.woff2', '.ttf'}


def public_assets(static: Path) -> dict[str, Path]:
    """Freeze the public manifest. Neither symlinks nor arbitrary paths are served."""
    base = static.resolve(strict=True)
    return {path.relative_to(base).as_posix(): path for path in base.rglob('*')
            if path.suffix.lower() in PUBLIC_SUFFIXES and path.is_file()
            and not any(part.is_symlink() for part in [path, *path.parents])
            and path.resolve().is_relative_to(base)}


BOOT = r'''
(() => {
  const banner = document.createElement('div');
  banner.id = 'design-preview-banner'; banner.setAttribute('role','status');
  banner.textContent = 'Design preview · Sample conversation · No model running · Edits save to your separate preview board';
  document.body.prepend(banner);
  const notice = () => { banner.textContent = 'Preview only. Your draft is kept; prompts and account or runtime changes are disabled.'; };
  const blocked = '#send,#stop,#steer,#fresh-start,#attach,#chat-mode,#dream-controls-open,#dream-effort,#dream-vision,[id^="dream-frontier-"],#dream-nav-settings,#studio-settings';
  document.addEventListener('click', event => {
    if(event.target.closest?.(blocked)) { event.preventDefault(); event.stopImmediatePropagation(); notice(); }
  }, true);
  document.addEventListener('keydown', event => {
    if(event.target.id === 'input' && event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault(); event.stopImmediatePropagation(); notice();
    }
  }, true);
  const send = document.getElementById('send');
  if(send) {
    // The shipped composer updates these attributes after session/history events.
    // Keep the preview affordance truthful without changing the draft or host state.
    const keepSendDisabled = () => {
      if(!send.disabled) send.disabled = true;
      if(send.title !== 'Sending is disabled in this preview') send.title = 'Sending is disabled in this preview';
    };
    keepSendDisabled();
    new MutationObserver(keepSendDisabled).observe(send, {attributes:true, attributeFilter:['disabled','title']});
  }
  const start = () => {
    if(!window.DREAM_SESSION?.session_id) return;
    window.DreamWorkspace?.navigate('chat');
    window.DreamDesignBoard?.open({docked:true});
    if(window.DreamDesignBoard?.setDocked) window.DreamDesignBoard.setDocked(true);
    else Array.from(document.querySelectorAll('#design-board button')).find(button => button.textContent === 'Beside chat')?.click();
  };
  window.addEventListener('dream:session', start, {once:true});
  if(window.DREAM_SESSION?.session_id) start();
})();
'''


def shell_routes(static: Path, token: str, nonce: str, workspace: Path, headers: dict):
    """Return isolated shell routes, without importing a server, engine or accounts."""
    manifest = public_assets(static)
    session = {'workspace': str(workspace), 'session_id': 'isolated-preview',
               'provider': 'preview', 'model': 'Design preview', 'startup_only': False,
               'vision': {'state': 'off', 'source': 'isolated preview'}}
    fixtures = {
        'accounts': {'accounts': [], 'api_keys': []},
        'runtime': {'workspace': str(workspace), 'provider': 'preview', 'model': 'No model running',
                    'run': {'state': 'idle'}, 'execution': {'checked': False, 'reason': 'Isolated preview'},
                    'performance': {'supported': False}},
        'presets': {'presets': [], 'active': '', 'session': '', 'sha256': ''},
        'telemetry': {}, 'artifacts': {'session': [], 'earlier': []},
        'commands': {'commands': []},
    }

    def same_origin(connection):
        origin = connection.headers.get('origin')
        expected = str(connection.base_url).rstrip('/').replace('ws://', 'http://').replace('wss://', 'https://')
        return ((origin is None or origin.rstrip('/') == expected)
                and connection.headers.get('sec-fetch-site', 'same-origin').lower() in ('same-origin', 'none'))

    def authorized(connection, *, websocket=False):
        supplied = connection.query_params.get('token', '') if websocket else connection.headers.get('x-dream-token', '')
        return hmac.compare_digest(supplied.encode(), token.encode())

    async def page(request):
        if request.query_params.get('companion') != '1':
            return RedirectResponse('/dream?companion=1', headers=headers)
        source = (static / 'index.html').read_text()
        # Use the real bootstrap and modules, adding a token and preview-only guard.
        source = re.sub(r'<script(?![^>]*\bsrc=)([^>]*)>', rf'<script nonce="{nonce}"\1>', source)
        prelude = '<script nonce="' + nonce + '">history.replaceState(null,"",location.pathname+location.search+"#token="+' + json.dumps(token) + ');</script>'
        source = source.replace('<head>', '<head>' + prelude, 1)
        style = '<style>#design-preview-banner{flex:0 0 auto;min-height:28px;padding:5px 18px;background:#241622;color:#f7d9e8;font:12px/1.5 system-ui;z-index:1500;text-align:center}#send:disabled{opacity:.45}</style>'
        source = source.replace('</head>', style + '</head>', 1)
        source = source.replace('</body>', '<script nonce="' + nonce + '">' + BOOT + '</script></body>', 1)
        return HTMLResponse(source, headers=headers)

    async def asset(request):
        path = manifest.get(request.path_params['name'])
        # Recheck symlinks on every access: a changed file cannot expand the manifest.
        if path is None or not path.is_file() or any(p.is_symlink() for p in [path, *path.parents]):
            return Response(status_code=404, headers=headers)
        return Response(path.read_bytes(), media_type=mimetypes.guess_type(path.name)[0], headers=headers)

    async def fixture(request):
        if not authorized(request):
            return JSONResponse({'error': 'unauthorized'}, status_code=401, headers=headers)
        if not same_origin(request):
            return JSONResponse({'error': 'Origin does not match this preview.'}, status_code=403, headers=headers)
        name = request.path_params['name']
        if request.method == 'GET' and name in fixtures:
            return JSONResponse(fixtures[name], headers=headers)
        return JSONResponse({'error': 'Unavailable in the isolated design preview. Your draft is kept.'},
                            status_code=403, headers=headers)

    async def events(websocket):
        if not authorized(websocket, websocket=True) or not same_origin(websocket):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        await websocket.send_json({'kind': 'hello', 'data': session})
        await websocket.send_json({'kind': 'history', 'data': {'events': [
            {'kind': 'user', 'data': 'Help me refine this design.'},
            {'kind': 'text_delta', 'data': 'This is a sample conversation. Select an element, edit it directly, or add feedback to the draft beside the board.'},
            {'kind': 'turn_end', 'data': {}},
        ]}})
        try:
            # No command protocol: inbound text/binary is never parsed or dispatched.
            message = await websocket.receive()
            if message['type'] != 'websocket.disconnect':
                await websocket.close(code=1008, reason='This preview stream is read-only.')
        except WebSocketDisconnect:
            pass

    return [Route('/dream', page), Route('/assets/{name:path}', asset),
            Route('/api/{name:path}', fixture, methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE']),
            WebSocketRoute('/ws', events)]
