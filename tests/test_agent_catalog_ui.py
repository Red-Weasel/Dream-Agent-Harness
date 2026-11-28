"""Catalog provenance and unknown capabilities stay visible without provider calls."""
import copy
from urllib.parse import parse_qs, urlparse

from playwright.async_api import expect
from test_chat_tools_dock import agents_fixture
from test_chat_workbench import CHOICES, CONFIG, control_fixture
from test_desktop_chat import chat as _chat

chat = _chat

MODEL = {'id': 'new-fixture-model', 'label': 'New fixture model', 'efforts': [],
         'catalog_note': 'Provider fixture catalog.', 'catalog_source':'fixture_provider','availability_checked':True,
         'capability_note': 'Provider defaults; capability metadata unavailable.'}


async def echo_catalog(route):
    # The dock reads Claude's list the native way (DREAM-439); the fixture answers the transport it is asked for.
    req = route.request
    values = req.post_data_json if req.method == 'POST' else {
        key: value[0] for key, value in parse_qs(urlparse(req.url).query).items()}
    await route.fulfill(json={'ok': True, 'result': {'provider': values['provider'], 'transport': values['transport'],
                                                     'state': 'ready', 'models': [MODEL]}})


async def test_main_picker_shows_source_and_does_not_invent_unknown_effort(chat):
    _, page, _, _ = chat
    requests = []
    await control_fixture(page, requests)

    async def status(route):
        if route.request.post_data_json['action'] != 'agent_status':
            await route.fallback()
            return
        choices = copy.deepcopy(CHOICES)
        choices[1].update(models=[MODEL], model_note='Bundled model suggestions, not a live account list.')
        await route.fulfill(json={'ok': True, 'result': {'config': CONFIG, 'choices': choices, 'busy': False}})

    await page.route('**/api/control', status)
    await page.route('**/api/model-catalog**', lambda route: route.fulfill(json={'ok':True,'result':{'provider':'anthropic','transport':'native','state':'ready','models':[MODEL]}}))
    await page.locator('#cw-main-model').click()
    await page.get_by_label('Main provider', exact=True).select_option('anthropic')
    await page.locator('#cw-dialog').get_by_label('Model', exact=True).select_option(MODEL['id'])
    await expect(page.locator('#cw-dialog .model-catalog-status')).to_contain_text('Provider fixture catalog')
    await expect(page.locator('#cw-dialog .model-catalog-status')).to_contain_text('capability metadata unavailable')
    assert await page.locator('#cw-dialog').get_by_label('Effort', exact=True).locator('option').all_text_contents() == ['Provider default']


async def test_prebuilt_picker_reports_catalog_source_and_unknown_capabilities(chat):
    _, page, _, _ = chat
    await agents_fixture(page)
    state = {'version': 1, 'revision': 1, 'session_id': 'chat-test', 'available': True,
             'definitions': [], 'runs': [],
             'templates': [{'id': 'researcher', 'name': 'Researcher', 'instructions': 'Inspect evidence.'}],
             'choices': [{'key': 'anthropic', 'label': 'Claude', 'available': True,
                          'models': [MODEL], 'efforts': ['low', 'high'],
                          'model_note': 'Bundled model suggestions, not a live account list.'}]}
    await page.route('**/api/dream-agents', lambda route: route.fulfill(json=state))
    await page.route('**/api/model-catalog**', echo_catalog)
    await page.locator('.cw-provider[data-provider="anthropic"]').click()
    form = page.get_by_role('form', name='Start an agent')
    await form.get_by_role('combobox', name='Model', exact=True).select_option(MODEL['id'])
    await expect(page.locator('#chat-tools-dock .model-catalog-status').first).to_contain_text('Provider fixture catalog')
    await expect(page.locator('#chat-tools-dock .model-catalog-status').first).to_contain_text('capability metadata unavailable')
    assert await form.get_by_role('combobox', name='Reasoning effort', exact=True).locator('option').all_text_contents() == ['Provider default']
