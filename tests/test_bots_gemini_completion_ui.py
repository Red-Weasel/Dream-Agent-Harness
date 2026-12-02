"""DREAM-834: the Bots page offers no Google sign-in. Real page, real server and engine state; nothing of Google's.

# DREAM-834: Dream's own Google sign-in and requests were removed; Gemini runs through Google's own program.
This file was the pasted-code Gemini sign-in in the Bots page (a sign-in started, pasted, cancelled). Gemini signs
in inside Antigravity now, so the same row is checked for the new rule: it says where the sign-in lives, it follows
whether Google's program is on this computer, and it has no Sign in or Sign out button.
"""
from playwright.async_api import expect

from dream.bots.engines import sign_in_state
from dream.core.backends.transports import antigravity_cli
from dream.core.signin import store as signin_store
from signin_fakes import make_credential
from test_bots_host import setup  # noqa: F401
from test_bots_live import live  # noqa: F401
from test_bots_look import browser  # noqa: F401

NOT_INSTALLED = "Install Google's Antigravity and sign in there. Dream uses Antigravity's own program."


async def open_gemini(page):
    page.setup.engines._sign_in = sign_in_state
    await page.setup.host.refresh_auth()
    page.push()
    await page.evaluate("DreamBots.act('prefs', {view:'models'})")
    await page.get_by_role('searchbox', name='Search providers', exact=True).fill('Gemini')
    return page.locator('.bt-mrow').filter(has=page.get_by_text('Gemini', exact=True))


async def test_without_googles_program_the_row_says_where_to_sign_in_and_offers_no_sign_in(live):
    page = live
    saved = signin_store.default_store()
    saved.write(make_credential('gemini', expires_at=9999999999))       # a sign-in an older version saved
    row = await open_gemini(page)
    await expect(row.get_by_text(NOT_INSTALLED, exact=True)).to_be_visible()
    await expect(row.get_by_role('combobox', name='Gemini model', exact=True)).to_be_disabled()
    for name in ('Sign in to Gemini', 'Sign out of Gemini', 'Paste return URL', 'Cancel sign-in'):
        await expect(row.get_by_role('button', name=name, exact=True)).to_have_count(0)
    assert page.setup.server.signin is None                             # no sign-in manager was ever made
    assert not any(action['type'].startswith('sign') for action in page.actions) and not page.errors


async def test_with_googles_program_the_row_is_ready_and_still_offers_no_sign_in(live, monkeypatch):
    page = live
    monkeypatch.setattr(antigravity_cli, 'installed', lambda: '/fixture/bin/agy')     # looked up, never started
    row = await open_gemini(page)
    await expect(row.get_by_text('Signed in', exact=True)).to_be_visible()
    await expect(row.get_by_role('combobox', name='Gemini model', exact=True)).to_be_enabled()
    await expect(row.get_by_text(NOT_INSTALLED, exact=True)).to_have_count(0)
    for name in ('Sign in to Gemini', 'Sign out of Gemini'):
        await expect(row.get_by_role('button', name=name, exact=True)).to_have_count(0)
    assert page.setup.server.signin is None and not page.errors
