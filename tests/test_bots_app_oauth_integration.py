"""Real browser/host/callback regression for attempt-owned publication identity.

Private files and synthetic provider/keyring adapters; no model or owner account.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest
from playwright.async_api import expect

from test_bots_host import setup  # noqa: F401
from test_bots_look import browser  # noqa: F401
from test_app_oauth_store_integration import grant_fixture  # noqa: F401
from test_bots_app_oauth_host import oauth  # noqa: F401
from test_app_oauth_broker import authorize
from dream.bots import apps

@pytest.fixture
async def joined(oauth,browser):
    f,source,bound,descriptor,store,http,controller=oauth
    bot=f.store.create('Owner bot', '', 'claude')
    bot.apps=[bound['name']]
    f.store.save_settings(bot)
    peer=f.store.create('Peer bot', '', 'codex')
    await f.server.start()
    page=await browser.new_page(viewport={'width':1440,'height':900})
    errors=[]
    requests=[]
    page.on('pageerror',lambda e:errors.append(str(e)))
    page.on('request',lambda r: requests.append(r.url))
    await page.add_init_script('''window.gatePopups=[]; window.open=()=>{
      const p={closed:false, opener:window, close(){this.closed=true;},location:{replace(u){p.url=u;}}};
      gatePopups.push(p);return p;};''')
    await page.goto(f.server.url)
    await page.wait_for_function('!!window.DreamBots')
    await page.evaluate("DreamBots.act('prefs',{view:'apps'})")
    try:
        yield SimpleNamespace(page=page,f=f,source=source,bound=bound,descriptor=descriptor,
            store=store,http=http,controller=controller,bot=bot,peer=peer)
        assert not errors
        assert all(u.startswith(f.server.url.split('/#')[0]+'/') for u in requests), requests
        assert not f.fleet
    finally:
        await page.close()
        await f.server.stop()

async def begin_ui(j):
    p=j.page
    await p.get_by_role('button',name='Sign in to grant-fixture',exact=True).click()
    d=p.get_by_role('dialog',name='Sign in to grant-fixture',exact=True)
    await expect(d.get_by_label('Public client ID',exact=True)).to_be_visible()
    await d.get_by_label('Public client ID',exact=True).fill('independent-public-client')
    await d.get_by_role('button',name='Start authorization',exact=True).click()
    await expect(d.get_by_role('link',name='Open authorization page',exact=True)).to_be_visible(timeout=8000)
    key=next(reversed(j.controller._attempts))
    status=await j.controller.status(key)
    assert await p.evaluate('gatePopups.length')==1
    assert await p.evaluate('gatePopups[0].url')==status['authorization_url']
    return d,status

async def test_real_browser_own_publication_does_not_cancel_finishing_grant(joined,monkeypatch):
    j=joined
    entered,release=asyncio.Event(),asyncio.Event()
    activate=j.store.activate
    async def slow(*args,**kwargs):
        entered.set()
        await release.wait()
        return await activate(*args,**kwargs)
    monkeypatch.setattr(j.store,'activate',slow)
    d,status=await begin_ui(j)
    await authorize(status,issuer=j.descriptor.issuer)
    await asyncio.wait_for(entered.wait(),3)
    try:
        # The newly published row reaches the real socket while persistence is still finishing.
        await asyncio.sleep(1.5)
        current=await j.controller.status(status['id'])
        assert current['state']=='finishing',current
    finally:
        release.set()
    await expect(d.get_by_role('status')).to_contain_text('Connected.',timeout=6000)
    assert (await j.controller.status(status['id']))['state']=='connected'

async def test_real_browser_external_replacement_still_cancels_finishing_grant(joined,monkeypatch):
    j=joined
    entered,release=asyncio.Event(),asyncio.Event()
    activate=j.store.activate
    async def slow(*args,**kwargs):
        entered.set();await release.wait()
        return await activate(*args,**kwargs)
    monkeypatch.setattr(j.store,'activate',slow)
    d,status=await begin_ui(j)
    await authorize(status,issuer=j.descriptor.issuer)
    await asyncio.wait_for(entered.wait(),3)
    published=json.loads(j.source.read_text())
    reference=published['servers'][0]['oauth_ref']
    published['servers'][0].update(url='https://replaced.example.invalid/mcp',revision='a'*32)
    j.source.write_text(json.dumps(published))
    j.f.host._apps_cache=None
    j.f.server.push(j.f.host.snapshot())
    try:
        await expect(d.get_by_role('status')).to_contain_text('cancelled',timeout=5000)
        assert (await j.controller.status(status['id']))['state']=='cancelled'
    finally:
        release.set()
    with pytest.raises(ValueError):await j.store.read_tokens(reference)
    assert json.loads(j.source.read_text())==published
