"""Read-only comparison preparation through real HTTP, stores and artifact registry."""
import asyncio
from contextlib import suppress
import hashlib
import json
from types import SimpleNamespace

from bs4 import BeautifulSoup
import httpx
import pytest
from starlette.applications import Starlette

from dream import config
from dream.core.backends.base import Event
from dream.gui.artifacts import ArtifactRegistry
from dream.gui.design_board import BoardBusy, DesignBoardStore
from dream.gui.design_board_compare import routes


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    server = SimpleNamespace(workspace=workspace, session={'session_id': 'test-session'})
    server._workspace = lambda: server.workspace
    server._authorized = lambda request: request.headers.get('x-dream-token') == 'test-token'
    server.artifacts = ArtifactRegistry(server._workspace, lambda: server.session['session_id'],
                                        lambda event: None, store=tmp_path / 'artifacts')
    board = DesignBoardStore(workspace).create('blank', 0)['board']
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=Starlette(routes=routes(server))),
                                base_url='http://testserver', headers={'x-dream-token': 'test-token'}) as http:
        http.workspace, http.server, http.board = workspace, server, board
        async def tick():
            while True:
                await asyncio.sleep(0.01)
        heartbeat = asyncio.create_task(tick())
        try:
            yield http
        finally:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat


def identity(client, **updates):
    return {'workspace': str(client.workspace), 'session_id': 'test-session', 'expected_revision': 1,
            'artboard_id': client.board['artboards'][0]['id'], 'breakpoint': 'base', **updates}


def payload(client, **updates):
    return {**identity(client), 'source': {'kind': 'html', 'name': 'example.html',
                                        'html': '<!doctype html><h1>Hello</h1>'}, **updates}


def register(client, text='<h1>Selected page</h1>', path='site/index.html', registry=None):
    registry = registry or client.server.artifacts
    registry.observe(Event('turn_start', {}))
    registry.observe(Event('tool_use', {'id': 'write', 'name': 'write_file', 'input': {'path': path}}))
    target = client.workspace / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    registry.observe(Event('tool_result', {'id': 'write', 'name': 'write_file', 'content': 'ok'}))
    return registry.snapshot()[-1]['id']


@pytest.mark.parametrize('headers,status', [({'x-dream-token': ''}, 401),
                                          ({'origin': 'https://elsewhere.invalid'}, 403),
                                          ({'origin': 'null'}, 403),
                                          ({'sec-fetch-site': 'cross-site'}, 403)])
async def test_auth_and_origin_guard_both_routes(client, headers, status):
    assert (await client.get('/api/design-board/compare/sources', params=identity(client), headers=headers)).status_code == status
    assert (await client.post('/api/design-board/compare/prepare', json=payload(client), headers=headers)).status_code == status


