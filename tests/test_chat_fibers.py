"""Fiber motion uses real Studio intake and browser rendering, without inference."""
import asyncio
from pathlib import Path

import pytest
from playwright.async_api import async_playwright, expect

from dream.core.backends.base import Event
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from lease_isolation import isolated_lease_dir  # noqa: F401

ARTIFACTS = Path(__file__).resolve().parents[1] / 'artifacts/dream388-chat-beads'


@pytest.fixture
async def fibers(tmp_path, monkeypatch, request):
    monkeypatch.delenv('DREAM_DESKTOP_SESSION_FILE', raising=False)
    prompts = []
    server = StudioServer(EventBus(), on_prompt=prompts.append, on_control=lambda _: {},
        session={'provider': 'test', 'model': 'fixture', 'session_id': 'fibers-fixture',
                 'workspace': str(tmp_path)})
    url = await server.start()
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=['--disable-gpu'])
            video = {}
            if 'capture' in request.node.name and '1440' in request.node.name:
                ARTIFACTS.mkdir(parents=True, exist_ok=True)
                video = {'record_video_dir': str(tmp_path / 'video'),
                         'record_video_size': {'width': 1440, 'height': 960}}
            context = await browser.new_context(viewport={'width': 1440, 'height': 960}, **video)
            await context.add_init_script("""window.fiberSent=[];window.addEventListener('dream:prompt-sent',e=>window.fiberSent.push(e.detail));""")
            page = await context.new_page()
            page.set_default_timeout(4000)
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            await page.goto(url.replace('/#', '/?companion=1#'))
            await expect(page.locator('#stat')).to_have_text('Ready')
            await page.wait_for_function('window.DreamFibers && DreamFibers.snapshot().ready')
            yield server, page, prompts, errors
            await context.close()
            if video:
                await page.video.save_as(str(ARTIFACTS / 'fiber-motion-1440.webm'))
            await browser.close()
    finally:
        await server.stop()


async def status(page):
    return await page.evaluate('DreamFibers.snapshot()')


async def report(server, page):
    await server._accept_prompt('Review the repository changes and explain the next steps.')
    server.bus.publish(Event('thinking_delta', 'I will compare the patch against the requested behavior and check the affected tests.'))
    server.bus.publish(Event('tool_use', {'id': 'review-read', 'name': 'read_file', 'input': {'path': 'docs/project/notes.md'}}))
    server.bus.publish(Event('tool_result', {'id': 'review-read', 'content': 'Two changes found: clearer tool names and shared composer behavior.', 'is_error': False}))
    server.bus.publish(Event('text_delta', '''## Review of the current changes

The chat composer now shares its attachment handling and keyboard controls with Lucid Dream. Uploaded files stay attached when you switch views.

### What the checks covered

- A failed request preserves the draft and attachments.
- Keyboard navigation reaches each tool without moving the conversation.
- Tool results keep the details available for inspection.

The remaining check is a real provider retry. This report uses a local browser fixture and makes no model calls.

```python
assert draft_is_preserved
assert submitted_once
```
'''))
    server.bus.publish(Event('result', {}))
    await expect(page.locator('#stream')).to_contain_text('The remaining check is a real provider retry.')
    await expect(page.locator('#stat')).to_have_text('Ready')
    # Let finite message entrances finish before comparing reading-area pixels.
    await page.evaluate('''()=>Promise.all(document.getAnimations()
        .filter(a=>Number.isFinite(a.effect?.getComputedTiming().endTime))
        .map(a=>a.finished.catch(()=>{})))''')


