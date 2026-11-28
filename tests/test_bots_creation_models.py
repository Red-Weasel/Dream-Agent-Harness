"""Creation saves exact model choices before the bot can run; no model calls."""
import pytest
from playwright.async_api import expect
from test_bots_host import setup, action, eventually
from test_bots_live import live
from test_bots_look import browser


async def test_create_model_and_effort_are_persisted_and_reported(setup):
    result = await action(setup, None, 'create', name='Chosen engine', engine='claude',
                          model='claude-opus-5-5', effort='high')
    bot = setup.store.get(result['bot_id'])
    assert (bot.model, bot.effort) == ('claude-opus-5-5', 'high')
    row = next(row for row in setup.host.snapshot()['bots'] if row['id'] == bot.id)
    assert row['model'] == {'id': bot.model, 'effort': 'high'}
    assert not setup.fleet


@pytest.mark.parametrize('fields', [
    {'model': 'missing-id'}, {'model': 'claude-opus-5-5', 'effort': 'nonsense'},
    {'model': None, 'effort': 'high'}, {'model': 'x', 'custom_model': 'yes'},
    {'model': ' ', 'custom_model': True}, {'engine': 'local', 'model': 'different'},
])
async def test_invalid_creation_selection_creates_nothing(setup, fields):
    with pytest.raises(ValueError):
        await action(setup, None, 'create', **{'name': 'Rejected', 'engine': 'claude', **fields})
    assert not setup.store.list()
    assert not setup.fleet


async def test_explicit_custom_model_is_retained(setup):
    result = await action(setup, None, 'create', name='Custom', engine='claude',
                          model='private-model-v1', custom_model=True)
    assert setup.store.get(result['bot_id']).model == 'private-model-v1'
    assert not setup.fleet


async def test_model_from_the_live_account_list_is_accepted_without_a_typed_id(setup, monkeypatch):
    """DREAM-439: the page lists the account's live models; Bots accepts one its built-in list lacks."""
    from dream.core import account_model_catalog
    monkeypatch.setattr(account_model_catalog.catalog, '_capabilities',
                        {'anthropic': [{'id': 'claude-live-only', 'label': 'Live only', 'efforts': ['low', 'high']}]})
    result = await action(setup, None, 'create', name='Live list', engine='claude',
                          model='claude-live-only', effort='high')
    assert (setup.store.get(result['bot_id']).model, setup.store.get(result['bot_id']).effort) == (
        'claude-live-only', 'high')
    other = setup.store.create('Edit fixture', '', 'claude')
    await action(setup, other, 'bot-model', id='claude-live-only')
    assert setup.store.get(other.id).model == 'claude-live-only'
    assert not setup.fleet


async def test_creation_controls_switch_provider_keep_failed_draft_and_save(live):
    page = live
    await page.evaluate("DreamBots.act('new')")
    await page.get_by_label('Name', exact=True).fill('Creation choices')
    await page.get_by_label('Instructions', exact=True).fill('Keep these instructions.')
    model = page.get_by_role('combobox', name='New bot model', exact=True)
    effort = page.get_by_role('combobox', name='New bot effort', exact=True)
    await model.select_option('claude-opus-5-5')
    await effort.select_option('high')
    await page.locator('[data-key="new:eng:codex"]').click()
    await expect(model).to_have_value('gpt-6.1-sol')
    await expect(effort).to_have_value('')
    await model.select_option('gpt-6.1-sol')
    await effort.select_option('high')
    page.fail_action = 'create'
    await page.locator('[data-key="new:create"]').click()
    await expect(page.get_by_text('Action failed:', exact=False)).to_be_visible()
    await expect(model).to_have_value('gpt-6.1-sol')
    await expect(effort).to_have_value('high')
    await expect(page.get_by_label('Name', exact=True)).to_have_value('Creation choices')
    assert not page.setup.store.list()
    page.fail_action = None
    await page.locator('[data-key="new:create"]').click()
    await expect(page.locator('[data-key="ed:instructions"]')).to_be_visible()
    bot = page.setup.store.list()[0]
    assert (bot.engine, bot.model, bot.effort) == ('codex', 'gpt-6.1-sol', 'high')
    payload = [a['p'] for a in page.actions if a['type'] == 'create'][-1]
    assert (payload['model'], payload['effort']) == (bot.model, bot.effort)
    assert not page.setup.fleet


