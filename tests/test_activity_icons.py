"""Actual SVG/CSS browser behavior, isolated from Dream and all model providers."""
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

ASSETS = Path(__file__).parents[1] / 'dream' / 'gui' / 'static'
NAMES = ['thinking', 'reasoning', 'dreaming', 'planning', 'insight', 'deep-thought',
         'tool-call', 'terminal', 'coding', 'writing', 'reading', 'editing',
         'browsing', 'searching', 'exploring', 'fetching', 'download', 'upload',
         'streaming', 'processing', 'parallel', 'agents', 'delegating', 'merging',
         'memory', 'context', 'waiting', 'paused', 'retrying', 'testing',
         'running', 'complete', 'warning', 'error', 'interrupted', 'resting']


@pytest.fixture
async def icons():
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(args=['--disable-gpu'])
        page = await browser.new_page(viewport={'width': 1200, 'height': 1060})
        await page.set_content('<!doctype html><html><body><main id="icons"></main></body></html>')
        await page.add_style_tag(path=str(ASSETS / 'activity-icons.css'))
        await page.add_script_tag(path=str(ASSETS / 'activity-icons.js'))
        try:
            yield page
        finally:
            await browser.close()


async def test_all_36_reference_icons_have_unique_geometry_and_native_motion(icons):
    result = await icons.evaluate("""() => {
      const api=DreamActivityIcons;
      for(const name of api.names){
        const cell=document.createElement('section'),label=document.createElement('p');
        label.textContent=name.replaceAll('-',' ');cell.append(api.create(name,{size:72}),label);
        document.querySelector('#icons').append(cell);
      }
      const geometries=[...document.querySelectorAll('.dai svg')].map(svg=>
        [...svg.querySelectorAll('path,circle,ellipse')].map(n=>
          [n.tagName,...['d','cx','cy','r','rx','ry'].map(k=>n.getAttribute(k))]).join('|'));
      return {names:api.names,frozen:Object.isFrozen(api.names)&&Object.isFrozen(api),
        distinct:new Set(geometries).size,
        svgCount:document.querySelectorAll('svg').length,
        animated:[...document.querySelectorAll('.dai')].map(n=>n.getAnimations({subtree:true}).length),
        named:[...document.querySelectorAll('.dai')].every(n=>n.getAttribute('role')==='img'&&n.getAttribute('aria-label')),
        unsafe:document.querySelectorAll('svg script,svg foreignObject,svg image,use').length};
    }""")
    assert result['names'] == NAMES and result['frozen']
    assert result['distinct'] == result['svgCount'] == 36
    assert all(result['animated']) and result['named'] and result['unsafe'] == 0
    await icons.add_style_tag(content='''body{margin:0;background:#000;color:#d7d8df;font:17px sans-serif}
        #icons{display:grid;grid-template-columns:repeat(6,1fr);padding:35px 20px;gap:10px}
        section{text-align:center;display:grid;justify-items:center;align-content:center;height:150px}
        p{margin:16px 0 0}''')
    await icons.evaluate("document.querySelectorAll('.dai').forEach(n=>n.dataset.animated='false')")
    await icons.screenshot(path='/tmp/dream402-activity-icons.png', full_page=True)


