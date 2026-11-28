"""Selected Bots model provenance through isolated snapshots; no provider calls."""
import json
import os
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from playwright.async_api import expect
from test_bots_host import setup, eventually
from test_bots_live import live
from test_bots_look import browser


SAVED_MODEL_MISSING = 'The saved model is not in this list; choose one from the list.'


async def _serve_claude_catalog(page, reply):
    requests = []

    async def catalog(route):
        request = route.request
        if request.method == 'GET':
            payload = dict(parse_qsl(urlsplit(request.url).query))
        else:
            assert request.method == 'POST'
            payload = request.post_data_json
        if payload['provider'] != 'anthropic':
            await route.fallback()
            return
        assert payload == {'provider': 'anthropic', 'transport': 'shared'}
        assert request.headers.get('x-dream-token') == page.setup.server.token
        requests.append(request.method)
        await route.fulfill(json={'ok': True, 'result': {**payload, **reply}})

    await page.route('**/api/model-catalog**', catalog)
    return requests


async def _expect_retained_model(select, model):
    await expect(select).to_have_value(model)
    selected = select.locator('option:checked')
    await expect(selected).to_have_text(f'{model} · configured, not in catalog')
    await expect(selected).to_have_js_property('disabled', True)


async def test_default_and_bot_override_show_the_selected_catalog_source(live):
    page = live
    cache = Path(os.environ['CODEX_HOME']) / 'models_cache.json'
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({'fetched_at': '2020-01-01T00:00:00Z', 'models': [
        {'slug': 'gpt-6.1-sol', 'display_name': 'Cached fixture', 'visibility': 'list',
         'supported_reasoning_levels': [{'effort': 'high'}]}]}))
    bot = page.setup.store.create('Catalog fixture', '', 'codex')
    page.push()
    await page.evaluate("id => DreamBots.act('select', {kind:'bot', id})", bot.id)
    await page.evaluate("DreamBots.act('prefs', {view:'models'})")
    await page.get_by_role('searchbox', name='Search providers', exact=True).fill('Codex')
    source = page.locator('.bt-dialog .bt-model-source')
    await expect(source).to_contain_text('Installed Codex CLI cache (stale)')
    await expect(source).to_contain_text('Not a live Dream account check')
    await page.get_by_role('combobox', name='Codex model', exact=True).select_option('gpt-6-astra')
    await expect(source).to_contain_text('Bundled suggestion')
    await page.get_by_role('button', name='Close settings').click()
    await page.evaluate("DreamBots.act('panel', {view:'engine'})")
    source = page.locator('.bt-panel .bt-model-source')
    await expect(source).to_contain_text('Bundled suggestion')
    await page.get_by_role('combobox', name='Model', exact=True).select_option('gpt-6.1-sol')
    await expect(source).to_contain_text('Installed Codex CLI cache (stale)')
    await page.get_by_role('combobox', name='Model', exact=True).select_option('')
    await expect(source).to_contain_text('Bundled suggestion')
    assert not page.setup.fleet  # Catalog viewing and selection do not launch a model.


async def test_missing_metadata_is_not_mistaken_for_verified_access(live):
    from dream.bots import settings

    page = live
    saved = 'fixture-legacy-saved'
    settings.save({'engines': {'claude': {'model': saved}}})
    await _serve_claude_catalog(page, {
        'state': 'ready',
        'models': [
            {'id': saved, 'label': 'Legacy saved model', 'efforts': ['high']},
            {'id': 'fixture-legacy-other', 'label': 'Legacy other model', 'efforts': ['low']},
        ],
    })
    await page.reload()
    await page.wait_for_function('!!window.DreamBots')
    await page.evaluate("DreamBots.act('prefs', {view:'models'})")
    await page.get_by_role('searchbox', name='Search providers', exact=True).fill('Claude')

    source = page.locator('.bt-dialog .bt-model-source')
    await expect(source).to_have_text(
        'Provider returned no models. Refresh to retry, or choose provider default. '
        + SAVED_MODEL_MISSING
    )
    await expect(source).to_have_attribute('data-model', saved)
    select = page.get_by_role('combobox', name='Claude model', exact=True)
    await _expect_retained_model(select, saved)
    await expect(select.locator('option:enabled:not([value=""])')).to_have_count(0)
    await expect(select.locator('option[value="fixture-legacy-other"]')).to_have_count(0)
    await expect(page.get_by_role('combobox', name='Claude thinking', exact=True).locator(
        'option'
    )).to_have_text(['Provider default'])
    assert settings.read()['engines']['claude']['model'] == saved


