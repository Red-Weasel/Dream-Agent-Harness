"""Opt-in, private-data-free gallery of shipped Dream navigation and dialog pages.

DREAM_UI_GALLERY_DIR=artifacts/dream-ui-review-20261018 pytest -q tests/test_dream_ui_gallery.py
Only the disposable Studio socket and shipped static assets reach the server. API
responses are deterministic fixture data. No Engine or provider is constructed.
"""
from __future__ import annotations

import html
import hashlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.async_api import async_playwright, expect

from dream.core.backends.base import Event
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from dream.gui.analytics import summarize
from test_bots_look import open_page as open_bots, wait_for_pictures
from test_council_ui import CouncilAPI
from test_studio_controls import API as ControlsAPI
from test_deepsleep_ui import BoardAPI

OUT = os.environ.get('DREAM_UI_GALLERY_DIR')
pytestmark = pytest.mark.skipif(not OUT, reason='Set DREAM_UI_GALLERY_DIR for the local screenshot artifact run')
VIEWS = {
    'home': ('Home', '#dream-home', 'Empty workspace, original welcome artwork'),
    'chat': ('Chat', '#input', 'Empty conversation, bottom composer'),
    'nested': ('Nested Dream', '#dream-nested-page', 'No running agents'),
    'deepsleep': ('Factory', '#dream-deepsleep', 'Empty terminal board'),
    'studio': ('Artifacts', '[aria-label="Artifact preview"]', 'No generated artifacts'),
    'projects': ('Projects', '#dream-projects-page', 'Two generic saved projects'),
    'skills': ('Skills', '#dream-skills-page', 'Three generic skills'),
    'memory': ('Lucid Control', '#dream-memory-page', 'Generic instructions, live context disabled'),
    'files': ('Files', '#dream-files-page', 'Generic project files, read-only browser'),
    'sleepwalk': ('Sleepwalk', '#dream-sleepwalk-page', 'No scheduled work, one template'),
    'council': ('Council', '#dream-council', 'Configuration dialog, providers signed out'),
    'settings': ('Settings', '#dream-controls', 'Full Settings page with generic saved preferences'),
    'understand': ('Understand', '#dream-understand', 'Side panel, no graph or checkpoints'),
}


def settings():
    def row(key, label, help_text, value):
        return dict(key=key, label=label, help=help_text, value=value, display=str(value),
                    origin='default', source_text='Built-in default', applies='Next session',
                    edit={'kind': 'switch'})
    return dict(file='/workspace/config/settings.json', provider='machx', model='local-preview',
                sections=[dict(id='behaviour', title='Conversation', intro='How Dream handles the current task.', rows=[
                    row('behaviour.context_self_edit', 'Model-managed context', 'Let the local model maintain its context file. Locked messages stay protected.', False),
                    row('behaviour.semantic_memory', 'Semantic memory', 'Find related saved notes with the embedding index.', True)])], warnings=[])