async def test_actual_click_enter_failed_empty_and_replay_receipts(fibers):
    server, page, prompts, errors = fibers
    await page.locator('#send').click()
    assert await page.evaluate('fiberSent') == []
    await page.locator('#input').fill('First accepted prompt')
    await page.locator('#send').click()
    await page.wait_for_function('fiberSent.length===1')
    assert prompts == ['First accepted prompt']
    await page.wait_for_function('DreamFibers.snapshot().burstCount===1')
    await page.wait_for_function('DreamFibers.snapshot().activity===1')
    await page.wait_for_timeout(1250)
    state = await status(page)
    assert state['aiWorking'] and state['activity'] == 1
    server.bus.publish(Event('turn_end', {}))
    await expect(page.locator('#send')).to_have_text('Send')
    await page.wait_for_function('DreamFibers.snapshot().activity===0 && !DreamFibers.snapshot().aiWorking')
    await page.locator('#input').fill('Second accepted prompt')
    await page.locator('#input').press('Enter')
    await page.wait_for_function('fiberSent.length===2')
    assert prompts == ['First accepted prompt', 'Second accepted prompt']
    await page.wait_for_function('DreamFibers.snapshot().burstCount===2')
    server.bus.publish(Event('turn_end', {}))
    await page.route('**/api/prompt', lambda route: route.fulfill(status=503, json={'error': 'Fixture refusal'}))
    await page.locator('#input').fill('Keep this rejected draft')
    await page.locator('#send').click()
    await expect(page.locator('#studio-error')).to_contain_text('Fixture refusal')
    await expect(page.locator('#input')).to_have_value('Keep this rejected draft')
    assert len(await page.evaluate('fiberSent')) == 2
    await page.wait_for_function('!DreamFibers.snapshot().aiWorking && DreamFibers.snapshot().activity===0')
    server.bus.publish(Event('turn_start', {}))
    await page.wait_for_function('DreamFibers.snapshot().activity===1')
    server.bus.publish(Event('text_delta', 'Background work is finishing.'))
    server.bus.publish(Event('result', {}))
    await expect(page.locator('#stream')).to_contain_text('Background work is finishing.')
    assert len(await page.evaluate('fiberSent')) == 2
    await page.reload()
    await expect(page.locator('#stream')).to_contain_text('Background work is finishing.')
    assert await page.evaluate('fiberSent') == []
    assert not (await status(page))['aiWorking']
    assert not errors


async def test_queue_steer_single_receipt_and_local_commands(fibers):
    server, page, _, errors = fibers
    await report(server, page)
    server.bus.publish(Event('turn_start', {'steering_target': 'fixture-turn'}))
    await expect(page.locator('#send')).to_have_text('Queue')
    seen = []
    async def accept(route):
        seen.append(route.request.post_data_json)
        await asyncio.sleep(.08)
        await route.fulfill(json={'ok': True, 'steering': {'status': 'pending'}})
    await page.route('**/api/prompt', accept)
    await page.locator('#input').fill('Queue one follow-up')
    await page.locator('#send').evaluate('n=>{n.click();n.click()}')
    await expect(page.locator('#input')).to_have_value('')
    assert len(seen) == 1
    assert await page.evaluate('fiberSent') == [{'delivery': 'queue'}]
    await page.wait_for_function('DreamFibers.snapshot().burstCount===1')
    await page.locator('#input').fill('Steer the current turn')
    await page.locator('#steer').click()
    await expect(page.locator('#input')).to_have_value('')
    assert len(seen) == 2 and seen[-1]['delivery'] == 'steer'
    assert await page.evaluate('fiberSent') == [{'delivery': 'queue'}, {'delivery': 'steer'}]
    await page.wait_for_function('DreamFibers.snapshot().burstCount===2')
    await page.wait_for_timeout(1250)
    assert (await status(page))['activity'] == 1
    await page.locator('#input').fill('/checkup')
    await page.locator('#send').click()
    await expect(page.locator('#chat-tools-dock')).to_be_visible()
    assert len(seen) == 2 and len(await page.evaluate('fiberSent')) == 2
    server.bus.publish(Event('error', 'Fixture turn failed'))
    await page.wait_for_function('!DreamFibers.snapshot().aiWorking && DreamFibers.snapshot().activity===0')
    assert not errors


