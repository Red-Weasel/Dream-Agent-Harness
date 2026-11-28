"""The panel beside the chat in the desktop's real web view (DREAM-233, batch A1): the real `DreamWindow`'s
WebKitGTK view at its default size, on a private headless GTK display, with a scripted build (the real registry,
the real `write_file` handler). Proves in the engine the owner sees what tests/test_chat_artifact_panel.py proves
in Chromium: the panel to the right of the chat with the page painted (a pixel of its header), the slide from the
right, Preview | Code, close and the card, and that nothing took the focus.

The driver process and its protocol are tests/test_chat_webkit.py's (`--driver` runs that module's driver here);
this file adds the session with a registry. Run with system Python and GI bindings on private Broadway
or a configured X11 display. No model, no engine."""
from __future__ import annotations

import asyncio
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

if __name__ == '__main__' and sys.argv[1:] == ['--driver']:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from dream.desktop import engine_controls
    from test_chat_webkit import driver
    engine_controls.served_model = lambda: None
    sys.exit(driver())

import pytest  # noqa: E402

from dream.gui import preview as preview_mod  # noqa: E402
from dream.gui.artifacts import ArtifactRegistry  # noqa: E402
from dream.gui.bus import EventBus  # noqa: E402
from dream.gui.server import StudioServer  # noqa: E402
from dream.tools import context as tool_context  # noqa: E402
from dream.tools.context import ToolContext  # noqa: E402
from test_chat_artifact_panel import COFFEE, Scripted  # noqa: E402
from test_chat_webkit import WebKit  # noqa: E402

SHOTS = Path(os.environ.get('DREAM_A1_SHOTS') or '/nonexistent')
X11 = os.environ.get('DREAM_CHAT_WEBKIT_X11')


