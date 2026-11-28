"""Rendered Home quote placement and font, without a model or live user state."""
import pytest
from playwright.async_api import expect
from test_home_settings_flow import startup, isolated


@pytest.mark.parametrize('width,height', [(1600,900), (1000,800), (390,844)])
async def test_home_quote_leads_page_without_hiding_controls(startup, width, height):
    _, page, errors, _ = startup
    await page.set_viewport_size({'width': width, 'height': height})
    # Native Dream supplies navigation outside this WebKit page.
    await page.locator('html').evaluate("e=>e.classList.add('dream-native')")
    quote = page.locator('.dh-quote')
    await expect(quote).to_be_visible()
    assert await page.evaluate("async()=>{const faces=await document.fonts.load('400 36px Almendra');return faces.length>0&&faces.every(f=>f.status==='loaded')}")
    box = await quote.bounding_box()
    home = await page.locator('#dream-home').bounding_box()
    heading = await page.locator('#dream-home-title').bounding_box()
    assert box['y'] - home['y'] < 60 and box['x'] - home['x'] < 90
    assert box['y'] + box['height'] < heading['y']
    assert await quote.evaluate("e=>parseFloat(getComputedStyle(e).fontSize)") >= 28
    assert (await quote.evaluate("e=>getComputedStyle(e).fontFamily")).startswith('Almendra')
    assert await page.locator('#dream-home').evaluate('e=>e.scrollWidth<=e.clientWidth+1')
    await page.screenshot(path=f'/tmp/dream426-home-{width}.png', full_page=True)
    await page.locator('#dream-home-connect').scroll_into_view_if_needed()
    await expect(page.locator('#dream-home-connect')).to_be_visible()
    assert not errors