async def test_selected_html_has_bound_identity_digests_and_no_mutation(client, tmp_path):
    before = {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    response = await client.post('/api/design-board/compare/prepare', json=payload(client, breakpoint='phone'))
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['identity'] == identity(client, breakpoint='phone')
    assert result['viewport'] == {'width': 390, 'height': client.board['artboards'][0]['height']}
    assert result['provenance']['rendering'] == 'static HTML rendering'
    assert result['provenance']['raw_sha256'] == hashlib.sha256(payload(client)['source']['html'].encode()).hexdigest()
    assert result['provenance']['prepared_sha256'] == result['source_digest']
    assert result['source_digest'] == hashlib.sha256(result['html'].encode()).hexdigest()
    assert response.headers['cache-control'] == 'no-store'
    assert response.headers['x-content-type-options'] == 'nosniff'
    assert {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()} == before


@pytest.mark.parametrize('update,status', [({'workspace': '/other'}, 409), ({'session_id': 'other'}, 409),
                                         ({'expected_revision': 0}, 409), ({'expected_revision': True}, 400),
                                         ({'expected_revision': -1}, 400), ({'artboard_id': 'missing'}, 400),
                                         ({'artboard_id': []}, 400), ({'breakpoint': 'wide'}, 400),
                                         ({'unknown': 1}, 400), ({'session_id': ''}, 400)])
async def test_identity_and_revision_rejected(client, update, status):
    assert (await client.post('/api/design-board/compare/prepare', json=payload(client, **update))).status_code == status


async def test_get_requires_exact_single_query_fields(client):
    assert (await client.get('/api/design-board/compare/sources')).status_code == 400
    query = [(k, str(v)) for k, v in identity(client).items()]
    assert (await client.get('/api/design-board/compare/sources', params=query + [('breakpoint', 'phone')])).status_code == 400
    assert (await client.get('/api/design-board/compare/sources', params=identity(client, expected_revision='1.0'))).status_code == 400
    response = await client.get('/api/design-board/compare/sources', params=identity(client))
    assert response.status_code == 200 and response.json()['sources'] == []
    client.server.artifacts = None
    assert (await client.get('/api/design-board/compare/sources', params=identity(client))).json()['sources'] == []


@pytest.mark.parametrize('source', [None, {}, {'kind': 'url', 'url': 'http://localhost'},
                                  {'kind': 'html', 'name': '../page.html', 'html': '<p>x</p>'},
                                  {'kind': 'html', 'name': 'page.html', 'html': 1},
                                  {'kind': 'html', 'name': 'page.html', 'html': '<p>x</p>', 'path': '/tmp/x'},
                                  {'kind': 'artifact', 'id': '../a1', 'version': 1},
                                  {'kind': 'artifact', 'id': 'a1', 'version': True},
                                  {'kind': 'artifact', 'id': 'a1', 'version': 1, 'session': '../private'}])
async def test_source_contract_is_closed(client, source):
    assert (await client.post('/api/design-board/compare/prepare', json=payload(client, source=source))).status_code == 400


@pytest.mark.parametrize('raw', ['{', '[]', '{"source":{},"source":{}}', '{"expected_revision":NaN}', '{"x":Infinity}'])
async def test_malformed_duplicate_and_nonfinite_json(client, raw):
    assert (await client.post('/api/design-board/compare/prepare', content=raw)).status_code == 400


async def test_stream_html_and_dom_bounds(client, monkeypatch):
    import dream.gui.design_board_compare as compare
    monkeypatch.setattr(compare, 'MAX_REQUEST_BYTES', 100)
    async def chunks():
        yield b' ' * 50
        yield b' ' * 51
    assert (await client.post('/api/design-board/compare/prepare', content=chunks())).status_code == 413
    monkeypatch.setattr(compare, 'MAX_REQUEST_BYTES', 10000)
    monkeypatch.setattr(compare, 'MAX_HTML_BYTES', 50)
    assert (await client.post('/api/design-board/compare/prepare', json=payload(client, source={
        'kind': 'html', 'name': 'page.html', 'html': '<p>' + 'x' * 50 + '</p>'}))).status_code == 400
    monkeypatch.setattr(compare, 'MAX_HTML_BYTES', 1000)
    monkeypatch.setattr(compare, 'MAX_ELEMENTS', 5)
    assert (await client.post('/api/design-board/compare/prepare', json=payload(client, source={
        'kind': 'html', 'name': 'page.html', 'html': '<i>x</i>' * 6}))).status_code == 400


async def test_hostile_html_is_static_and_reports_fidelity_limits(client):
    html = '''<!doctype html><html><head><base href="https://private.invalid/"><meta http-equiv="refresh" content="0;url=https://other.invalid">
      <link rel="stylesheet" href="https://other.invalid/a.css"><style>h1{color:red;background:url(https://other.invalid/x)}</style>
      <script nonce="attacker">fetch('/secret')</script></head><body onload="alert(1)">
      <h1 onclick="alert(1)">Heading</h1><form action="/send"><input autofocus name="message" value="kept"></form>
      <a href="javascript:alert(1)" ping="https://other.invalid">Link text</a><iframe srcdoc="<script>alert(1)</script>"></iframe>
      <object data="/secret"></object><embed src="/secret"><svg><foreignObject><script>alert(1)</script></foreignObject>
      <set attributeName="href" to="javascript:alert(1)"></set><text>Vector label</text></svg></body></html>'''
    response = await client.post('/api/design-board/compare/prepare', json=payload(client, source={
        'kind': 'html', 'name': 'page.html', 'html': html}))
    assert response.status_code == 200, response.text
    result = response.json()
    soup = BeautifulSoup(result['html'], 'html.parser')
    assert not soup.find(['script', 'base', 'meta', 'link', 'iframe', 'object', 'embed', 'foreignobject', 'set'])
    assert all(not any(str(key).lower().startswith('on') or key in ('nonce', 'autofocus', 'action', 'href', 'ping')
                       for key in tag.attrs) for tag in soup.find_all(True))
    assert soup.h1.text == 'Heading' and 'Link text' in soup.get_text() and 'Vector label' in soup.get_text()
    assert any('script' in message.lower() for message in result['warnings'])
    assert any('screenshot' in message.lower() for message in result['warnings'])
    assert any('network' in message.lower() for message in result['warnings'])


async def test_static_sanitization_preserves_styled_navigation_layout_and_mapping_ids(client):
    html = '''<style>a.cta{display:block;padding:12px}form.layout{display:flex;gap:24px}</style>
      <a class="cta" style="width:140px;height:40px" data-dream-node-id="cta"
         href="javascript:alert(1)" target="_top" ping="https://other.invalid">Continue</a>
      <form class="layout" style="width:300px" data-dream-node-id="form" action="/submit" target="_top">
      <input class="field" data-dream-node-id="field" value="visible" formaction="/submit" formtarget="_top">
      <button class="submit">Send</button></form>'''
    response = await client.post('/api/design-board/compare/prepare', json=payload(client, source={
        'kind': 'html', 'name': 'layout.html', 'html': html}))
    assert response.status_code == 200
    soup = BeautifulSoup(response.json()['html'], 'html.parser')
    assert soup.a['class'] == ['cta'] and soup.a['style'] == 'width:140px;height:40px'
    assert soup.a['data-dream-node-id'] == 'cta'
    assert soup.form['class'] == ['layout'] and soup.form['style'] == 'width:300px'
    assert soup.form['data-dream-node-id'] == 'form' and soup.form.input['value'] == 'visible'
    assert soup.style.string == 'a.cta{display:block;padding:12px}form.layout{display:flex;gap:24px}'
    assert not soup.select('[href], [action], [target], [ping], [formaction], [formtarget], [disabled]')


async def test_artifact_selection_freezes_current_dependencies_and_versions(client):
    css = client.workspace / 'site' / 'style.css'
    css.parent.mkdir()
    css.write_text('h1{color:red}')
    aid = register(client, '<link rel="stylesheet" href="style.css"><h1>Saved</h1>')
    listing = (await client.get('/api/design-board/compare/sources', params=identity(client))).json()['sources']
    assert listing == [{'id': aid, 'version': 1, 'session': 'test-session', 'title': 'Saved', 'path': 'site/index.html'}]
    request = payload(client, source={'kind': 'artifact', 'id': aid, 'version': 1})
    first = (await client.post('/api/design-board/compare/prepare', json=request)).json()
    assert 'color:red' in first['html']
    css.write_text('h1{color:blue}')
    second = (await client.post('/api/design-board/compare/prepare', json=request)).json()
    assert 'color:blue' in second['html']
    assert first['provenance']['raw_sha256'] == second['provenance']['raw_sha256']
    assert first['source_digest'] != second['source_digest']
    assert any('current' in message.lower() and 'dependenc' in message.lower() for message in second['warnings'])
    assert (await client.post('/api/design-board/compare/prepare', json=payload(client, source={
        'kind': 'artifact', 'id': aid, 'version': 999}))).status_code == 400


async def test_earlier_artifacts_are_workspace_scoped(client, tmp_path):
    earlier = ArtifactRegistry(client.workspace, 'earlier', lambda event: None, store=tmp_path / 'artifacts')
    aid = register(client, registry=earlier)
    other = tmp_path / 'other'
    other.mkdir()
    foreign = ArtifactRegistry(other, 'foreign', lambda event: None, store=tmp_path / 'artifacts')
    synthetic = SimpleNamespace(workspace=other, server=SimpleNamespace(artifacts=foreign))
    register(synthetic)
    listing = (await client.get('/api/design-board/compare/sources', params=identity(client))).json()['sources']
    assert [row['session'] for row in listing] == ['earlier']
    source = {'kind': 'artifact', 'id': aid, 'version': 1, 'session': 'earlier'}
    assert (await client.post('/api/design-board/compare/prepare', json=payload(client, source=source))).status_code == 200
    assert (await client.post('/api/design-board/compare/prepare', json=payload(client, source={**source, 'session': 'foreign'}))).status_code == 400


@pytest.mark.parametrize('path', ['../secret.html', '.private/secret.html', 'uploads/secret.html', '/secret.html'])
async def test_corrupt_registered_paths_are_never_prepared(client, path, monkeypatch):
    aid = register(client)
    client.server.artifacts.get(aid).path = path
    import dream.gui.design_board_compare as compare
    def forbidden(*args, **kwargs):
        pytest.fail('unsafe artifact reached dependency bundling')
    monkeypatch.setattr(compare, 'prepare_studio_media', forbidden)
    response = await client.post('/api/design-board/compare/prepare', json=payload(client, source={
        'kind': 'artifact', 'id': aid, 'version': 1}))
    assert response.status_code == 400


async def test_bundling_failure_is_refused_without_raw_exception(client, monkeypatch):
    aid = register(client)
    import dream.gui.design_board_compare as compare
    def fail(*args, **kwargs):
        raise ValueError('/private/path secret')
    monkeypatch.setattr(compare, 'prepare_studio_media', fail)
    response = await client.post('/api/design-board/compare/prepare', json=payload(client, source={
        'kind': 'artifact', 'id': aid, 'version': 1}))
    assert response.status_code == 400
    assert '/private/path' not in response.text and 'secret' not in response.text


@pytest.mark.parametrize('change', ['workspace', 'session', 'revision'])
async def test_late_changes_during_preparation_are_conflicts(client, tmp_path, monkeypatch, change):
    import dream.gui.design_board_compare as compare
    original = compare.prepare_studio_media
    aid = register(client)
    def switch(*args, **kwargs):
        result = original(*args, **kwargs)
        if change == 'workspace':
            replacement = tmp_path / 'replacement'
            replacement.mkdir()
            client.server.workspace = replacement
        elif change == 'session':
            client.server.session = {'session_id': 'replacement'}
        else:
            board = DesignBoardStore(client.workspace).state()['board']
            board['title'] = 'Changed while preparing'
            DesignBoardStore(client.workspace).save(board, 1)
        return result
    monkeypatch.setattr(compare, 'prepare_studio_media', switch)
    assert (await client.post('/api/design-board/compare/prepare', json=payload(client, source={
        'kind': 'artifact', 'id': aid, 'version': 1}))).status_code == 409


async def test_switch_while_body_streams_is_conflict(client):
    async def chunks():
        yield json.dumps(payload(client)).encode()
        client.server.session = {'session_id': 'changed'}
    assert (await client.post('/api/design-board/compare/prepare', content=chunks())).status_code == 409


async def test_busy_error_is_retryable_and_missing_workspace_is_controlled(client, monkeypatch):
    original = DesignBoardStore._checked_state
    def busy(*args):
        raise BoardBusy('Design storage is busy.')
    monkeypatch.setattr(DesignBoardStore, '_checked_state', busy)
    response = await client.post('/api/design-board/compare/prepare', json=payload(client))
    assert response.status_code == 503 and response.headers['retry-after'] == '1'
    monkeypatch.setattr(DesignBoardStore, '_checked_state', original)
    assert (await client.post('/api/design-board/compare/prepare', json=payload(client))).status_code == 200
    client.server.workspace = None
    assert (await client.post('/api/design-board/compare/prepare', json=payload(client))).status_code == 400


@pytest.mark.parametrize('breakpoint,width', [('base', None), ('desktop', 1280), ('tablet', 768), ('phone', 390)])
async def test_breakpoint_viewports_match_saved_editor_contract(client, breakpoint, width):
    result = (await client.get('/api/design-board/compare/sources', params=identity(client, breakpoint=breakpoint))).json()
    assert result['viewport']['width'] == (width or client.board['artboards'][0]['width'])


async def test_replaced_artifact_symlink_and_private_workspace_are_refused(client, tmp_path):
    aid = register(client)
    path = client.workspace / 'site' / 'index.html'
    path.unlink()
    outside = tmp_path / 'private.html'
    outside.write_text('<h1>must not be read</h1>')
    path.symlink_to(outside)
    assert (await client.get('/api/design-board/compare/sources', params=identity(client))).json()['sources'] == []
    reply = await client.post('/api/design-board/compare/prepare', json=payload(client, source={
        'kind': 'artifact', 'id': aid, 'version': 1}))
    assert reply.status_code == 400 and 'must not be read' not in reply.text


async def test_after_worker_session_change_and_retry_are_safe(client, monkeypatch):
    import dream.gui.design_board_compare as compare
    original = compare.run_in_threadpool
    calls = 0
    async def switch_after_worker(*args, **kwargs):
        nonlocal calls
        result = await original(*args, **kwargs)
        calls += 1
        if calls == 1:
            client.server.session = {}
        return result
    monkeypatch.setattr(compare, 'run_in_threadpool', switch_after_worker)
    assert (await client.post('/api/design-board/compare/prepare', json=payload(client))).status_code == 409
    client.server.session = {'session_id': 'test-session'}
    monkeypatch.setattr(compare, 'run_in_threadpool', original)
    a = (await client.post('/api/design-board/compare/prepare', json=payload(client))).json()
    b = (await client.post('/api/design-board/compare/prepare', json=payload(client))).json()
    assert a == b


async def test_source_listing_rechecks_session_after_registry_work(client, monkeypatch):
    original = client.server.artifacts.library
    def switch():
        result = original()
        client.server.session = {'session_id': 'changed'}
        return result
    monkeypatch.setattr(client.server.artifacts, 'library', switch)
    assert (await client.get('/api/design-board/compare/sources', params=identity(client))).status_code == 409


async def test_studio_live_session_property_is_used(client):
    client.server._session = {'session_id': 'actual-session'}
    reply = await client.post('/api/design-board/compare/prepare', json=payload(client, session_id='actual-session'))
    assert reply.status_code == 200
    assert (await client.post('/api/design-board/compare/prepare', json=payload(client))).status_code == 409


async def test_dom_depth_attribute_and_prepared_size_are_bounded(client, monkeypatch):
    import dream.gui.design_board_compare as compare
    monkeypatch.setattr(compare, 'MAX_DEPTH', 4)
    response = await client.post('/api/design-board/compare/prepare', json=payload(client, source={
        'kind': 'html', 'name': 'deep.html', 'html': '<div>' * 6 + 'x' + '</div>' * 6}))
    assert response.status_code == 400
    monkeypatch.setattr(compare, 'MAX_ATTRIBUTES', 2)
    response = await client.post('/api/design-board/compare/prepare', json=payload(client, source={
        'kind': 'html', 'name': 'attrs.html', 'html': '<div a="1" b="2" c="3">x</div>'}))
    assert response.status_code == 400
    monkeypatch.setattr(compare, 'MAX_PREPARED_BYTES', 8)
    assert (await client.post('/api/design-board/compare/prepare', json=payload(client))).status_code == 400


@pytest.mark.parametrize('html,limit,value', [('<i>x</i>' * 6, 'MAX_ELEMENTS', 5),
                                          ('<i>' * 6 + 'x' + '</i>' * 6, 'MAX_DEPTH', 5),
                                          ('<p a="1" b="2" c="3">x</p>', 'MAX_ATTRIBUTES', 2)])
@pytest.mark.parametrize('kind', ['html', 'artifact'])
async def test_raw_structure_limits_precede_dom_and_dependency_work(client, monkeypatch, html, limit, value, kind):
    import dream.gui.design_board_compare as compare
    if kind == 'artifact':
        aid = register(client, html)
        source = {'kind': 'artifact', 'id': aid, 'version': 1}
    else:
        source = {'kind': 'html', 'name': 'bounded.html', 'html': html}
    def forbidden(*args, **kwargs):
        pytest.fail('over-limit HTML reached DOM parsing or dependency bundling')
    monkeypatch.setattr(compare, limit, value)
    monkeypatch.setattr(compare, 'BeautifulSoup', forbidden)
    monkeypatch.setattr(compare, 'prepare_studio_media', forbidden)
    assert (await client.post('/api/design-board/compare/prepare', json=payload(client, source=source))).status_code == 400


async def test_bundled_structure_is_preflighted_before_sanitizer_dom(client, monkeypatch):
    import dream.gui.design_board_compare as compare
    aid = register(client)
    monkeypatch.setattr(compare, 'MAX_ELEMENTS', 5)
    monkeypatch.setattr(compare, 'prepare_studio_media', lambda *args, **kwargs: '<i>x</i>' * 6)
    def forbidden(*args, **kwargs):
        pytest.fail('over-limit prepared HTML reached sanitizer DOM parsing')
    monkeypatch.setattr(compare, 'BeautifulSoup', forbidden)
    assert (await client.post('/api/design-board/compare/prepare', json=payload(client, source={
        'kind': 'artifact', 'id': aid, 'version': 1}))).status_code == 400
