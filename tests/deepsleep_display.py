"""Deep Sleep's controls as they are now, for tests written against the earlier page.

- Display: each terminal that Dream itself runs has a "Display" select in its footer: Terminal, Messages
  ("conversation") or Event log ("activity"). It was one page-wide "Text layout". A provider's own terminal program
  has none (it is always the terminal).
- Sync: "Sync workspace" in the Workspace menu re-reads the board. It was "Refresh workspace" in the top bar.
- The owner's message label: "Your message label" in Workspace settings. It was a field in each terminal's footer."""

SELECTS = '.ds-terminal-display select'


async def set_display(page, value):
    """Choose a display on every terminal that has the choice, as the page-wide control used to."""
    selects = page.locator(SELECTS)
    await selects.first.wait_for(state='attached')
    for index in range(await selects.count()):
        await selects.nth(index).select_option(value)


def display(page):
    """The first terminal's Display select (its value is what the page-wide control's was)."""
    return page.locator(SELECTS).first


async def sync_workspace(page, close=True):
    """Re-read the board: Workspace menu, Sync workspace. Leaves the menu open with close=False (its status line
    says what happened)."""
    menu = page.get_by_role('button', name='Workspace menu', exact=True)
    if not await page.locator('dialog.ds-menu-dialog[open]').count():
        await menu.click()
    await page.get_by_role('button', name='Sync workspace', exact=True).click()
    if close:
        await page.get_by_role('button', name='Close workspace menu', exact=True).click()


async def message_label(page):
    """The field for the name shown on the owner's messages, with Workspace settings open (Workspace menu, Workspace
    settings). One field for the workspace; it applies as it changes."""
    if not await page.locator('dialog.ds-workspace-dialog[open]').count():
        await page.get_by_role('button', name='Workspace menu', exact=True).click()
        await page.get_by_role('button', name='Workspace settings', exact=True).click()
    return page.get_by_label('Your message label', exact=True)


async def close_message_label(page):
    await page.get_by_role('button', name='Close workspace settings', exact=True).click()
