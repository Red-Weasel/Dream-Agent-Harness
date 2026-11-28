"""Real sign-in API and browser polling, with fictional Google responses only."""
from playwright.async_api import expect

from dream.bots.engines import sign_in_state
from test_bots_gemini_oauth import gemini  # noqa: F401
from test_bots_host import setup  # noqa: F401
from test_bots_live import live  # noqa: F401
from test_bots_look import browser  # noqa: F401


async def open_gemini(page, gemini):
    page.setup.server.signin = gemini.manager
    page.setup.engines._sign_in = sign_in_state
    await page.setup.host.refresh_auth()
    # Browser authorization is fictional. Never navigate a popup to a provider.
    await page.evaluate('window.open = () => null')
    await page.evaluate("DreamBots.act('prefs', {view:'models'})")
    await page.get_by_role('searchbox', name='Search providers', exact=True).fill('Gemini')


async def test_pasted_code_connects_ui_before_first_chat(live, gemini, monkeypatch):
    page = live
    await open_gemini(page, gemini)
    assert gemini.store.read('gemini') is None
    await page.get_by_role('button', name='Sign in to Gemini', exact=True).click()
    await page.get_by_role('button', name='Paste return URL', exact=True).click()
    await page.get_by_label('Return URL or code', exact=True).fill('synthetic-code')
    await page.get_by_role('button', name='Submit', exact=True).click()
    await expect(page.get_by_role('button', name='Sign out of Gemini', exact=True)).to_be_visible()
    await expect(page.get_by_role('combobox', name='Gemini model', exact=True)).to_be_enabled()
    await expect(page.get_by_text('Connected to Gemini.', exact=True)).to_be_visible()
    assert gemini.store.read('gemini').project is None
    assert not page.setup.fleet and not page.errors
    assert not any(row['type'] in {'send', 'send-group'} for row in page.actions)
    from dream.core.signin.store import StoreLocked
    def locked(provider):
        raise StoreLocked()
    monkeypatch.setattr(gemini.store, 'read', locked)
    await page.setup.host.refresh_auth()
    await expect(page.get_by_text('Keyring locked.', exact=False)).to_be_visible()
    await expect(page.get_by_text('Connected to Gemini.', exact=True)).to_have_count(0)


async def test_cancelling_paste_keeps_account_disconnected(live, gemini):
    page = live
    await open_gemini(page, gemini)
    await page.get_by_role('button', name='Sign in to Gemini', exact=True).click()
    await page.get_by_role('button', name='Cancel sign-in', exact=True).click()
    await expect(page.get_by_role('button', name='Sign in to Gemini', exact=True)).to_be_visible()
    await expect(page.get_by_role('button', name='Paste return URL', exact=True)).to_have_count(0)
    assert gemini.store.read('gemini') is None
    assert not gemini.manager._active and not page.errors