class GalleryAPI:
    """Deny by default. Unknown requests are visible fixture gaps, never live reads."""
    def __init__(self, origin):
        self.origin = origin
        self.requests, self.unavailable, self.external, self.writes = [], [], [], []
        self.controls = ControlsAPI()
        self.council = CouncilAPI()
        self.council.status['config'].update(orchestrator='machx', advisors=[])
        self.council.status['model'] = 'local-preview'
        self.council.status['choices'] = [dict(key=k, label=l, available=False, efforts=[], models=[])
            for k,l in [('machx','Local'), ('anthropic','Claude'), ('codex','Codex'), ('antigravity','Gemini'), ('grok','Grok')]]
        self.board = BoardAPI()

    async def route(self, route):
        request = route.request
        url = urlsplit(request.url)
        if f'{url.scheme}://{url.netloc}' != self.origin:
            self.external.append(request.url)
            await route.abort()
            return
        if url.path == '/' or url.path.startswith('/assets/') or url.path == '/favicon.ico':
            await route.continue_()
            return
        path = url.path.removeprefix('/api/')
        self.requests.append(path)
        if path == 'control':
            action = request.post_data_json.get('action')
            if action in ('permission_mode_status', 'council_status', 'provider_login_status'):
                await self.council.route(route)
                return
            if action == 'settings_get':
                await route.fulfill(json={'ok':True, 'result':settings()})
                return
            if action == 'context_self_edit_status':
                await route.fulfill(json={'ok':True, 'result':{'enabled':False, 'available':False, 'reason':'Disabled in this preview'}})
                return
            self.writes.append(action)
        elif request.method != 'GET':
            # Page reports are presentation telemetry and are answered locally.
            if path == 'report':
                await route.fulfill(json={'ok':True})
                return
            self.writes.append(path)
        elif path in ('runtime','extensions','learning'):
            await self.controls.route(route)
            return
        elif path == 'deepsleep':
            await self.board.route(route)
            return
        data = {
            'analytics': summarize({'extensions':[
                {'id':'tool:read_file','name':'read_file','kind':'tool','enabled':True,'usage':{'state':'observed','counts':{'attempted':24,'completed':22,'failed':2}}},
                {'id':'tool:web_search','name':'web_search','kind':'tool','enabled':True,'usage':{'state':'observed','counts':{'attempted':20,'completed':2,'failed':18}}},
                {'id':'tool:view_image','name':'view_image','kind':'tool','enabled':True,'usage':{'state':'not_observed','counts':{}}}], 'warnings':[]}),
            'dream-agents': {'version':1,'revision':1,'available':False,'session_id':'gallery-preview','runs':[],
                'definitions':[{'id':'reviewer','name':'Adversarial reviewer','provider':'codex','model':'','effort':None,'instructions':'Check completed work for unsupported claims, broken behavior and missing tests. Cite the evidence for each finding.','mode':'review','trigger':'manual','builtin':True}],
                'choices':[{'key':'codex','label':'Codex','available':False,'review_available':True,'models':[],'efforts':['low','medium','high']}]},
            'telemetry': {'available':False},
            'artifacts': {'session':[], 'earlier':[]},
            'accounts': {'accounts':[]},
            'project/recovery': {'runs':[], 'message':'No saved runs in this preview workspace.'},
            'project/manifest': {'pins':[]},
            'projects': {'projects':[
                {'id':'field-notes','name':'Field notes','workspace':'/workspace/field-notes','instructions':'Keep decisions with their supporting sources.','revision':1,'session_count':3},
                {'id':'interface-review','name':'Interface review','workspace':'/workspace/interface-review','instructions':'Check keyboard access and narrow layouts.','revision':1,'session_count':1}]},
            'skills': {'skills':[{'name':name,'description':desc,'source':'bundled','enabled':True,'managed':False} for name,desc in [
                ('source-review','Compare primary sources and retain the evidence behind each conclusion.'),
                ('interface-check','Inspect keyboard access, text contrast, and layouts at narrow widths.'),
                ('project-notes','Keep concise decisions and next steps in the project notes.')]], 'notes':[]},
            'presets': {'presets':[], 'sha256':'fixture'},
            'skill-selection': {'names':[], 'revision':1,'session_id':'gallery-preview'},
            'memory': {'items':[]},
            'lucid': {'global':[{'scope':'global','key':'instructions','label':'Instructions','about':'How Dream should work with you.','exists':False,'editable':True}],
                      'project':[], 'workspace':'/workspace/field-notes','styles':[]},
            'lucid/context': {'items':[], 'sessions':[], 'records':[]},
            'files': {'root':'project','path':'','base':'/workspace/field-notes','entries':[
                {'name':'README.md','type':'file','size':1248}, {'name':'decisions.md','type':'file','size':832}, {'name':'assets','type':'dir'}]},
            'sleepwalk': {'automations':[], 'templates':[{'id':'review','title':'Daily project review','summary':'Review progress and list the next decisions.','icon':'spark','instructions':'Review the project notes.'}], 'problems':[], 'background':'off', 'connectors':[], 'choices':[]},
            'sleepwalk/runs': {'runs':[], 'problems':[]},
            'understand/status': {'graph':None, 'dashboard':False},
            'checkpoints': {'checkpoints':[]},
            'session': {'session_id':'gallery-preview','workspace':'/workspace/field-notes','provider':'machx','model':'local-preview'},
        }
        if request.method == 'GET' and path in data:
            await route.fulfill(json=data[path])
            return
        self.unavailable.append(path)
        await route.fulfill(status=503, json={'error':'Unavailable in the isolated visual preview.'})