@pytest.mark.parametrize('delivery', ['queue', 'steer'])
async def test_failed_pending_send_cannot_restore_finished_work(fibers, delivery):
    server, page, _, errors = fibers
    await report(server, page)
    server.bus.publish(Event('turn_start', {'steering_target': 'fixture-turn'}))
    await page.wait_for_function('DreamFibers.snapshot().activity===1')
    pending, release = asyncio.Event(), asyncio.Event()
    async def refuse(route):
        pending.set()
        await release.wait()
        await route.fulfill(status=503, json={'error': 'Delayed fixture refusal'})
    await page.route('**/api/prompt', refuse)
    await page.locator('#input').fill('Preserve failed follow-up')
    await page.locator('#steer' if delivery == 'steer' else '#send').click()
    await asyncio.wait_for(pending.wait(), 3)
    server.bus.publish(Event('turn_end', {}))
    await page.wait_for_function('!DreamFibers.snapshot().aiWorking')
    release.set()
    await expect(page.locator('#studio-error')).to_contain_text('Delayed fixture refusal')
    await expect(page.locator('#input')).to_have_value('Preserve failed follow-up')
    await page.wait_for_function('DreamFibers.snapshot().activity===0')
    assert not (await status(page))['aiWorking']
    assert await page.evaluate('fiberSent') == []
    assert not errors


async def test_deterministic_round_beads_and_inward_paths(fibers):
    server, page, _, _ = fibers
    await report(server, page)
    samples = await page.evaluate("""()=>({idle:DreamFibers.sample(1000),later:DreamFibers.sample(1100),
        working:DreamFibers.sample(1000,1),sustained:DreamFibers.sample(100000,1)})""")
    assert samples['idle']['speed'] == 0
    assert samples['idle']['illumination'] == 0
    assert samples['working']['illumination'] == 1
    assert samples['working']['beadSpeed'] == 48
    assert (await status(page))['imageAligned']
    assert (await status(page))['energyPixels'] <= 600000
    assert samples['working']['speed'] == samples['sustained']['speed'] == 8
    assert len(samples['idle']['beads']) == 210
    assert all(scene['offsetX'] == scene['offsetY'] == 0 for scene in samples.values())
    beads = samples['idle']['beads']
    assert len({round(b['coreRadius'], 3) for b in beads}) >= 5
    assert len({round(b['opacity'], 3) for b in beads}) >= 5
    for scene in samples.values():
        assert all(0 < b['coreRadius'] <= 1.4 and b['coreRadius'] < b['haloRadius'] <= 2.4 for b in scene['beads'])
    moving = 0
    for before, after in zip(samples['idle']['beads'], samples['later']['beads']):
        assert 'tailX' not in before and 'tailY' not in before
        if after['progress'] >= before['progress']:
            # Travel is measured along the photographed path, so a bend cannot
            # change physical speed. Short fragments retain the minimum cycle.
            expected_distance = min(.255, before['pathLength'] * 3 / 9250) * 100
            assert after['distance'] - before['distance'] == pytest.approx(expected_distance)
            assert abs(after['x'] - .5) <= abs(before['x'] - .5) + .000001
            moving += abs(after['x'] - before['x']) > .000001
    assert moving >= 180
    server.bus.publish(Event('turn_start', {}))
    await page.wait_for_function('DreamFibers.snapshot().activity===1')
    await page.evaluate('DreamFibers.seek(2000,1)')
    frame = (await status(page))['frames']
    await page.wait_for_timeout(140)
    assert (await status(page))['frames'] == frame
    await page.evaluate('DreamFibers.resume()')
    await page.wait_for_function('(frame)=>DreamFibers.snapshot().frames>frame', arg=frame)


async def test_dim_bloom_envelopes_are_repeatable_bounded_and_work_only(fibers):
    server, page, _, errors = fibers
    await report(server, page)
    samples = await page.evaluate("""()=>({a:DreamFibers.sample(8000,1),
        repeat:DreamFibers.sample(8000,1),later:DreamFibers.sample(200000,1),
        idle:DreamFibers.sample(8000,0)})""")
    state = await status(page)
    assert state['bloomReady'] and state['bloomPixels'] <= 600000
    assert state['bloomSourcePixels'] <= 600000
    assert samples['a'] == samples['repeat']
    assert samples['idle']['filaments'] == []
    assert len(samples['a']['filaments']) == len(samples['later']['filaments']) == 56
    assert {f['seed'] for f in samples['a']['filaments']} != {f['seed'] for f in samples['later']['filaments']}
    for scene in [samples['a'], samples['later']]:
        for f in scene['filaments']:
            assert 0 <= f['pathIndex'] < state['pathCount']
            assert 0 <= f['start'] < f['end'] <= 1
            assert 20 <= f['spread'] <= 36
            assert 0 <= f['opacity'] <= .3
        assert scene['beadSpeed'] == 48 and len(scene['beads']) == 210
        assert all(b['coreRadius'] <= 1.4 and b['haloRadius'] <= 2.4 for b in scene['beads'])
    assert not errors


