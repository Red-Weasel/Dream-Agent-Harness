"""DREAM-684 and DREAM-688 in the page: a provider whose own Factory terminal is working has a green light without
being called signed in, whatever the sign-in read says; the light arrives when Factory is entered and goes out by
itself when its proof runs out, with no reload."""
import pytest
from playwright.async_api import expect

from test_bots_look import browser  # noqa: F401
from test_fault_a5_account_tooltip_ui import account_pills  # noqa: F401

GREEN, RED = 'rgb(88, 201, 138)', 'rgb(255, 85, 102)'
PROOF = "Its Factory terminal used Dream's tools within the last fifteen minutes."


def row_of(account, provider):
    return next(row for row in account['accounts'] if row['provider'] == provider)


@pytest.mark.parametrize('status', ['signed_out', 'unknown', 'unavailable'])
async def test_a_working_terminal_is_green_whatever_the_sign_in_read_says(account_pills, status):
    """`unknown` is the case this light exists for: a CLI with no sign-in status command. The green rule used to sit
    before the amber one and lose to it."""
    page, account = account_pills
    gemini, grok = page.locator('#dream-frontier-antigravity'), page.locator('#dream-frontier-grok')
    row = row_of(account, 'antigravity')
    row['status'] = status
    await page.evaluate('DreamFrontiers.refresh()')
    await expect(gemini).to_have_attribute('data-account-status', status)
    await expect(gemini.locator('.dream-account-light')).not_to_have_css('background-color', GREEN)
    row['terminal'] = {'working': True, 'detail': PROOF, 'expires_in': 600}
    await page.evaluate('DreamFrontiers.refresh()')
    await expect(gemini).to_have_attribute('data-account-terminal', 'working')
    await expect(gemini.locator('.dream-account-light')).to_have_css('background-color', GREEN)
    await expect(gemini).to_have_attribute('data-account-status', status)             # the sign-in is still what it was
    await expect(gemini).to_have_attribute('aria-label', 'Sign in to Gemini · working in its Factory terminal')
    assert 'Factory terminal' in await gemini.get_attribute('title')
    state = await page.evaluate('DreamFrontiers.state().controls')
    assert state['antigravity']['terminal'] is True and state['antigravity']['signed_in'] is False
    assert 590 <= state['antigravity']['terminal_expires'] <= 600 and state['antigravity']['status'] == status
    assert 'terminal' not in state['grok'] and state['grok']['signed_in'] is False
    await expect(grok.locator('.dream-account-light')).to_have_css('background-color', RED)


async def test_the_light_goes_out_by_itself_when_its_proof_runs_out(account_pills):
    page, account = account_pills
    gemini = page.locator('#dream-frontier-antigravity')
    row = row_of(account, 'antigravity')
    row['terminal'] = {'working': True, 'detail': PROOF, 'expires_in': 2}
    await page.evaluate('DreamFrontiers.refresh()')
    await expect(gemini.locator('.dream-account-light')).to_have_css('background-color', GREEN)
    row.pop('terminal')                                                              # nothing is asked of the page
    await expect(gemini).not_to_have_attribute('data-account-terminal', 'working', timeout=8000)
    await expect(gemini.locator('.dream-account-light')).to_have_css('background-color', RED)
    await expect(gemini).to_have_attribute('aria-label', 'Sign in to Gemini · signed out')
    assert 'terminal' not in await page.evaluate('DreamFrontiers.state().controls.antigravity')


