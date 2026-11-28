"""Copilot settings contracts with isolated snapshots; no provider or account access."""
import asyncio
import copy
import re
from urllib.parse import parse_qsl, urlsplit

from playwright.async_api import expect
from test_bots_host import eventually, setup
from test_bots_live import live
from test_bots_look import browser


COPILOT_CATALOG = {'provider': 'copilot', 'transport': 'shared'}
COPILOT_EMPTY = 'Catalog unavailable. Refresh to retry, or choose provider default.'
# what the picker says when the provider's list was read and is empty (fault fix A4)
COPILOT_NONE = 'Provider returned no models. Refresh to retry, or choose provider default.'
COPILOT_SIGNED_OUT = 'The shared provider has no usable sign-in or API key.'
COPILOT_MISSING = 'The saved model is not in this list; choose one from the list.'
COPILOT_NOTE = 'Advertised by this shared account; generation and tool support are not tested.'
COPILOT_READY = f'Provider catalog loaded. {COPILOT_NOTE} Availability checked.'
COPILOT_REFRESH = 'Refresh GitHub Copilot models'


async def copilot(page, signed=True, choices=None, *, allow_signin=None, refresh_gate=None):
    model = {
        'signed': signed,
        'account': 'Signed in' if signed else '',
        'model': 'fixture-one',
        'effort': None,
        'choices': choices or [],
        'context_window': None,
        'max_output_tokens': None,
        'output_limit_supported': True,
        'catalog_problem': COPILOT_EMPTY if signed and not choices else '',
    }
    original = page.setup.host.snapshot

    def snapshot():
        data = copy.deepcopy(original())
        data['ENGINES'] = [e for e in data['ENGINES'] if e['id'] != 'copilot']
        data['ENGINES'].append({
            'id': 'copilot', 'label': 'GitHub Copilot', 'mark': None,
            'ready': bool(model['signed'] and model['choices']),
            'reason': 'No enabled Copilot models available',
        })
        data['MODELS']['copilot'] = copy.deepcopy(model)
        data['PERMISSIONS']['copilot'] = [['ask', 'Ask before actions']]
        return data

    page.setup.host.snapshot = snapshot
    page.setup.server.state_provider = snapshot
    actions = []
    catalog = {'requests': [], 'fail_refresh': False, 'remembered': []}

    def check_token(request):
        assert request.headers.get('x-dream-token') == page.setup.server.token
        assert page.setup.server.token not in request.url

    async def catalogue(route):
        request = route.request
        if request.method == 'GET':
            payload = dict(parse_qsl(urlsplit(request.url).query))
        else:
            assert request.method == 'POST'
            payload = request.post_data_json
        if payload['provider'] != 'copilot':
            await route.fallback()
            return
        assert payload == COPILOT_CATALOG
        check_token(request)
        catalog['requests'].append((request.method, payload))
        if request.method == 'POST':
            if refresh_gate is not None:
                pending, release = refresh_gate
                pending.set()
                await release.wait()
            if catalog['fail_refresh']:
                await route.fulfill(status=503, json={'error': 'Catalog fixture offline'})
                return
            if model['signed']:
                model.update(choices=[
                    ['fixture-one', 'Fixture One', ['low', 'high']],
                    ['fixture-two', 'Fixture Two', ['low', 'high']],
                ], catalog_problem='')

        rows = [
            {'id': ident, 'label': label, 'efforts': efforts, 'catalog_source': 'account',
             'catalog_note': COPILOT_NOTE, 'availability_checked': True}
            for ident, label, efforts in model['choices']
        ] if model['signed'] else []
        if not model['signed']:
            state, error = 'signed_out', COPILOT_SIGNED_OUT
        elif rows:
            state, error = 'ready', None
            catalog['remembered'] = [
                {'id': row['id'], 'label': row['label'], 'efforts': row['efforts'],
                 'catalog_source': 'remembered', 'seen': '2026-01-01', 'suggested': True}
                for row in rows
            ]
        else:
            state, error = 'empty', None
        await route.fulfill(json={'ok': True, 'result': {
            **payload, 'state': state, 'models': rows, 'error': error,
            'fallback': catalog['remembered'] if not rows else [],
        }})

    async def action(route):
        body = route.request.post_data_json
        kind, payload = body['type'], body['p']
        if kind != 'signin-status' and payload.get('engine') != 'copilot':
            await route.fallback()
            return
        check_token(route.request)
        actions.append(body)
        if kind == 'default-model':
            assert payload['model'] in {row[0] for row in model['choices']}
            model['model'] = payload['model']
        elif kind == 'default-effort':
            model['effort'] = payload['effort']
        elif kind == 'default-limits':
            model.update({key: value for key, value in payload.items() if key != 'engine'})
        elif kind == 'signout':
            model.update(signed=False, account='', choices=[], catalog_problem='')
        elif kind == 'signin-start':
            await route.fulfill(json={
                'login_id': 'fixture-login', 'state': 'pending', 'mode': 'device',
                'user_code': 'TEST-CODE', 'url': 'https://github.com/login/device',
                'message': 'Enter the code in GitHub.',
            })
            return
        elif kind == 'signin-status':
            assert payload == {'id': 'fixture-login'}
            if allow_signin is not None:
                await allow_signin.wait()
            model.update(signed=True, account='Signed in')
            await route.fulfill(json={'state': 'connected', 'message': 'Connected to GitHub.'})
            return
        else:
            await route.fulfill(status=400, json={'error': 'Unexpected Copilot action'})
            return
        await route.fulfill(json={'ok': True})

    await page.route('**/api/model-catalog**', catalogue)
    await page.route('**/api/act', action)
    await eventually(lambda: bool(page.sockets))
    page.push()
    await page.wait_for_function("DreamBots.data.MODELS.copilot.model === 'fixture-one'")
    await page.evaluate("DreamBots.act('prefs', {view:'models'})")
    await page.get_by_role('searchbox', name='Search providers', exact=True).fill('copilot')
    return model, actions, catalog