@pytest.fixture
async def desktop_build(tmp_path, monkeypatch):
    if importlib.util.find_spec('gi') is None or (not X11 and shutil.which('broadwayd') is None):
        pytest.skip('Requires system GTK/WebKit bindings and Broadway or a configured X11 display')
    monkeypatch.delenv('DREAM_DESKTOP_SESSION_FILE', raising=False)
    monkeypatch.setattr(preview_mod, 'display_render_node', lambda: None)
    ws = tmp_path / 'ws'
    ws.mkdir()
    prompts = []
    bus = EventBus()
    registry = ArtifactRegistry(ws, 's1', bus.publish, store=tmp_path / 'store')
    srv = StudioServer(bus, on_prompt=prompts.append, session={'workspace': str(ws), 'provider': 'test', 'model': 'fixture',
                       'session_id': 'chat-test'}, artifacts=registry, follow_model_view=False)
    scripted = Scripted(srv, registry, ws)
    monkeypatch.setattr(tool_context, '_CTX', ToolContext(
        store=None, working=None, browser=None,  # type: ignore[arg-type]
        session_id='s1', workspace=ws, emit=scripted.funnel,
    ))
    monkeypatch.setattr(preview_mod, '_PREVIEW', None)
    url = await srv.start()
    monkeypatch.setattr(tool_context, '_STUDIO', srv)
    runtime = tempfile.mkdtemp(prefix='dream-wk-')
    os.chmod(runtime, 0o700)
    env = {'HOME': runtime, 'TMPDIR': runtime, 'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'LANG': 'C.UTF-8',
           'XDG_RUNTIME_DIR': runtime, 'GDK_BACKEND': 'broadway', 'BROADWAY_DISPLAY': ':6', 'NO_AT_BRIDGE': '1',
           'PYTHONPATH': os.environ.get('PYTHONPATH', ''), 'PYTHONDONTWRITEBYTECODE': '1'}
    log = open(Path(runtime) / 'driver.log', 'wb')
    display = process = None
    try:
        if X11:
            env.update(GDK_BACKEND='x11', DISPLAY=X11)
            authority = os.environ.get('XAUTHORITY')
            if authority is None:
                default_authority = Path.home() / '.Xauthority'
                if default_authority.is_file():
                    authority = str(default_authority)
            if authority:
                env['XAUTHORITY'] = authority
        else:
            # A helper display must not outlive the run that started it: a stopped or killed test run used to leave
            # one behind every time (56 were found on 2026-11-19). setpriv has the kernel end it with its parent.
            bound = [shutil.which('setpriv'), '--pdeathsig', 'TERM'] if shutil.which('setpriv') else []
            display = subprocess.Popen(bound + ['broadwayd', '--unixsocket', str(Path(runtime) / 'http.socket'), ':6'],
                                       env=env, stdout=log, stderr=log)
            for _ in range(100):
                if b'Listening on' in Path(log.name).read_bytes():
                    break
                await asyncio.sleep(0.05)
            else:
                pytest.fail(Path(log.name).read_text(errors='replace') or 'broadwayd did not become ready')
        process = await asyncio.create_subprocess_exec(sys.executable, str(Path(__file__).resolve()), '--driver',
                                                       env=env, stdin=asyncio.subprocess.PIPE,
                                                       stdout=asyncio.subprocess.PIPE, stderr=log)
        wk = WebKit(process)
        await wk.answer()
        base, _, token = url.partition('/#token=')
        await wk.call('connect', base=base, token=token, session_id='chat-test')
        await wk.call('focus')
        await wk.wait(
            "document.getElementById('stat')?.textContent === 'Ready'"
            " && document.documentElement.classList.contains('dream-native')"
            " && window.DREAM_SESSION?.session_id === 'chat-test'"
        )
        await wk.js("(document.getElementById('dream-nav-chat').click(), true)")
        await wk.wait("document.documentElement.dataset.dreamView === 'chat'")
        yield srv, wk, scripted, prompts
    except BaseException:
        log.flush()
        sys.stderr.write(Path(log.name).read_text(errors='replace')[-4000:])
        raise
    finally:
        if process is not None:
            try:
                await asyncio.wait_for(wk.call('quit'), 5)
                await asyncio.wait_for(process.wait(), 5)
            except Exception:
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                await process.wait()
        if display is not None:
            display.terminate(); display.wait(5)
        log.close()
        await srv.stop()
        pv = preview_mod._PREVIEW
        if pv is not None:
            await pv.aclose()
        shutil.rmtree(runtime, ignore_errors=True)


GEOMETRY = """(() => {
  const box = el => { const r = el.getBoundingClientRect(); return {x: r.x, y: r.y, w: r.width, h: r.height, r: r.right}; };
  const panel = document.getElementById('artpanel'), frame = document.querySelector('#artbody iframe');
  return {main: box(document.getElementById('main')), panel: box(panel), split: box(document.querySelector('.split')),
          frame: frame ? box(frame) : null, panelShown: getComputedStyle(panel).display !== 'none' && panel.getBoundingClientRect().width > 0,
          view: document.documentElement.dataset.dreamView, chatArt: document.body.classList.contains('chat-art'),
          transform: getComputedStyle(panel).transform, transition: getComputedStyle(panel).transitionDuration,
          active: document.activeElement ? document.activeElement.id || document.activeElement.tagName : null,
          title: document.getElementById('artname').textContent, vn: document.getElementById('artvn').textContent,
          inner: [innerWidth, innerHeight]};
})()"""


