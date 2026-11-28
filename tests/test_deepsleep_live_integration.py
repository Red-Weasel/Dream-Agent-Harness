"""Shipped browser + real Dream child CLIs + controlled HTTP model, no GPUs."""
import asyncio
from contextlib import asynccontextmanager, contextmanager, nullcontext
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import async_playwright, expect

from dream import config
from dream.core import providers
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from test_deepsleep_launch_follow_ui import new_terminal
from test_deepsleep_ui import STATIC


class ModelHTTP(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path.startswith('/v1/models'):
            data = {'object': 'list', 'data': [{'id': 'controlled-model', 'object': 'model'}]}
        else:
            data = {'total_slots': 1, 'slot_ctx': 32768, 'prompt_cache_slots': 1,
                    'default_generation_settings': {'n_ctx': 32768},
                    'vision': {'ready': False, 'reason': 'controlled text fixture'},
                    'lanes': 1, 'lanes_active': 0, 'inflight': 0, 'queued': 0}
        raw = json.dumps(data).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.requests.append(payload)
        chunks = [dict(id='fixture', object='chat.completion.chunk', model='controlled-model',
            choices=[{'index': 0, 'delta': {'role': 'assistant', 'content': 'Fixture verified.'}, 'finish_reason': None}]),
            dict(id='fixture', object='chat.completion.chunk', model='controlled-model',
            choices=[{'index': 0, 'delta': {}, 'finish_reason': 'stop'}],
            usage={'prompt_tokens': 10, 'completion_tokens': 3, 'total_tokens': 13})]
        raw = ''.join('data: ' + json.dumps(c) + '\n\n' for c in chunks).encode() + b'data: [DONE]\n\n'
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


async def eventually(predicate, seconds=25):
    end = asyncio.get_running_loop().time() + seconds
    while not predicate():
        assert asyncio.get_running_loop().time() < end, 'Actual Dream child did not reach the expected state'
        await asyncio.sleep(0.1)


@contextmanager
def fixture_model(handler, **state):
    http = ThreadingHTTPServer(('127.0.0.1', 0), handler)
    http.requests = []
    for name, value in state.items():
        setattr(http, name, value)
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    try:
        yield http
    finally:
        release = getattr(http, 'release_turn', None)
        if release is not None:
            release.set()
        http.shutdown()
        http.server_close()
        thread.join(timeout=2)


@asynccontextmanager
async def live_factory(runtime, workspace, monkeypatch, session_id, *,
                       handler=ModelHTTP, provider='machx', **model_state):
    from dream.gui import deepsleep

    monkeypatch.delenv('DREAM_DESKTOP_SESSION_FILE', raising=False)
    monkeypatch.setattr(config, 'ROOT', runtime)
    login_env = deepsleep.login_env

    def fixture_login_env(*args, **kwargs):
        return {**login_env(*args, **kwargs), 'DREAM_MONITOR': '0'}

    monkeypatch.setattr(deepsleep, 'login_env', fixture_login_env)
    model = fixture_model(handler, **model_state) if handler else nullcontext(None)
    with model as http:
        if http is not None:
            monkeypatch.setitem(
                providers.PROVIDERS, 'machx',
                replace(providers.PROVIDERS['machx'],
                        base_url=f'http://127.0.0.1:{http.server_port}/v1'),
            )
        server = StudioServer(EventBus(), session={
            'session_id': session_id, 'workspace': str(workspace), 'provider': provider,
        })
        try:
            url = await server.start()
            yield server, url, http
        finally:
            # A failed browser interaction must also release a held fake turn.
            if http is not None and hasattr(http, 'release_turn'):
                http.release_turn.set()
            await server.stop()


@asynccontextmanager
async def factory_page(url, width, height, *, capture='', timeout=15000, **options):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True, args=['--disable-gpu'])
        try:
            page = await browser.new_page(
                viewport={'width': width, 'height': height}, **options,
            )
            page.set_default_timeout(timeout)
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            await page.route('**/api/accounts', lambda route: route.fulfill(json={'accounts': []}))
            if capture:
                source = (STATIC / 'vendor/xterm.js').read_text() + capture
                await page.route('**/assets/vendor/xterm.js', lambda route: route.fulfill(
                    content_type='text/javascript', body=source))
            await page.route('**/api/model-catalog*', fixture_catalog)
            await page.goto(url.replace('/#', '/?companion=1#'))
            await page.get_by_role('button', name='Go to Factory', exact=True).click()
            yield page, errors
        finally:
            await browser.close()


def terminal_card(page, node):
    return page.locator(f'.ds-node[data-node="{node.id}"]')


async def workflow_input_ready(card):
    await expect(card).to_have_attribute('data-state', 'ready')
    await card.locator('.ds-terminal-status[hidden]').wait_for(state='attached')
    await card.locator('.ds-terminal:not([inert]) .xterm-helper-textarea').wait_for(
        state='attached')


