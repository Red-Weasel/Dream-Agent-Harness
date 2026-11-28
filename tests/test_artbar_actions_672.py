"""DREAM-672: Markup and Add to board are in the preview bar on a wide panel and in its More menu on a narrow one,
so the title keeps its room; they work from the menu, and the menu closes when one is chosen."""
from playwright.async_api import expect

from test_chat_artifact_kinds import COFFEE, build  # noqa: F401

WHERE = """() => {
  const bar = document.querySelector('#artpanel .artbar').getBoundingClientRect();
  const box = id => { const r = document.getElementById(id).getBoundingClientRect(); return {x: r.x, r: r.right, w: r.width, shown: r.width > 0 && r.height > 0}; };
  return {bar: [bar.x, bar.right], name: box('artname'), more: box('artmore'), markup: box('preview-markup'),
          board: box('artifact-design-board'), ext: box('artext'), close: box('artclose'), refresh: box('artrefresh'),
          parents: [document.getElementById('preview-markup').parentElement.id, document.getElementById('artifact-design-board').parentElement.id]};
}"""


async def open_page(build):
    scripted, page, _, _ = build
    await scripted.turn("build it", [("write_file", {"path": "coffee-shop/index.html", "content": COFFEE})])
    await expect(page.frame_locator("#artbody iframe").locator("#h")).to_have_text("Beans & Steam")
    await expect(page.locator("#artext")).to_be_visible()
    return page


async def test_on_a_narrow_bar_both_are_in_the_menu_and_the_title_has_room(build):
    page = await open_page(build)
    at = await page.evaluate(WHERE)
    assert at["parents"] == ["artmenu", "artmenu"]
    assert at["more"]["shown"] and not at["markup"]["shown"] and not at["board"]["shown"], at
    assert at["name"]["w"] >= 240, at["name"]                          # it had 108 px with the two buttons beside it
    more = page.locator("#artmore")
    await more.click()
    for name in ("Markup", "Add to board"):
        entry = page.locator("#artmenu").get_by_role("button", name=name, exact=True)
        await expect(entry).to_be_visible()
        box = await entry.bounding_box()
        assert 28 <= box["height"] <= 40, (name, box)                  # a menu row like the others
    await page.locator("#artmenu").get_by_role("button", name="Markup", exact=True).click()
    await expect(page.locator(".pm-workspace")).to_be_visible()        # markup started from the menu
    await expect(more).to_have_attribute("aria-expanded", "false")     # and the menu closed
    # DREAM-676: focus is not lost with the hidden row: the markup pane has it, and More when markup ends
    await expect(page.locator(".pm-workspace")).to_be_focused()
    await page.locator(".pm-toolbar .pm-done").click()
    await expect(page.locator(".pm-workspace")).to_be_hidden()
    await expect(more).to_be_focused()
    # the menu never runs past the panel: in a short window it is capped and scrolls
    await page.set_viewport_size({"width": 1100, "height": 330})
    await more.click()
    fit = await page.evaluate("""() => { const m = document.getElementById('artmenu').getBoundingClientRect(),
      p = document.getElementById('artpanel').getBoundingClientRect(), s = getComputedStyle(document.getElementById('artmenu'));
      return [m.bottom <= p.bottom + 1, s.overflowY, document.getElementById('artmenu').style.maxHeight !== '']; }""")
    assert fit == [True, "auto", True], fit


async def test_on_a_wide_bar_both_are_in_the_bar_in_their_old_places(build):
    scripted, page, _, _ = build
    await page.set_viewport_size({"width": 2200, "height": 1000})
    page = await open_page(build)
    at = await page.evaluate(WHERE)
    assert not at["more"]["shown"] and at["markup"]["shown"] and at["board"]["shown"], at
    assert at["ext"]["r"] <= at["markup"]["x"] < at["markup"]["r"] <= at["refresh"]["x"], at       # after Open in browser
    assert at["board"]["r"] <= at["close"]["x"] and at["close"]["x"] - at["board"]["r"] <= 12, at  # right before close
    assert at["bar"][0] <= at["name"]["x"] and at["close"]["r"] <= at["bar"][1] + 1, at
    await page.get_by_role("button", name="Markup", exact=True).click()
    await expect(page.locator(".pm-workspace")).to_be_visible()
