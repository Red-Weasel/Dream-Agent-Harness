"""The helpers panel stays steady and shows a waiting helper's answer buttons (DREAM-805).

Owner, 2026-11-29, of the panel a helper's chip opens: it said "No agents yet" with four helpers waiting, and
then: [feedback]. The panel refreshes every four
seconds from Dream's list of the agents started from the panel itself; helpers the main model started were not
in that list, so each refresh wiped them and the next live update put them back.

The real page, the real server and the real panel service, with a stand-in for the session's helpers: across
several refreshes the helper the main model started is listed without a break, and its question has its buttons."""
import pytest
from playwright.async_api import async_playwright, expect

from dream.gui.bus import EventBus
from dream.gui.server import StudioServer

pytestmark = pytest.mark.asyncio
SESSION = "helpers-steady"
HELPER = {"run_id": "r1", "session_id": SESSION, "name": "Dream tool inventory audit", "provider": "anthropic",
          "model": "claude-fixture", "state": "waiting_for_approval", "prompt": "List the tools.", "tool_count": 3,
          "permission": "plan", "revision": 1, "result": "", "error": "",
          "events": [{"id": "e1", "t": "approval", "state": "pending", "tool": "List a folder",
                      "detail": "/elsewhere/skills", "actions": ["allow", "deny"]}]}


@pytest.fixture
async def panel(monkeypatch):
    monkeypatch.delenv("DREAM_DESKTOP_SESSION_FILE", raising=False)
    asked = []

    async def control(payload):
        asked.append(payload)
        if payload.get("action") == "session_agent_status":
            HELPER["revision"] += 1            # the real runtime counts every look
            return {"runs": [dict(HELPER)]}
        return {}
    server = StudioServer(EventBus(), on_control=control,
                          session={"provider": "codex", "model": "fixture", "session_id": SESSION})
    url = await server.start()
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=["--disable-gpu"])
            page = await browser.new_page(viewport={"width": 1600, "height": 1000})
            page.set_default_timeout(8000)
            yield page, url.replace("/#", "/?companion=1#"), asked
            await browser.close()
    finally:
        await server.stop()


async def test_a_helper_the_main_model_started_is_listed_without_a_break_and_can_be_answered(panel):
    page, url, asked = panel
    await page.goto(url)
    await expect(page.locator("#stat")).to_have_text("Ready")
    await page.evaluate("window.DreamToolsDock.open('agents', {run: 'r1'})")       # what the helper's chip does
    row = page.locator(".ct-roster-row")
    await expect(row).to_have_count(1)
    await expect(row.locator("strong")).to_have_text("Dream tool inventory audit")
    await expect(row.locator(".ct-roster-status")).to_have_text("Needs your OK")
    # Watch the list from now on: any moment it is empty, or says there are no agents, is recorded.
    await page.evaluate("""() => {
      window.__gaps = [];
      const list = document.querySelector('.ct-roster'), look = () => {
        const rows = list.querySelectorAll('.ct-roster-row').length;
        if(rows !== 1 || /No agents yet/.test(list.textContent)) window.__gaps.push(list.textContent.trim().slice(0, 80));
      };
      new MutationObserver(look).observe(list, {childList: true, subtree: true, characterData: true});
      window.__watch = setInterval(look, 50);
    }""")
    before = len([p for p in asked if p.get("action") == "session_agent_status"])
    await page.wait_for_timeout(9500)                                             # more than two refreshes
    after = len([p for p in asked if p.get("action") == "session_agent_status"])
    assert after - before >= 2, "the panel did refresh meanwhile"
    assert await page.evaluate("window.__gaps") == [], "the list never emptied and never said there were no agents"
    await expect(row).to_have_count(1)
    # ...and what the helper waits for can be answered there.
    run = page.locator(".ct-run:not([hidden])")
    await expect(run.get_by_role("button", name="Allow once", exact=True).first).to_be_visible()
    await expect(run.get_by_role("button", name="Deny", exact=True).first).to_be_visible()