async def test_the_build_opens_the_panel_beside_the_chat_in_the_real_window(desktop_build, tmp_path):
    srv, wk, scripted, prompts = desktop_build
    g0 = await wk.js(GEOMETRY)
    assert g0['view'] == 'chat' and not g0['panelShown'] and g0['inner'][0] >= 1000, g0
    await wk.js("""(() => { window.__slide = []; const p = document.getElementById('artpanel');
      for(const k of ['transitionstart', 'transitionend']) p.addEventListener(k, e => { if(e.target === p && e.propertyName === 'opacity') __slide.push([k, getComputedStyle(p).opacity]); });
      return true; })()""")
    await scripted.turn('build a landing page for a coffee shop',
                        [('write_file', {'path': 'coffee-shop/index.html', 'content': COFFEE})])
    await wk.wait("!!document.querySelector('#artbody iframe') && document.body.classList.contains('chat-art')")
    heading = await srv.ask_frame('eval', {'code': "document.getElementById('h').textContent"}, timeout=10)
    assert heading == 'Beans & Steam', heading                                                  # the page runs in the frame
    g = await wk.js(GEOMETRY)
    print('WEBKIT PANEL:', g)
    assert g['view'] == 'chat' and g['chatArt'] and g['panelShown'], g                         # the view stayed Chat
    assert g['panel']['x'] >= g['main']['r'] - 1 and g['main']['w'] >= 360, g                  # right of the chat
    assert g['frame'] and g['frame']['w'] >= 300 and g['frame']['h'] >= 300, g
    assert g['title'] == 'Coffee Shop' and g['vn'] == 'v1', g
    assert g['active'] in ('input', 'BODY', None), g                                            # nothing took the focus
    slide = await wk.wait('__slide.length >= 2 && __slide')
    # it fades in (the earlier slide from the right was replaced by the chat's later design) and ends fully shown
    assert slide[0][0] == 'transitionstart' and float(slide[0][1]) < 1, slide
    assert slide[-1][0] == 'transitionend' and float(slide[-1][1]) == 1, slide
    assert g['transition'] == '0.18s' and g['transform'] == 'none', g
    # What was painted: the page's header (#6b3e26) inside the frame, and the chat's own surface left of the panel.
    fx, fy = g['frame']['x'] + 24, g['frame']['y'] + 24
    painted = (await wk.call('snapshot', path=str(Path(SHOTS if SHOTS.is_dir() else tmp_path) / 'webkit-chat-panel.png'),
                             pixels=[[fx, fy], [g['main']['x'] + 8, g['main']['y'] + g['main']['h'] / 2]]))['pixels']
    print('WEBKIT PIXELS:', painted)
    assert all(abs(a - b) <= 12 for a, b in zip(painted[0], [0x6b, 0x3e, 0x26])), painted      # the header colour
    assert painted[1] != painted[0], painted
    if SHOTS.is_dir():
        await wk.call('window_png', path=str(SHOTS / 'webkit-window-chat-panel.png'))
    # DREAM-240, in the real window: nothing above the work area, the chat is a column with the composer inside it,
    # the preview runs down beside it, and the resize edge sits between them.
    await wk.wait("document.body.classList.contains('cn-column')")
    col = await wk.js("""(() => { const r = s => { const b = document.querySelector(s).getBoundingClientRect(); return {x: b.x, y: b.y, w: b.width, h: b.height, r: b.right, b: b.bottom}; };
        return {main: r('#main'), panel: r('#artpanel'), foot: r('body>footer'), edge: r('#chat-split'), split: r('.split'),
                header: getComputedStyle(document.querySelector('body>header')).display, bar: getComputedStyle(document.getElementById('dream-workbar')).display}; })()""")
    print('WEBKIT COLUMN:', col)
    assert col['header'] == 'none' and col['bar'] == 'none' and col['split']['y'] <= 16, col
    assert abs(col['foot']['r'] - col['main']['r']) <= 1 and abs(col['panel']['b'] - col['foot']['b']) <= 1, col
    assert col['edge']['w'] == 8 and abs(col['edge']['x'] - col['main']['r']) <= 2 and col['main']['w'] >= 360 and col['panel']['w'] >= 388, col
    # Preview | Code by a real click; Code shows the file
    await wk.click('#artcode')
    await wk.wait("document.querySelector('#artbody pre')?.textContent.includes('<title>Coffee Shop</title>')")
    assert (await wk.js(GEOMETRY))['view'] == 'chat'
    await wk.click('#artprev')
    await wk.wait("!!document.querySelector('#artbody iframe')")
    # Close: the chat is back at full width and the card stays
    await wk.click('#artclose')
    await wk.wait("!document.querySelector('#artbody iframe')")
    g2 = await wk.js(GEOMETRY)
    assert not g2['panelShown'] and g2['view'] == 'chat' and abs(g2['main']['w'] - g2['split']['w']) <= 2, g2   # #main's 1 px side borders
    text = await wk.js("(document.querySelector('#stream .artcard')?.textContent || '').split(/\\s+/).join(' ').trim()")
    assert text == '</> Coffee Shop · Page · v1 · Open', text          # the kind's glyph, the title, kind, version, Open
    if SHOTS.is_dir():
        await wk.call('snapshot', path=str(SHOTS / 'webkit-chat-card.png'))
    await wk.click('#stream .artcard .go')
    await wk.wait("!!document.querySelector('#artbody iframe') && document.body.classList.contains('chat-art')")
    assert prompts == ['build a landing page for a coffee shop']


