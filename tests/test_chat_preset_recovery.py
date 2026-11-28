"""Failed preset selection must never masquerade as a saved change."""
from playwright.async_api import expect
from test_desktop_chat import chat  # noqa: F401


async def test_failed_preset_save_and_refresh_restore_last_confirmed_selection(chat):
    _, page, _, _ = chat
    requests = []
    state = {'active': 'confirmed', 'session': 'confirmed', 'sha256': 'fixture',
             'presets': [{'name': 'confirmed'}, {'name': 'attempted'}]}

    async def presets(route):
        method = route.request.method
        requests.append(method)
        if 'POST' not in requests:
            await route.fulfill(json=state)
        else:
            await route.fulfill(status=503, json={'error': 'fixture unavailable'})

    await page.route('**/api/presets', presets)
    await page.reload()
    await expect(page.locator('#preset-select')).to_have_value('confirmed')
    await page.locator('#preset-select').select_option('attempted', force=True)
    await expect(page.locator('#preset-cost')).to_contain_text('Presets unavailable')
    await expect(page.locator('#preset-select')).to_have_value('confirmed')
    assert requests[requests.index('POST'):] == ['POST', 'GET']


async def test_saved_preset_remains_confirmed_when_refresh_and_next_save_fail(chat):
    _, page, _, _ = chat
    writes = []
    state = {'active': 'first', 'session': 'first', 'sha256': 'fixture',
             'presets': [{'name': 'first'}, {'name': 'second'}]}

    async def presets(route):
        if route.request.method == 'POST':
            writes.append(route.request.post_data_json)
            if len(writes) == 1:
                state.update(active='second', sha256='updated')
                await route.fulfill(json=state)
                return
        if not writes:
            await route.fulfill(json=state)
        else:
            await route.fulfill(status=503, json={'error': 'fixture unavailable'})

    await page.route('**/api/presets', presets)
    await page.reload()
    await expect(page.locator('#preset-select')).to_have_value('first')
    await page.locator('#preset-select').select_option('second', force=True)
    await expect(page.locator('#preset-cost')).to_contain_text('Presets unavailable')
    await expect(page.locator('#preset-select')).to_be_enabled()
    await expect(page.locator('#preset-select')).to_have_value('second')
    await page.locator('#preset-select').select_option('first', force=True)
    await expect(page.locator('#preset-select')).to_be_enabled()
    await expect(page.locator('#preset-select')).to_have_value('second')
    assert [write['sha256'] for write in writes] == ['fixture', 'updated']


async def test_pre_save_refresh_cannot_overwrite_confirmed_save_or_revision(chat):
    import asyncio

    _, page, _, _ = chat
    writes = []
    stale_started, release_stale = asyncio.Event(), asyncio.Event()
    hold_next_read = False
    original = {'active': 'first', 'session': 'first', 'sha256': 'original',
                'presets': [{'name': 'first'}, {'name': 'second'}]}
    saved = {**original, 'active': 'second', 'sha256': 'confirmed'}

    async def presets(route):
        nonlocal hold_next_read
        if route.request.method == 'POST':
            writes.append(route.request.post_data_json)
            if len(writes) == 1:
                await route.fulfill(json=saved)
            else:
                await route.fulfill(status=503, json={'error': 'fixture unavailable'})
        elif hold_next_read:
            hold_next_read = False
            stale_started.set()
            await release_stale.wait()
            await route.fulfill(json=original)
        elif writes:
            await route.fulfill(status=503, json={'error': 'fixture unavailable'})
        else:
            await route.fulfill(json=original)

    await page.route('**/api/presets', presets)
    await page.reload()
    await expect(page.locator('#preset-select')).to_have_value('first')
    hold_next_read = True
    stale_read = asyncio.create_task(page.evaluate('loadPresets()'))
    try:
        await asyncio.wait_for(stale_started.wait(), 3)
        await page.locator('#preset-select').select_option('second', force=True)
        await expect(page.locator('#preset-cost')).to_contain_text('Presets unavailable')
        await expect(page.locator('#preset-select')).to_be_enabled()
        release_stale.set()
        await stale_read  # The stale response has been consumed, not merely delivered.
        await expect(page.locator('#preset-select')).to_have_value('second')
        await page.locator('#preset-select').select_option('first', force=True)
        await expect(page.locator('#preset-select')).to_be_enabled()
        await expect(page.locator('#preset-select')).to_have_value('second')
        assert [write['sha256'] for write in writes] == ['original', 'confirmed']
    finally:
        release_stale.set()
        await stale_read
