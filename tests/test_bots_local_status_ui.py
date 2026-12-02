"""Models' Local status uses readiness, not the cloud authorization contract."""
import pytest
from playwright.async_api import expect

from test_bots_host import setup  # noqa: F401
from test_bots_live import live  # noqa: F401
from test_bots_look import browser  # noqa: F401


@pytest.mark.parametrize('ready,model,reason,expected', [
    (False, None, 'Local: no model loaded', 'Local: no model loaded'),
    (True, 'Review local model', '', 'Review local model'),
    (False, 'Previously loaded model', 'Local: the engine is not running', 'Local: the engine is not running'),
    (False, None, '', 'No local model loaded'),
])
async def test_local_model_status_reports_readiness(live, ready, model, reason, expected):
    page = live
    page.setup.engines._local = {'ready': ready, 'model': model, 'reason': reason}
    page.push()
    await page.evaluate("DreamBots.act('prefs', {view:'models'})")
    row = page.locator('.bt-mrow').filter(has=page.get_by_text('Local', exact=True))
    await expect(row.get_by_text(expected, exact=True)).to_be_visible()
    await expect(row).not_to_contain_text('Signed in')
    await expect(row).not_to_contain_text('Sign in')
    if not ready and model:
        await expect(row).not_to_contain_text(model)


async def test_cloud_model_account_status_and_controls_are_unchanged(live):
    page = live
    page.setup.engines._cloud['codex'] = {'signed': True, 'account': 'Signed in', 'reason': ''}
    page.setup.engines._cloud['grok'] = {'signed': False, 'account': 'Not signed in', 'reason': 'Sign in to Grok in Models.'}
    page.setup.engines._cloud['gemini'] = {'signed': False, 'account': 'Not signed in',
                                           'reason': "Install Google's Antigravity and sign in there. Dream uses Antigravity's own program."}
    page.push()
    await page.evaluate("DreamBots.act('prefs', {view:'models'})")
    search = page.get_by_role('searchbox', name='Search providers', exact=True)
    await search.fill('Codex')
    row = page.locator('.bt-mrow').filter(has=page.get_by_text('Codex', exact=True))
    await expect(row.get_by_text('Signed in', exact=True)).to_be_visible()
    await expect(row.get_by_role('button', name='Sign out of ChatGPT', exact=True)).to_be_visible()
    await expect(row.get_by_role('combobox', name='Codex model', exact=True)).to_be_enabled()
    # DREAM-834: Dream's own Google sign-in and requests were removed; Gemini runs through Google's own program.
    # The signed-out account with a Sign in button is Grok here (it was Gemini); Gemini's row offers no sign-in.
    await search.fill('Grok')
    row = page.locator('.bt-mrow').filter(has=page.get_by_text('Grok', exact=True))
    await expect(row.get_by_role('button', name='Sign in to Grok', exact=True)).to_be_visible()
    await expect(row.get_by_role('combobox', name='Grok model', exact=True)).to_be_disabled()
    await search.fill('Gemini')
    row = page.locator('.bt-mrow').filter(has=page.get_by_text('Gemini', exact=True))
    await expect(row.get_by_text("Install Google's Antigravity and sign in there. Dream uses Antigravity's own program.",
                                 exact=True)).to_be_visible()
    await expect(row.get_by_role('button', name='Sign in to Gemini', exact=True)).to_have_count(0)
    await expect(row.get_by_role('button', name='Sign out of Gemini', exact=True)).to_have_count(0)
    await expect(row.get_by_role('combobox', name='Gemini model', exact=True)).to_be_disabled()