async def _expect_empty_copilot_select(select):
    await expect(select).to_be_enabled()
    await expect(select).to_have_value('fixture-one')
    selected = select.locator('option:checked')
    await expect(selected).to_have_text('fixture-one · configured, not in catalog')
    await expect(selected).to_have_js_property('disabled', True)
    await expect(select.locator('option:enabled:not([value=""])')).to_have_count(0)


def _copilot_posts(catalog):
    return [payload for method, payload in catalog['requests'] if method == 'POST']


async def test_copilot_empty_catalog_refresh_failure_retry_and_selection(live):
    page = live
    _, actions, catalog = await copilot(page)
    dialog = page.locator('.bt-dialog')
    source = dialog.locator('.bt-model-source')
    select = dialog.get_by_role('combobox', name='GitHub Copilot model', exact=True)
    refresh = dialog.get_by_role('button', name=COPILOT_REFRESH, exact=True)
    limits = dialog.get_by_role('form', name='GitHub Copilot limits', exact=True)
    models = select.locator('option:not([value=""])')

    await expect(dialog.get_by_text('Signed in', exact=True)).to_be_visible()
    await expect(source).to_have_attribute('role', 'status')
    await expect(source).to_have_text(f'{COPILOT_NONE} {COPILOT_MISSING}')
    await _expect_empty_copilot_select(select)

    catalog['fail_refresh'] = True
    await refresh.click()
    await expect(source).to_have_text(f'Catalog fixture offline {COPILOT_MISSING}')
    await _expect_empty_copilot_select(select)
    await expect(refresh).to_be_enabled()

    catalog['fail_refresh'] = False
    await refresh.click()
    await expect(source).to_have_text(COPILOT_READY)
    await expect(limits).to_be_visible()
    await page.wait_for_function("DreamBots.data.ENGINES.find(e => e.id === 'copilot').ready === true")
    await expect(models).to_have_text(['Fixture One', 'Fixture Two'])
    await expect(select).to_have_value('fixture-one')
    assert actions == []
    assert _copilot_posts(catalog) == [COPILOT_CATALOG, COPILOT_CATALOG]

    search = dialog.get_by_role('searchbox', name='Search GitHub Copilot models', exact=True)
    await search.fill('Fixture Two')
    await expect(select.locator('option')).to_have_text(['Fixture One (current)', 'Fixture Two'])
    await search.press('Escape')
    await expect(search).to_have_value('')
    await expect(models).to_have_text(['Fixture One', 'Fixture Two'])
    await search.press('ArrowDown')
    await expect(select).to_be_focused()
    await select.select_option('fixture-two')
    await expect(source).to_have_attribute('data-model', 'fixture-two')
    await expect(source).to_have_text(COPILOT_READY)

    thinking = dialog.get_by_role('combobox', name='GitHub Copilot thinking', exact=True)
    await thinking.select_option('high')
    await limits.get_by_role('spinbutton', name='GitHub Copilot context budget').fill('32768')
    await limits.get_by_role('spinbutton', name='GitHub Copilot output limit').fill('2048')
    await limits.get_by_role('button', name='Save limits', exact=True).click()
    await expect(limits.get_by_role('status')).to_have_text('Limits saved. Applied on the next turn.')

    for width, height in [(1440, 900), (390, 844)]:
        await page.set_viewport_size({'width': width, 'height': height})
        assert await dialog.locator('.bt-dialog-body').evaluate(
            'node => node.scrollWidth <= node.clientWidth + 1'
        )

    await dialog.get_by_role('button', name='Sign out of GitHub Copilot', exact=True).click()
    confirm = page.get_by_role('dialog', name='Sign out of GitHub Copilot?', exact=True)
    await confirm.get_by_role('button', name='Confirm', exact=True).click()
    await expect(dialog.get_by_role('button', name='Sign in to GitHub Copilot', exact=True)).to_be_visible()
    await expect(source).to_contain_text(COPILOT_SIGNED_OUT)
    await expect(source).to_contain_text('not confirmed now.')
    await expect(select).to_have_value('fixture-two')
    await expect(select).to_be_disabled()
    await expect(select.locator('option:checked')).to_have_text('Fixture Two')
    await expect(refresh).to_be_enabled()
    assert _copilot_posts(catalog) == [COPILOT_CATALOG, COPILOT_CATALOG]
    assert [(action['type'], action['p']) for action in actions] == [
        ('default-model', {'engine': 'copilot', 'model': 'fixture-two'}),
        ('default-effort', {'engine': 'copilot', 'effort': 'high'}),
        ('default-limits', {'engine': 'copilot', 'context_window': 32768, 'max_output_tokens': 2048}),
        ('signout', {'engine': 'copilot'}),
    ]


