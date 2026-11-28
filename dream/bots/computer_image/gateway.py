"""Private container gateway. Only the host owner API should proxy this endpoint.

VNC capabilities are short-lived and revocable; revocation closes active sockets.
The desktop user owns this computer. Leases coordinate that user's operations;
they are not a security boundary against arbitrary code already in this container.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
from pathlib import Path
import secrets
import signal
import time

from aiohttp import web, WSMsgType

WIDTH, HEIGHT = 1280, 800
MAX_OUTPUT = 2 * 1024 * 1024
MAX_FILE = 4 * 1024 * 1024
HOME = Path('/home/dream/work')
ADMIN = os.environ.pop('DREAM_COMPUTER_TOKEN', '')
SESSIONS = {}
MUTATION = asyncio.Lock()
PROTECTED = os.environ.get('DREAM_COMPUTER_PROTECTED') == '1'
PROTECTED_BINDING = None


def block_protected():
    global PROTECTED_BINDING
    PROTECTED_BINDING = None


def protected_owner(data):
    """Only explicit owner capabilities permit raw desktop access in this mode."""
    if PROTECTED:
        require_cap(data.get('capability'), control=True)


async def protected_call(command, args, binding=None):
    payload = json.dumps({'args': args, 'binding': binding})
    result = await run(['python3', '/opt/dream-computer/protected_browser.py', command, payload], timeout=30)
    if result['code']:
        block_protected()
        raise web.HTTPConflict(text='Protected page unavailable; use manual sign-in to approve the page again')
    try:
        value = json.loads(result['stdout'])
        if not isinstance(value['binding'], dict) or not isinstance(value['result'], dict):
            raise ValueError()
        return value
    except (ValueError, KeyError, TypeError):
        block_protected()
        raise OSError('Protected browser unavailable') from None


class Invalid(ValueError):
    pass


def integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise Invalid('Integer outside permitted range')
    return value


async def run(argv, *, timeout=30, data=None, limit=MAX_OUTPUT):
    """Drain pipes concurrently; terminate the command group on cancel/timeout/limit."""
    if not isinstance(argv, list) or not 1 <= len(argv) <= 256 or any(
        not isinstance(x, str) or '\0' in x or len(x) > 65536 for x in argv
    ):
        raise Invalid('Expected a bounded argv array')
    timeout = integer(timeout, 1, 120)
    env = {k: v for k, v in os.environ.items() if k != 'DREAM_COMPUTER_TOKEN'}
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=HOME, env=env, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    total = 0
    exceeded = False
    async def read(stream):
        nonlocal total, exceeded
        result = bytearray()
        while chunk := await stream.read(65536):
            total += len(chunk)
            if total > limit:
                exceeded = True
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
            else:
                result.extend(chunk)
        return bytes(result)
    async def communicate():
        if data:
            proc.stdin.write(data)
            await proc.stdin.drain()
        proc.stdin.close()
        out, err = await asyncio.gather(read(proc.stdout), read(proc.stderr))
        await proc.wait()
        if exceeded:
            raise Invalid('Command output limit exceeded; inspect state before retrying')
        return {'code': proc.returncode, 'stdout': out, 'stderr': err}
    task = asyncio.create_task(communicate())
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout)
    finally:
        # A shell can leave descendants after its own exit; terminate its group.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(task, 2)
        # A deliberately detached child may keep inherited pipes open after its
        # command group dies. Closing the subprocess transport bounds that case.
        if proc.returncode is None or not proc.stdout.at_eof() or not proc.stderr.at_eof():
            proc._transport.close()
        await proc.wait()


async def expire(token):
    session = SESSIONS.pop(token, None)
    if session:
        if PROTECTED and session['control']:
            block_protected()
        for ws, transport in tuple(session['sockets'].items()):
            # Close the transport immediately: waiting for the peer's close frame
            # would leave a revoked control connection usable during that wait.
            if transport:
                transport.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(ws.close(code=1008, message=b'Session ended'), 1)


async def prune():
    for token, session in tuple(SESSIONS.items()):
        if session['expires'] <= time.monotonic():
            await expire(token)


def require_cap(token, control=False):
    session = SESSIONS.get(token) if isinstance(token, str) else None
    if not session or session['expires'] <= time.monotonic() or (control and not session['control']):
        raise web.HTTPForbidden(text='Screen session expired or revoked')
    return session


async def check_mutation(data):
    await prune()
    if data.get('capability') is not None:
        require_cap(data['capability'], control=True)
    elif any(s['control'] for s in SESSIONS.values()):
        raise web.HTTPConflict(text='Release human control before the bot acts')


@web.middleware
async def boundary(request, handler):
    try:
        if request.path not in ('/screen', '/vnc.html') and not request.path.startswith('/novnc/'):
            supplied = request.headers.get('Authorization', '')
            if not ADMIN or not secrets.compare_digest(supplied, 'Bearer ' + ADMIN):
                raise web.HTTPUnauthorized(text='Computer authorization required')
        # Debian's aiohttp 3.8 keeps handlers alive after client disconnect. A
        # disconnected owner request must cancel its command group, not let a
        # stopped bot perform a delayed mutation. Check the actual transport.
        task = asyncio.create_task(handler(request))
        async def watch_connection():
            while not task.done():
                await asyncio.sleep(.05)
                if request.transport is None or request.transport.is_closing():
                    task.cancel()
                    return
        watcher = asyncio.create_task(watch_connection())
        try:
            return await task
        finally:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
    except (Invalid, ValueError, KeyError, TypeError):
        return web.json_response({'error': 'Invalid computer request'}, status=400)
    except asyncio.TimeoutError:
        return web.json_response({'error': 'Operation timed out; inspect state before retrying', 'uncertain': True}, status=504)
    except OSError:
        return web.json_response({'error': 'Computer operation failed; inspect state before retrying', 'uncertain': True}, status=502)


async def object_body(request):
    data = await request.json()
    if not isinstance(data, dict):
        raise Invalid()
    return data


async def health(request):
    await prune()
    return web.json_response({'ready': True, 'width': WIDTH, 'height': HEIGHT,
                              'control': any(s['control'] for s in SESSIONS.values()),
                              'protected': PROTECTED, 'protected_protocol': 1,
                              'login_required': PROTECTED and PROTECTED_BINDING is None,
                              'approved_origin': (PROTECTED_BINDING or {}).get('origin', '')})


async def session(request):
    data = await object_body(request)
    async with MUTATION:
        await prune()
        if request.method == 'DELETE':
            if 'token' in data:
                await expire(data['token'])
            else:
                for token, s in tuple(SESSIONS.items()):
                    if s['control'] or data.get('all') is True:
                        await expire(token)
            return web.json_response({'released': True})
        control = data.get('control', False)
        if type(control) is not bool:
            raise Invalid()
        if control and any(s['control'] for s in SESSIONS.values()):
            raise web.HTTPConflict(text='Human control is already held')
        if len(SESSIONS) >= 32:
            raise web.HTTPTooManyRequests(text='Close an existing screen session')
        token = secrets.token_urlsafe(32)
        ttl = integer(data.get('ttl', 900), 10, 3600)
        if PROTECTED and control:
            block_protected()
        SESSIONS[token] = {'control': control, 'expires': time.monotonic() + ttl, 'sockets': {}}
        return web.json_response({'token': token, 'control': control, 'expiresIn': ttl,
                                  'width': WIDTH, 'height': HEIGHT})


async def validate(request):
    data = await object_body(request)
    await prune()
    session = require_cap(data.get('token'), data.get('control', False))
    return web.json_response({'valid': True, 'control': session['control']})


async def screen(request):
    await prune()
    session = require_cap(request.query.get('token'))
    if len(session['sockets']) >= 4:
        raise web.HTTPTooManyRequests(text='Too many screen viewers')
    reader, writer = await asyncio.open_connection('127.0.0.1', 5901 if session['control'] else 5900)
    ws = web.WebSocketResponse(max_msg_size=1024 * 1024, heartbeat=20)
    await ws.prepare(request)
    try:
        require_cap(request.query.get('token'))
    except web.HTTPForbidden:
        writer.close()
        await ws.close(code=1008)
        return ws
    session['sockets'][ws] = request.transport
    async def forward():
        while chunk := await reader.read(65536):
            await ws.send_bytes(chunk)
        await ws.close()
    task = asyncio.create_task(forward())
    try:
        async for message in ws:
            require_cap(request.query.get('token'))
            if message.type == WSMsgType.BINARY:
                writer.write(message.data)
                await writer.drain()
            elif message.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                break
    finally:
        session['sockets'].pop(ws, None)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
        writer.close()
        await writer.wait_closed()
        if PROTECTED and session['control']:
            await expire(request.query.get('token'))
    return ws


async def observation(request):
    if PROTECTED:
        # The host must not expose owner capabilities to agent tools.
        require_cap(request.headers.get('X-Dream-Control-Capability'))
    result = await run(['import', '-window', 'root', 'png:-'], limit=8 * 1024 * 1024)
    if PROTECTED:
        require_cap(request.headers.get('X-Dream-Control-Capability'))
    if result['code'] or not result['stdout'].startswith(b'\x89PNG'):
        raise OSError('Capture failed')
    return web.Response(body=result['stdout'], content_type='image/png', headers={'Cache-Control': 'no-store'})


def action_argv(action):
    if not isinstance(action, dict):
        raise Invalid()
    kind = action.get('kind')
    if kind == 'move':
        return ['xdotool', 'mousemove', str(integer(action['x'], 0, WIDTH - 1)), str(integer(action['y'], 0, HEIGHT - 1))]
    if kind == 'click':
        return ['xdotool', 'click', str(integer(action.get('button', 1), 1, 3))]
    if kind == 'scroll':
        steps = integer(action.get('steps', 1), 1, 20)
        button = 4 if action.get('direction') == 'up' else 5 if action.get('direction') == 'down' else None
        if not button:
            raise Invalid()
        return ['xdotool', 'click', '--repeat', str(steps), '--delay', '50', str(button)]
    if kind == 'type':
        value = action.get('text')
        if not isinstance(value, str) or len(value) > 16000 or '\0' in value:
            raise Invalid()
        return ['xdotool', 'type', '--clearmodifiers', '--delay', '0', '--', value]
    if kind == 'key':
        value = action.get('key')
        import re
        if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_+]{1,80}', value):
            raise Invalid()
        return ['xdotool', 'key', '--clearmodifiers', value]
    raise Invalid()


async def actions(request):
    data = await object_body(request)
    items = data.get('actions')
    if not isinstance(items, list) or not 1 <= len(items) <= 24:
        raise Invalid()
    commands = [action_argv(a) for a in items]  # Validate the full batch first.
    async with MUTATION:
        await check_mutation(data)
        protected_owner(data)
        completed = 0
        for argv in commands:
            if PROTECTED:
                require_cap(data.get('capability'), control=True)
            try:
                result = await run(argv, timeout=10)
            except (TimeoutError, OSError, Invalid):
                return web.json_response({'completed': completed, 'uncertain': True, 'error': 'Input failed; inspect before retrying'})
            if result['code']:
                return web.json_response({'completed': completed, 'uncertain': True, 'error': 'Input failed'})
            completed += 1
        if PROTECTED:
            require_cap(data.get('capability'), control=True)
        return web.json_response({'completed': completed, 'uncertain': False})


async def execute(request):
    if PROTECTED:
        raise web.HTTPForbidden(text='Shell access is unavailable in protected mode')
    data = await object_body(request)
    async with MUTATION:
        await check_mutation(data)
        result = await run(data['argv'], timeout=data.get('timeout', 30))
        return web.json_response({k: v.decode('utf-8', errors='replace') if isinstance(v, bytes) else v for k, v in result.items()})


async def launch_desktop_process(request, argv):
    proc = await asyncio.create_subprocess_exec(*argv, cwd=HOME,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True)
    # Reap user-closeable applications without tying desktop lifetime to them.
    task = asyncio.create_task(proc.wait())
    request.app['desktop_tasks'].add(task)
    task.add_done_callback(request.app['desktop_tasks'].discard)


async def browser_window(window_class, process_name):
    """The front normal window of this image's browser, and every window of its class.

    A native window drag can switch Fluxbox workspaces, so this looks across
    desktops, not only at currently visible windows. Chromium's hidden utility
    windows and a window another process gave the same class do not count.
    """
    found = await run(['xdotool', 'search', '--class', window_class],
                      timeout=2, limit=16384)
    windows = found['stdout'].splitlines()
    if len(windows) > 64:
        raise OSError('Too many browser windows')
    for candidate in reversed(windows):
        if not candidate.isdigit():
            raise OSError('Invalid browser window')
        candidate = candidate.decode('ascii')
        kind = await run(['xprop', '-id', candidate, '_NET_WM_WINDOW_TYPE'], timeout=2)
        if kind['code'] or b'_NET_WM_WINDOW_TYPE_NORMAL' not in kind['stdout']:
            continue
        pid = await run(['xdotool', 'getwindowpid', candidate], timeout=2)
        process = pid['stdout'].strip()
        if pid['code'] or not process.isdigit():
            continue
        try:
            actual = Path('/proc', process.decode('ascii'), 'comm').read_bytes().strip()
        except OSError:
            continue
        if actual == process_name:
            return candidate, sorted(windows)
    return None, sorted(windows)


async def launch(request):
    data = await object_body(request)
    app = data.get('app')
    if app not in ('browser', 'terminal', 'files'):
        raise Invalid()
    async with MUTATION:
        await check_mutation(data)
        protected_owner(data)
        if PROTECTED and app != 'browser':
            raise web.HTTPForbidden(text='Desktop apps are unavailable in protected mode')
        if app == 'browser':
            browser = os.environ.get('DREAM_COMPUTER_BROWSER', 'brave')
            if browser == 'brave':
                window_class, process_name = '^[Bb]rave-browser$', b'brave'
            elif browser == 'chromium':
                window_class, process_name = '^chromium$', b'chromium'
            else:
                raise Invalid('Unsupported computer browser')
            # A bot that reopens its browser must be told when it is open. A restored
            # session maps its windows one after another and each takes the focus,
            # so the first one seen is not yet the one to activate: after starting
            # the browser, wait until its windows have stayed the same for half a
            # second. Then activate the one in front and verify actual focus,
            # looking again if another window took it meanwhile. The host waits
            # 35 seconds for this request.
            async with asyncio.timeout(15):
                window, seen = await browser_window(window_class, process_name)
                if window is None:
                    # Utility windows do not mean a usable browser is open.
                    await launch_desktop_process(request, ['/opt/dream-computer/launch-browser.sh'])
                    for _ in range(30):
                        await asyncio.sleep(.1)
                        window, seen = await browser_window(window_class, process_name)
                        if window is not None:
                            break
                    steady = 0
                    for _ in range(15):
                        if window is None or steady == 5:
                            break
                        await asyncio.sleep(.1)
                        window, current = await browser_window(window_class, process_name)
                        steady = steady + 1 if current == seen else 0
                        seen = current
                if window is None:
                    raise OSError('No normal browser window')
                active = False
                for attempt in range(3):
                    if attempt:
                        window, seen = await browser_window(window_class, process_name)
                        if window is None:
                            raise OSError('No normal browser window')
                    desktop = await run(['xdotool', 'get_desktop_for_window', window], timeout=2)
                    if desktop['code'] or not desktop['stdout'].strip().isdigit():
                        raise OSError('No browser desktop')
                    raised = await run(['xdotool', 'set_desktop', desktop['stdout'].strip().decode('ascii'),
                                        'windowmap', window, 'windowraise', window,
                                        'windowactivate', '--sync', window], timeout=3)
                    if raised['code']:
                        raise OSError('Browser could not be activated')
                    # Fluxbox publishes _NET_ACTIVE_WINDOW asynchronously when changing
                    # desktop. xdotool's focus sync can finish before that publication.
                    for _ in range(20):
                        focus = await run(['xdotool', 'getactivewindow'], timeout=2)
                        if focus['code'] == 0 and focus['stdout'].strip() == window.encode('ascii'):
                            active = True
                            break
                        await asyncio.sleep(.05)
                    if active:
                        break
                if not active:
                    raise OSError('Browser did not become active')
            return web.json_response({'launched': True})
        argv = ['xterm'] if app == 'terminal' else ['pcmanfm', str(HOME)]
        await launch_desktop_process(request, argv)
        return web.json_response({'launched': True})


async def browser(request):
    global PROTECTED_BINDING
    data = await object_body(request)
    command = data.get('command')
    if command not in ('navigate', 'snapshot', 'act'):
        raise Invalid()
    args = data.get('args', {})
    if not isinstance(args, dict) or len(json.dumps(args)) > 65536:
        raise Invalid()
    async with MUTATION:
        if PROTECTED:
            await check_mutation(data)
            if data.get('capability') is None:
                if PROTECTED_BINDING is None:
                    raise web.HTTPConflict(text='Manual sign-in and page approval required')
                try:
                    value = await protected_call(command, args, PROTECTED_BINDING)
                    PROTECTED_BINDING = value['binding']
                    return web.json_response(value['result'])
                except BaseException:
                    # Cancellation, timeout and uncertain mutation all require review.
                    block_protected()
                    raise
        if command != 'snapshot':
            await check_mutation(data)
        result = await run(['python3', '/opt/dream-computer/page_browser.py', command, json.dumps(args)], timeout=30)
        if PROTECTED:
            require_cap(data.get('capability'), control=True)
        if result['code']:
            raise OSError('Browser helper failed')
        return web.json_response(json.loads(result['stdout']))


async def protected_complete(request):
    global PROTECTED_BINDING
    if not PROTECTED:
        raise web.HTTPConflict(text='Protected mode is not enabled')
    data = await object_body(request)
    if set(data) != {'capability', 'origin'}:
        raise Invalid()
    async with MUTATION:
        await prune()
        require_cap(data.get('capability'), control=True)
        block_protected()
        try:
            value = await protected_call('complete', {'origin': data.get('origin')})
            # The capability may have expired or its VNC connection disconnected
            # while reload was settling. Never release agent access in that case.
            require_cap(data.get('capability'), control=True)
            for token in tuple(SESSIONS):
                await expire(token)
            PROTECTED_BINDING = value['binding']
            return web.json_response(value['result'])
        except BaseException:
            block_protected()
            raise


@contextlib.contextmanager
def parent_fd(path):
    """Pin each directory without following symlinks, including concurrent replacements."""
    if not isinstance(path, str) or '\0' in path or path.startswith('/') or len(path) > 2048:
        raise Invalid()
    parts = path.split('/') if path else []
    if any(p in ('', '.', '..') for p in parts):
        raise Invalid()
    fd = os.open(HOME, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, parts[-1] if parts else '.'
    finally:
        os.close(fd)


def file_operation(data):
    operation = data.get('operation')
    with parent_fd(data.get('path', '')) as (parent, name):
        if operation == 'list':
            fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            try:
                with os.scandir(fd) as entries:
                    rows = []
                    for entry in entries:
                        if len(rows) >= 1000:
                            raise Invalid('Directory entry limit exceeded')
                        rows.append({'name': entry.name, 'directory': entry.is_dir(follow_symlinks=False),
                                     'symlink': entry.is_symlink(), 'size': entry.stat(follow_symlinks=False).st_size})
                    return {'files': sorted(rows, key=lambda row: row['name'])}
            finally:
                os.close(fd)
        if operation == 'read':
            import stat
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, 'rb') as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise Invalid()
                content = stream.read(MAX_FILE + 1)
                if len(content) > MAX_FILE:
                    raise Invalid()
                return {'data': base64.b64encode(content).decode(), 'size': len(content)}
        if operation == 'mkdir':
            if name == '.':
                raise Invalid()
            os.mkdir(name, 0o700, dir_fd=parent)
            return {'created': True}
        if operation == 'write':
            if name == '.':
                raise Invalid()
            raw = data.get('data')
            if not isinstance(raw, str) or len(raw) > (MAX_FILE * 4 // 3 + 4):
                raise Invalid()
            content = base64.b64decode(raw, validate=True)
            if len(content) > MAX_FILE:
                raise Invalid()
            temporary = '.dream-upload-' + secrets.token_hex(16)
            try:
                fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=parent)
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                # Replacing a symlink replaces its inode, never its target.
                os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
                os.fsync(parent)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(temporary, dir_fd=parent)
            return {'size': len(content)}
    raise Invalid()


async def files(request):
    if PROTECTED:
        raise web.HTTPForbidden(text='File access is unavailable in protected mode')
    data = await object_body(request)
    async with MUTATION:
        if data.get('operation') not in ('list', 'read'):
            await check_mutation(data)
        return web.json_response(await asyncio.to_thread(file_operation, data))


async def viewer(request):
    # Relative paths allow this document to run beneath the owner's authenticated proxy.
    return web.Response(text='''<!doctype html><meta charset="utf-8"><title>Bot computer</title>
<style>html,body,#screen{margin:0;width:100%;height:100%;background:#111;overflow:hidden}</style>
<div id="screen"></div><script type="module">
import RFB from './novnc/core/rfb.js';
const token = new URLSearchParams(location.search).get('token');
const url = new URL('./screen', location.href); url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
url.searchParams.set('token', token || '');
const rfb = new RFB(document.getElementById('screen'), url.href);
rfb.scaleViewport = true; rfb.resizeSession = false;
rfb.addEventListener('disconnect', () => { document.getElementById('screen').textContent = 'Computer disconnected. Reconnect to continue.'; });
</script>''', content_type='text/html', headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})


async def maintenance(app):
    async def loop():
        while True:
            await asyncio.sleep(1)
            await prune()
    task = asyncio.create_task(loop())
    yield
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    for token in tuple(SESSIONS):
        await expire(token)


def application():
    app = web.Application(middlewares=[boundary], client_max_size=6 * 1024 * 1024)
    app['desktop_tasks'] = set()
    app.router.add_get('/health', health)
    app.router.add_post('/session', session)
    app.router.add_delete('/session', session)
    app.router.add_post('/validate', validate)
    app.router.add_get('/screen', screen)
    app.router.add_get('/observe', observation)
    app.router.add_post('/actions', actions)
    app.router.add_post('/execute', execute)
    app.router.add_post('/launch', launch)
    app.router.add_post('/browser', browser)
    app.router.add_post('/protected/complete', protected_complete)
    app.router.add_post('/files', files)
    app.router.add_get('/vnc.html', viewer)
    app.router.add_static('/novnc/', '/usr/share/novnc', follow_symlinks=False)
    app.cleanup_ctx.append(maintenance)
    return app


if __name__ == '__main__':
    if len(ADMIN) < 32:
        raise SystemExit('Missing computer authorization')
    web.run_app(application(), host='0.0.0.0', port=8080, access_log=None, print=None)