HEADER = """(() => {
  const box = e => { const b = e.getBoundingClientRect(); return {w: b.width, h: b.height, x: b.x, r: b.right, clipped: e.scrollWidth > e.clientWidth + 1}; };
  const at = id => box(document.getElementById(id));
  return {name: at('artname'), more: at('artmore'), ext: at('artext'), refresh: at('artrefresh'), menu: at('artmenu'),
          seg: [...document.querySelectorAll('#artpanel .seg button')].map(box), bar: box(document.querySelector('#artpanel .artbar')),
          inner: [innerWidth, innerHeight]};
})()"""


async def test_the_header_its_menu_a_report_and_the_artifacts_tab_in_the_real_window(desktop_build, tmp_path):
    """DREAM-235 / DREAM-236 in the engine the owner sees: the header's title has its room and the secondary actions
    are the menu (a container query), a report renders, and the Artifacts tab lists what was built and opens it at
    full width."""
    srv, wk, scripted, prompts = desktop_build
    await scripted.turn('build a landing page for a coffee shop',
                        [('write_file', {'path': 'coffee-shop/index.html', 'content': COFFEE})])
    await wk.wait("!!document.querySelector('#artbody iframe') && document.body.classList.contains('chat-art')")
    await wk.wait("document.getElementById('artext').style.display !== 'none'")
    # the slide has ended: the header is where a click will find it
    await wk.wait("['none', 'matrix(1, 0, 0, 1, 0, 0)'].includes(getComputedStyle(document.getElementById('artpanel')).transform)")
    h = await wk.js(HEADER)
    print('WEBKIT HEADER:', h)
    assert h['bar']['x'] >= 0 and h['bar']['r'] <= h['inner'][0] + 1, h
    assert h['name']['w'] >= 200 and not h['name']['clipped'], h                               # the title in full
    assert len(h['seg']) == 2 and all(b['w'] > 0 and not b['clipped'] for b in h['seg']), h   # Preview | Code whole
    assert h['bar']['h'] <= 52 and 0 < h['ext']['h'] <= 34, h                                  # one row, one line
    assert h['more']['w'] > 0 and h['refresh']['w'] == 0, h                                    # the actions are the menu
    await wk.click('#artmore')
    await wk.wait("document.getElementById('artmenu').classList.contains('open')")
    h = await wk.js(HEADER)
    assert h['refresh']['w'] > 0 and h['menu']['x'] >= 0 and h['menu']['r'] <= h['inner'][0], h
    if SHOTS.is_dir():
        await wk.call('snapshot', path=str(SHOTS / 'webkit-header-menu.png'))
    await wk.click('#artmore')
    await wk.wait("!document.getElementById('artmenu').classList.contains('open')")
    # a report: its Markdown rendered in the panel, no frame
    await scripted.turn('write it up', [('write_file', {'path': 'notes.md', 'content': '# Field notes\n\n| a | b |\n|---|---|\n| 1 | 2 |\n'})])
    await wk.wait("document.querySelector('#artbody .artdoc h1')?.textContent === 'Field notes'")
    assert await wk.js("[document.querySelectorAll('#artbody .artdoc td').length, document.querySelectorAll('#artbody iframe').length]") == [2, 0]
    if SHOTS.is_dir():
        await wk.call('snapshot', path=str(SHOTS / 'webkit-report.png'))
    # the Artifacts tab: what the sidebar's entry dispatches (DreamWindow._dispatch_view)
    await wk.js("(window.dispatchEvent(new CustomEvent('dream:navigate', {detail: {view: 'studio', session_id: 'chat-test'}})), true)")
    await wk.wait("document.querySelectorAll('#art-home-list .art-row').length === 2")
    home = await wk.js("""(() => { const r = id => document.getElementById(id).getBoundingClientRect();
        return {view: document.documentElement.dataset.dreamView, home: r('studio-empty').width, body: r('artbody').width, main: r('main').width,
                titles: [...document.querySelectorAll('#art-home-list .art-row b')].map(b => b.textContent)}; })()""")
    assert home['view'] == 'studio' and home['home'] > 0 and home['body'] == 0 and home['main'] == 0, home
    assert home['titles'] == ['Field notes', 'Coffee Shop'], home                              # newest first
    if SHOTS.is_dir():
        await wk.call('snapshot', path=str(SHOTS / 'webkit-artifacts-tab.png'))
    await wk.click('#art-home-list .art-row .primary')                                          # Open: the tab's viewer
    await wk.wait("!document.body.classList.contains('art-home') && document.querySelector('#artbody .artdoc h1')?.textContent === 'Field notes'")
    g = await wk.js(GEOMETRY)
    assert g['view'] == 'studio' and not g['chatArt'] and g['main']['w'] == 0 and g['panel']['w'] >= g['split']['w'] - 4, g