async def test_safe_labels_fallback_size_and_set_preserves_host_content(icons):
    result = await icons.evaluate("""() => {
      const api=DreamActivityIcons,host=document.createElement('div'),button=document.createElement('button');
      let clicked=false;button.textContent='Existing action';button.onclick=()=>clicked=true;host.append(button);document.body.append(host);
      const label='<img src=x onerror=alert(1)>',first=api.set(host,'Tool call',{size:32,label,animated:false});
      const reused=api.set(host,'tool-call',{size:32,label,animated:false})===first;
      const replacement=api.set(host,'complete',{size:999,label:''});button.click();
      const unknown=api.create('__proto__',{size:NaN});
      const bad=api.create('<svg onload=alert(1)>',{label});document.body.append(bad);
      return {reused,clicked,firstLabel:first.getAttribute('aria-label'),safe:document.querySelectorAll('img,script[onload]').length===0,
        order:host.firstElementChild===replacement&&host.lastElementChild===button,
        count:host.querySelectorAll('.dai').length,decorative:replacement.getAttribute('aria-hidden'),
        max:replacement.querySelector('svg').getAttribute('width'),fallback:unknown.dataset.icon,
        size:unknown.querySelector('svg').getAttribute('width'),text:bad.getAttribute('aria-label')};
    }""")
    assert result == {'reused': True, 'clicked': True, 'firstLabel': '<img src=x onerror=alert(1)>',
                      'safe': True, 'order': True, 'count': 1, 'decorative': 'true', 'max': '256',
                      'fallback': 'thinking', 'size': '24', 'text': '<img src=x onerror=alert(1)>'}


async def test_reduced_motion_and_explicit_static_leave_all_icons_visible(icons):
    await icons.evaluate("DreamActivityIcons.names.forEach(n=>document.body.append(DreamActivityIcons.create(n)))")
    await icons.emulate_media(reduced_motion='reduce')
    reduced = await icons.evaluate("""() => ({animations:document.getAnimations().length,
       parts:[...document.querySelectorAll('.dai-part')].map(n=>getComputedStyle(n).opacity)})""")
    assert reduced['animations'] == 0 and all(float(value) > 0 for value in reduced['parts'])
    await icons.emulate_media(reduced_motion='no-preference')
    assert await icons.evaluate('document.getAnimations().length') > 36
    await icons.evaluate("document.querySelectorAll('.dai').forEach(n=>n.dataset.animated='false')")
    assert await icons.evaluate('document.getAnimations().length') == 0


async def test_document_visibility_pauses_and_resumes_native_animations(icons):
    await icons.evaluate("document.body.append(DreamActivityIcons.create('reasoning'))")
    await icons.evaluate("""() => {
      Object.defineProperty(document,'hidden',{configurable:true,get:()=>true});
      document.dispatchEvent(new Event('visibilitychange'));
    }""")
    await icons.wait_for_function("document.getAnimations().every(a=>a.playState==='paused'&&!a.pending)")
    before = await icons.evaluate('document.getAnimations()[0].currentTime')
    await icons.wait_for_timeout(80)
    assert await icons.evaluate('document.getAnimations()[0].currentTime') == before
    await icons.evaluate("""() => {
      Object.defineProperty(document,'hidden',{configurable:true,get:()=>false});
      document.dispatchEvent(new Event('visibilitychange'));
    }""")
    await icons.wait_for_function("document.getAnimations().every(a=>a.playState==='running')")


async def test_seek_is_deterministic_and_terminal_states_finish(icons):
    result = await icons.evaluate("""() => {
      const icon=DreamActivityIcons.create('reasoning');document.body.append(icon);
      const animation=icon.getAnimations({subtree:true})[0],part=icon.querySelector('.dai-part');
      animation.pause();animation.currentTime=0;const start=getComputedStyle(part).transform;
      animation.currentTime=3500;const middle=getComputedStyle(part).transform;
      animation.currentTime=7000;getComputedStyle(part).transform;
      animation.currentTime=3500;const repeat=getComputedStyle(part).transform;
      const terminal=['terminal','error','complete','interrupted','paused','warning'].map(name=>{
        const node=DreamActivityIcons.create(name);document.body.append(node);
        const animations=node.getAnimations({subtree:true});
        const finite=animations.every(a=>a.effect.getTiming().iterations===1);
        animations.forEach(a=>a.finish());
        return finite&&animations.every(a=>a.playState==='finished');
      });
      return {start,middle,repeat,terminal};
    }""")
    assert result['start'] != result['middle'] and result['repeat'] == result['middle']
    assert all(result['terminal'])