# Owner-approved DREAM-336 change: subtract 16 from neutral fill channels, clamp at zero.
# Check computed styles on the visible destinations, not source token spellings.
# Home cards were RGB16 in the approved capture; expanded tool panels were RGB20.
BLACK_FILL_CASES = {
    'home': [('.dream-home-card', 0)],
    'chat': [('.composer', 5)],
    'chat-working': [('.composer', 5), ('#stream', 0)],
    'chat-completed': [('.composer', 5), ('#stream', 0), ('#stream .tool[open]', 4)],
    'nested': [('#dream-nested-page .nd-top', 0)],
    'deepsleep': [('.ds-viewport', 0)],
    'studio': [('#artpanel', 0)],
    'projects': [('#dream-projects-page .library-layout', 0)],
    'skills': [('#dream-skills-page .library-layout', 0)],
    'memory': [('#dream-memory-page .library-heading', 0)],
    'files': [('#dream-files-page .library-layout', 0)],
    'sleepwalk': [('#dream-sleepwalk-page .sw-card', 5)],
    'sleepwalk-runs': [('#dream-sleepwalk-page .library-heading', 0)],
    'council': [('#dream-council', 5), ('#council-main', 5)],
    'settings': [('#dream-controls', 0), ('#dream-controls .dc-page-content', 5)],
    'settings-runtime': [('#dream-controls', 0), ('#dream-controls .dc-page-content', 5)],
    'settings-extensions': [('#dream-controls', 0), ('#dream-controls .dc-page-content', 5)],
    'settings-learn': [('#dream-controls', 0), ('#dream-controls .dc-page-content', 5)],
    'settings-analytics': [('#dream-controls', 0), ('#dream-controls .dc-page-content', 5)],
    'chat-tools': [('#chat-tools-dock', 5), ('.composer', 5)],
    'understand': [('#dream-understand', 5)],
    'bots': [('.bt-side', 0), ('#dream-bots', 0)],
}


async def loaded_palette(page, key):
    cases=list(BLACK_FILL_CASES[key])
    if key != 'bots':
        cases[0:0]=[('#dream-nav', 0), ('#dream-nav button[aria-current=page]', 16)]
    measurements=[]
    for selector, channel in cases:
        locator=page.locator(selector).first
        assert await locator.count(), (key, selector, 'missing palette acceptance element')
        actual=await locator.evaluate('n=>getComputedStyle(n).backgroundColor')
        expected=f'rgb({channel}, {channel}, {channel})'
        measurements.append(dict(selector=selector, actual=actual, expected=expected, matches=actual==expected))
    return measurements


async def capture(page, folder, key, title, state, width, errors):
    await page.evaluate('document.fonts.ready')
    await page.evaluate('() => new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))')
    metrics = await page.evaluate('''() => ({width:innerWidth, height:innerHeight,
        scrollWidth:document.documentElement.scrollWidth,
        overflow:document.documentElement.scrollWidth>innerWidth,
        overflowElements:[...document.querySelectorAll('body *')].filter(e=>{
            const r=e.getBoundingClientRect(),s=getComputedStyle(e);
            return r.width>0&&r.height>0&&s.visibility!=='hidden'&&r.right>innerWidth+2;
        }).slice(0,12).map(e=>({tag:e.tagName,id:e.id,classes:String(e.className).slice(0,100)}))})''')
    metrics['neutral_fills']=await loaded_palette(page,key)
    filename=f'{key}-{width}.png'
    await page.mouse.move(0,0)
    await page.screenshot(path=str(folder/filename), full_page=False, animations='disabled')
    return dict(page=key,title=title,state=state,viewport=f'{width} × {page.viewport_size["height"]}',
                file=filename,metrics=metrics,page_errors=list(errors))