async def test_added_strand_glow_is_visible_at_reading_size(fibers):
    from io import BytesIO
    from PIL import Image
    server, page, _, errors = fibers
    await report(server, page)
    frames = (8000, 24000, 40000)
    lit = []
    for time in frames:
        await page.evaluate('(t)=>DreamFibers.seek(t,1)', time)
        lit.append(Image.open(BytesIO(await page.screenshot())).convert('RGB'))
    # Isolate this layer. Keep the photographed art, bead positions, illumination,
    # layout and text identical instead of comparing work against idle.
    source = (Path(__file__).resolve().parents[1] / 'dream/gui/static/chat-fibers.js').read_text()
    marker = 'paintFilaments(scene.filaments);'
    assert source.count(marker) == 1
    await page.route('**/chat-fibers.js*', lambda route: route.fulfill(
        body=source.replace(marker, ''), content_type='application/javascript'))
    await page.reload()
    await page.wait_for_function('window.DreamFibers?.snapshot().ready')
    await expect(page.locator('#stream')).to_contain_text('The remaining check is a real provider retry.')
    await page.evaluate("""()=>Promise.all(document.getAnimations().filter(a=>Number.isFinite(a.effect?.getComputedTiming().endTime)).map(a=>a.finished.catch(()=>{})))""")
    for time, excited in zip(frames, lit):
        await page.evaluate('(t)=>DreamFibers.seek(t,1)', time)
        plain = Image.open(BytesIO(await page.screenshot())).convert('RGB')
        # Visible changes must survive normal screenshot scale. A one-level
        # difference in a few antialiased pixels did not produce a visible effect.
        bounds = (190, 60, 405, 750)
        brightened = sum(max(b-a for a,b in zip(old,new)) >= 8
            for old,new in zip(plain.crop(bounds).get_flattened_data(), excited.crop(bounds).get_flattened_data()))
        assert brightened >= 350, f'Strand glow too faint at {time}: {brightened} pixels'
        # Glow must spill violet light into the dark space around photographed
        # strands. A sharp pale line on an already-bright ridge does not qualify.
        halo = [(old, new) for old,new in zip(plain.crop(bounds).get_flattened_data(),
                excited.crop(bounds).get_flattened_data())
                if old[2] <= 45 and new[2]-old[2] >= 3]
        assert len(halo) >= 350, f'No diffuse light around fibers at {time}: {len(halo)}'
        assert sum(new[1]-old[1] < (new[2]-old[2])*.75 for old,new in halo) >= len(halo)*.85
        center = (760, 300, 900, 400)
        assert plain.crop(center).tobytes() == excited.crop(center).tobytes()
    assert not errors


async def test_original_fiber_pixels_light_up_only_while_working(fibers):
    from io import BytesIO
    from PIL import Image
    server, page, _, errors = fibers
    def rgb(image):
        data = image.tobytes()
        return zip(data[0::3], data[1::3], data[2::3])
    await report(server, page)
    await page.evaluate('DreamFibers.seek(8000,0)')
    idle = Image.open(BytesIO(await page.screenshot())).convert('RGB')
    await page.evaluate('DreamFibers.seek(8000,1)')
    excited = Image.open(BytesIO(await page.screenshot())).convert('RGB')
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    idle.save(ARTIFACTS / 'matched-time-idle.png')
    excited.save(ARTIFACTS / 'matched-time-excited.png')
    # Same time, positions, art and text. Only strand illumination changes.
    # This perimeter strip is outside the reading column and contains real fibers.
    bounds = (205, 90, 395, 690)
    before, after = idle.crop(bounds), excited.crop(bounds)
    brightened = sum(max(b-a for a,b in zip(old,new)) >= 3
                     for old,new in zip(rgb(before), rgb(after)))
    assert brightened > 1000, f'Actual original strands did not brighten: {brightened}'
    # The original dark center stays dark, including the text overlay.
    center = (760, 300, 900, 400)
    before, after = idle.crop(center), excited.crop(center)
    changed = sum(max(abs(b-a) for a,b in zip(old,new)) >= 3
                  for old,new in zip(rgb(before), rgb(after)))
    assert changed < 200, f'Illumination invaded the reading center: {changed}'
    await page.evaluate('DreamFibers.resume()')
    state = await status(page)
    assert state['illumination'] == 0 and not state['running']
    assert not errors


