"""Global artifacts remain bounded, owner-authenticated and output-scoped."""
import base64
import io
import os

from bs4 import BeautifulSoup
from PIL import Image
import pytest

from dream.bots import artifacts
from test_bots_resources import setup, client, auth


def test_global_outputs_survive_reload_and_exclude_private_links(setup, tmp_path):
    store, first, _ = setup
    other = store.create('Other', '', 'grok')
    (first.work() / 'report.md').write_text('# Report')
    (other.work() / 'site.html').write_text('<h1>Site</h1>')
    store.add_file(first, 'private.md', b'REFERENCE SECRET')
    (first.work() / '.state').mkdir()
    (first.work() / '.state' / 'leak.md').write_text('PRIVATE')
    (first.work() / 'credentials.json').write_text('SECRET')
    (first.work() / 'AGENTS.md').write_text('INSTRUCTIONS')
    outside = tmp_path / 'outside.md'; outside.write_text('OUTSIDE')
    (first.work() / 'link.md').symlink_to(outside)
    os.link(outside, first.work() / 'hard.md')
    os.mkfifo(first.work() / 'pipe.md')
    rows = artifacts.list_artifacts(store)
    assert {(r['bot_id'], r['path']) for r in rows['artifacts']} == {(first.id, 'report.md'), (other.id, 'site.html')}
    assert not rows['truncated']
    assert artifacts.list_artifacts(store) == rows
    assert all(len(r['id']) == 32 and r['bot_name'] for r in rows['artifacts'])


def test_global_bound_is_explicit(setup, monkeypatch):
    store, bot, _ = setup
    for n in range(4):
        (bot.work() / f'{n}.md').write_text('Report')
    monkeypatch.setattr(artifacts, 'MAX_ARTIFACTS', 2)
    result = artifacts.list_artifacts(store)
    assert result['truncated'] and len(result['artifacts']) == 2


async def test_artifact_routes_auth_same_page_and_safe_download(setup):
    store, bot, server = setup
    name = '<report>.md'
    (bot.work() / name).write_text('Exact bytes')
    async with client(server) as c:
        assert (await c.get('/api/artifacts')).status_code == 401
        assert (await c.get('/api/artifacts', params={'token': server.token})).status_code == 401
        assert (await c.get('/api/artifacts', headers={**auth(server), 'Origin': 'https://foreign.invalid'})).status_code == 403
        listed = await c.get('/api/artifacts', headers=auth(server))
        assert listed.status_code == 200 and listed.json()['artifacts'][0]['name'] == name
        params = {'bot': bot.id, 'path': name}
        preview = await c.get('/api/artifact', params=params, headers=auth(server))
        assert preview.status_code == 200 and preview.json()['text'] == 'Exact bytes'
        downloaded = await c.get('/api/file', params={**params, 'area': 'output', 'download': '1'}, headers=auth(server))
        assert downloaded.content == b'Exact bytes'
        store.delete(bot.id)
        assert (await c.get('/api/artifact', params=params, headers=auth(server))).status_code == 404


def test_html_preview_has_no_active_or_external_resources(setup):
    _, bot, _ = setup
    (bot.work() / 'assets').mkdir()
    picture = io.BytesIO(); Image.new('RGB', (2, 2), 'red').save(picture, format='PNG')
    (bot.work() / 'assets' / 'image.png').write_bytes(picture.getvalue())
    (bot.work() / 'assets' / 'style.css').write_text('h1 {color:red}')
    (bot.work() / 'index.html').write_text('''<html><head><base href="https://foreign.invalid/"><meta http-equiv="refresh" content="0;url=https://foreign.invalid"><link rel="stylesheet" href="assets/style.css"><script>fetch('/api/state')</script></head><body onload="steal()"><h1>Preview</h1><img src="assets/image.png"><img src="https://foreign.invalid/x"><a href="https://foreign.invalid">Leave</a><iframe src="https://foreign.invalid"></iframe><svg><a href="javascript:steal()">Bad</a></svg></body></html>''')
    result = artifacts.read_artifact(bot, 'index.html')
    assert result['preview'] == 'html'
    soup = BeautifulSoup(result['html'], 'html.parser')
    assert not soup.find(['script', 'iframe', 'base', 'link', 'object', 'embed'])
    assert not soup.find('meta', attrs={'http-equiv': 'refresh'})
    assert not soup.find(attrs={'onload': True})
    assert not soup.find('a', href=True)
    csp = soup.find('meta', attrs={'http-equiv': 'Content-Security-Policy'})['content']
    assert "script-src 'none'" in csp and "connect-src 'none'" in csp
    assert 'h1 {color:red}' in result['html']
    embedded = soup.find('img', src=True)['src']
    assert embedded.startswith('data:image/png;base64,')
    assert base64.b64decode(embedded.split(',', 1)[1]) == picture.getvalue()


@pytest.mark.parametrize('path', ['../private.md', '.state/events.jsonl', 'credentials.json', 'link.md'])
def test_preview_cannot_expand_output_scope(setup, tmp_path, path):
    _, bot, _ = setup
    outside = tmp_path / 'outside.md'; outside.write_text('PRIVATE')
    (bot.work() / 'link.md').symlink_to(outside)
    with pytest.raises((ValueError, OSError)):
        artifacts.read_artifact(bot, path)


def test_media_preview_size_rejected_before_body_read(setup, monkeypatch):
    _, bot, _ = setup
    path = bot.work() / 'large.mp4'
    with path.open('wb') as stream:
        stream.truncate(artifacts.MAX_MEDIA + 1)
    def forbidden(*args, **kwargs):
        pytest.fail('Oversized preview opened a stream to read file bytes')
    monkeypatch.setattr(artifacts.resources.os, 'fdopen', forbidden)
    result = artifacts.read_artifact(bot, 'large.mp4')
    assert result['preview'] is None and 'download' in result['reason'].lower()


def test_svg_is_static_and_media_bytes_are_bounded(setup):
    _, bot, _ = setup
    (bot.work() / 'shape.svg').write_text('<svg xmlns="http://www.w3.org/2000/svg"><script>steal()</script><rect width="3" height="3"/><image href="https://foreign.invalid"/></svg>')
    rendered = artifacts.read_artifact(bot, 'shape.svg')
    assert rendered['preview'] == 'html' and '<script' not in rendered['html']
    assert 'href=' not in rendered['html']
    (bot.work() / 'clip.wav').write_bytes(b'RIFF' + b'\0' * 4 + b'WAVE' + b'fixture')
    media = artifacts.read_artifact(bot, 'clip.wav')
    assert media['preview'] == 'audio' and base64.b64decode(media['base64']).startswith(b'RIFF')


def test_local_stylesheet_cannot_inject_navigation_after_sanitizing(setup):
    _, bot, _ = setup
    (bot.work() / 'style.css').write_text('</style><meta http-equiv="refresh" content="0;url=https://foreign.invalid"><script>steal()</script><style>')
    (bot.work() / 'index.html').write_text('<link rel="stylesheet" href="style.css"><h1>Static</h1>')
    html = artifacts.read_artifact(bot, 'index.html')['html']
    reparsed = BeautifulSoup(html, 'html.parser')
    assert not reparsed.find('meta', attrs={'http-equiv': 'refresh'})
    assert not reparsed.find('script')
    assert len(reparsed.find_all('meta')) == 1