async def test_the_nested_views_right_hand_pane_in_the_real_window(desktop_build, tmp_path):
    """DREAM-243 in WebKitGTK: what Dream builds opens in the Nested view's Preview pane, over the workers' area and
    under their bar, the orchestrator column untouched; Map lays the Understand dock over the same area; a tool call
    shows as "Writing" in the column while the model writes it (DREAM-242)."""
    from dream.core.backends.base import Event
    srv, wk, scripted, prompts = desktop_build
    await wk.js("(() => { document.getElementById('dream-nav-nested').click(); return true; })()")
    await wk.wait("document.documentElement.dataset.dreamView === 'nested' && !!document.getElementById('nd-pane-preview')")
    geo = """(() => { const r = s => { const e = document.querySelector(s); if (!e) return null; const b = e.getBoundingClientRect();
        return {x: Math.round(b.x), y: Math.round(b.y), w: Math.round(b.width), h: Math.round(b.height), r: Math.round(b.right), b: Math.round(b.bottom), shown: getComputedStyle(e).display !== 'none' && b.width > 0}; };
      return {orch: r('.nd-orch'), top: r('.nd-top'), panel: r('#artpanel'), dock: r('#dream-understand'), split: r('.split'),
              pane: document.documentElement.dataset.ndPane, view: document.documentElement.dataset.dreamView,
              tabs: [...document.querySelectorAll('.nd-top [role=tab]')].map(t => t.textContent)}; })()"""
    g0 = await wk.js(geo)
    assert g0['tabs'] == ['Workers', 'Preview', 'Map'] and g0['pane'] == 'workers', g0
    scripted.funnel(Event('turn_start', {}))
    scripted.funnel(Event('tool_preview', '<tool_call><function=run_bash><parameter=command>ls the-sea-module'))
    await wk.wait("document.querySelector('#nd-convo details.nd-writing .nd-tail')?.textContent.includes('the-sea-module')")
    scripted.funnel(Event('turn_end', {}))
    await scripted.turn('build a landing page for a coffee shop',
                        [('write_file', {'path': 'coffee-shop/index.html', 'content': COFFEE})])
    await wk.wait("document.documentElement.dataset.ndPane === 'preview' && !!document.querySelector('#artbody iframe')")
    heading = await srv.ask_frame('eval', {'code': "document.getElementById('h').textContent"}, timeout=10)
    assert heading == 'Beans & Steam', heading                                                  # the page runs in the pane
    await asyncio.sleep(0.4)                                                                    # the panel's slide has ended
    g = await wk.js(geo)
    print('WEBKIT NESTED PANE:', g)
    assert g['view'] == 'nested' and g['orch'] == g0['orch'], (g0, g)                            # the column is untouched
    assert g['panel']['shown'] and abs(g['panel']['x'] - g['top']['x']) <= 1 and abs(g['panel']['w'] - g['top']['w']) <= 1, g
    assert abs(g['panel']['y'] - g['top']['b']) <= 1 and abs(g['panel']['b'] - g['split']['b']) <= 2, g
    if SHOTS.is_dir():
        await wk.call('snapshot', path=str(SHOTS / 'webkit-nested-preview.png'))
    await wk.click('#nd-pane-map')
    await wk.wait("document.documentElement.classList.contains('understand-open')")
    m = await wk.js(geo)
    assert m['pane'] == 'map' and m['orch'] == g0['orch'], (g0, m)                               # the map does not squeeze the view
    assert m['dock']['shown'] and abs(m['dock']['x'] - m['top']['x']) <= 1 and abs(m['dock']['y'] - m['top']['b']) <= 1, m
    assert not m['panel']['shown'], m
    if SHOTS.is_dir():
        await wk.call('snapshot', path=str(SHOTS / 'webkit-nested-map.png'))
    await wk.click('#nd-pane-workers')
    await wk.wait("document.documentElement.dataset.ndPane === 'workers' && !document.documentElement.classList.contains('understand-open')")