@pytest.mark.parametrize('width', [390, 1440])
async def test_listed_creation_keyboard_and_layout(live, width):
    page = live
    await page.set_viewport_size({'width': width, 'height': 900})
    await page.evaluate("DreamBots.act('new')")
    await page.get_by_label('Name', exact=True).fill('Listed fixture')
    model = page.get_by_role('combobox', name='New bot model', exact=True)
    # DREAM-439: the model is chosen from the engine's list; no typed model ID is offered.
    await expect(model.locator('option[value="claude-opus-5-5"]')).to_have_count(1)
    await expect(model.locator('option[value="__custom__"]')).to_have_count(0)
    await expect(page.get_by_role('textbox', name='Custom model ID', exact=True)).to_have_count(0)
    await model.select_option('claude-opus-5-5')
    await model.focus()
    await model.press('Tab')
    await expect(page.get_by_role('combobox', name='New bot effort', exact=True)).to_be_focused()
    assert await page.locator('.bt-new').evaluate('''n => {
        const children = [...n.children];
        return children.slice(1).every((node, i) => node.getBoundingClientRect().top >= children[i].getBoundingClientRect().bottom);
    }''')
    await page.locator('[data-key="new:create"]').scroll_into_view_if_needed()
    assert await page.locator('.bt-new').evaluate('n => n.scrollWidth <= n.clientWidth + 1')
    await page.screenshot(path=f'/tmp/dream-bot-create-{width}.png')
    await page.locator('[data-key="new:create"]').click()
    await expect(page.locator('[data-key="ed:instructions"]')).to_be_visible()
    assert page.setup.store.list()[0].model == 'claude-opus-5-5'


@pytest.mark.parametrize('engine', ['claude', 'codex', 'grok', 'gemini'])
async def test_catalog_creation_matches_each_provider(setup, engine):
    choices = setup.engines.models({})[engine]['choices']
    model, _, efforts = choices[0]
    effort = efforts[-1] if efforts else None
    result = await action(setup, None, 'create', name='Provider fixture', engine=engine, model=model, effort=effort)
    bot = setup.store.get(result['bot_id'])
    assert (bot.engine, bot.model, bot.effort) == (engine, model, effort)
    assert not setup.fleet


async def test_copilot_custom_cannot_bypass_eligible_catalog(setup):
    with pytest.raises(ValueError, match='catalog'):
        await action(setup, None, 'create', name='Not eligible', engine='copilot',
                     model='private-model', custom_model=True)
    assert not setup.store.list()


async def test_catalog_disappears_draft_keeps_selection(live, monkeypatch):
    from dream.bots import engines
    page = live
    await page.evaluate("DreamBots.act('new')")
    await page.get_by_label('Name', exact=True).fill('Stale choice')
    model = page.get_by_role('combobox', name='New bot model', exact=True)
    await model.select_option('claude-opus-5-5')
    original = engines.model_choices
    monkeypatch.setattr(engines, 'model_choices', lambda provider: [] if provider == 'anthropic' else original(provider))
    # DREAM-439: Bots also accepts Dream's suggested list, so the model leaves that list too.
    from dream.core import model_picker
    known = model_picker.known_models
    monkeypatch.setattr(model_picker, 'known_models',
                        lambda provider, transport: [] if provider == 'anthropic' else known(provider, transport))
    page.push()
    await expect(model).to_have_value('claude-opus-5-5')
    await page.locator('[data-key="new:create"]').click()
    await expect(page.get_by_text('Action failed:', exact=False)).to_contain_text('catalog')
    await expect(model).to_have_value('claude-opus-5-5')
    assert not page.setup.store.list()
    monkeypatch.setattr(engines, 'model_choices', original)
    monkeypatch.setattr(model_picker, 'known_models', known)
    page.push()
    await page.locator('[data-key="new:create"]').click()
    await expect(page.locator('[data-key="ed:instructions"]')).to_be_visible()
    assert page.setup.store.list()[0].model == 'claude-opus-5-5'


async def test_switch_to_local_clears_provider_override(live):
    page = live
    await page.evaluate("DreamBots.act('new')")
    await page.get_by_label('Name', exact=True).fill('Local fixture')
    await page.get_by_role('combobox', name='New bot model', exact=True).select_option('claude-opus-5-5')
    await page.get_by_role('combobox', name='New bot effort', exact=True).select_option('high')
    await page.locator('[data-key="new:eng:local"]').click()
    await expect(page.get_by_role('combobox', name='New bot model', exact=True)).to_have_count(0)
    await page.locator('[data-key="new:create"]').click()
    await expect(page.locator('[data-key="ed:instructions"]')).to_be_visible()
    bot = page.setup.store.list()[0]
    assert (bot.engine, bot.model, bot.effort) == ('local', None, None)
    assert not page.setup.fleet


async def test_created_selection_reaches_first_message_engine_start(setup):
    result = await action(setup, None, 'create', name='First message selection', engine='codex',
                          model='gpt-6.1-sol', effort='high')
    await setup.host.send(result['bot_id'], 'First fixture message')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts)
    engine = setup.fleet[0]
    assert engine.started
    assert engine.kwargs['model'] == 'gpt-6.1-sol'
    assert engine.kwargs['provider'] == 'codex'
    assert engine.effort == 'high'
    assert engine.prompts == ['First fixture message']
    engine.finish('Fixture complete')
    await eventually(lambda: not setup.host.procs[result['bot_id']].turn_active)