def write_gallery(folder, records, audit):
    native_path=folder/'native'/'manifest.json'
    native=json.loads(native_path.read_text()) if native_path.exists() else None
    supplemental_path=folder/'supplemental.json'
    supplemental=json.loads(supplemental_path.read_text()) if supplemental_path.exists() else []
    source=Path(__file__).resolve().parents[1]
    stylesheet_hashes={str(p.relative_to(source)):hashlib.sha256(p.read_bytes()).hexdigest() for p in [source/'dream/gui/static/palette.css',source/'dream/gui/static/branding.css',source/'dream/gui/static/chat-workbench.css',source/'dream/gui/static/chat-activity.css',source/'dream/bots/static/bots.css',source/'dream/gui/static/controls.css',source/'dream/gui/static/library.css',source/'dream/gui/static/chat-tools-dock.css']}
    manifest=dict(captured_at=datetime.now(timezone.utc).isoformat(), stylesheet_hashes=stylesheet_hashes, scope='Shipped UI with synthetic data; no owner runtime or model calls.',
                  pages=records, supplemental_pages=supplemental, audit=audit,
                  native_manifest='native/manifest.json' if native else None,
                  native_gaps=[] if native else ['Terminal and Browser require separate native GTK captures.'])
    (folder/'manifest.json').write_text(json.dumps(manifest,indent=2)+'\n')
    cards=[]
    native_records=[]
    if native:
        for r in native.get('screenshots',[]):
            size=r['actual_size']
            native_records.append(dict(page='native-'+r['page'], title=r['page'].title()+' · native', state=r['state']+' · isolated real GTK widget', viewport=f'{size[0]} × {size[1]}', file='native/'+r['file'], metrics={'overflow':False}, page_errors=[]))
    for r in records+supplemental+native_records:
        flag=('Native widget capture; see native manifest' if r['page'].startswith('native-') else 'Focused behavioral test capture' if r['metrics']['overflow'] is None else 'Horizontal overflow detected' if r['metrics']['overflow'] else 'Viewport fits')
        error_note=f'{len(r["page_errors"])} page errors' if r['page_errors'] is not None else 'See test evidence'
        cards.append(f'<article data-page="{html.escape(r["page"])}"><a href="{r["file"]}"><img loading="lazy" src="{r["file"]}" alt="{html.escape(r["title"])} at {r["viewport"]}"></a><div><h2>{html.escape(r["title"])} <small>{r["viewport"]}</small></h2><p>{html.escape(r["state"])}</p><p class="measure">{flag} · {error_note}</p><a href="{r["file"]}">Open full screenshot</a></div></article>')
    (folder/'index.html').write_text('''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Dream page review</title><style>
    :root{color-scheme:dark;font:15px/1.5 Arial,sans-serif;background:#080808;color:#eee}*{box-sizing:border-box}body{margin:0;padding:36px;max-width:1800px;margin:auto}header{border-bottom:1px solid #444;padding-bottom:24px;margin-bottom:28px}h1{font:42px Georgia,serif;margin:0 0 12px}p{max-width:900px;color:#c6c6c6}a{color:#f38bb7;text-underline-offset:4px}nav{display:flex;gap:12px;flex-wrap:wrap}button{font:inherit;padding:8px 14px;background:#141414;border:1px solid #666;border-radius:6px;color:#eee}button[aria-pressed=true]{border-color:#f38bb7;color:#f38bb7}main{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:24px}article{border:1px solid #343434;background:#111;border-radius:8px;overflow:hidden}article img{width:100%;height:340px;object-fit:contain;background:#050505;display:block}article>div{padding:18px}h2{font-size:19px;margin:0}small{font-weight:normal;color:#aaa;font-size:13px;margin-left:8px}.measure{font-size:13px}article[hidden]{display:none}@media(max-width:850px){body{padding:20px}main{grid-template-columns:1fr}article img{height:280px}}:focus-visible{outline:2px solid #f38bb7;outline-offset:4px}</style>
    <header><h1>Dream page review</h1><p>Actual shipped pages, captured in an isolated browser with generic fixture data. Desktop is 1440 × 1000. Mobile is 390 × 900. Empty and unavailable states are labeled. These screenshots do not contain saved conversations, account identities, or model output.</p><p><a href="manifest.json">Coverage and measurement manifest</a>. Native Terminal and Browser captures use their actual desktop dimensions.</p><nav aria-label="Screenshot size"><button aria-pressed="true" data-size="all">All captures</button><button aria-pressed="false" data-size="1440">Desktop</button><button aria-pressed="false" data-size="390">Mobile</button></nav></header><main>'''+''.join(cards)+'''</main><script>document.querySelectorAll('[data-size]').forEach(b=>b.onclick=()=>{document.querySelectorAll('[data-size]').forEach(x=>x.setAttribute('aria-pressed',String(x===b)));document.querySelectorAll('article').forEach(a=>a.hidden=b.dataset.size!=='all'&&!a.querySelector('img').src.endsWith('-'+b.dataset.size+'.png'))})</script></html>''')