async def frame_point(srv, wk, element_id):
    """Where a real click lands on an element inside the panel's frame: the frame's box plus the element's in it."""
    box = await wk.js("(() => { const r = document.querySelector('#artbody iframe').getBoundingClientRect(); return [r.x, r.y]; })()")
    inner = await srv.ask_frame('eval', {'code': f"(() => {{ const r = document.getElementById('{element_id}').getBoundingClientRect();"
                                                 " return [r.x + r.width / 2, r.y + r.height / 2]; })()"}, timeout=10)
    return box[0] + inner[0], box[1] + inner[1]


async def open_page(srv, wk, scripted, path, content):
    await scripted.turn('write the report', [('write_file', {'path': path, 'content': content})])
    await wk.wait("!!document.querySelector('#artbody iframe') && document.body.classList.contains('chat-art')")
    await wk.wait("['none', 'matrix(1, 0, 0, 1, 0, 0)'].includes(getComputedStyle(document.getElementById('artpanel')).transform)")
    await asyncio.sleep(0.3)


REPORT = ("<!doctype html><html><head><meta charset='utf-8'><title>Status Report</title></head><body style='margin:24px'>"
          "<h1 id='h'>Status Report</h1><p><a id='toc' href='#results'>Results</a> <a id='rel' href='details.html'>Details</a></p>"
          "<div style='height:2000px'></div><h2 id='results'>Results</h2></body></html>")


async def test_a_reports_own_links_keep_it_open_in_the_real_window(desktop_build, tmp_path):
    """DREAM-297 in the engine the owner sees, with real clicks: a srcdoc page's links resolve against Studio's own
    address, so "#results" or "details.html" loaded Studio's server into the frame and it went white, then closed.
    An in-page link now moves within the page and a relative one goes nowhere; the report stays open."""
    srv, wk, scripted, prompts = desktop_build
    await open_page(srv, wk, scripted, 'status/index.html', REPORT)
    await wk.call('click', **dict(zip('xy', await frame_point(srv, wk, 'toc'))))
    await asyncio.sleep(0.5)
    assert await srv.ask_frame('eval', {'code': '[location.href, scrollY > 0]'}, timeout=10) == ['about:srcdoc#results', True]
    await srv.ask_frame('eval', {'code': '(scrollTo(0, 0), true)'}, timeout=10)
    await wk.call('click', **dict(zip('xy', await frame_point(srv, wk, 'rel'))))
    await asyncio.sleep(4)        # past the 3 s a document that left is given before its frame closes
    assert await srv.ask_frame('eval', {'code': "[location.href, document.getElementById('h').textContent]"},
                               timeout=10) == ['about:srcdoc#results', 'Status Report']
    assert 'closed' not in await wk.js("document.getElementById('artnote').textContent")


