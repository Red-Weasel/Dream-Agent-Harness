"""DREAM-458: the Ctx Rewrite control says, in view, when a conversation cannot use it.

The owner, 2026-11-15: [feedback]. In a conversation on Claude, Codex, Grok or Gemini every control was greyed
out under the label "Ctx Rewrite · Manual", with the reason only in a tooltip."""
from playwright.async_api import expect

from test_context_rewrite_ui import controls as _controls, rewrite_ui as _rewrite_ui

controls = _controls
rewrite_ui = _rewrite_ui


async def test_a_conversation_that_keeps_its_own_context_says_so_in_view(rewrite_ui):
    _, page, state, writes, _, _, errors = rewrite_ui
    toggle, note = page.locator('#ctx-rewrite'), page.locator('#ctx-rewrite-action-help')
    await expect(toggle).to_have_text('Ctx Rewrite · Off')
    await expect(note).to_contain_text('Rewriting is off')
    # What a Claude conversation answers: no mode, no schedule, only that Dream does not own the context.
    for key in ('mode', 'manager', 'schedule', 'rewrite_at', 'rewrite_tokens', 'target', 'companion_model'):
        state.pop(key)
    state.update(supported=False, enabled=False, provider='anthropic', model='claude-opus-5-5',
                 reason='The native client owns its internal context; Dream cannot rewrite that history.')
    await page.evaluate("window.DREAM_SESSION = {...window.DREAM_SESSION, model: 'claude-opus-5-5'}")
    await expect(toggle).to_have_text('Ctx Rewrite · not available', timeout=8000)     # the control's own 5 s refresh
    await expect(toggle).to_be_disabled()
    await expect(toggle).to_have_attribute('data-enabled', 'false')
    # DREAM-487 / DREAM-642 (owner): no sentence under the buttons; the control's label and tooltip say it.
    await expect(note).to_be_hidden()
    assert 'Dream cannot rewrite that history' in await toggle.get_attribute('title')
    assert await page.locator('#cw-bench').evaluate('n=>n.getBoundingClientRect().height') <= 52      # still one row
    for name in ('#ctx-compact-now', '#ctx-review-now', '#ctx-reset-now'):
        await expect(page.locator(name)).to_be_disabled()
        await expect(page.locator(name)).to_be_hidden()        # switched off, and this window is narrow: they give way
    await page.set_viewport_size({'width': 1440, 'height': 900})
    for name in ('#ctx-compact-now', '#ctx-review-now', '#ctx-reset-now'):
        await expect(page.locator(name)).to_be_visible()       # greyed, in a window with room
    assert await page.locator('#cw-bench').evaluate('n=>n.getBoundingClientRect().height') <= 52
    await page.set_viewport_size({'width': 800, 'height': 900})
    # Back on a model whose context Dream owns, the control works again and the note returns to its own text.
    state.update(supported=True, mode='off', manager='self', schedule='auto', rewrite_at=50, rewrite_tokens=64000,
                 target=25, companion_model='', reason='')
    await expect(toggle).to_have_text('Ctx Rewrite · Off', timeout=8000)
    await expect(toggle).to_be_enabled()
    await expect(note).to_contain_text('Rewriting is off')
    assert writes == [] and errors == []