async def fixture_catalog(route):
    query = parse_qs(urlsplit(route.request.url).query, keep_blank_values=True)
    fields = route.request.post_data_json if route.request.method == 'POST' else {
        key: values[0] for key, values in query.items()
    }
    await route.fulfill(json={
        'provider': fields['provider'], 'transport': fields['transport'],
        'state': 'ready', 'models': [],
    })


async def create_terminal_from_dialog(page, provider, experience, workspace):
    dialog, _ = await new_terminal(page)
    await dialog.get_by_label('New terminal provider', exact=True).select_option(provider)
    profile = dialog.get_by_label('Terminal experience', exact=True)
    if provider == 'machx':
        await expect(profile).to_be_disabled()
    else:
        await profile.select_option(experience)
    await expect(profile).to_have_value(experience)
    await dialog.get_by_label('Session repository folder', exact=True).fill(str(workspace))
    await dialog.get_by_role('button', name='Create terminal', exact=True).click()
    await expect(dialog).to_be_hidden()


async def sync_factory_workspace(page):
    await page.get_by_role('button', name='Workspace menu', exact=True).click()
    menu = page.get_by_role('dialog', name='Workspace menu', exact=True)
    async with page.expect_response(lambda response:
        response.request.method == 'GET' and urlsplit(response.url).path == '/api/deepsleep'
    ) as synced:
        await menu.get_by_role('button', name='Sync workspace', exact=True).click()
    assert (await synced.value).ok
    await expect(menu.get_by_role('status')).to_contain_text('Workspace synced.')
    await menu.get_by_role('button', name='Close workspace menu', exact=True).click()


NORMAL_BUFFER_CAPTURE = r'''
window.terminals = [];
const Base = window.Terminal;
window.Terminal = class extends Base {
  constructor(...args) { super(...args); terminals.push(this); }
};
window.transcript = () => {
  const b = terminals[0].buffer.normal;
  return Array.from({length: b.length}, (_, i) => b.getLine(i).translateToString(true)).join('\n');
};
'''


async def test_shipped_ui_real_dream_terminals_and_linked_completion(tmp_path, monkeypatch):
    runtime, workspace = tmp_path / 'isolated-runtime', tmp_path / 'workspace'
    runtime.mkdir()
    workspace.mkdir()
    async with live_factory(
        runtime, workspace, monkeypatch, 'actual-child-fixture',
    ) as (server, url, http):
        board = server._board()
        async with factory_page(url, 1700, 1050, timeout=10000) as (page, errors):
            made = []
            for count in (1, 2):
                await create_terminal_from_dialog(page, 'machx', 'dream', workspace)
                await eventually(lambda: len(board.nodes) == count)
                node = list(board.nodes.values())[-1]
                await eventually(lambda: node.state == 'ready' and node.address)
                made.append(node)
            a, b = made
            await sync_factory_workspace(page)
            await expect(page.locator('.ds-node')).to_have_count(2)
            assert a.process.pid != b.process.pid

            messages = page.get_by_role(
                'button', name='Message Board: show connections and delivery activity', exact=True)
            await messages.click()
            await page.get_by_text('Connections and delivery details', exact=True).click()
            await page.get_by_label('Automatically forward completed replies on new links').check()
            await messages.click()

            first, second = terminal_card(page, a), terminal_card(page, b)
            await first.get_by_role('button', name='Link from ' + a.title, exact=True).click()
            await second.get_by_role('button', name='Link to ' + b.title, exact=True).click()
            await expect(page.locator('.ds-wire')).to_have_count(1)
            assert next(iter(board.links.values()))['auto_forward'] is True

            await messages.click()
            await workflow_input_ready(first)
            await first.locator('.xterm-helper-textarea').focus()
            await page.keyboard.type('Reply with a brief test result.')
            await page.keyboard.press('Enter')
            await eventually(lambda: any(
                r['target'] == b.id and r['state'] == 'completed'
                for r in board.receipts.values()), 30)
            owner, forwarded = sorted(board.receipts.values(), key=lambda r: r['hops'])
            assert (owner['source'], owner['target'], owner['state']) == ('owner', a.id, 'completed')
            assert (forwarded['source'], forwarded['target'], forwarded['state']) == (a.id, b.id, 'completed')
            assert forwarded['root_id'] == owner['id']
            assert len(http.requests) == 2
            assert http.requests[0]['messages'][-1]['content'].startswith('Reply with a brief test result.\n\n')
            received = http.requests[1]['messages'][-1]['content']
            assert received.startswith('External linked-session material.')
            assert f'Source session: {a.id}\n' in received and 'Fixture verified.' in received
            await sync_factory_workspace(page)
            await page.screenshot(path=str(tmp_path / 'linked-completion.png'))
            assert not errors
    assert all(node.process.returncode is not None and node.master is None for node in made)
