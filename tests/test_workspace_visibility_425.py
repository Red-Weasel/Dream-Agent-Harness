from pathlib import Path
import pytest
from playwright.async_api import async_playwright

SCRIPT = Path(__file__).parents[1] / 'dream/gui/static/workspace-visibility.js'


@pytest.fixture
async def view():
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=['--disable-gpu'])
        page = await browser.new_page()
        await page.set_content('<html><head></head><body><footer><textarea>Keep my draft</textarea></footer></body></html>')
        await page.add_script_tag(path=str(SCRIPT))
        yield page
        await browser.close()


async def test_native_transient_failure_does_not_erase_socket_synchronization(view):
    assert await view.evaluate('''() => {
      const v=DreamWorkspaceVisibility,f=document.querySelector('footer');
      v.setSynchronized(true);v.setConnected(true);v.setConnected(false);
      if(!f.inert)throw Error('Disconnected composer remained enabled');
      v.setConnected(true);
      return !f.inert&&document.documentElement.dataset.workspaceSynchronized==='true';
    }''')


async def test_native_success_cannot_unlock_unsynchronized_socket(view):
    assert await view.evaluate('''() => {
      const v=DreamWorkspaceVisibility,f=document.querySelector('footer');
      v.setSynchronized(false);v.setConnected(false);v.setConnected(true);
      if(!f.inert)throw Error('Native polling bypassed socket synchronization');
      v.setSynchronized(true);return !f.inert;
    }''')
    assert await view.locator('textarea').input_value() == 'Keep my draft'


async def test_inactive_animation_frames_resume_without_stopping_any_runtime(view):
    await view.evaluate('''() => {window.count=0;function tick(){count++;requestAnimationFrame(tick)}requestAnimationFrame(tick)}''')
    await view.wait_for_function('count>=2')
    paused = await view.evaluate('() => {DreamWorkspaceVisibility.setActive(false);return count}')
    await view.wait_for_timeout(100)
    assert await view.evaluate('count') == paused
    await view.evaluate('DreamWorkspaceVisibility.setActive(true)')
    await view.wait_for_function('(before)=>count>before', arg=paused)
