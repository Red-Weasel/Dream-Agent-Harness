"""Factory recovery against a real local WebSocket and retained fake PTY state.

No model, shell child, credentials, or owner runtime is started by this fixture.
"""
import asyncio
import json
from copy import deepcopy

import pytest
from playwright.async_api import async_playwright, expect
from deepsleep_catalog import CATALOG_JS, model_catalog
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from test_deepsleep_ui import STATIC, avatar_asset, sync, xterm_assets


class RetainedTerminal:
    def __init__(self):
        self.output = 'RETAINED_HISTORY\r\n$ '
        self.draft = ''
        self.inputs = []
        self.protocol_inputs = []
        self.attached = False
        self.truncated = False
        self.segments = [{'sequence': 0, 'data': self.output}]
        self.reply_keys = set()
        self.reply_packets = []
        self.drop_first_snapshot = False
        self.drop_first_reply = False
        self.sockets = []
        self.calls = []
        self.reject = False
        self.hold_auth = False
        self.fail_connections = False
        self.process_id = 'fake-process-409'
        self.state = {'workspace': '/work/retained', 'providers': [
            {'key': 'anthropic', 'label': 'Claude', 'models': ['fixture']}],
            'nodes': [{'id': 'node-409', 'title': 'Claude', 'provider': 'anthropic',
                       'profile': 'native', 'state': 'ready', 'session_id': 'session-409', 'launch_generation': 3,
                       'workspace': '/work/retained',
                       'layout': {'x': 20, 'y': 20, 'width': 650, 'height': 570}}],
            'links': [], 'receipts': []}

    async def route(self, route):
        if route.request.method == 'POST':
            body = route.request.post_data_json
            self.calls.append(body)
            if body['action'] == 'close':
                self.state['nodes'] = []
            elif body['action'] == 'restart':
                node = self.state['nodes'][0]
                if body.get('expected_generation') != node['launch_generation']:
                    await route.fulfill(status=409, json={'error': 'Terminal changed; review before restarting.'})
                    return
                node['launch_generation'] += 1
                self.process_id = 'replacement-process-409'
                self.output = 'NEW_CONVERSATION\r\n$ '
                self.draft = ''
                self.attached = False
                self.segments = [{'sequence': 0, 'data': self.output}]
                self.reply_keys.clear()
        await route.fulfill(json={'result': deepcopy(self.state)} if route.request.method == 'POST' else deepcopy(self.state))

    async def socket(self, ws):
        self.sockets.append(ws)
        try:
            hello = json.loads(await ws.recv())
            assert hello == {'token': 'fixture-token'}
            if self.reject:
                await ws.close(4401, 'Unauthorized')
                return
            if self.fail_connections:
                await ws.close(1011, 'Transport unavailable')
                return
            if not self.hold_auth:
                await self.authorize(ws)
            async for raw in ws:
                packet = json.loads(raw)
                if packet.get('type') == 'terminal_reply':
                    self.reply_packets.append(packet)
                    key = (packet['launch_generation'], packet['sequence'], packet['ordinal'])
                    if self.drop_first_reply:
                        self.drop_first_reply = False
                        await ws.close(1000)
                        return
                    if key in self.reply_keys:
                        continue
                    self.reply_keys.add(key)
                    self.protocol_inputs.append(packet['data'])
                elif packet.get('type') == 'input':
                    self.inputs.append(packet['data'])
                    if packet['data'].startswith('\x1b[') and packet['data'].endswith('R'):
                        self.protocol_inputs.append(packet['data'])
                        continue
                    self.draft += packet['data']
                    await self.emit(packet['data'], ws)
        except ConnectionClosed:
            pass

    async def authorize(self, ws):
        await ws.send(json.dumps({'type': 'state', 'state': 'ready', 'snapshot_pending': True}))
        if self.drop_first_snapshot:
            self.drop_first_snapshot = False
            self.attached = True
            await ws.close(1000)
            return
        await ws.send(json.dumps({'type': 'output', 'data': self.output, 'snapshot': True, 'reattach': self.attached, 'launch_generation': self.state['nodes'][0]['launch_generation'], 'segments': self.segments, 'truncated': self.truncated}))
        self.attached = True

    async def emit(self, text, ws=None):
        sequence = self.segments[-1]['sequence'] + 1
        self.segments.append({'sequence': sequence, 'data': text})
        self.output += text
        if ws is not None:
            await ws.send(json.dumps({'type': 'output', 'data': text, 'sequence': sequence,
                                      'launch_generation': self.state['nodes'][0]['launch_generation']}))