async def test_saved_unknown_default_and_override_survive_initial_load(live):
    from dream.bots import settings

    page = live
    settings.save({'engines': {'claude': {'model': 'custom-default', 'effort': 'high'}}})
    bot = page.setup.store.create('Saved custom fixture', '', 'claude')
    bot.model, bot.effort = 'removed-override', 'high'
    page.setup.store.save_settings(bot)
    await _serve_claude_catalog(page, {
        'state': 'ready',
        'models': [{
            'id': 'fixture-listed',
            'label': 'Listed model',
            'efforts': ['low'],
            'catalog_source': 'account',
            'availability_checked': True,
        }],
    })

    await page.reload()
    await page.wait_for_function('!!window.DreamBots')
    await page.evaluate("id => DreamBots.act('select', {kind:'bot', id})", bot.id)
    await page.evaluate("DreamBots.act('panel', {view:'engine'})")

    panel = page.locator('.bt-panel')
    panel_source = panel.locator('.bt-model-source')
    await expect(panel_source).to_have_text(f'Provider catalog loaded. {SAVED_MODEL_MISSING}')
    await expect(panel_source).to_have_attribute('data-model', 'removed-override')
    await _expect_retained_model(panel.get_by_role('combobox', name='Model', exact=True),
                                 'removed-override')

    await page.evaluate("DreamBots.act('prefs', {view:'models'})")
    await page.get_by_role('searchbox', name='Search providers', exact=True).fill('Claude')
    dialog = page.locator('.bt-dialog')
    default_source = dialog.locator('.bt-model-source')
    await expect(default_source).to_have_text(f'Provider catalog loaded. {SAVED_MODEL_MISSING}')
    await expect(default_source).to_have_attribute('data-model', 'custom-default')
    await _expect_retained_model(
        dialog.get_by_role('combobox', name='Claude model', exact=True), 'custom-default'
    )

    for thinking in (
        panel.locator('select[aria-label="Thinking"]'),
        dialog.get_by_role('combobox', name='Claude thinking', exact=True),
    ):
        await expect(thinking).to_have_value('high')
        await expect(thinking).not_to_have_js_property('disabled', True)
        selected = thinking.locator('option:checked')
        await expect(selected).to_have_text('High · unverified, choose supported effort')
        await expect(selected).to_have_js_property('disabled', True)
        await expect(thinking.locator('option:enabled')).to_have_text(['Provider default'])

    default = settings.read()['engines']['claude']
    assert (default['model'], default['effort']) == ('custom-default', 'high')
    saved = page.setup.store.get(bot.id)
    assert (saved.model, saved.effort) == ('removed-override', 'high')
    assert not [
        action for action in page.actions
        if action['type'] in {'bot-model', 'bot-effort', 'default-model', 'default-effort'}
    ]


