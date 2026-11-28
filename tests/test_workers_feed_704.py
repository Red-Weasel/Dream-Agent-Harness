"""DREAM-704 (the owner, 2026-11-21, with screenshots of a quiz on the cards): [feedback]. The workers view in a real browser at his window size, with scripted workers."""
from __future__ import annotations

import pytest
from playwright.async_api import expect

from test_nested_drawer import lanes
from test_nested_view import _activity, open_nested, studio  # noqa: F401

pytestmark = pytest.mark.asyncio
SIZE = dict(width=2554, height=1338)
GREEN, DONE, RED, YELLOW = "rgb(88, 201, 138)", "rgb(143, 240, 184)", "rgb(255, 143, 154)", "rgb(242, 193, 78)"


def say(s, run, kind, **fields):
    s.srv.bus.publish(_activity(run, "writer", kind, **fields))


async def box(locator):
    return await locator.bounding_box()


async def test_the_view_is_the_orchestrator_one_tall_feed_and_the_list_always_there(studio):
    async with studio(**SIZE) as s:
        page = await open_nested(s)
        lanes(s, 5, {"r-2": "completed", "r-4": "failed"})
        feed, panel = page.locator(".nd-win[data-run-id]"), page.locator("#nd-drawer")
        await expect(feed).to_have_count(1)                                   # one worker's feed
        await expect(feed).to_have_attribute("data-run-id", "r-1")            # the first still going, until one is chosen
        await expect(page.locator(".nd-card")).to_have_count(0)               # no cards
        await expect(page.locator(".nd-belt")).to_be_hidden()
        await expect(panel).to_be_visible()                                   # the list is there without a click
        await expect(panel.locator(".nd-item")).to_have_count(5)
        for gone in ("#nd-drawer-btn", "#nd-drawer-close", "#nd-auto", "#nd-prev", "#nd-next", "[data-unpin]"):
            await expect(page.locator(gone).first).to_be_hidden()
        orch, middle, right, main = (await box(page.locator(".nd-orch")), await box(feed), await box(panel),
                                     await box(page.locator(".nd-main")))
        assert orch["x"] + orch["width"] <= middle["x"] and middle["x"] + middle["width"] <= right["x"] + 1   # left, middle, right
        assert middle["height"] >= 0.9 * main["height"]                       # the feed goes all the way down
        assert right["x"] + right["width"] <= 2554 + 1 and right["width"] >= 300
        assert await s.page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")


async def test_a_click_in_the_list_shows_that_worker_and_it_stays_chosen(studio):
    async with studio(**SIZE) as s:
        page = await open_nested(s)
        lanes(s, 3, {})
        feed = page.locator(".nd-win[data-run-id]")
        await page.locator('.nd-item[data-run-id="r-3"]').click()
        await expect(feed).to_have_attribute("data-run-id", "r-3")
        await expect(page.locator('.nd-item[data-run-id="r-3"]')).to_have_attribute("aria-current", "true")
        await expect(page.locator('.nd-item[aria-current="true"]')).to_have_count(1)
        await expect(page.locator("#nd-drawer .nd-item")).to_have_count(3)    # the list did not turn into a detail
        say(s, "r-4", "status", status="running", text="Subagent started.")  # a new worker does not take the feed
        await expect(page.locator("#nd-drawer .nd-item")).to_have_count(4)
        await expect(feed).to_have_attribute("data-run-id", "r-3")
        await page.locator('.nd-pips .nd-pip[data-run-id="r-2"]').click()     # a numbered box chooses too
        await expect(feed).to_have_attribute("data-run-id", "r-2")
        await s.page.keyboard.press("Escape")                                 # nothing to close
        await expect(page.locator("#nd-drawer")).to_be_visible()