@pytest.fixture
async def recovery_page(request):
    api = RetainedTerminal()
    if getattr(request, 'param', None) in ['startup-query', 'dropped-startup']:
        api.output += '\x1b[6n'
        api.segments[0]['data'] = api.output
    api.drop_first_snapshot = getattr(request, 'param', None) == 'dropped-startup'
    terminal_js, fit_js, terminal_css = xterm_assets()
    async with serve(api.socket, '127.0.0.1', 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with async_playwright() as playwright:
            # Mocked HTTP has no Chromium network address space; permit only this
            # test browser to reach the real loopback WS fixture. No product flag.
            browser = await playwright.chromium.launch(headless=True, args=['--disable-gpu', '--disable-features=LocalNetworkAccessChecks'])
            page = await browser.new_page(viewport={'width': 1500, 'height': 980})
            page.set_default_timeout(4000)
            errors = []
            diagnostics = []
            page.on('console', lambda message: diagnostics.append(message.text))
            page.on('requestfailed', lambda request: diagnostics.append(request.failure))
            page.on('pageerror', lambda error: errors.append(str(error)))
            await page.route('**/api/deepsleep', api.route)
            await page.route('**/api/model-catalog**', model_catalog(api))
            await page.route('**/api/projects', lambda route: route.fulfill(json={'projects': []}))
            await page.route('**/api/deepsleep/files', lambda route: route.fulfill(json={
                'workspace': '/work/retained', 'path': '', 'entries': []}))
            await page.route('**/assets/avatars/*', avatar_asset)
            await page.route(f'http://127.0.0.1:{port}/', lambda route: route.fulfill(
                content_type='text/html', body='''<!doctype html><html data-dream-view="deepsleep"><body>
                <script>const TOKEN='fixture-token';</script></body></html>'''))
            await page.goto(f'http://127.0.0.1:{port}/')
            async def load_assets():
                for path in [terminal_css, STATIC / 'deepsleep.css', STATIC / 'deepsleep-drawer.css']:
                    await page.add_style_tag(path=str(path))
                for path in [terminal_js, fit_js, STATIC / 'deepsleep-drawer.js', STATIC / 'deepsleep-flow.js', CATALOG_JS, STATIC / 'deepsleep.js']:
                    if path.name == 'deepsleep.js':
                        await page.evaluate('''() => { const T=window.Terminal; window.fixtureTerminals=[];
                          window.Terminal=class extends T {constructor(o){super(o);fixtureTerminals.push(this);}};}''')
                    await page.add_script_tag(path=str(path))
            async def reload_page():
                await page.reload()
                await load_assets()
            api.reload_page = reload_page
            await load_assets()
            try:
                await expect(page.locator('.ds-terminal-status')).to_contain_text('Disconnected' if getattr(request, 'param', None) == 'dropped-startup' else 'Transport ready')
            except AssertionError:
                print('WS diagnostics:', diagnostics, 'accepted sockets:', len(api.sockets), 'port:', port)
                raise
            yield page, api, errors
            await browser.close()


BUFFER = '''()=>{const b=fixtureTerminals[0].buffer.active;
return Array.from({length:b.length},(_,i)=>b.getLine(i).translateToString(true)).join('\\n');}'''


async def test_manual_reconnect_resyncs_history_without_replaying_input(recovery_page):
    page, api, errors = recovery_page
    card = page.locator('.ds-node')
    await card.locator('.xterm-helper-textarea').focus()
    await page.keyboard.type('unsent draft')
    await page.wait_for_function("()=>fixtureTerminals[0].buffer.active.getLine(1).translateToString(true).includes('unsent draft')")
    before = deepcopy(api.state['nodes'][0])
    await api.sockets[-1].close(1000)
    await expect(card.locator('.ds-recovery')).to_contain_text('Reconnect')
    await expect(card.get_by_role('button', name='Restart Claude')).to_be_visible()
    await card.get_by_role('button', name='Reconnect Claude').click()
    await expect(card.locator('.ds-terminal-status')).to_contain_text('Transport ready')
    await page.wait_for_timeout(150)
    text = await page.evaluate(BUFFER)
    assert text.count('RETAINED_HISTORY') == 1
    assert text.count('unsent draft') == 1
    assert api.draft == 'unsent draft'
    assert api.state['nodes'][0] == before
    assert api.process_id == 'fake-process-409'
    assert not api.calls
    assert not errors


async def test_auth_rejection_never_auto_retries_and_manual_waits_for_state(recovery_page):
    page, api, errors = recovery_page
    card = page.locator('.ds-node')
    api.reject = True
    await api.sockets[-1].close(4401, 'Unauthorized')
    await expect(card.locator('.ds-recovery')).to_contain_text('access')
    await page.wait_for_timeout(1300)
    assert len(api.sockets) == 1
    api.reject = False
    api.hold_auth = True
    await card.get_by_role('button', name='Reconnect Claude').click()
    await expect(card.locator('.ds-terminal-status')).to_contain_text('Checking access')
    await card.locator('.xterm-helper-textarea').focus()
    await page.keyboard.type('blocked')
    assert not api.inputs
    await api.authorize(api.sockets[-1])
    await expect(card.locator('.ds-terminal-status')).to_contain_text('Transport ready')
    await page.keyboard.type('accepted')
    await page.wait_for_timeout(100)
    assert api.draft == 'accepted'
    assert not errors


async def test_transport_reconnect_is_bounded_and_deleted_nodes_do_not_resurrect(recovery_page):
    page, api, errors = recovery_page
    api.fail_connections = True
    await api.sockets[-1].close(1011)
    await expect(page.locator('.ds-recovery')).to_contain_text('Reconnect')
    await page.wait_for_timeout(7800)
    assert len(api.sockets) == 4  # three attempts, even if every new socket opens
    await page.wait_for_timeout(1200)
    assert len(api.sockets) == 4
    await expect(page.get_by_role('button', name='Reconnect Claude')).to_be_enabled()
    api.fail_connections = False
    await page.get_by_role('button', name='Reconnect Claude').click()
    await expect(page.locator('.ds-terminal-status')).to_contain_text('Transport ready')
    await api.sockets[-1].close(1011)
    count = len(api.sockets)
    api.state['nodes'] = []
    await sync(page)
    await expect(page.locator('.ds-node')).to_have_count(0)
    await page.wait_for_timeout(1500)
    assert len(api.sockets) == count
    assert not errors


async def test_restart_requires_review_and_escape_preserves_terminal(recovery_page):
    page, api, errors = recovery_page
    await api.sockets[-1].close(1000)
    await page.get_by_role('button', name='Restart Claude').click()
    dialog = page.get_by_role('dialog', name='Restart terminal')
    await expect(dialog).to_contain_text('new conversation')
    await expect(dialog).to_contain_text('/work/retained')
    assert not api.calls
    await dialog.press('Escape')
    await expect(dialog).not_to_be_visible()
    await expect(page.get_by_role('button', name='Restart Claude')).to_be_focused()
    assert not api.calls
    assert not errors


async def test_healthy_terminal_has_a_reviewable_restart_control(recovery_page):
    page, api, errors = recovery_page
    await page.get_by_role('button', name='Terminal tools for Claude').click()
    await page.get_by_role('button', name='Restart terminal…', exact=True).click()
    dialog = page.get_by_role('dialog', name='Restart terminal')
    await expect(dialog).to_contain_text('new conversation')
    await expect(dialog).to_contain_text('running')
    assert not api.calls
    await dialog.get_by_role('button', name='Cancel', exact=True).click()
    assert not api.calls
    assert not errors


async def test_transient_reconnect_preserves_files_and_layout(recovery_page):
    page, api, errors = recovery_page
    card = page.locator('.ds-node')
    await card.get_by_role('button', name='File explorer for Claude').click()
    explorer = card.locator('.ds-file-explorer')
    await expect(explorer).to_be_visible()
    await explorer.get_by_role('separator', name='Resize file explorer').press('ArrowRight')
    width = await explorer.evaluate('(e)=>e.getBoundingClientRect().width')
    layout = deepcopy(api.state['nodes'][0]['layout'])
    await explorer.get_by_role('button', name='Expand or restore terminal for files').click()
    await api.sockets[-1].close(1011)
    await expect(card.locator('.ds-recovery')).to_be_visible()
    await page.screenshot(path='/tmp/dream409-disconnected-desktop.png')
    await page.wait_for_timeout(1250)
    await expect(card.locator('.ds-terminal-status')).to_contain_text('Transport ready')
    assert len(api.sockets) == 2
    assert (await page.evaluate(BUFFER)).count('RETAINED_HISTORY') == 1
    await expect(explorer).to_be_visible()
    assert await explorer.evaluate('(e)=>e.getBoundingClientRect().width') == width
    assert api.state['nodes'][0]['layout'] == layout
    assert not api.inputs
    assert not [c for c in api.calls if c['action'] in ['restart', 'create', 'send']]
    await explorer.get_by_role('button', name='Close file explorer').click()
    await page.set_viewport_size({'width': 390, 'height': 844})
    await api.sockets[-1].close(1000)
    await expect(card.locator('.ds-recovery')).to_be_visible()
    await page.screenshot(path='/tmp/dream409-disconnected-mobile.png')
    await expect(card.get_by_role('button', name='Reconnect Claude')).to_be_visible()
    await card.get_by_role('button', name='Restart Claude').focus()
    await page.keyboard.press('Enter')
    await expect(page.get_by_role('dialog', name='Restart terminal')).to_be_visible()
    await page.screenshot(path='/tmp/dream409-restart-mobile.png')
    await page.keyboard.press('Escape')
    assert not errors


async def test_confirmed_restart_is_new_conversation_and_keeps_repository(recovery_page):
    page, api, errors = recovery_page
    await page.get_by_role('button', name='Terminal tools for Claude').click()
    await page.get_by_role('button', name='Restart terminal…', exact=True).click()
    dialog = page.get_by_role('dialog', name='Restart terminal')
    assert not api.calls
    await dialog.get_by_role('button', name='Confirm restart terminal').click()
    await expect(dialog).not_to_be_visible()
    await expect(page.locator('.ds-terminal-status')).to_contain_text('Transport ready')
    await page.wait_for_timeout(100)
    assert api.calls == [{'action': 'restart', 'node': 'node-409', 'replace': True, 'expected_generation': 3}]
    assert api.process_id == 'replacement-process-409'
    assert api.state['nodes'][0]['workspace'] == '/work/retained'
    assert not api.inputs
    assert 'NEW_CONVERSATION' in await page.evaluate(BUFFER)
    assert 'RETAINED_HISTORY' not in await page.evaluate(BUFFER)
    assert not errors


async def test_stale_restart_refusal_keeps_review_and_does_not_retry(recovery_page):
    page, api, errors = recovery_page
    await page.get_by_role('button', name='Terminal tools for Claude').click()
    await page.get_by_role('button', name='Restart terminal…', exact=True).click()
    dialog = page.get_by_role('dialog', name='Restart terminal')
    api.state['nodes'][0]['launch_generation'] = 4
    await dialog.get_by_role('button', name='Confirm restart terminal').click()
    await expect(dialog).to_contain_text('Terminal changed; review before restarting.')
    await expect(dialog.get_by_role('button', name='Confirm restart terminal')).to_be_disabled()
    assert len(api.calls) == 1
    assert api.process_id == 'fake-process-409'
    assert not api.inputs
    await dialog.get_by_role('button', name='Close', exact=True).click()
    await page.get_by_role('button', name='Reconnect Claude').click()
    await expect(page.locator('.ds-terminal-status')).to_contain_text('Transport ready')
    assert len(api.calls) == 1
    assert not errors


async def wait_until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(.01)


@pytest.mark.parametrize('recovery_page', ['startup-query'], indirect=True)
async def test_replayed_terminal_query_never_writes_a_second_reply(recovery_page):
    page, api, errors = recovery_page
    await wait_until(lambda: len(api.protocol_inputs) == 1)
    assert api.draft == ''
    await api.sockets[-1].close(1000)
    await page.get_by_role('button', name='Reconnect Claude').click()
    await expect(page.locator('.ds-terminal-status')).to_contain_text('Transport ready')
    await page.wait_for_timeout(150)
    assert len(api.protocol_inputs) == 1, 'Historical query replay wrote a new terminal response into the PTY'
    await api.emit('\x1b[6n', api.sockets[-1])
    await wait_until(lambda: len(api.protocol_inputs) == 2)
    assert api.draft == ''
    assert not errors


@pytest.mark.parametrize('recovery_page', ['startup-query'], indirect=True)
async def test_fresh_page_uses_server_reattach_marker_to_suppress_history_replies(recovery_page):
    page, api, errors = recovery_page
    await wait_until(lambda: len(api.protocol_inputs) == 1)
    await api.reload_page()
    await expect(page.locator('.ds-terminal-status')).to_contain_text('Transport ready')
    await page.wait_for_timeout(150)
    assert len(api.protocol_inputs) == 1
    assert not api.draft
    await api.emit('\x1b[6n', api.sockets[-1])
    await wait_until(lambda: len(api.protocol_inputs) == 2)
    assert not errors


async def test_replaced_process_requires_manual_reattach(recovery_page):
    page, api, errors = recovery_page
    await api.sockets[-1].close(4410, 'Terminal process changed')
    await expect(page.locator('.ds-recovery')).to_contain_text('new conversation')
    await page.wait_for_timeout(1300)
    assert len(api.sockets) == 1
    assert not api.inputs
    await page.get_by_role('button', name='Reconnect Claude').click()
    await expect(page.locator('.ds-terminal-status')).to_contain_text('Transport ready')
    assert len(api.sockets) == 2
    assert not api.inputs
    assert not errors


@pytest.mark.parametrize('recovery_page', ['startup-query'], indirect=True)
async def test_new_offline_query_is_answered_while_old_answer_is_not_replayed(recovery_page):
    page, api, errors = recovery_page
    await wait_until(lambda: len(api.protocol_inputs) == 1)
    await api.sockets[-1].close(1000)
    await api.emit('\x1b[6n')
    await page.get_by_role('button', name='Reconnect Claude').click()
    await expect(page.locator('.ds-terminal-status')).to_contain_text('Transport ready')
    await wait_until(lambda: len(api.protocol_inputs) == 2)
    assert not api.draft
    assert {packet['sequence'] for packet in api.reply_packets} == {0, 1}
    assert not errors


@pytest.mark.parametrize('recovery_page', ['dropped-startup'], indirect=True)
async def test_first_dropped_snapshot_recovers_unanswered_startup_query(recovery_page):
    page, api, errors = recovery_page
    assert not api.protocol_inputs
    await page.get_by_role('button', name='Reconnect Claude').click()
    await expect(page.locator('.ds-terminal-status')).to_contain_text('Transport ready')
    await wait_until(lambda: len(api.protocol_inputs) == 1)
    assert not api.draft
    assert not errors


async def test_multiple_offline_queries_keep_distinct_reply_ordinals(recovery_page):
    page, api, errors = recovery_page
    await api.sockets[-1].close(1000)
    await api.emit('\x1b[5n\x1b[6n')
    await page.get_by_role('button', name='Reconnect Claude').click()
    await expect(page.locator('.ds-terminal-status')).to_contain_text('Transport ready')
    await wait_until(lambda: len(api.protocol_inputs) == 2)
    assert [p['ordinal'] for p in api.reply_packets] == [0, 1]
    assert len({p['sequence'] for p in api.reply_packets}) == 1
    await api.sockets[-1].close(1000)
    await page.get_by_role('button', name='Reconnect Claude').click()
    await expect(page.locator('.ds-terminal-status')).to_contain_text('Transport ready')
    await page.wait_for_timeout(150)
    assert len(api.protocol_inputs) == 2
    assert not api.draft
    assert not errors


async def test_lost_reply_before_server_acceptance_can_recover(recovery_page):
    page, api, errors = recovery_page
    api.drop_first_reply = True
    await api.emit('\x1b[6n', api.sockets[-1])
    await expect(page.locator('.ds-terminal-status')).to_contain_text('Disconnected')
    assert not api.protocol_inputs
    await page.get_by_role('button', name='Reconnect Claude').click()
    await expect(page.locator('.ds-terminal-status')).to_contain_text('Transport ready')
    await wait_until(lambda: len(api.protocol_inputs) == 1)
    assert len(api.reply_packets) == 2
    assert len({(p['sequence'], p['ordinal']) for p in api.reply_packets}) == 1
    assert not api.draft
    assert not errors


async def test_query_split_across_retained_segments_and_owner_input_stay_distinct(recovery_page):
    page, api, errors = recovery_page
    await api.emit('\x1b[', api.sockets[-1])
    await api.emit('6n', api.sockets[-1])
    await wait_until(lambda: len(api.protocol_inputs) == 1)
    assert api.reply_packets[0]['sequence'] == 2
    await page.locator('.xterm-helper-textarea').focus()
    await page.keyboard.type('owner draft')
    await wait_until(lambda: api.draft == 'owner draft')
    assert ''.join(api.inputs) == 'owner draft'
    await api.sockets[-1].close(1000)
    await page.get_by_role('button', name='Reconnect Claude').click()
    await expect(page.locator('.ds-terminal-status')).to_contain_text('Transport ready')
    await page.wait_for_timeout(150)
    assert len(api.protocol_inputs) == 1
    assert api.draft == 'owner draft'
    assert not errors


@pytest.mark.parametrize('query', [
    '\x1b[5n', '\x1b[6n', '\x1b[?6n', '\x1b[c', '\x1b[>c',
    '\x1b[4$p', '\x1b[?25$p', '\x1b]4;1;?\x1b\\', '\x1b]10;?\x1b\\',
    '\x1b]11;?\x1b\\', '\x1b]12;?\x1b\\', '\x1bP$qm\x1b\\', '\x1b[?1004h',
    '\x1b[14t', '\x1b[16t', '\x1b[18t',
])
async def test_vendored_terminal_query_families_use_reply_identity(recovery_page, query):
    page, api, errors = recovery_page
    if query.endswith('t'):
        await page.evaluate('fixtureTerminals[0].options.windowOptions={getWinSizePixels:true,getCellSizePixels:true,getWinSizeChars:true}')
    await api.emit(query, api.sockets[-1])
    await wait_until(lambda: len(api.protocol_inputs) == 1)
    assert not api.inputs, 'Parser response used the owner input channel'
    await api.sockets[-1].close(1000)
    await page.get_by_role('button', name='Reconnect Claude').click()
    await expect(page.locator('.ds-terminal-status')).to_contain_text('Transport ready')
    await page.wait_for_timeout(100)
    assert len(api.protocol_inputs) == 1
    assert not api.inputs
    assert not errors


async def test_truncated_multisegment_history_withholds_replies_but_live_query_works(recovery_page):
    page, api, errors = recovery_page
    await api.sockets[-1].close(1000)
    api.truncated = True
    api.segments = [{'sequence': 41, 'data': 'partial-prefix\x1b[5n'},
                    {'sequence': 42, 'data': '\x1b[6n'}]
    api.output = ''.join(segment['data'] for segment in api.segments)
    await page.get_by_role('button', name='Reconnect Claude').click()
    await expect(page.locator('.ds-terminal-status')).to_contain_text('Transport ready')
    await page.wait_for_timeout(100)
    assert not api.protocol_inputs
    await expect(page.locator('.ds-node-note')).to_contain_text('restored history were withheld')
    await api.emit('\x1b[6n', api.sockets[-1])
    await wait_until(lambda: len(api.protocol_inputs) == 1)
    assert api.reply_packets[0]['sequence'] == 43
    assert not api.inputs
    assert not errors
