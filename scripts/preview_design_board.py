#!/usr/bin/env python3
"""Serve the real design editor with isolated sample data and no Dream engine.

Run from the checkout: .venv/bin/python scripts/preview_design_board.py
Only explicit public assets are served; the repository and state are not mounted.
"""
from __future__ import annotations

import argparse
import hmac
import json
from pathlib import Path
import secrets
import socket
from types import SimpleNamespace

from starlette.applications import Starlette
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import HTMLResponse
from starlette.routing import Route

from dream.gui.design_board import DesignBoardStore
from dream.gui.design_board_files import BoardFileStore
from dream.gui.design_board_routes import routes
from dream.gui.design_board_compare import routes as comparison_routes
from scripts.design_board_shell_preview import shell_routes

REPO = Path(__file__).resolve().parents[1]
STATIC = REPO / 'dream/gui/static'
DEFAULT_STATE = REPO / 'artifacts/dream356-board-preview/state'
ASSETS = {'design-board.css': 'text/css', 'design-board.js': 'text/javascript',
          'design-board-compare.css': 'text/css', 'design-board-compare.js': 'text/javascript'}


def create_app(state_dir: Path) -> Starlette:
    """Bind production routes to a separate preview document, never config.VAR_DIR."""
    state_dir = Path(state_dir).absolute()
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    workspace = state_dir / 'sample-workspace'
    workspace.mkdir(exist_ok=True, mode=0o700)
    workspace = workspace.resolve(strict=True)
    store = DesignBoardStore(workspace, root=state_dir / 'boards')
    if store.state()['board'] is None:
        store.create('lucid', 0)
    token, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
    server = SimpleNamespace(
        _workspace=lambda: workspace,
        session={'workspace': str(workspace), 'session_id': 'isolated-preview'},
        _design_source_apply=False,
        _authorized=lambda request: hmac.compare_digest(
            request.headers.get('x-dream-token', '').encode(), token.encode()),
    )
    session = json.dumps({'workspace': str(workspace), 'session_id': 'isolated-preview'}).replace('<', '\\u003c')
    page = '''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Dream design board preview</title>
<link rel="stylesheet" href="/assets/design-board.css">
<style>
body{margin:0;background:#08080b;color:#eee;font:14px/1.5 system-ui,sans-serif}
.preview-banner{display:flex;align-items:center;gap:14px;padding:12px 20px;border-bottom:1px solid #343039}
.preview-banner span{color:#bcb2c3}.preview-banner button{margin-left:auto}
button{color:#ffd3e5;background:#211e25;border:1px solid #675463;border-radius:8px;padding:8px 12px;cursor:pointer}
.preview-draft{max-width:640px;margin:10vh 32px;padding:24px;border:1px solid #49404a;border-radius:16px}
.preview-draft p{color:#c4b8c9}.preview-draft textarea{box-sizing:border-box;width:100%;height:260px;background:#111014;color:#eee;border:1px solid #675463;border-radius:8px;padding:12px;font:inherit}
.db-editor{top:72px}.db-beside{top:72px}.preview-notice{min-height:24px;color:#ffb6d5}
@media(max-width:650px){.preview-banner{padding:8px;gap:8px;font-size:11px}.preview-draft{margin:32px 12px;padding:14px}}
</style>
<header class="preview-banner"><strong>Dream design board</strong><span>Isolated preview · no model running</span><a href="/dream?companion=1" style="color:#ffd3e5">See it inside Dream</a><button id="preview-open">Open board</button></header>
<main class="preview-draft"><h1>Try a direct edit.</h1><p>Double-click a heading. Change its font or color, reorder layers, then try Undo. Your preview edits save separately from Dream.</p>
<label for="preview-draft">Preview feedback draft</label><p>This is a draft only. This preview cannot send prompts or run agents.</p>
<textarea id="preview-draft" placeholder="Selected-object feedback appears here."></textarea><p id="preview-notice" class="preview-notice" role="status"></p></main>
<script nonce="NONCE">const TOKEN=TOKEN_VALUE;window.DREAM_SESSION=SESSION_VALUE;</script>
<link rel="stylesheet" href="/assets/design-board-compare.css">
<script src="/assets/design-board-compare.js"></script>
<script src="/assets/design-board.js"></script>
<script nonce="NONCE">
document.getElementById('preview-open').addEventListener('click',()=>DreamDesignBoard.open());
window.addEventListener('dream:design-feedback',event=>{
 const draft=document.getElementById('preview-draft');
 draft.value+=(draft.value?'\\n\\n':'')+event.detail.text;
 document.getElementById('preview-notice').textContent='Added to this preview draft. Nothing was sent.';
 DreamDesignBoard.close();draft.focus();event.detail.accepted=true;
});
DreamDesignBoard.open();
</script></html>'''.replace('NONCE', nonce).replace('TOKEN_VALUE', json.dumps(token)).replace('SESSION_VALUE', session)
    headers = {
        'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        'Referrer-Policy': 'no-referrer', 'X-Frame-Options': 'DENY',
        'Content-Security-Policy': "default-src 'none'; script-src 'self' 'nonce-" + nonce
        + "'; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' blob: data:; frame-src about:; "
        "font-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    }

    async def home(_request):
        return HTMLResponse(page, headers=headers)

    app = Starlette(routes=[Route('/', home),
                            *routes(server, store_factory=lambda _workspace: store,
                                    file_store_factory=lambda _workspace: BoardFileStore(workspace, root=state_dir / 'assets')),
                            *comparison_routes(server, store_factory=lambda _workspace: store),
                            *shell_routes(STATIC, token, nonce, workspace, headers)])
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['127.0.0.1', 'localhost'])
    app.state.board_store = store
    return app


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8770, help='Loopback port; 0 chooses an unused port.')
    parser.add_argument('--state-dir', type=Path, default=DEFAULT_STATE, help='Separate preview state directory.')
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error('port must be between 0 and 65535')
    import uvicorn
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(('127.0.0.1', args.port))
        except OSError as exc:
            parser.exit(1, f'Cannot bind preview port: {exc}. Try --port 0.\n')
        app = create_app(args.state_dir)
        print(f'Dream board preview: http://127.0.0.1:{listener.getsockname()[1]}/', flush=True)
        print('Preview state is separate. Ctrl+C stops this preview only.', flush=True)
        try:
            uvicorn.Server(uvicorn.Config(app, log_level='warning', access_log=False)).run(sockets=[listener])
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