async def test_bead_wakes_activate_original_strands_without_moving_artwork(fibers):
    from io import BytesIO
    from PIL import Image
    server, page, _, errors = fibers
    await report(server, page)
    await page.evaluate('DreamFibers.seek(8000,1)')
    excited = Image.open(BytesIO(await page.screenshot())).convert('RGB')
    beads = await page.evaluate('DreamFibers.sample(8000,1).beads')
    source = (Path(__file__).resolve().parents[1] / 'dream/gui/static/chat-fibers.js').read_text()
    marker = 'paintFiberWakes(scene);'
    assert source.count(marker) == 1
    await page.route('**/chat-fibers.js*', lambda route: route.fulfill(
        body=source.replace(marker, ''), content_type='application/javascript'))
    await page.reload()
    await page.wait_for_function('window.DreamFibers?.snapshot().ready')
    await expect(page.locator('#stream')).to_contain_text('The remaining check is a real provider retry.')
    await page.evaluate("""()=>Promise.all(document.getAnimations().filter(a=>Number.isFinite(a.effect?.getComputedTiming().endTime)).map(a=>a.finished.catch(()=>{})))""")
    await page.evaluate('DreamFibers.seek(8000,1)')
    plain = Image.open(BytesIO(await page.screenshot())).convert('RGB')
    assert await page.evaluate('DreamFibers.sample(8000,1).beads') == beads
    bounds = (190, 60, 405, 750)
    brightened = sum(max(b-a for a,b in zip(old,new)) >= 3 for old,new in zip(
        plain.crop(bounds).get_flattened_data(), excited.crop(bounds).get_flattened_data()))
    assert brightened > 300, f'Fiber wake is not visible at reading size: {brightened}'
    center = (760, 300, 900, 400)
    assert plain.crop(center).tobytes() == excited.crop(center).tobytes()
    assert await page.locator('.dream-fibers-plane').evaluate('n=>getComputedStyle(n).transform') == 'none'
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    excited.save(ARTIFACTS / 'wake-enabled.png')
    plain.save(ARTIFACTS / 'wake-disabled.png')
    assert not errors


