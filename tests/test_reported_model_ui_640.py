"""DREAM-640: the window shows whether the provider confirmed the model. The real page, no provider."""
from playwright.async_api import expect

from dream.core.backends.base import Event
from test_desktop_chat import chat as _chat_fixture

chat = _chat_fixture


async def test_the_model_button_shows_a_confirmed_model_then_a_mismatch(chat):
    srv, page, _, _ = chat
    button = page.locator('#cw-main-model')
    srv.bus.publish(Event('hello', {'session_id': 'chat-test', 'provider': 'Gemini', 'model': 'gemini-4-neon-low',
                                    'workspace': '/fixture/workspace'}))
    await expect(button).to_have_text('gemini-4-neon-low ⌄')           # nothing reported: as it always read
    assert await button.get_attribute('data-model-confirmed') == 'no'
    assert 'Confirmed' not in await button.get_attribute('title')

    srv.bus.publish(Event('model_identity', {'requested': 'gemini-4-neon-low', 'reported': 'gemini-4-neon', 'agrees': True}))
    await expect(button).to_have_text('gemini-4-neon-low ✓ ⌄')
    assert await button.get_attribute('data-model-confirmed') == 'yes'
    assert 'Confirmed by the provider: gemini-4-neon' in await button.get_attribute('title')

    srv.bus.publish(Event('model_identity', {'requested': 'gemini-4-neon-low', 'reported': 'another-model', 'agrees': False}))
    await expect(button).to_have_text('⚠ another-model ⌄')
    assert await button.get_attribute('data-model-confirmed') == 'mismatch'
    assert 'not the model Dream asked for' in await button.get_attribute('title')


async def test_a_default_model_is_named_once_the_provider_says_what_it_is_and_a_new_session_starts_clean(chat):
    srv, page, _, _ = chat
    button = page.locator('#cw-main-model')
    srv.bus.publish(Event('hello', {'session_id': 'chat-test', 'provider': 'Claude', 'model': '', 'workspace': '/fixture/workspace',
                                    'model_identity': {'requested': None, 'reported': 'claude-opus-5-5', 'agrees': None}}))
    await expect(button).to_have_text('claude-opus-5-5 ✓ ⌄')
    srv.bus.publish(Event('hello', {'session_id': 'chat-test-2', 'provider': 'Claude', 'model': 'claude-sonnet-5-5',
                                    'workspace': '/fixture/workspace'}))
    await expect(button).to_have_text('claude-sonnet-5-5 ⌄')
    assert await button.get_attribute('data-model-confirmed') == 'no'
