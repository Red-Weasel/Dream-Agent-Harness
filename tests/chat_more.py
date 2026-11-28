"""Chat and Artifacts show no bars above the work area (DREAM-240): what the page's header and work bar held is the
More menu under the composer. A test that clicked a bar's control there goes the owner's way, through the menu."""


async def more(page, control_id):
    """Open More and click the row that clicks the page's own control of this id."""
    if control_id == "dream-controls-open":
        await page.locator("#dream-nav-settings").click()
        await page.locator("#dc-tab-runtime").click()
        return
    menu = page.locator("#chat-menu > summary")
    if await menu.is_visible():
        await menu.click()
        await page.locator(f'#chat-menu [data-proxy="{control_id}"]').click()
        return
    # The desktop view (DREAM-619): the owner-directed composer hides the More menu; its rows live in the Tools
    # panel (New chat and the Design, Checkpoints, Metrics and Prompt optimizer tabs) and on the context button.
    if control_id == "dream-inspect-toggle":
        await page.locator("#cw-context").click()
        return
    target = _TOOLS.get(control_id)
    assert target, f"the desktop Chat view offers no way to {control_id!r}: the More menu is hidden there"
    if await page.locator("#chat-tools-dock").is_hidden():
        if await page.locator("#cw-tools-toggle").is_hidden():        # the Artifacts view has no composer: Tools is in Chat
            await page.locator("#dream-nav-chat").click()
        await page.locator("#cw-tools-toggle").click()
    await page.locator(target).click()


_TOOLS = {"studio-new": "#chat-tools-dock .ct-new", "studio-design": "#ct-tab-design",
          "studio-checkpoints": "#ct-tab-checkpoints", "railtoggle": "#ct-tab-metrics",
          "dream-optimize-open": "#ct-tab-optimizer"}


async def bar_action(page, selector):
    """An action of the preview panel's bar. While the bar is narrower than its actions they are in its More menu
    (DREAM-672: Markup and Add to board too), so the menu is opened first when the action is not showing."""
    action, more_button = page.locator(selector), page.locator('#artmore')
    await page.wait_for_function(
        "sel => [document.querySelector(sel), document.getElementById('artmore')].some(e => e && e.getClientRects().length)",
        arg=selector)                                           # the bar is showing, folded or not
    if not await action.is_visible() and await more_button.is_visible():
        await more_button.click()
    return action
