"""Session-fenced live context controls use the active owner's runtime."""
from types import SimpleNamespace

import pytest

from dream.tools.context import ToolContext, bind_context
from dream.tui.app import App
from test_cache_friendly_head import FakeEngine, backend as make_backend
from test_desktop_chat import chat as _chat

chat = _chat


def owner(tmp_path):
    backend = make_backend(FakeEngine(), key='openai')
    backend.context_file_owner = 'owner-session'
    context = ToolContext(store=None, working=None, browser=None,
                          session_id='owner-session', workspace=tmp_path)
    app = object.__new__(App)
    app.engine = SimpleNamespace(backend=backend, session_id='owner-session',
                                 provider=backend.provider, model=backend.model, _tool_context=context)
    return app, backend, context


async def test_live_choice_survives_settings_refresh_and_off_needs_no_restart(tmp_path):
    app, backend, _ = owner(tmp_path)
    result = await app._runtime_control({'action': 'context_management', 'op': 'configure',
        'session_id': 'owner-session', 'mode': 'companion', 'schedule': 'threshold',
        'rewrite_tokens': 64000})
    assert result['enabled'] and result['mode'] == 'companion'
    assert result['provider'] == 'openai' and result['context_owner'] == 'Dream'
    backend.apply_context_policy({'context_self_edit': False, 'context_schedule': 'manual'})
    assert backend._context_self_edit_enabled()
    assert backend._context_policy['context_schedule'] == 'threshold'
    assert app.engine.context_management_override['mode'] == 'companion'
    result = await app._runtime_control({'action': 'context_management', 'op': 'configure',
        'session_id': 'owner-session', 'mode': 'off'})
    assert not result['enabled'] and app.initial_context_self_edit is False
    assert app.initial_context_management['mode'] == 'off'


@pytest.mark.parametrize('payload', [
    {'op': 'configure', 'session_id': 'stale', 'mode': 'self'},
    {'op': 'configure', 'session_id': 'owner-session', 'mode': 'self', 'path': '/private'},
    {'op': 'configure', 'session_id': 'owner-session', 'mode': 'invalid'},
    {'op': 'configure', 'session_id': 'owner-session'},
    {'op': 'review', 'session_id': 'owner-session', 'mode': 'self'},
    {'op': 'review'},
])
async def test_stale_or_malformed_controls_leave_policy_unchanged(tmp_path, payload):
    app, backend, _ = owner(tmp_path)
    previous = dict(backend._context_policy)
    with pytest.raises(ValueError):
        await app._runtime_control({'action': 'context_management', **payload})
    assert backend._context_policy == previous


async def test_manual_during_work_queues_and_uses_the_owned_context(tmp_path):
    app, backend, context = owner(tmp_path)
    with bind_context(context):
        backend.configure_context_management({'mode': 'self', 'schedule': 'manual'})
    backend._context_turn_active = True
    result = await app._runtime_control({'action': 'context_management', 'op': 'review',
                                        'session_id': 'owner-session'})
    assert result['maintenance']['state'] == 'queued'
    assert backend._maintenance_controller().queued
    await backend.close_background()


async def test_native_client_status_is_explicit_and_cannot_pretend_to_rewrite(tmp_path):
    app, _, _ = owner(tmp_path)
    app.engine.backend = object()
    result = await app._runtime_control({'action': 'context_management', 'op': 'status',
                                        'session_id': 'owner-session'})
    assert result['supported'] is False and result['enabled'] is False
    with pytest.raises(ValueError, match='native client'):
        await app._runtime_control({'action': 'context_management', 'op': 'configure',
                                    'session_id': 'owner-session', 'mode': 'self'})


async def test_browser_review_reaches_real_app_controller_and_changes_live_markdown(chat, tmp_path):
    import json
    import re
    from playwright.async_api import expect
    from test_live_context_ui import live

    server, page, prompts, _ = chat
    app, backend = live(tmp_path)
    backend.context_file_owner = app.engine.session_id
    server._on_control = app._runtime_control
    calls = []

    async def proposal(payload):
        calls.append(payload)
        blocks = json.loads(payload['messages'][-1]['content'])['blocks']
        selected = next(block for block in blocks if 'Old explanation' in block['text'])
        return {'choices': [{'message': {'content': json.dumps({'edits': [
            {'id': selected['id'], 'text': 'Old'}]})}, 'finish_reason': 'stop'}]}

    backend._context_maintenance_post = proposal
    await page.reload()
    await expect(page.locator('#ctx-rewrite')).to_have_text('Ctx Rewrite · Auto', timeout=10000)
    await page.locator('#ctx-rewrite-settings').click()
    dialog = page.get_by_role('dialog', name='Context rewrite settings and history')
    await dialog.get_by_role('button', name='Review now', exact=True).click()
    await expect(dialog).to_contain_text(re.compile('rewritten', re.I), timeout=10000)
    assert len(calls) == 1
    assert 'tools' not in calls[0]
    assert backend.messages[2]['content'] == 'Old'
    assert 'Keep the code BLUE' in backend._context_file.path.read_text()
    assert backend._context_file.revision == 1
    assert not prompts
    await page.keyboard.press('Escape')
    await expect(dialog).not_to_be_visible()
    await page.locator('#ctx-rewrite').click()  # Auto -> Manual, same session.
    await expect(page.locator('#ctx-rewrite')).to_have_text('Ctx Rewrite · Manual')
    await page.locator('#ctx-rewrite').click()  # Manual -> Every turn.
    await expect(page.locator('#ctx-rewrite')).to_have_text('Ctx Rewrite · Every turn')
    assert backend._context_policy['context_schedule'] == 'turn'
    await page.locator('#ctx-rewrite').click()  # threshold
    await page.locator('#ctx-rewrite').click()  # Off
    await expect(page.locator('#ctx-rewrite')).to_have_text('Ctx Rewrite · Off')
    assert not backend._context_self_edit_enabled()
    await backend.close_background()