async def test_idle_freezes_beads_and_active_artwork_remains_fixed(fibers):
    server, page, _, errors = fibers
    await report(server, page)
    await page.wait_for_function('DreamFibers.snapshot().active && !DreamFibers.snapshot().running')
    async def frozen():
        before = await page.evaluate("""()=>({state:DreamFibers.snapshot(),
            transform:document.querySelector('.dream-fibers-plane').style.transform,
            pixels:document.querySelector('.dream-fibers canvas').toDataURL()})""")
        await page.wait_for_timeout(300)
        assert await page.evaluate("""before=>{const now=DreamFibers.snapshot();return now.frames===before.state.frames && now.elapsedMs===before.state.elapsedMs &&
            document.querySelector('.dream-fibers-plane').style.transform===before.transform &&
            document.querySelector('.dream-fibers canvas').toDataURL()===before.pixels} """, before)
    await frozen()
    await page.evaluate('DreamFibers.seek(2000,1)')
    working_pixels = await page.locator('.dream-fibers canvas').evaluate('c=>c.toDataURL()')
    await page.evaluate('DreamFibers.resume()')
    assert (await status(page))['activity'] == 0
    assert await page.locator('.dream-fibers canvas').evaluate('c=>c.toDataURL()') != working_pixels
    await frozen()
    has_beads = """()=>{const c=document.querySelector('.dream-fibers canvas');
        return c.getContext('2d').getImageData(0,0,c.width,c.height).data.some((v,i)=>i%4===3&&v>0)}"""
    assert await page.evaluate(has_beads)
    await page.emulate_media(reduced_motion='reduce')
    await page.wait_for_function('DreamFibers.snapshot().reduced')
    assert not await page.evaluate(has_beads)
    await page.emulate_media(reduced_motion='no-preference')
    await page.wait_for_function('!DreamFibers.snapshot().reduced')
    assert await page.evaluate(has_beads)
    await frozen()
    await page.evaluate("Object.defineProperty(document,'hidden',{configurable:true,get:()=>true});document.dispatchEvent(new Event('visibilitychange'))")
    before_width = (await status(page))['width']
    await page.set_viewport_size({'width': 1280, 'height': 960})
    await page.wait_for_function('(width)=>DreamFibers.snapshot().width!==width', arg=before_width)
    assert not await page.evaluate(has_beads)
    await page.evaluate("delete document.hidden;document.dispatchEvent(new Event('visibilitychange'))")
    assert await page.evaluate(has_beads)
    await frozen()
    server.bus.publish(Event('turn_start', {}))
    await page.wait_for_function('DreamFibers.snapshot().activity===1 && DreamFibers.snapshot().running')
    assert (await status(page))['beadSpeed'] == 48
    plane = page.locator('.dream-fibers-plane')
    assert await plane.evaluate('n=>getComputedStyle(n).transform') == 'none'
    before = await page.evaluate('({time:performance.now(),elapsed:DreamFibers.snapshot().elapsedMs})')
    await page.wait_for_timeout(600)
    after = await page.evaluate('({time:performance.now(),elapsed:DreamFibers.snapshot().elapsedMs})')
    # Keep the shared glow clock unchanged; bead travel has its own multiplier.
    assert 7 <= (after['elapsed']-before['elapsed'])/(after['time']-before['time']) <= 9
    assert await plane.evaluate('n=>getComputedStyle(n).transform') == 'none'
    server.bus.publish(Event('result', {}))
    await page.wait_for_function('!DreamFibers.snapshot().running && DreamFibers.snapshot().activity===0')
    await frozen()
    server.bus.publish(Event('turn_start', {}))
    await page.wait_for_function('DreamFibers.snapshot().activity===1 && DreamFibers.snapshot().running')
    assert not errors


@pytest.mark.parametrize('kind,data', [
    ('turn_end', {}), ('turn_end', {'interrupted': True}),
    ('result', {}), ('error', 'Fixture error'),
])
async def test_working_activity_follows_terminal_events_and_active_reload(fibers, kind, data):
    server, page, _, errors = fibers
    await report(server, page)
    server.bus.publish(Event('turn_start', {}))
    await page.wait_for_function('DreamFibers.snapshot().activity===1')
    # Replaying an unfinished turn restores working state without a new send.
    await page.reload()
    await page.wait_for_function('window.DreamFibers && DreamFibers.snapshot().activity===1')
    assert (await status(page))['aiWorking']
    assert await page.evaluate('fiberSent') == []
    server.bus.publish(Event(kind, data))
    await page.wait_for_function('!DreamFibers.snapshot().aiWorking && DreamFibers.snapshot().activity===0')
    assert not errors


