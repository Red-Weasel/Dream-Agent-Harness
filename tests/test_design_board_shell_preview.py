"""The actual Dream frontend can preview the board without runtime capabilities."""
import re
import asyncio


from scripts.preview_design_board import STATIC, create_app
from test_design_board_preview import authorize, preview as _preview

preview = _preview


async def test_shell_uses_shipped_frontend_with_nonce_and_safe_public_assets(preview):
    client, store, owner = preview
    await authorize(client)
    redirect = await client.get('/dream')
    assert redirect.status_code == 307
    page = await client.get(redirect.headers['location'])
    assert page.status_code == 200
    assert 'Design preview · Sample conversation' in page.text
    assert 'No model running' in page.text
    assert 'window.DreamDesignBoard?.open({docked:true})' in page.text
    for name in ['workspace.js', 'design-board-integration.js', 'companion.js', 'chat-fibers.js', 'dream-fibers.png']:
        response = await client.get('/assets/' + name)
        assert response.content == (STATIC / name).read_bytes()
    assert (await client.get('/assets/vendor/xterm.js')).status_code == 200
    for tag in re.findall(r'<script[^>]*>', page.text):
        if 'src=' not in tag:
            assert 'nonce=' in tag
    assert "script-src 'self' 'nonce-" in page.headers['content-security-policy']
    assert "form-action 'none'" in page.headers['content-security-policy']
    assert not owner.exists()


async def test_fixtures_read_only_and_no_account_runtime_actions(preview):
    client, store, owner = preview
    assert (await client.get('/api/accounts')).status_code == 401
    await authorize(client)
    revision = store.state()['board']['revision']
    accounts = await client.get('/api/accounts')
    assert accounts.json() == {'accounts': [], 'api_keys': []}
    assert (await client.get('/api/runtime')).json()['model'] == 'No model running'
    for path in ['/api/accounts', '/api/prompt', '/api/control', '/api/upload', '/api/open_file',
                 '/api/deepsleep/control', '/api/projects', '/api/checkpoints/example/restore']:
        for method in ['POST', 'PUT', 'PATCH', 'DELETE']:
            response = await client.request(method, path, json={'action': 'run', 'prompt': 'must never execute'})
            assert response.status_code == 403
    assert (await client.get('/api/runtime', headers={'origin': 'https://elsewhere.example'})).status_code == 403
    assert (await client.get('/api/accounts', headers={'sec-fetch-site': 'cross-site'})).status_code == 403
    assert (await client.get('/api/download?path=/etc/passwd')).status_code == 403
    assert store.state()['board']['revision'] == revision
    assert not owner.exists()


async def test_public_asset_symlink_is_not_served(preview, tmp_path, monkeypatch):
    # Exercise the handler's manifest against an isolated fixture tree, not owner assets.
    from scripts.design_board_shell_preview import public_assets
    public = tmp_path / 'public'
    public.mkdir()
    secret = tmp_path / 'secret.js'
    secret.write_text('private')
    (public / 'link.js').symlink_to(secret)
    (public / 'safe.css').write_text('body{}')
    assert set(public_assets(public)) == {'safe.css'}


