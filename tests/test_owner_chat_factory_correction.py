"""Owner's neutral, bottom-docked Chat and Factory artwork contract in shipped UI."""
import os
from pathlib import Path

from playwright.async_api import expect
from dream.core.backends.base import Event
from test_desktop_chat import chat  # noqa: F401
from test_chat_workbench import control_fixture
from test_deepsleep_ui import BoardAPI, add

PREFIX = os.environ.get('DREAM_UI_REVIEW_PREFIX', '/tmp/dream333-final')

async def capture(page, name):
    await page.screenshot(path=f'{PREFIX}-{name}.png')

async def test_empty_and_active_chat_have_neutral_compact_bottom_dock(chat):
    srv, page, _, _ = chat
    await control_fixture(page, [])
    failures = []
    for active in (False, True):
        if active:
            await page.locator('#input').fill('Inspect the local result')
            await page.locator('#send').click()
            await expect(page.locator('#stream .msg.you')).to_be_visible()
            srv.bus.publish(Event('text_delta', 'The result is ready to review.'))
            srv.bus.publish(Event('result', {}))
            await expect(page.locator('#stream .msg.dream')).to_be_visible()
        for width in (1440, 390):
            await page.set_viewport_size({'width': width, 'height': 900})
            await page.locator('#input').fill('Continue reviewing')
            data = await page.evaluate('''()=>{
                const rect=s=>{const r=document.querySelector(s).getBoundingClientRect();return {top:r.top,bottom:r.bottom,height:r.height,width:r.width}};
                const selectors=['body','.split','#main','body>footer','.composer','#cw-bench','#dream-nav-chat','#send'];
                return {height:innerHeight,overflow:document.documentElement.scrollWidth>innerWidth,
                    footer:rect('body>footer'),composer:rect('.composer'),
                    fills:selectors.map(s=>[s,getComputedStyle(document.querySelector(s)).backgroundColor]),
                    bench:getComputedStyle(document.querySelector('#cw-bench')).borderBottomWidth};
            }''')
            if active:   # the fibers: the still picture, or the live layer drawn over it once it is ready
                assert await page.locator('.split').evaluate("n=>getComputedStyle(n).backgroundImage.includes('dream-fibers.png')||!!n.querySelector(':scope>.dream-fibers')")
            else:        # the empty chat is the welcome line on the plain canvas (the eclipse picture is the Home page's now)
                await expect(page.locator('.dream-welcome-copy h2')).to_be_in_viewport()
            await capture(page, f'chat-{width}-{"active" if active else "empty"}')
            if abs(data['footer']['bottom']-data['height']) > 2: failures.append(('footer_not_bottom',width,active,data))
            if data['composer']['height'] > (130 if width>700 else 155): failures.append(('oversized',width,active,data))
            if data['overflow']: failures.append(('overflow',width,active))
            base=dict(data['fills'])
            if base['body>footer'] != base['body']: failures.append(('footer_band',width,active,base))
            if data['bench'] != '0px': failures.append(('bench_shelf',width,active,data['bench']))
            for selector,color in data['fills']:
                values=[float(x) for x in color.replace('rgba(', '').replace('rgb(', '').rstrip(')').replace(',', ' ').split()]
                if len(values)==4 and values[3]==0: continue
                if max(values[:3])-min(values[:3])>1: failures.append(('tinted_fill',selector,width,active,color))
            for state in ('hover','focus'):
                if state=='hover':await page.locator('#send').hover()
                else:await page.locator('#send').focus()
                color=await page.locator('#send').evaluate('n=>getComputedStyle(n).backgroundColor')
                rgb=[int(x) for x in color.removeprefix('rgb(').rstrip(')').split(', ')]
                if max(rgb)-min(rgb)>1:failures.append(('send_tint',state,color))
    assert not failures, failures


async def test_factory_uses_perimeter_fibers_and_cards_remain_opaque(chat):
    _, page, _, _ = chat
    api=BoardAPI()
    await page.route('**/api/deepsleep',api.route)
    await page.route('**/api/model-catalog**',api.catalog)                 # a new terminal's model is chosen from the list
    await page.route_web_socket('**/ws/deepsleep/*',api.socket)
    await page.locator('#dream-nav-deepsleep').click()
    await expect(page.locator('#dream-deepsleep')).to_be_visible()
    await add(page)
    failures=[]
    for width in (1440,390):
        await page.set_viewport_size({'width':width,'height':900})
        style=await page.locator('.ds-viewport').evaluate('n=>{const s=getComputedStyle(n);return [s.backgroundImage,s.backgroundSize,s.backgroundRepeat]}')
        if width==390:
            await page.get_by_label('Fit all nodes',exact=True).click()
            bounds=await page.locator('.ds-node').first.bounding_box()
            viewport=await page.locator('.ds-viewport').bounding_box()
            assert bounds['x']>=viewport['x']-1 and bounds['x']+bounds['width']<=viewport['x']+viewport['width']+1
        await capture(page,f'factory-{width}')
        if not ('dream-fibers.png' in style[0] and style[1]=='100% 100%' and style[2]=='no-repeat'):failures.append(('factory_background',style))
        assert await page.locator('.ds-node').first.evaluate('n=>getComputedStyle(n).backgroundColor')=='rgb(0, 0, 0)'
    await page.locator('#dream-nav-nested').click()
    await expect(page.locator('#dream-nested-page')).to_be_visible()
    await capture(page,'nested-390')
    nested=await page.locator('#dream-nested-page').evaluate('n=>getComputedStyle(n).backgroundImage')
    if 'dream-fibers.png' not in nested:failures.append(('nested_background',nested))
    assert not failures,failures


async def test_chat_dialog_actions_keep_neutral_fills_and_visible_focus(chat):
    _,page,_,_=chat
    await control_fixture(page,[])
    await page.locator('#cw-main-model').click()      # the chat's own dialog: the main model (an agent's settings are in Tools now)
    await expect(page.locator('#cw-dialog')).to_be_visible()
    action=page.locator('#cw-dialog .cw-action')
    for width in (1440,390):
        await page.set_viewport_size({'width':width,'height':900})
        for state in ('rest','hover','focus'):
            if state=='hover':await action.hover()
            if state=='focus':await action.focus()
            color=await action.evaluate('n=>getComputedStyle(n).backgroundColor')
            rgb=[int(x) for x in color.removeprefix('rgb(').rstrip(')').split(', ')]
            assert max(rgb)-min(rgb)<=1,(state,color)
        await capture(page,f'chat-dialog-{width}')


async def test_home_retains_eclipse_and_quiet_presentation_hides_artwork(chat):
    _,page,_,_=chat
    await page.locator('#dream-nav-home').click()
    hero=page.locator('.dh-art')                                          # the Home page's picture (it was .dream-hero)
    await expect(hero).to_be_visible()
    assert 'dream-eclipse-v2.png' in await hero.evaluate('n=>getComputedStyle(n).backgroundImage')
    await page.evaluate("document.documentElement.dataset.atmosphere='quiet'")
    assert await hero.evaluate("n=>getComputedStyle(n).backgroundImage==='none'||getComputedStyle(n).display==='none'||getComputedStyle(n).visibility==='hidden'")
    assert await page.locator('#dream-home').evaluate('n=>getComputedStyle(n).backgroundImage')=='none'
    await page.locator('#dream-nav-deepsleep').click()
    assert await page.locator('.ds-viewport').evaluate('n=>getComputedStyle(n).backgroundImage')=='none'