async def test_the_feed_is_in_the_order_things_happened(studio):
    async with studio(**SIZE) as s:
        page = await open_nested(s)
        say(s, "r-1", "status", status="running", text="Subagent started.")
        say(s, "r-1", "request", status="awaiting_response", request_index=1)
        say(s, "r-1", "thinking_delta", request_index=1, text="First I read the shelf.")
        say(s, "r-1", "tool_use", status="requested", data={"id": "t1", "name": "read_file", "input": {"path": "shelf.md"}})
        say(s, "r-1", "tool_result", status="returned", data={"id": "t1", "name": "read_file", "content": "three books", "is_error": False})
        say(s, "r-1", "response", status="received", request_index=1, text="The shelf has three books.")
        say(s, "r-1", "request", status="awaiting_response", request_index=2)
        say(s, "r-1", "tool_use", status="requested", data={"id": "t2", "name": "run_bash", "input": {"command": "wc -l shelf.md"}})
        body = page.locator(".nd-win[data-run-id='r-1'] .nd-wbody")
        await expect(body.locator(".nd-tool")).to_have_count(2)
        kinds = await body.evaluate("b => [...b.children].map(c => c.matches('.nd-fe-status') ? 'status' : c.matches('details.nd-think') ? 'thinking'"
                                    " : c.matches('.nd-tools') ? 'tool:' + (c.textContent.includes('read_file') ? 'read_file' : c.textContent.includes('run_bash') ? 'run_bash' : '?') : c.matches('.nd-stream') ? 'text' : '?')")
        assert kinds == ["status", "thinking", "tool:read_file", "text", "tool:run_bash"]
        await expect(body.locator(".nd-tool").first).to_contain_text("three books")       # a call with the end of its result
        assert "waiting for the reply" not in await body.inner_text()                     # requests are not listed in the feed


async def test_each_worker_says_what_it_is_doing_in_colour(studio):
    async with studio(**SIZE) as s:
        page = await open_nested(s)
        for run in ("r-1", "r-2", "r-3", "r-4", "r-5", "r-6", "r-7"):
            say(s, run, "status", status="running", text="Subagent started.")
            say(s, run, "request", status="awaiting_response", request_index=1)
        say(s, "r-1", "thinking_delta", request_index=1, text="Hmm.")
        say(s, "r-2", "text_delta", request_index=1, text="Here is the plan.")
        say(s, "r-3", "tool_use", status="requested", data={"id": "a", "name": "read_file", "input": {"path": "a.md"}})
        say(s, "r-4", "tool_use", status="requested", data={"id": "b", "name": "run_bash", "input": {"command": "make"}})
        say(s, "r-5", "tool_use", status="requested", data={"id": "c", "name": "web_search", "input": {"query": "x"}})
        say(s, "r-6", "status", status="completed", text="Subagent completed.")
        say(s, "r-7", "status", status="failed", text="It failed.")
        want = {"r-1": ("Thinking", GREEN), "r-2": ("Writing", GREEN), "r-3": ("Reading", GREEN),
                "r-4": ("Running a command", GREEN), "r-5": ("Searching", GREEN), "r-6": ("Done", DONE), "r-7": ("Failed", RED)}
        for run, (word, colour) in want.items():
            state = page.locator(f'.nd-item[data-run-id="{run}"] .nd-state')
            await expect(state).to_have_text(word)
            await expect(state).to_have_css("color", colour)
        await expect(page.locator(".nd-win .nd-state")).to_have_text("Thinking")          # the feed's head says it too
        await expect(page.locator('.nd-item[data-run-id="r-4"]')).to_have_attribute("aria-label", "4 writer, Working, Running a command")
        say(s, "r-3", "tool_result", status="returned", data={"id": "a", "name": "read_file", "content": "ok", "is_error": False})
        await expect(page.locator('.nd-item[data-run-id="r-3"] .nd-state')).to_have_text("Waiting for the model")
        say(s, "r-3", "tool_use", status="requested", data={"id": "d", "name": "str_replace_edit", "input": {"path": "a.md"}})
        await expect(page.locator('.nd-item[data-run-id="r-3"] .nd-state')).to_have_text("Editing")
        say(s, "r-5", "status", status="interrupted", text="Stopped by you.")
        stopped = page.locator('.nd-item[data-run-id="r-5"] .nd-state')
        await expect(stopped).to_have_text("Stopped")
        await expect(stopped).to_have_css("color", YELLOW)


async def test_a_real_worker_keeps_its_controls_and_its_message_box_in_the_feed(studio):
    async with studio(**SIZE) as s:
        page = await open_nested(s)
        lanes(s, 2, {})
        feed = page.locator(".nd-win[data-run-id='r-1']")
        await expect(feed.locator('[data-ctl="agent_stop"]')).to_be_enabled()
        await expect(feed.locator('[data-ctl="agent_pause"]')).to_be_enabled()
        assert await feed.locator("textarea").get_attribute("placeholder") == "Message writer"