async def test_capture_every_web_destination(tmp_path, monkeypatch):
    monkeypatch.delenv('DREAM_DESKTOP_SESSION_FILE', raising=False)
    folder=Path(OUT);folder.mkdir(parents=True,exist_ok=True)
    srv=StudioServer(EventBus(),session={'session_id':'gallery-preview','workspace':'/workspace/field-notes','provider':'machx','model':'local-preview'})
    url=await srv.start()
    base=urlsplit(url);api=GalleryAPI(f'{base.scheme}://{base.netloc}')
    records=[];all_errors=[]
    try:
        async with async_playwright() as p:
            browser=await p.chromium.launch(headless=True,args=['--disable-gpu'])
            for width,height in [(1440,1000),(390,900)]:
                page=await browser.new_page(viewport={'width':width,'height':height},reduced_motion='reduce')
                page.set_default_timeout(7000)
                errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
                await page.route('**/*',api.route)
                await page.goto(url.replace('/#','/?companion=1#'))
                await expect(page.locator('#dream-nav-home')).to_be_visible()
                nav=await page.locator('#dream-nav button[id^="dream-nav-"]').evaluate_all('ns=>ns.map(n=>n.id.replace("dream-nav-",""))')
                assert set(nav)==set(VIEWS),nav
                for key,(title,selector,state) in VIEWS.items():
                    await page.evaluate('document.querySelectorAll("dialog[open]").forEach(d=>d.close())')
                    await page.locator('#dream-nav-'+key).click()
                    # Some destinations use a dialog or side panel without changing the active view.
                    await expect(page.locator(selector)).to_be_visible()
                    await page.wait_for_timeout(180)
                    records.append(await capture(page,folder,key,title,state,width,errors))
                    if key=='settings':
                        for tab in ('Runtime','Extensions','Learn','Analytics'):
                            await page.get_by_role('tab',name=tab,exact=True).click()
                            await page.wait_for_timeout(120)
                            records.append(await capture(page,folder,'settings-'+tab.lower(),'Settings · '+tab,'Generic runtime and extension data; no model or capture service',width,errors))
                    if key=='chat':
                        await expect(page.locator('#chat-tools-dock')).to_be_hidden()
                        await page.locator('#cw-tools-toggle').click()
                        await expect(page.locator('#ct-agent-name')).to_have_value('Adversarial reviewer')
                        records.append(await capture(page,folder,'chat-tools','Chat · Dream Agents','Expanded tools panel with a sample role; no provider connected or agent launched',width,errors))
                        await page.get_by_role('button',name='Collapse tools',exact=True).click()
                    if key=='sleepwalk':
                        await page.get_by_role('tab',name='Runs',exact=True).click()
                        records.append(await capture(page,folder,'sleepwalk-runs','Sleepwalk · runs','No automation runs',width,errors))
                    if key=='understand' and width==390:
                        await page.locator('#dream-nav-understand').click()
                        srv.bus.publish(Event('turn_start', {}))
                        srv.bus.publish(Event('thinking_delta','I will compare the project notes with the requested changes.'))
                        srv.bus.publish(Event('tool_use', {'id':'gallery-read','name':'read_file','input':{'path':'docs/decisions.md'}}))
                        await expect(page.locator('#stream .tool')).to_be_visible()
                        for active_width,active_height in [(390,900),(1440,1000)]:
                            await page.set_viewport_size({'width':active_width,'height':active_height})
                            records.append(await capture(page,folder,'chat-working','Chat · working','Scripted thinking and running tool; no model request',active_width,errors))
                        srv.bus.publish(Event('tool_result',{'id':'gallery-read','content':'Notes checked. Two references need updating.','is_error':False}))
                        srv.bus.publish(Event('text_delta','The notes are checked. Two references need updating.'))
                        srv.bus.publish(Event('result',{}))
                        await expect(page.locator('#stream .tool .badge')).to_have_text('Completed')
                        await page.locator('#stream .tool summary').click()
                        for active_width,active_height in [(390,900),(1440,1000)]:
                            await page.set_viewport_size({'width':active_width,'height':active_height})
                            records.append(await capture(page,folder,'chat-completed','Chat · completed','Scripted result with expanded tool evidence',active_width,errors))
                all_errors.extend(errors)
                await page.close()
                bots=await open_bots(browser,size=(width,height))
                await wait_for_pictures(bots)
                records.append(await capture(bots,folder,'bots','Bots','Shipped preview with sample bots; no runner connected',width,bots.trouble))
                all_errors.extend(bots.trouble)
                await bots.close()
            await browser.close()
    finally:
        await srv.stop()
        write_gallery(folder,records,dict(unavailable=sorted(set(api.unavailable)),external=api.external,writes=api.writes,page_errors=all_errors))
    assert len(records)==44
    assert not [(r['file'],m) for r in records for m in r['metrics']['neutral_fills'] if not m['matches']]
    assert not api.unavailable
    assert not api.external
    assert not api.writes
    assert not all_errors