async def test_copilot_signed_out_cached_controls_are_disabled(live):
    page=live
    await copilot(page,False,[['fixture-one','Fixture One',['high']]])
    await expect(page.get_by_role('combobox',name='GitHub Copilot model',exact=True)).to_be_disabled()
    await expect(page.get_by_role('combobox',name='GitHub Copilot thinking',exact=True)).to_be_disabled()
    await expect(page.get_by_role('searchbox',name='Search GitHub Copilot models',exact=True)).to_be_disabled()
    await expect(page.get_by_role('spinbutton',name='GitHub Copilot context budget')).to_be_disabled()
    await expect(page.get_by_role('form',name='GitHub Copilot limits').get_by_role('button',name='Save limits')).to_be_disabled()


async def test_copilot_device_signin_connects_without_inventing_models(live):
    page = live
    allow_signin = asyncio.Event()
    model, actions, catalog = await copilot(page, signed=False, allow_signin=allow_signin)
    dialog = page.locator('.bt-dialog')
    source = dialog.locator('.bt-model-source')
    select = dialog.get_by_role('combobox', name='GitHub Copilot model', exact=True)

    await expect(source).to_have_text(f'{COPILOT_SIGNED_OUT} {COPILOT_MISSING}')
    await expect(select).to_be_disabled()
    await page.evaluate('window.open = () => null')
    try:
        await dialog.get_by_role('button', name='Sign in to GitHub Copilot', exact=True).click()
        card = dialog.get_by_role('group', name='GitHub Copilot sign-in', exact=True)
        await expect(card.get_by_text('Code: TEST-CODE', exact=True)).to_be_visible()
        await expect(card.get_by_role('link', name='Open sign-in page')).to_have_attribute(
            'href', 'https://github.com/login/device'
        )
    finally:
        allow_signin.set()

    await expect(dialog.get_by_text('Signed in', exact=True)).to_be_visible()
    await expect(dialog.get_by_role('button', name=COPILOT_REFRESH, exact=True)).to_be_enabled()
    await expect(source).to_have_text(f'{COPILOT_NONE} {COPILOT_MISSING}')
    await _expect_empty_copilot_select(select)
    assert [(action['type'], action['p']) for action in actions] == [
        ('signin-start', {'engine': 'copilot', 'method': None}),
        ('signin-status', {'id': 'fixture-login'}),
    ]
    assert model['model'] == 'fixture-one' and model['choices'] == []
    assert len(catalog['requests']) >= 2
    assert _copilot_posts(catalog) == []


