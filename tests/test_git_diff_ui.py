"""Live diff dock journeys with an authenticated HTTP fixture, no inference."""
import asyncio

from playwright.async_api import expect
from test_desktop_chat import chat  # noqa: F401


def state():
    return {'session_id': 'chat-test', 'is_git': True, 'files': [
        {'path': 'src/workspace.py', 'area': 'unstaged', 'change': 'modified', 'note': '',
         'patch': '--- a/src/workspace.py\n+++ b/src/workspace.py\n@@ -1 +1 @@\n-old value\n+new value\n'},
        {'path': 'notes/new.txt', 'area': 'untracked', 'change': 'new', 'patch': '',
         'note': 'New file. Contents are not read until tracked by Git.'}],
        'warnings': [], 'counts': {'unstaged': 1, 'staged': 0, 'untracked': 1}}


async def fixture(page):
    data, calls, settings = state(), [], {'fail': False, 'hold': None}
    async def route(request):
        body = request.request.post_data_json
        if body.get('action') != 'git_diff':
            await request.fallback()
            return
        calls.append(body)
        response = dict(data)
        if settings['hold']:
            await settings['hold'].wait()
        if settings['fail']:
            await request.fulfill(status=503, json={'error': 'Git cannot read this repository.'})
        else:
            await request.fulfill(json={'ok': True, 'result': response})
    await page.route('**/api/control', route)
    if not await page.locator('#ct-tab-diff').count():
        await page.add_style_tag(url='/assets/git-diff.css')
        await page.add_script_tag(url='/assets/git-diff.js')
    return data, calls, settings


async def test_diff_read_only_refresh_keyboard_and_desktop(chat):
    _, page, prompts, _ = chat
    await page.set_viewport_size({'width': 1440, 'height': 1000})
    _, calls, _ = await fixture(page)
    await expect(page.locator('#chat-tools-dock')).to_be_hidden()
    assert calls == []
    await page.evaluate("DreamToolsDock.open('diff')")
    await expect(page.locator('.gd-file')).to_have_count(2)
    await page.locator('.gd-file summary').first.focus()
    await page.keyboard.press('Enter')
    await expect(page.locator('.gd-patch')).to_be_visible()
    await page.screenshot(path='/tmp/dream339-diff-1440.png')
    await page.get_by_role('button', name='Refresh diff', exact=True).click()
    await expect(page.locator('.gd-status')).to_contain_text('Updated')
    await expect(page.locator('.gd-patch')).to_be_visible()
    await expect(page.get_by_role('button', name='Refresh diff', exact=True)).to_be_focused()
    assert all(c == {'action': 'git_diff', 'session_id': 'chat-test'} for c in calls)
    assert prompts == []
    await page.keyboard.press('Escape')
    await expect(page.locator('#chat-tools-dock')).to_be_hidden()
    await expect(page.locator('#cw-tools-toggle')).to_be_focused()
    count = len(calls)
    await page.clock.install()
    await page.clock.fast_forward(15000)
    assert len(calls) == count


async def test_mobile_safe_paths_error_retry_notgit_and_clean(chat):
    _, page, prompts, _ = chat
    await page.set_viewport_size({'width': 390, 'height': 844})
    data, _, settings = await fixture(page)
    data['files'][0]['path'] = '<img src=x onerror=alert(1)>' + 'longname' * 15
    await page.evaluate("DreamToolsDock.open('diff')")
    await expect(page.locator('.gd-file')).to_have_count(2)
    await page.locator('.gd-file summary').first.click()
    assert await page.locator('#git-diff-panel img').count() == 0
    assert await page.locator('#chat-tools-dock').evaluate('n=>n.scrollWidth<=n.clientWidth+1')
    await page.screenshot(path='/tmp/dream339-diff-390.png')
    settings['fail'] = True
    await page.get_by_role('button', name='Refresh diff').click()
    await expect(page.locator('.gd-status')).to_have_text('Git cannot read this repository.')
    await expect(page.locator('.gd-file')).to_have_count(0)
    await page.screenshot(path='/tmp/dream339-diff-error.png')
    settings['fail'] = False
    data['is_git'] = False
    await page.get_by_role('button', name='Refresh diff').click()
    await expect(page.locator('.gd-files')).to_contain_text('not a Git repository')
    data['is_git'] = True
    data['files'] = []
    await page.get_by_role('button', name='Refresh diff').click()
    await expect(page.locator('.gd-empty')).to_be_visible()
    assert prompts == []


async def test_session_change_discards_old_response(chat):
    _, page, _, _ = chat
    data, calls, settings = await fixture(page)
    settings['hold'] = asyncio.Event()
    await page.evaluate("DreamToolsDock.open('diff')")
    await expect(page.locator('.gd-status')).to_contain_text('Reading')
    held = settings['hold']
    settings['hold'] = None
    data['session_id'] = 'replacement'
    data['files'] = []
    await page.evaluate("DREAM_SESSION={...DREAM_SESSION,session_id:'replacement'};window.dispatchEvent(new Event('dream:session'))")
    held.set()
    await expect(page.locator('.gd-empty')).to_be_visible()
    assert calls[-1]['session_id'] == 'replacement'
    await expect(page.locator('.gd-file')).to_have_count(0)


async def test_visible_poll_and_timeout_recovery(chat):
    _, page, _, _ = chat
    _, calls, settings = await fixture(page)
    await page.clock.install()
    await page.evaluate("DreamToolsDock.open('diff')")
    await expect(page.locator('.gd-file')).to_have_count(2)
    await page.clock.fast_forward(5100)
    await expect(page.locator('.gd-status')).to_contain_text('Updated')
    assert len(calls) >= 2
    settings['hold'] = asyncio.Event()
    await page.get_by_role('button', name='Refresh diff').click()
    await expect(page.locator('.gd-status')).to_contain_text('Reading')
    await page.clock.fast_forward(15100)
    await expect(page.locator('.gd-status')).to_contain_text('timed out')
    await expect(page.get_by_role('button', name='Refresh diff')).to_be_enabled()
    settings['hold'].set()