async def test_websocket_auth_origin_and_inbound_command_rejection(preview):
    client, store, owner = preview
    page = await authorize(client)
    token = re.search(r'const TOKEN="([^"]+)"', page.text)[1]
    app = client._transport.app

    async def connect(query, extra_headers=()):
        incoming, outgoing = asyncio.Queue(), asyncio.Queue()
        await incoming.put({'type': 'websocket.connect'})
        scope = {'type': 'websocket', 'asgi': {'version': '3.0'}, 'scheme': 'ws',
                 'path': '/ws', 'raw_path': b'/ws', 'root_path': '',
                 'query_string': query.encode(), 'server': ('127.0.0.1', 8770),
                 'client': ('127.0.0.1', 12345), 'subprotocols': [],
                 'headers': [(b'host', b'127.0.0.1:8770'), *extra_headers]}
        task = asyncio.create_task(app(scope, incoming.get, outgoing.put))
        return task, incoming, outgoing

    for query, headers in [('', []), ('token=wrong', []),
                           ('token=' + token, [(b'origin', b'https://elsewhere.example')]),
                           ('token=' + token, [(b'sec-fetch-site', b'cross-site')])]:
        task, incoming, outgoing = await connect(query, headers)
        denied = await asyncio.wait_for(outgoing.get(), 2)
        assert denied == {'type': 'websocket.close', 'code': 1008, 'reason': ''}
        await asyncio.wait_for(task, 2)
    task, incoming, outgoing = await connect('token=' + token, [(b'origin', b'http://127.0.0.1:8770')])
    try:
        import json
        assert (await asyncio.wait_for(outgoing.get(), 2))['type'] == 'websocket.accept'
        hello = json.loads((await asyncio.wait_for(outgoing.get(), 2))['text'])
        assert hello['kind'] == 'hello'
        assert hello['data']['workspace'] == str(store.workspace)
        history = json.loads((await asyncio.wait_for(outgoing.get(), 2))['text'])
        assert history['kind'] == 'history'
        assert 'sample conversation' in history['data']['events'][1]['data']
        await incoming.put({'type': 'websocket.receive', 'text': '{"action":"prompt","prompt":"never execute"}'})
        assert (await asyncio.wait_for(outgoing.get(), 2))['code'] == 1008
        await asyncio.wait_for(task, 2)
    finally:
        if not task.done():
            task.cancel()
    assert not owner.exists()


async def test_actual_shell_browser_board_feedback_preserves_preview_draft(tmp_path):
    """A private loopback server and software browser; never starts Dream or a model."""
    import socket
    from pathlib import Path
    import uvicorn
    from playwright.async_api import async_playwright, expect

    app = create_app(tmp_path / 'browser-preview')
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level='warning', access_log=False))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    await asyncio.sleep(.01)
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(args=['--disable-gpu'])
                try:
                    page = await browser.new_page(viewport={'width': 1440, 'height': 960})
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.set_default_timeout(6000)
                    await page.goto(f'http://127.0.0.1:{port}/dream?companion=1')
                    await expect(page.locator('#design-preview-banner')).to_contain_text('No model running')
                    await expect(page.locator('#stream')).to_contain_text('This is a sample conversation.')
                    await expect(page.locator('#design-board')).to_be_visible()
                    await expect(page.locator('.db-artboard')).to_have_count(3)
                    await expect(page.locator('#send')).to_be_disabled()
                    await expect(page.locator('#stream')).to_be_visible()
                    await page.get_by_role('button', name='Add element', exact=True).click()
                    await expect(page.get_by_role('button', name='Dropdown', exact=True)).to_be_visible()
                    await page.keyboard.press('Escape')
                    await expect(page.locator('#stream')).to_be_visible()
                    await expect(page.locator('#design-board')).to_be_visible()
                    await page.locator('#input').fill('Keep this draft')
                    await page.locator('#input').press('Enter')
                    await expect(page.locator('#input')).to_have_value('Keep this draft')
                    await expect(page.locator('#design-preview-banner')).to_contain_text('Your draft is kept')
                    # Exercise the production feedback host through its actual composer.
                    accepted = await page.evaluate("""() => {
                        const detail = {workspace: DREAM_SESSION.workspace, text: 'Design board request: refine the heading.'};
                        window.dispatchEvent(new CustomEvent('dream:design-feedback', {detail, cancelable:true}));
                        return detail.accepted;
                    }""")
                    assert accepted is True
                    await expect(page.locator('#input')).to_have_value('Keep this draft\n\nDesign board request: refine the heading.')
                    await page.evaluate('DreamDesignBoard.open({docked:true}); DreamDesignBoard.setDocked?.(true)')
                    await expect(page.locator('#design-board')).to_be_visible()
                    output = Path('artifacts/dream358-board-preview')
                    output.mkdir(parents=True, exist_ok=True)
                    await page.screenshot(path=str(output / 'actual-dream-shell.png'))
                    assert errors == [], errors
                finally:
                    await browser.close()
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, 10)