async def test_entering_factory_reads_the_proof_at_once_and_a_failed_status_read_does_not_hide_it(account_pills):
    page, account = account_pills
    asked, answer = [], {'terminals': {'codex': {'working': True, 'detail': 'A request completed in its Factory terminal within the last fifteen minutes.', 'expires_in': 3},
                                       'grok': {'working': True, 'detail': 'x', 'expires_in': 0}}}

    async def terminals(route):
        asked.append(route.request.url)
        await route.fulfill(json=answer)
    await page.route('**/api/accounts/terminals', terminals)
    codex = page.locator('#dream-frontier-codex')
    await expect(codex.locator('.dream-account-light')).to_have_css('background-color', RED)
    assert asked == []                                                               # nothing polls outside Factory
    await page.evaluate("document.documentElement.dataset.dreamView = 'deepsleep'")  # the view changes: no call from the test
    await expect(codex).to_have_attribute('data-account-terminal', 'working')
    await expect(codex.locator('.dream-account-light')).to_have_css('background-color', GREEN)
    assert len(asked) == 1
    state = await page.evaluate('DreamFrontiers.state().controls')
    assert state['codex']['terminal'] is True and 'terminal' not in state['grok']    # a proof with no time left is none
    account['fail'] = True                                                           # the sign-in read now fails outright
    await page.evaluate('DreamFrontiers.refresh()')
    await expect(codex).to_have_attribute('aria-label', 'Sign in to Codex · working in its Factory terminal')
    await expect(codex.locator('.dream-account-light')).to_have_css('background-color', GREEN)
    assert (await page.evaluate('DreamFrontiers.state()'))['statusReadFailed'] is True
    answer['terminals'] = {}                                                         # the terminal stops; the proof runs out
    await expect(codex).not_to_have_attribute('data-account-terminal', 'working', timeout=9000)
    await expect(codex.locator('.dream-account-light')).not_to_have_css('background-color', GREEN)
    assert len(asked) >= 2                                                           # read again when the proof ran out


async def test_a_real_sign_in_is_never_relabelled(account_pills):
    page, account = account_pills

    async def terminals(route):
        await route.fulfill(json={'terminals': {'anthropic': {'working': True, 'detail': 'x', 'expires_in': 600}}})
    await page.route('**/api/accounts/terminals', terminals)
    row_of(account, 'anthropic').update(status='signed_in', detail='Saved sign-in shared with Bots.')
    await page.evaluate('DreamFrontiers.refresh()')
    claude = page.locator('#dream-frontier-anthropic')
    await expect(claude).to_have_attribute('data-account-status', 'signed_in')
    await page.evaluate('DreamFrontiers.refreshTerminals()')
    state = await page.evaluate('DreamFrontiers.state().controls')
    assert state['anthropic']['signed_in'] is True and 'terminal' not in state['anthropic']   # signed in is said as signed in
    await expect(claude).to_have_attribute('aria-label', 'Sign in to Claude · signed in')
    await expect(claude).not_to_have_attribute('data-account-terminal', 'working')


# --- DREAM-693 ---------------------------------------------------------------------------------------------------


async def test_a_read_that_hangs_does_not_keep_the_light_on(account_pills):
    """Expiry has its own timer. A read that was started just before the proof ran out, and never answers, used to
    keep the light green until the read was given up ten seconds later."""
    import asyncio
    page, account = account_pills
    release, asked = asyncio.Event(), []

    async def terminals(route):
        asked.append(1)
        await release.wait()
        await route.fulfill(json={'terminals': {}})
    await page.route('**/api/accounts/terminals', terminals)
    gemini = page.locator('#dream-frontier-antigravity')
    row_of(account, 'antigravity')['terminal'] = {'working': True, 'detail': PROOF, 'expires_in': 2}
    try:
        await page.evaluate('DreamFrontiers.refresh()')
        await expect(gemini.locator('.dream-account-light')).to_have_css('background-color', GREEN)
        await page.evaluate("document.documentElement.dataset.dreamView = 'deepsleep'")     # a read starts, and hangs
        await expect(gemini).not_to_have_attribute('data-account-terminal', 'working', timeout=5000)
        await expect(gemini.locator('.dream-account-light')).to_have_css('background-color', RED)
        assert asked                                                    # the read was still out when the light went off
    finally:
        release.set()


async def test_an_inactive_workspace_view_does_not_poll_and_an_active_one_reads_at_once(account_pills):
    page, account = account_pills
    asked = []

    async def terminals(route):
        asked.append(1)
        await route.fulfill(json={'terminals': {}})
    await page.route('**/api/accounts/terminals', terminals)
    await page.evaluate("document.documentElement.classList.add('workspace-view-inactive');"
                        "document.documentElement.dataset.dreamView = 'deepsleep'")
    await page.wait_for_timeout(700)
    assert asked == []                                                  # Factory is selected, but not what is showing
    await page.evaluate("document.documentElement.classList.remove('workspace-view-inactive');"
                        "window.dispatchEvent(new CustomEvent('dream:workspace-visibility', {detail: {active: true}}))")
    for _ in range(40):
        if asked:
            break
        await page.wait_for_timeout(100)
    assert len(asked) == 1