async def test_the_list_gives_way_to_evaluations_and_comes_back(studio):
    async with studio(**SIZE) as s:
        page = await open_nested(s)
        lanes(s, 2, {})
        panel = page.locator("#nd-drawer")
        await expect(panel).to_be_visible()
        await page.locator("#nd-tab-evaluations").click()
        await expect(panel).to_be_hidden()
        await page.locator("#nd-tab-agents").click()
        await expect(panel).to_be_visible()
        await expect(panel.locator(".nd-item")).to_have_count(2)


async def test_reading_back_in_a_long_feed_is_not_disturbed_by_another_worker(studio):
    async with studio(**SIZE) as s:
        page = await open_nested(s)
        say(s, "r-1", "status", status="running", text="Subagent started.")
        for i in range(60):
            say(s, "r-1", "tool_use", status="requested", data={"id": f"t{i}", "name": "read_file", "input": {"path": f"f{i}.md"}})
            say(s, "r-1", "tool_result", status="returned", data={"id": f"t{i}", "name": "read_file", "content": "line\n" * 6, "is_error": False})
        say(s, "r-2", "status", status="running", text="Subagent started.")
        body = page.locator(".nd-win[data-run-id='r-1'] .nd-wbody")
        await expect(body.locator(".nd-tool")).to_have_count(60)
        at_end = await body.evaluate("b => b.scrollHeight - b.scrollTop - b.clientHeight")
        assert at_end < 4 and await body.evaluate("b => b.scrollHeight > b.clientHeight")     # it follows the newest
        await body.evaluate("b => { b.scrollTop = 200; }")
        await s.page.wait_for_timeout(150)
        for i in range(5):                                                    # the other worker keeps talking
            say(s, "r-2", "text_delta", request_index=1, text=f"word {i} ")
        await expect(page.locator('.nd-item[data-run-id="r-2"] .nd-state')).to_have_text("Writing")
        await s.page.wait_for_timeout(200)
        assert await body.evaluate("b => b.scrollTop") == 200                 # where the owner left it
        say(s, "r-1", "text_delta", request_index=1, text="A new line in this feed.")
        await expect(body.locator(".nd-stream")).to_have_text("A new line in this feed.")
        assert await body.evaluate("b => b.scrollTop") == 200                 # still: he scrolled away from the end


def test_the_earlier_layout_is_served_only_when_asked_for_by_the_tests(monkeypatch):
    from starlette.testclient import TestClient
    from dream.gui.bus import EventBus
    from dream.gui.server import StudioServer
    monkeypatch.delenv("DREAM_NESTED_LAYOUT", raising=False)
    with TestClient(StudioServer(EventBus()).app, base_url="http://127.0.0.1") as client:
        assert 'data-nd-layout' not in client.get("/").text[:400]
        monkeypatch.setenv("DREAM_NESTED_LAYOUT", "cards")
        assert '<html data-nd-layout="cards"' in client.get("/").text[:400]


async def test_every_workers_numbered_box_shows_however_many_there_are(studio):
    """DREAM-705: with 23 quiz problems the boxes in the bar were cut off after nine. They sit at the head of the list
    now and wrap; each is inside the view, none hidden behind another row."""
    async with studio(**SIZE) as s:
        page = await open_nested(s)
        for i in range(1, 41):
            say(s, f"r-{i}", "status", status="running", text="Subagent started.")
            if i % 3 == 0:
                say(s, f"r-{i}", "status", status="completed", text="Subagent completed.")
        pips = page.locator("#nd-drawer .nd-pips .nd-pip")
        await expect(pips).to_have_count(40)
        await expect(page.locator(".nd-top .nd-pips")).to_have_count(0)        # not in the one-line bar any more
        boxes = [await pips.nth(i).bounding_box() for i in range(40)]
        panel = await page.locator("#nd-drawer").bounding_box()
        assert all(b and b["width"] >= 20 and panel["x"] <= b["x"] and b["x"] + b["width"] <= panel["x"] + panel["width"] for b in boxes)
        rows = sorted({round(b["y"]) for b in boxes})
        assert len(rows) >= 2                                                    # wrapped, not cut off
        assert len({(round(b["x"]), round(b["y"])) for b in boxes}) == 40      # each has its own place
        await pips.nth(36).click()                                              # and any of them chooses its worker
        await expect(page.locator(".nd-win[data-run-id]")).to_have_attribute("data-run-id", "r-37")
        await expect(pips.nth(36)).to_have_attribute("aria-current", "true")
        await expect(page.locator('#nd-drawer .nd-pip[aria-current="true"]')).to_have_count(1)
        assert await s.page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
