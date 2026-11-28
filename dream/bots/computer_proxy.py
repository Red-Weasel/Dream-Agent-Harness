"""Fixed-target noVNC proxy behind the Bots owner's origin and session checks."""
from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
from urllib.parse import quote

from starlette.responses import JSONResponse, Response
from starlette.websockets import WebSocketDisconnect
import websockets

from .server import UNAUTHORIZED


async def viewer(server, request):
    if not server.authorized(request, query=True):
        return JSONResponse({"error": UNAUTHORIZED}, status_code=401)
    if server.computers is None:
        return JSONResponse({"error": "Computers are still starting."}, status_code=503)
    bot, cap = request.path_params["bot_id"], request.path_params["capability"]
    try:
        server.computers._bot(bot)
        await server.computers._capability(bot, {"capability": cap})
    except (ValueError, RuntimeError, OSError):
        return JSONResponse({"error": "Computer session expired. Reopen the computer."}, status_code=403)
    nonce = secrets.token_urlsafe(24)
    # Trusted packaged code only. A bot can replace a same-UID gateway process;
    # never execute HTML/JavaScript returned by its computer in the owner origin.
    assets = "/novnc/core/rfb.js"
    socket = f"/api/computer/{quote(bot, safe='')}/ws?token={quote(server.token, safe='')}&capability={quote(cap, safe='')}"
    html = f'''<!doctype html><html><head><meta charset="utf-8"><meta name="referrer" content="no-referrer">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Private computer</title>
<style>html,body,#screen{{margin:0;width:100%;height:100%;background:#111;overflow:hidden;color:#eee;font:16px sans-serif}}
#status{{position:absolute;top:0;left:0;padding:8px;background:#111}}</style></head><body>
<div id="screen"></div><div id="status" role="status">Connecting to the private computer…</div>
<script type="module" nonce="{nonce}">
let rfb, ended = false;
try {{
const {{default:RFB}} = await import({json.dumps(assets)});
const url = new URL({json.dumps(socket)}, location.href); url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
rfb = new RFB(document.getElementById('screen'), url.href);
rfb.scaleViewport = true; rfb.resizeSession = false;
rfb.addEventListener('connect', () => {{document.getElementById('status').hidden = true;}});
rfb.addEventListener('disconnect', () => {{ended=true;const n=document.getElementById('status');n.hidden=false;
n.textContent='Computer session ended. Close this view and reconnect.';}});
}} catch {{const n=document.getElementById('status');n.hidden=false;
n.textContent='The desktop viewer could not load. Close this view and reconnect.';}}
window.addEventListener('pagehide', () => {{if(rfb && !ended)rfb.disconnect();}}, {{once:true}});
</script></body></html>'''
    return Response(html, media_type="text/html", headers={"Cache-Control": "no-store",
        "Content-Security-Policy": f"default-src 'none'; script-src 'self' 'nonce-{nonce}'; style-src 'unsafe-inline'; "
                                   "connect-src 'self'; img-src 'self' data: blob:; frame-ancestors 'self'"})


async def socket(server, websocket):
    if not server.authorized(websocket, query=True) or server.computers is None:
        await websocket.close(code=1008)
        return
    bot, cap = websocket.path_params["bot_id"], websocket.query_params.get("capability")
    tasks = []
    try:
        server.computers._bot(bot)
        await server.computers._capability(bot, {"capability": cap})
        target = await server.computers._call("screen_target", bot, cap)
        async with websockets.connect(target, subprotocols=["binary"], open_timeout=5,
                                      max_size=8 * 1024 * 1024, max_queue=4) as upstream:
            protocols = websocket.headers.get("sec-websocket-protocol", "").split(",")
            await websocket.accept(subprotocol="binary" if "binary" in [p.strip() for p in protocols] else None)

            async def to_computer():
                while True:
                    message = await websocket.receive_bytes()
                    if len(message) > 8 * 1024 * 1024:
                        raise ValueError("Screen input exceeds limit.")
                    await upstream.send(message)

            async def to_page():
                async for message in upstream:
                    if not isinstance(message, bytes):
                        raise ValueError("Invalid screen frame.")
                    await websocket.send_bytes(message)

            tasks = [asyncio.create_task(to_computer()), asyncio.create_task(to_page())]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except (ValueError, RuntimeError, OSError, TimeoutError, WebSocketDisconnect, websockets.exceptions.WebSocketException):
        pass
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        with contextlib.suppress(RuntimeError, OSError, WebSocketDisconnect):
            await websocket.close(code=1000)
