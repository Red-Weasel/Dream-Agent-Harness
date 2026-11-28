"""An unavailable visual reviewer preserves the artifact and reports its limitation."""
from playwright.async_api import expect
from dream.core.backends.base import Event
from test_desktop_companion import studio, ready, show  # noqa: F401


async def test_visual_review_unavailable_keeps_preview_and_specific_message(studio):
    srv, page, url, _prompts, errors = studio
    await ready(page, url)
    await show(srv, page)
    srv.bus.publish(Event('result', {
        'is_error': True, 'subtype': 'verification_unverified',
        'delivery_review': {'status': 'unverified', 'summary': 'Required see tool is unavailable.'}}))
    await expect(page.locator('#studio-error-text')).to_contain_text('Artifact preserved. Visual review is unverified.')
    await expect(page.locator('#studio-error-text')).to_contain_text('see tool is unavailable')
    await expect(page.locator('#artbody iframe')).to_be_visible()
    assert not errors