async def test_motion_lifecycle_respects_quiet_reduce_hidden_and_navigation(fibers):
    server, page, _, errors = fibers
    await report(server, page)
    server.bus.publish(Event('turn_start', {}))
    await page.wait_for_function('DreamFibers.snapshot().activity===1')
    await page.wait_for_function('DreamFibers.snapshot().running')
    await page.evaluate("window.motionEvents=[];window.motionProbe=matchMedia('(prefers-reduced-motion: reduce)');motionProbe.addEventListener('change',event=>motionEvents.push(event.matches));")
    await page.emulate_media(reduced_motion='reduce')
    try:
        await page.wait_for_function('!DreamFibers.snapshot().running && DreamFibers.snapshot().reduced')
    except Exception as error:
        pytest.fail(f'Reduced motion did not stop rendering: {await status(page)}; {error}')
    frame = (await status(page))['frames']
    await page.wait_for_timeout(120)
    assert (await status(page))['frames'] == frame
    await page.emulate_media(reduced_motion='no-preference')
    try:
        await page.wait_for_function('DreamFibers.snapshot().running')
    except Exception as error:
        pytest.fail(f'Motion did not resume: {await status(page)}; native events {await page.evaluate("motionEvents")}; {error}')
    await page.evaluate("document.documentElement.dataset.atmosphere='quiet'")
    await page.wait_for_function('!DreamFibers.snapshot().running && DreamFibers.snapshot().quiet')
    await page.evaluate("document.documentElement.dataset.atmosphere='full'")
    await page.wait_for_function('DreamFibers.snapshot().running')
    await page.locator('.split').evaluate("n=>n.style.display='none'")
    await page.wait_for_function('!DreamFibers.snapshot().running && DreamFibers.snapshot().width===0')
    await page.locator('.split').evaluate("n=>n.style.removeProperty('display')")
    await page.wait_for_function('DreamFibers.snapshot().running')
    await page.locator('#dream-nav-memory').click()
    await page.wait_for_function('!DreamFibers.snapshot().running')
    await page.locator('#dream-nav-chat').click()
    await page.wait_for_function('DreamFibers.snapshot().running')
    # Headless pages are all visible; emulate the browser visibility contract.
    await page.evaluate("Object.defineProperty(document,'hidden',{configurable:true,get:()=>true});document.dispatchEvent(new Event('visibilitychange'))")
    await page.wait_for_function('!DreamFibers.snapshot().running')
    frame = (await status(page))['frames']
    await page.wait_for_timeout(120)
    assert (await status(page))['frames'] == frame
    await page.evaluate("delete document.hidden;document.dispatchEvent(new Event('visibilitychange'))")
    await page.wait_for_function('DreamFibers.snapshot().running && DreamFibers.snapshot().activity===1')
    assert (await status(page))['aiWorking']
    server.bus.publish(Event('result', {}))
    await page.wait_for_function('DreamFibers.snapshot().activity===0')
    assert not errors


@pytest.mark.parametrize('width', [1440, 390])
async def test_readable_feed_controls_drop_and_motion_capture(fibers, width):
    server, page, _, errors = fibers
    await page.set_viewport_size({'width': width, 'height': 960 if width > 400 else 844})
    await report(server, page)
    styles = await page.locator('#stream').evaluate('''node=>{const css=getComputedStyle(node);return {opacity:css.opacity,bg:css.backgroundColor}}''')
    assert styles['opacity'] == '1'
    assert styles['bg'].startswith('rgba(') and 0 < float(styles['bg'].rstrip(')').split(',')[-1]) < 1
    assert await page.locator('.dream-fibers').evaluate('n=>getComputedStyle(n).pointerEvents') == 'none'
    assert await page.locator('#stream .msg.dream .body').first.evaluate('n=>getComputedStyle(n).opacity') == '1'
    await page.locator('#stream .tool summary').click()
    await expect(page.locator('#stream .tool')).to_contain_text('Two changes found')
    await page.locator('#stream .tool summary').click()
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(ARTIFACTS / f'chat-fibers-{width}.png'))
    assert (await status(page))['beadCount'] == (105 if width < 700 else 210)
    if width == 1440:
        await page.wait_for_timeout(1200)
        await page.locator('#input').fill('Check the next change')
        await page.locator('#send').click()
        await page.wait_for_timeout(2400)
        assert (await status(page))['activity'] == 1
        await page.screenshot(path=str(ARTIFACTS / 'chat-beads-working-1440.png'))
        server.bus.publish(Event('turn_end', {}))
        await page.wait_for_function('DreamFibers.snapshot().activity===0')
        await page.screenshot(path=str(ARTIFACTS / 'chat-beads-settled-1440.png'))
    await page.locator('#cw-tools-toggle').click()
    await expect(page.locator('#chat-tools-dock')).to_be_visible()
    assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    await page.screenshot(path=str(ARTIFACTS / f'chat-fibers-tools-{width}.png'))
    await page.locator('#ct-tab-agents').press('Escape')
    await expect(page.locator('#cw-tools-toggle')).to_be_focused()
    from test_chat_attachment_drop_ui import drop_files
    await drop_files(page, [('fiber-review.txt', 'The upload remains usable over the animated art.')])
    await expect(page.locator('.attachment-state')).to_have_text('Ready')
    assert not errors