async def test_selected_model_disappearing_does_not_change_saved_selection(live):
    from dream.bots import settings

    page = live
    model = 'claude-sonnet-5-5'
    settings.save({'engines': {'claude': {'model': model}}})
    bot = page.setup.store.create('Disappearing catalog fixture', '', 'claude')
    reply = {
        'state': 'ready',
        'models': [{
            'id': model,
            'label': 'Sonnet 5.5',
            'efforts': [],
            'catalog_source': 'account',
            'availability_checked': True,
        }],
    }
    requests = await _serve_claude_catalog(page, reply)
    await page.reload()
    await page.wait_for_function('!!window.DreamBots')
    await page.evaluate("id => DreamBots.act('select', {kind:'bot', id})", bot.id)
    await page.evaluate("DreamBots.act('panel', {view:'engine'})")

    panel = page.locator('.bt-panel')
    select = panel.get_by_role('combobox', name='Model', exact=True)
    source = panel.locator('.bt-model-source')
    await expect(select.locator(f'option[value="{model}"]:enabled')).to_have_text('Sonnet 5.5')
    await select.select_option(model)
    await eventually(lambda: page.setup.store.get(bot.id).model == model)
    await expect(source).to_have_text(
        'Provider catalog loaded. Source: account. Availability checked. '
        'No supported effort levels reported.'
    )

    reply.update(state='ready', models=[{
        'id': 'fixture-other',
        'label': 'Replacement',
        'efforts': [],
        'catalog_source': 'account',
        'availability_checked': True,
    }])
    await panel.get_by_role('button', name='Refresh Claude models', exact=True).click()
    missing = f'Provider catalog loaded. {SAVED_MODEL_MISSING}'
    await expect(source).to_have_text(missing)
    await _expect_retained_model(select, model)
    await expect(select.locator('option:enabled')).to_have_text([
        f'Use the default ({model})', 'Replacement',
    ])
    assert page.setup.store.get(bot.id).model == model
    assert [a['p']['id'] for a in page.actions if a['type'] == 'bot-model'] == [model]

    await select.select_option('')
    await eventually(lambda: page.setup.store.get(bot.id).model is None)
    await expect(select).to_have_value('')
    await expect(source).to_have_attribute('data-model', model)

    await page.evaluate("DreamBots.act('prefs', {view:'models'})")
    await page.get_by_role('searchbox', name='Search providers', exact=True).fill('Claude')
    await _expect_retained_model(page.get_by_role('combobox', name='Claude model', exact=True), model)
    await expect(page.locator('.bt-dialog .bt-model-source')).to_have_text(missing)
    assert settings.read()['engines']['claude']['model'] == model
    assert requests == ['GET', 'POST']
    assert [a['p']['id'] for a in page.actions if a['type'] == 'bot-model'] == [model, '']


async def test_catalog_supported_ultra_survives_reload_and_model_switch(live):
    from dream.bots import settings
    page = live
    cache = Path(os.environ['CODEX_HOME']) / 'models_cache.json'
    cache.parent.mkdir(parents=True, exist_ok=True)
    ids = ['fixture-ultra-one', 'fixture-ultra-two']
    cache.write_text(json.dumps({'models': [
        {'slug': model, 'display_name': model, 'visibility': 'list',
         'supported_reasoning_levels': [{'effort': level} for level in ['high', 'ultra']]}
        for model in ids]}))
    settings.save({'engines': {'codex': {'model': ids[0], 'effort': 'ultra'}}})
    bot = page.setup.store.create('Ultra fixture', '', 'codex')
    bot.model, bot.effort = ids[0], 'ultra'
    page.setup.store.save_settings(bot)
    await page.reload()
    await page.wait_for_function('!!window.DreamBots')
    await page.evaluate("id => DreamBots.act('select', {kind:'bot', id})", bot.id)
    await page.evaluate("DreamBots.act('panel', {view:'engine'})")
    thinking = page.get_by_role('combobox', name='Thinking', exact=True)
    await expect(thinking).to_have_value('ultra')
    await expect(thinking.locator('option[value=ultra]')).to_be_enabled()
    await page.get_by_role('combobox', name='Model', exact=True).select_option(ids[1])
    await expect(thinking).to_have_value('ultra')
    assert page.setup.store.get(bot.id).effort == 'ultra'
    await page.evaluate("DreamBots.act('prefs', {view:'models'})")
    await page.get_by_role('searchbox', name='Search providers', exact=True).fill('Codex')
    await expect(page.get_by_role('combobox', name='Codex thinking', exact=True)).to_have_value('ultra')
    await page.get_by_role('combobox', name='Codex model', exact=True).select_option(ids[1])
    assert settings.read()['engines']['codex']['effort'] == 'ultra'
    await page.reload()
    await page.wait_for_function('!!window.DreamBots')
    await page.evaluate("id => DreamBots.act('select', {kind:'bot', id})", bot.id)
    await page.evaluate("DreamBots.act('panel', {view:'engine'})")
    await expect(thinking).to_have_value('ultra')
    # Adding the label must not advertise ultra for models that do not list it.
    await page.get_by_role('combobox', name='Model', exact=True).select_option('gpt-6.1-sol')
    await expect(thinking.locator('option[value=ultra]')).to_have_count(0)
