"""Checkpoint listing failures are visible and recoverable in both page modes."""
import pytest
from playwright.async_api import expect

from test_desktop_companion import studio  # noqa: F401


@pytest.mark.parametrize('companion', [False, True])
@pytest.mark.parametrize('status', [200, 503])
async def test_checkpoint_error_does_not_look_empty_and_retry_recovers(studio, companion, status):
    _, page, url, _, errors = studio
    if not companion:
        url = url.replace('?companion=1', '?companion=0')
    reason = 'Cannot read checkpoints: PermissionError <img src=x onerror=alert(1)>'
    await page.route('**/api/checkpoints', lambda route: route.fulfill(status=status, json={'error': reason}))
    await page.goto(url)
    if companion:
        await page.locator('#dream-nav-chat').click()
        await page.locator('#cw-tools-toggle').click()
        await page.get_by_role('tab', name='Checkpoints', exact=True).click()
    else:
        if not await page.locator('#tab-undo').is_visible():
            await page.locator('#railtoggle').click()
        await page.locator('#tab-undo').click()
    body = page.locator('#undobody')
    await expect(body).to_contain_text(reason)
    await expect(body).not_to_contain_text('No checkpoints')
    await expect(body.locator('img')).to_have_count(0)
    await page.unroute('**/api/checkpoints')
    await page.route('**/api/checkpoints', lambda route: route.fulfill(json={'checkpoints': [{
        'id': '0001', 'label': 'Recovered checkpoint', 'created_at': '2026-01-01T00:00:00Z',
        'files': 1, 'sealed': True,
    }]}))
    await body.get_by_role('button', name='Retry', exact=True).click()
    await expect(body).to_contain_text('Recovered checkpoint')
    await expect(body).not_to_contain_text('Could not load')
    assert errors == []