BUSY = ("<!doctype html><html><head><meta charset='utf-8'><title>Busy Report</title></head><body style='margin:24px'>"
        "<h1>Busy Report</h1><p id='busy' onclick='for (const t = Date.now(); Date.now() - t < 60000;);'>Busy for a minute</p>"
        "</body></html>")


async def test_a_page_that_never_answers_is_closed_and_studio_comes_back(desktop_build, tmp_path):
    """DREAM-297: a previewed page's script runs in Studio's own web process, so one that never returns froze all of
    Studio and no click brought it back; the owner had to close Dream. After STUDIO_HANG_S without an answer the
    window ends that process: the reconnect screen says why, and Reconnect brings Studio back."""
    srv, wk, scripted, prompts = desktop_build
    await open_page(srv, wk, scripted, 'busy/index.html', BUSY)
    await wk.call('click', **dict(zip('xy', await frame_point(srv, wk, 'busy'))))
    for _ in range(100):          # WebKit notices in about 3 s, then STUDIO_HANG_S
        state = await wk.call('studio')
        if state['stack'] == 'welcome':
            break
        await asyncio.sleep(0.25)
    assert state['stack'] == 'welcome' and 'stopped responding' in state['welcome'], state
    await wk.call('reconnect')
    await wk.wait("document.getElementById('stat')?.textContent === 'Ready' && document.documentElement.classList.contains('dream-native')",
                  timeout=15)
    state = await wk.call('studio')
    assert state['stack'] == 'web' and state['responsive'] and state['trusted'], state


async def test_a_pdfs_pages_paint_in_the_real_window(desktop_build, monkeypatch, tmp_path):
    """DREAM-431: WebKitGTK puts no PDF viewer in the panel, which is why a document showed only a card; the pages
    Dream draws paint in the engine the owner sees, a portrait page and a landscape one each in its own shape."""
    if not (shutil.which('pdfinfo') and shutil.which('pdftoppm')):
        pytest.skip("Poppler's pdfinfo and pdftoppm are not installed")
    from dream.gui import document_preview
    from test_chat_artifact_kinds import shell
    from test_document_preview import pdf_bytes

    srv, wk, scripted, prompts = desktop_build
    monkeypatch.setattr(document_preview, 'cache_dir', lambda: tmp_path / 'page-cache')
    # The window opens on Home now; the panel beside the chat is the Chat view's.
    await wk.js("(document.getElementById('dream-nav-chat')?.click(), true)")
    await wk.wait("document.documentElement.dataset.dreamView === 'chat'")
    await scripted.turn('write the brief', [], end=False)
    await shell(scripted, {'papers/brief.pdf': pdf_bytes((600, 800), (800, 600), (600, 800))})
    await wk.wait("document.querySelectorAll('#artbody .artpages img').length === 3", timeout=20)
    await wk.wait("(() => { const i = document.querySelectorAll('#artbody .artpages img');"
                  " return i[0].complete && i[0].naturalWidth >= 800 && i[1].complete && i[1].naturalWidth >= 800; })()",
                  timeout=20)
    boxes = await wk.js("[...document.querySelectorAll('#artbody .artpages img')].map(i => {"
                        " const r = i.getBoundingClientRect(); return [r.width, r.height]; })")
    print('WEBKIT PAGES:', boxes)
    assert boxes[0][1] > boxes[0][0] > 0 and boxes[1][0] > boxes[1][1] > 0, boxes
    assert await wk.js("document.querySelectorAll('#artbody .artfile, #artbody iframe').length") == 0
    note = await wk.js("document.getElementById('artnote').textContent")
    assert 'papers/brief.pdf' in note and '3 pages' in note, note
    if SHOTS.is_dir():
        await wk.call('snapshot', path=str(SHOTS / 'webkit-pdf-pages.png'))
    scripted.end()