async def test_copilot_six_engine_picker_does_not_offer_empty_catalog(live, tmp_path):
    page=live
    bot=page.setup.store.create('Copilot keyboard fixture','','claude')
    model,actions,_=await copilot(page)
    await page.get_by_role('button',name='Close settings').click()
    await page.evaluate("id=>{DreamBots.act('select',{kind:'bot',id});DreamBots.act('panel',{view:'engine'});}",bot.id)
    choices=page.get_by_role('radiogroup',name='Engine',exact=True)
    await expect(choices.get_by_role('radio')).to_have_count(6)
    option=choices.get_by_role('radio',name=re.compile('GitHub Copilot'))
    await expect(option).to_have_attribute('aria-disabled','true')
    await option.click(force=True)
    assert not actions
    model['choices']=[['fixture-one','Fixture One',['high']]]
    page.push()
    await expect(option).not_to_have_attribute('aria-disabled','true')
    await choices.get_by_role('radio',name=re.compile('Claude')).focus()
    await page.keyboard.press('End')
    await expect(option).to_be_focused()
    assert not actions
    for width,height in [(1440,900),(390,844)]:
        await page.set_viewport_size({'width':width,'height':height})
        assert await page.locator('.bt-panel-body').evaluate('n=>n.scrollWidth<=n.clientWidth+1')
        await page.screenshot(path=str(tmp_path / f'dream309-copilot-engines-{width}.png'))


async def test_copilot_refresh_pending_is_explicit_and_does_not_retarget(live):
    page = live
    pending, release = asyncio.Event(), asyncio.Event()
    bot = page.setup.store.create('Copilot refresh fixture', '', 'copilot')
    model, actions, catalog = await copilot(page, refresh_gate=(pending, release))
    await page.wait_for_function(
        'id => DreamBots.data.bots.some(bot => bot.id === id)', arg=bot.id
    )
    await page.evaluate("""id => {
        DreamBots.act('select', {kind:'bot', id});
        DreamBots.act('panel', {view:'engine'});
    }""", bot.id)

    dialog = page.locator('.bt-dialog')
    source = dialog.locator('.bt-model-source')
    panel_source = page.locator('.bt-panel .bt-model-source')
    refresh = dialog.get_by_role('button', name=COPILOT_REFRESH, exact=True)
    general = dialog.get_by_role('button', name='General', exact=True)
    await expect(source).to_have_text(f'{COPILOT_NONE} {COPILOT_MISSING}')

    try:
        await refresh.click()
        await asyncio.wait_for(pending.wait(), timeout=5)
        await expect(refresh).to_be_disabled()
        await expect(refresh).to_have_text('Loading models…')
        await expect(source).to_have_text('Loading model catalog…')
        await expect(panel_source).to_have_text('Loading model catalog…')
        for version in (1, 2):
            page.setup.server.push({
                **page.setup.host.snapshot(),
                'fixture_catalog_update': version,
            })
            await page.wait_for_function(
                'version => DreamBots.data.fixture_catalog_update === version', arg=version
            )
            await expect(refresh).to_be_disabled()
            await expect(refresh).to_have_text('Loading models…')
            await expect(source).to_have_text('Loading model catalog…')
        await general.click()
        await expect(general).to_have_attribute('aria-current', 'true')
        await expect(dialog.get_by_role('heading', name='General', exact=True)).to_be_visible()
    finally:
        release.set()

    await expect(panel_source).to_have_text(COPILOT_READY)
    await expect(general).to_have_attribute('aria-current', 'true')
    await expect(dialog.get_by_role('heading', name='General', exact=True)).to_be_visible()
    await expect(refresh).to_have_count(0)
    await dialog.get_by_role('button', name='Models', exact=True).click()
    await expect(refresh).to_be_enabled()
    await expect(refresh).to_have_text('Refresh models')
    await expect(source).to_have_text(COPILOT_READY)
    select = dialog.get_by_role('combobox', name='GitHub Copilot model', exact=True)
    await expect(select).to_have_value('fixture-one')
    await expect(select.locator('option[value="fixture-two"]:enabled')).to_have_text('Fixture Two')
    assert _copilot_posts(catalog) == [COPILOT_CATALOG]
    assert actions == []
    assert not [a for a in page.actions if a['type'] in {
        'bot-model', 'bot-effort', 'default-model', 'default-effort',
    }]
    assert model['model'] == 'fixture-one'
    assert page.setup.store.get(bot.id).model is None
