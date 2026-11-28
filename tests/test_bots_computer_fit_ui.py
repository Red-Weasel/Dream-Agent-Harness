"""Stable computer surfaces across watch/control, using isolated browser fixtures."""
import math

import pytest
from playwright.async_api import expect

from test_bots_computer_ui import computer_page as computer_page, control, expand, wake
from test_bots_host import setup as setup, eventually
from test_bots_live import live as live
from test_bots_look import browser as browser, frames


async def surface(page):
    await frames(page)
    return await page.locator('.bt-computer-dialog .bt-computer-viewport').bounding_box()


def same_rect(actual, expected):
    assert actual is not None and expected is not None
    for key in ('x', 'y', 'width', 'height'):
        assert actual[key] == pytest.approx(expected[key], abs=1), (key, actual, expected)


@pytest.mark.parametrize('size', [(2048, 1089), (1440, 1000), (390, 844), (800, 500)])
async def test_watch_control_keeps_geometry_and_pointer_mapping(computer_page, size):
    page = computer_page
    await expand(page)
    await page.set_viewport_size(dict(zip(('width', 'height'), size)))
    screen = page.locator('.bt-computer-screen')
    await screen.evaluate('n => n.decode()')
    baseline = await surface(page)
    screen_before = await screen.bounding_box()
    for _ in range(3):
        await control(page)
        same_rect(await surface(page), baseline)
        same_rect(await screen.bounding_box(), screen_before)
        bounds = await screen.bounding_box()
        before = len([c for c in page.computer_calls if c['op'] == 'input'])
        await screen.click(position={'x': bounds['width'] / 2, 'y': bounds['height'] / 2})
        await eventually(lambda: len([c for c in page.computer_calls if c['op'] == 'input']) > before)
        event = [c for c in page.computer_calls if c['op'] == 'input'][-1]['events'][0]
        assert event['type'] == 'click'
        # Browser mouse positions round to CSS pixels before remote scaling.
        assert event['x'] == pytest.approx(640, abs=math.ceil(1280 / bounds['width']))
        assert event['y'] == pytest.approx(400, abs=math.ceil(800 / bounds['height']))
        # The pill's button, the last control in the view, stays reachable: Tab from it wraps to the bar above.
        stop = page.get_by_role('button', name='Stop controlling and watch', exact=True)
        await stop.focus()
        await page.keyboard.press('Tab')
        await expect(page.get_by_role('button', name='Fit screen', exact=True)).to_be_focused()
        await page.keyboard.press('Shift+Tab')
        await expect(stop).to_be_focused()
        same_rect(await surface(page), baseline)
        await stop.click()
        await expect(page.get_by_role('button', name='Take control', exact=True)).to_be_enabled()
        await expect(screen).to_be_visible()
        same_rect(await surface(page), baseline)
        same_rect(await screen.bounding_box(), screen_before)
    await page.screenshot(path=f'/tmp/dream-computer-fit-normal-{size[0]}-watch.png')
    await control(page)
    await expect(page.get_by_role('button', name='Stop controlling and watch', exact=True)).to_be_enabled()
    await page.screenshot(path=f'/tmp/dream-computer-fit-normal-{size[0]}-control.png')
    dialog = page.get_by_role('dialog', name='Scout computer', exact=True)
    assert await dialog.evaluate('n => n.scrollWidth <= n.clientWidth + 1')
    assert baseline['width'] > 100 and baseline['height'] > 100
    assert not page.errors
    await page.keyboard.press('Escape')
    await expect(dialog).to_have_count(0)


async def test_rejected_takeover_keeps_surface(computer_page):
    page = computer_page
    await expand(page)
    baseline = await surface(page)
    page.computer_failure = 'session'
    await page.get_by_role('button', name='Take control', exact=True).click()
    await expect(page.get_by_role('alert').filter(has_text='Stop the bot first')).to_be_visible()
    same_rect(await surface(page), baseline)
    await expect(page.locator('.bt-computer-state')).to_have_text('Watching')       # the watch session is kept
    assert not any(c['op'] == 'input' for c in page.computer_calls)
    page.computer_failure = None
    await control(page)
    same_rect(await surface(page), baseline)
    await expect(page.get_by_role('button', name='Stop controlling and watch', exact=True)).to_be_enabled()


@pytest.mark.parametrize('size', [(2048, 1089), (1440, 1000), (390, 844)])
async def test_interactive_viewer_uses_stable_viewport_on_repeated_takeover(computer_page, size):
    page = computer_page
    page.computer_viewer = True

    async def viewer(route):
        # Synthetic viewer: test the outer iframe contract, without Docker/RFB.
        await route.fulfill(content_type='text/html', body='<p>Interactive desktop fixture</p><button>Desktop key target</button>')

    await page.route('**/api/computer/*/view/*', viewer)
    await expand(page)
    await page.set_viewport_size(dict(zip(('width', 'height'), size)))
    baseline = await surface(page)
    screen = page.locator('.bt-computer-screen')
    await screen.evaluate('n => n.decode()')
    await frames(page)
    picture = await screen.bounding_box()           # DREAM-731: the live view takes the picture's place and size
    iframe = page.locator('.bt-computer-remote')
    for _ in range(3):
        await control(page)
        await expect(iframe).to_be_visible()
        await expect(page.frame_locator('.bt-computer-remote').get_by_text('Interactive desktop fixture')).to_be_visible()
        same_rect(await surface(page), baseline)
        same_rect(await iframe.bounding_box(), picture)
        await page.get_by_role('button', name='Fit screen', exact=True).click()
        same_rect(await surface(page), baseline)
        same_rect(await iframe.bounding_box(), picture)
        await page.get_by_role('button', name='Stop controlling and watch', exact=True).click()
        await expect(page.get_by_role('button', name='Take control', exact=True)).to_be_enabled()
        await expect(iframe).to_be_hidden()
        same_rect(await surface(page), baseline)
        same_rect(await screen.bounding_box(), picture)
    await control(page)
    target = page.frame_locator('.bt-computer-remote').get_by_role('button', name='Desktop key target')
    await target.focus()
    await target.press('Escape')
    await expect(page.get_by_role('dialog', name='Scout computer', exact=True)).to_have_count(0)


@pytest.mark.parametrize('size', [(800, 500), (390, 500)])
async def test_short_overview_can_wake_and_open_computer(computer_page, size):
    page = computer_page
    await page.set_viewport_size(dict(zip(('width', 'height'), size)))
    await wake(page)
    open_button = page.get_by_role('button', name='Open computer', exact=True)
    await open_button.scroll_into_view_if_needed()
    close_bounds = await page.get_by_role('button', name='Close details', exact=True).bounding_box()
    assert close_bounds and 0 <= close_bounds['y'] < size[1]
    await page.screenshot(path=f'/tmp/dream-computer-short-overview-normal-{size[0]}.png')
    await open_button.click()
    dialog = page.get_by_role('dialog', name='Scout computer', exact=True)
    await expect(dialog).to_be_visible()
    await page.keyboard.press('Escape')
    await expect(dialog).to_have_count(0)
    open_button = page.get_by_role('button', name='Open computer', exact=True)
    await expect(open_button).to_be_enabled()
    await open_button.focus()
    await page.keyboard.press('Enter')
    await expect(dialog).to_be_visible()
