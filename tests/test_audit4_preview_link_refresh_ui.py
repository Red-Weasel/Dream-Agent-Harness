"""Draft browser regression; not run while staging this patch."""
from playwright.async_api import expect

from dream.core.backends.base import Event
from dream.tools.studio import done
from test_studio_real_pages import pane, size


async def test_rollback_event_refreshes_cached_pane_link_and_notifies_library(pane):
    play, page, workspace, _ = pane
    target = workspace / "sample.html"
    target.write_text("<!doctype html><title>Fixture</title><p>Fixture page</p>")
    await play.turn("show fixture", [(done, {"path": "sample.html"})])
    link = page.locator("#artext")
    await expect(link).to_be_visible()
    old = await link.get_attribute("href")
    await page.evaluate("""() => {
        window.previewRefreshes = 0;
        window.addEventListener('dream:artifacts', () => window.previewRefreshes++);
    }""")
    if hasattr(play.server.pages, "bind_workspace"):
        play.server.pages.bind_workspace(None)
        play.server.pages.bind_workspace(workspace)
    else:
        # Reach the missing UI event handler on baseline as well.
        import secrets
        play.server.pages.token = secrets.token_urlsafe(32)
    fresh = play.server.pages.url_for(target)
    assert fresh and fresh != old
    play.server.bus.publish(Event('preview_links_changed', {}))
    await expect(link).to_have_attribute("href", fresh)
    await page.wait_for_function("window.previewRefreshes > 0")
