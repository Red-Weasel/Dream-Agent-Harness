"""Chat tool-dock journeys. DREAM-461 rebuilt the Dream Agents panel into one simple launcher
(owner, 2026-11-15: [feedback]): pick a provider, model and effort, type a prompt and Send. The
role/template/instructions/when/access editor is gone from the panel.
DREAM-780 (owner: [feedback]): the launcher starts a SAVED agent (General purpose unless another is chosen)
on the agent's own model unless a provider is picked; agents are built on the Agents page; the panel is 520 wide
with a flat tab strip."""
import copy
from urllib.parse import parse_qs, urlparse

from playwright.async_api import expect
from test_desktop_chat import chat as _chat_fixture
from test_chat_workbench import control_fixture

chat = _chat_fixture


async def agents_fixture(page):
    requests = []
    state = {'version': 1, 'revision': 1, 'session_id': 'chat-test', 'available': True,
             'definitions': [{'id': 'researcher', 'name': 'Researcher', 'provider': 'anthropic',
                              'model': 'fixture-model', 'effort': 'high', 'instructions': 'Research the completed work.',
                              'description': 'Investigate questions and produce sourced conclusions.',
                              'trigger': 'manual', 'mode': 'review', 'builtin': True},
                             {'id': 'general-purpose', 'name': 'General purpose', 'provider': '', 'model': '',
                              'effort': None, 'instructions': 'Understand the deliverable and complete it.',
                              'description': 'Plan and complete mixed tasks.', 'permission': '', 'tools_off': [],
                              'skills': [], 'trigger': 'manual', 'mode': 'work', 'builtin': True}],
             'templates':[{'id':'general-purpose','name':'General purpose','description':'Plan and complete mixed tasks.','instructions':'Understand the deliverable and complete it.'}], 'runs': [], 'choices': [{'key': 'anthropic', 'label': 'Claude', 'available': True, 'efforts':['low','high']},
                                    {'key': 'codex', 'label': 'Codex', 'available': True, 'efforts':['low','high']}]}
    async def handle(route):
        if route.request.method == 'GET':
            await route.fulfill(json=state)
            return
        data = route.request.post_data_json
        requests.append(data)
        if data['action'] == 'save':
            d = {**data['definition'], 'id': data['definition'].get('id', 'custom'), 'builtin': False}
            state['definitions'] = [x for x in state['definitions'] if x['id'] != d['id']] + [d]
            state['revision'] += 1
        elif data['action'] in {'run', 'arm', 'launch_template', 'launch_agent'}:
            state['runs'] = [{'run_id': 'fixture-run', 'role_id': data.get('id',data.get('template_id')), 'session_id': 'chat-test', 'provider':data.get('provider','anthropic'), 'model':data.get('model','fixture-model'), 'effort':data.get('effort'), 'prompt':data.get('prompt',''),
                              'state': 'armed' if data['action'] == 'arm' else 'running'}]
        elif data['action'] == 'stop':
            state['runs'][0]['state'] = 'stopped'
        await route.fulfill(json={'ok': True, 'result': copy.deepcopy(state)})
    async def control(route):
        payload=route.request.post_data_json
        if not payload['action'].startswith('session_agent_'):
            await route.fallback()
            return
        requests.append(payload)
        if payload['action']=='session_agent_stop':
            state['runs'][0]['state']='stopped'
            result=state['runs'][0]
        else:
            result={'runs':state['runs']}
        await route.fulfill(json={'ok':True,'result':copy.deepcopy(result)})
    async def catalog(route):
        req = route.request
        values = req.post_data_json if req.method == 'POST' else {
            key: value[0] for key, value in parse_qs(urlparse(req.url).query).items()}
        ids = (['fixture-model'] if values['provider'] == 'anthropic' else []) + [values['provider'] + '-listed']
        await route.fulfill(json={'ok': True, 'result': {'provider': values['provider'], 'transport': values['transport'],
            'state': 'ready', 'models': [{'id': ident, 'label': ident, 'efforts': ['low', 'high'],
                                          'catalog_source': 'fixture_provider'} for ident in ids]}})
    await page.route('**/api/control', control)
    await page.route('**/api/dream-agents', handle)
    await page.route('**/api/model-catalog**', catalog)
    if not await page.evaluate('Boolean(window.DreamToolsDock)'):
        await page.add_style_tag(url='/assets/chat-tools-dock.css')
        await page.add_script_tag(url='/assets/chat-tools-dock.js')
    return requests


async def test_launcher_is_agent_provider_model_effort_and_prompt(chat):
    _, page, prompts, _ = chat
    errors = []
    page.on('console', lambda m: errors.append(m.text) if m.type == 'error' else None)
    page.on('pageerror', lambda e: errors.append(str(e)))
    requests = await agents_fixture(page)
    await page.get_by_role('button', name='Tools', exact=True).click()
    await expect(page.get_by_role('tab', name='Dream Agents', exact=True)).to_have_attribute('aria-selected', 'true')
    # The old clutter is gone.
    for gone in ('Saved agents · edit or create', 'Bring in a helper'):
        await expect(page.get_by_text(gone, exact=True)).to_have_count(0)
    for gone in ('Launch agent', 'Save agent', 'Create agent', 'Run agent'):
        await expect(page.get_by_role('button', name=gone, exact=True)).to_have_count(0)
    # DREAM-780: the saved agents, in their order; General purpose unless he chose another; what it is for under it.
    form = page.get_by_role('form', name='Start an agent')
    agent = form.get_by_label('Agent', exact=True)
    await expect(agent).to_have_value('general-purpose')
    assert await agent.locator('option').all_text_contents() == ['Researcher', 'General purpose']
    await expect(page.locator('#ct-agent-about')).to_have_text('Plan and complete mixed tasks.')
    # "Agent's model" first and chosen: no model or effort to pick, and one line says what the agent runs on.
    pills = page.locator('.ct-provider-pill')
    assert await pills.evaluate_all('ns => ns.map(n => [n.dataset.provider, n.textContent, n.getAttribute("aria-pressed")])') == [
        ['', "Agent's model", 'true'], ['anthropic', 'Claude', 'false'], ['codex', 'Codex', 'false']]
    await expect(form.get_by_label('Model', exact=True)).to_be_hidden()
    await expect(form.get_by_label('Reasoning effort', exact=True)).to_be_hidden()
    await expect(page.locator('#ct-runs-on')).to_have_text("Runs on the main conversation's model")
    await agent.select_option('researcher')
    await expect(page.locator('#ct-agent-about')).to_have_text('Investigate questions and produce sourced conclusions.')
    await expect(page.locator('#ct-runs-on')).to_have_text('Runs on Claude · fixture-model · high effort')
    await agent.select_option('general-purpose')
    await expect(page.locator('#ct-agent-prompt')).to_be_visible()
    send = page.get_by_role('button', name='Send to agent', exact=True)
    # The default launch names the saved agent and nothing about a model.
    await page.locator('#ct-agent-prompt').fill('Summarise what changed today.')
    await send.click()
    await expect(page.locator('.ct-run-state')).to_have_text('Working')
    assert len(requests) == 1 and len(requests[0].pop('request_id')) == 32
    assert requests[0] == {'action': 'launch_agent', 'id': 'general-purpose', 'session_id': 'chat-test',
                           'prompt': 'Summarise what changed today.'}
    # A provider pill shows Model and Effort as before, and that model goes with this one launch.
    await page.locator('.ct-provider-pill', has_text='Codex').click()
    await expect(page.locator('#ct-runs-on')).to_be_hidden()
    await form.get_by_label('Model', exact=True).select_option('codex-listed')
    await form.get_by_label('Reasoning effort', exact=True).select_option('high')
    await page.locator('#ct-agent-prompt').fill('Inspect the workspace and report evidence.')
    await send.click()
    await expect(page.locator('#ct-agent-prompt')).to_have_value('')
    assert [r['action'] for r in requests] == ['launch_agent', 'launch_agent'], requests
    r = requests[1]
    assert list(r) == ['action', 'id', 'session_id', 'request_id', 'prompt', 'provider', 'model', 'effort']
    assert r['id'] == 'general-purpose' and r['provider'] == 'codex'
    assert r['model'] == 'codex-listed' and r['effort'] == 'high'
    assert r['prompt'] == 'Inspect the workspace and report evidence.' and len(r['request_id']) == 32
    assert not prompts and not errors, errors


async def test_last_agent_and_model_choice_are_remembered_and_edit_agents_opens_the_page(chat):
    _, page, prompts, _ = chat
    requests = await agents_fixture(page)
    await page.get_by_role('button', name='Tools', exact=True).click()
    form = page.get_by_role('form', name='Start an agent')
    await form.get_by_label('Agent', exact=True).select_option('researcher')
    await page.locator('.ct-provider-pill[data-provider="codex"]').click()
    assert await page.evaluate("[localStorage.getItem('dream.tools.agent'), localStorage.getItem('dream.tools.agentModel')]") == ['researcher', 'codex']
    await page.unroute('**/api/model-catalog**')                 # the page's own start-up reads are not the fixture's
    await page.reload()
    await expect(page.locator('#stat')).to_have_text('Ready')
    requests = await agents_fixture(page)
    await page.get_by_role('button', name='Tools', exact=True).click()
    await expect(page.get_by_role('form', name='Start an agent').get_by_label('Agent', exact=True)).to_have_value('researcher')
    await expect(page.locator('.ct-provider-pill[data-provider="codex"]')).to_have_attribute('aria-pressed', 'true')
    await expect(page.get_by_role('form', name='Start an agent').get_by_label('Model', exact=True)).to_be_visible()
    # Back to the agent's own model: the choice is kept the same way.
    await page.locator('.ct-provider-pill[data-provider=""]').click()
    assert await page.evaluate("localStorage.getItem('dream.tools.agentModel')") == ''
    await page.get_by_role('button', name='Edit agents', exact=True).click()
    await expect(page.locator('#chat-tools-dock')).to_be_hidden()
    await expect(page.locator('#dream-agents-page')).to_be_visible()
    assert await page.evaluate('document.documentElement.dataset.dreamView') == 'agents'
    assert not requests and not prompts


async def test_panel_is_520_wide_with_a_flat_tab_strip_and_one_main_action(chat):
    _, page, prompts, _ = chat
    await page.set_viewport_size({'width': 2559, 'height': 1349})
    await agents_fixture(page)
    await page.get_by_role('button', name='Tools', exact=True).click()
    await expect(page.locator('#ct-agent-pick')).to_have_value('general-purpose')
    await page.locator('.ct-provider-pill[data-provider="anthropic"]').click()
    await expect(page.locator('#chat-tools-dock .model-catalog-status')).to_contain_text('Provider catalog loaded.')
    await page.mouse.move(600, 300)
    facts = await page.evaluate("""() => {
      const dock = document.querySelector('#chat-tools-dock'), box = dock.getBoundingClientRect(), look = n => getComputedStyle(n);
      const rect = n => { const r = n.getBoundingClientRect(); return [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)]; };
      const tabs = [...dock.querySelectorAll('[role=tab]')], pills = [...dock.querySelectorAll('.ct-provider-pill[data-provider]:not([data-provider=""])')];
      const shown = [...dock.querySelectorAll('button,input,select,textarea,label,p,h2,h3')].filter(n => n.offsetParent !== null);
      return {
        width: Math.round(box.width), saved: localStorage.getItem('dream.tools.width'),
        footer: getComputedStyle(document.body).getPropertyValue('--ct-footer-right').trim(),
        tabs: tabs.map(rect), tabLook: tabs.map(n => [look(n).borderRadius, look(n).boxShadow, look(n).transform, look(n).fontSize, look(n).fontWeight]),
        tabClipped: tabs.filter(n => n.scrollWidth > n.clientWidth).map(n => n.textContent),
        pills: pills.map(rect), logos: [...dock.querySelectorAll('.ct-provider-pill img')].map(n => rect(n).slice(2)),
        outside: shown.filter(n => { const r = n.getBoundingClientRect(); return r.left < box.left - 0.5 || r.right > box.right + 0.5; }).map(n => n.id || n.className || n.textContent),
        scroll: dock.scrollWidth <= dock.clientWidth + 1 && document.documentElement.scrollWidth <= innerWidth,
        controls: [...dock.querySelectorAll('.ct-launch select')].filter(n => n.offsetParent !== null).map(n => [rect(n)[3], look(n).borderRadius, look(n).backgroundColor, look(n).borderTopColor]),
        left: [...new Set([...dock.querySelectorAll('.ct-header h2,.ct-tabs button:first-child,.ct-field>label,.ct-field-head>label,.ct-caption,#ct-agent-pick,.ct-providers,#ct-agent-prompt,.ct-roster-head h3,.ct-roster-summary')].map(n => Math.round(n.getBoundingClientRect().left - box.left - dock.clientLeft)))],
        send: [look(document.querySelector('.ct-send')).backgroundColor, look(document.querySelector('.ct-send')).color],
        ghosts: [...dock.querySelectorAll('.ct-new,.model-catalog-details button')].map(n => look(n).backgroundColor),
        head: [rect(document.querySelector('.ct-header h2'))[1], rect(document.querySelector('.ct-new'))[1], rect(document.querySelector('.ct-close'))[1]],
        newChatInHeader: !!document.querySelector('.ct-header .ct-new'),
        heading: [look(document.querySelector('.ct-roster-head h3')).fontSize, look(document.querySelector('.ct-roster-head h3')).fontWeight, look(document.querySelector('.ct-roster')).borderTopColor],
      };
    }""")
    assert facts['width'] == 520 and facts['saved'] is None and facts['footer'] == '520px', facts
    # One height, one width, a grid: every tab in a row shares its top, every column its left edge.
    assert {tab[3] for tab in facts['tabs']} == {32} and len({tab[2] for tab in facts['tabs']}) == 1, facts['tabs']
    assert len(facts['tabs']) == 8 and len({tab[1] for tab in facts['tabs']}) == 2 and len({tab[0] for tab in facts['tabs']}) == 4, facts['tabs']
    assert {tuple(look) for look in facts['tabLook']} == {('6px', 'none', 'none', '12px', '500')}, facts['tabLook']
    assert facts['tabClipped'] == [], facts
    # Provider cells: equal widths, 32 high, one logo size.
    assert {pill[3] for pill in facts['pills']} == {32} and len({pill[2] for pill in facts['pills']}) == 1, facts['pills']
    assert {tuple(logo) for logo in facts['logos']} <= {(16, 16)}, facts['logos']
    assert facts['outside'] == [] and facts['scroll'], facts
    assert {tuple(control) for control in facts['controls']} == {(36, '6px', 'rgb(10, 10, 10)', 'rgb(42, 42, 42)')}, facts['controls']
    assert facts['left'] == [20], facts                                    # 20px side padding, one left edge
    assert facts['send'] == ['rgb(240, 96, 158)', 'rgb(10, 10, 10)'] and set(facts['ghosts']) == {'rgba(0, 0, 0, 0)'}, facts
    assert facts['newChatInHeader'] and max(facts['head']) - min(facts['head']) <= 6, facts
    assert facts['heading'] == ['13px', '600', 'rgb(31, 31, 31)'], facts
    # Hover does not move or shadow a tab.
    tab = page.get_by_role('tab', name='Design', exact=True)
    before = await tab.bounding_box()
    await tab.hover()
    await expect(tab).to_have_css('background-color', 'rgb(17, 17, 17)')
    assert await tab.bounding_box() == before
    assert await tab.evaluate('n => [getComputedStyle(n).boxShadow, getComputedStyle(n).transform]') == ['none', 'none']
    # Double-click on the edge puts the width back to 520; a dragged width is kept; the least is 320.
    edge = page.get_by_role('separator', name='Resize tools panel')
    await edge.focus()
    await page.keyboard.press('ArrowLeft')
    assert float(await edge.get_attribute('aria-valuenow')) == 536
    assert await page.evaluate("localStorage.getItem('dream.tools.width')") == '536'
    await page.keyboard.press('Home')
    assert float(await edge.get_attribute('aria-valuenow')) == 320 and await edge.get_attribute('aria-valuemin') == '320'
    assert await page.locator('#chat-tools-dock').evaluate('n => n.scrollWidth <= n.clientWidth + 1')
    await edge.dblclick()
    assert float(await edge.get_attribute('aria-valuenow')) == 520
    assert not prompts


async def test_running_agent_can_be_stopped(chat):
    _, page, prompts, _ = chat
    requests = await agents_fixture(page)
    await page.get_by_role('button', name='Tools', exact=True).click()
    await page.locator('#ct-agent-prompt').fill('Do the thing.')
    await page.get_by_role('button', name='Send to agent', exact=True).click()
    await expect(page.locator('.ct-run-state')).to_have_text('Working')
    # The selected agent's feed renders in the panel with its own Stop (renderDetails, state-driven).
    stop = page.locator('.ct-runs').get_by_role('button', name='Stop agent', exact=True)
    await expect(stop).to_be_visible()
    await stop.click()
    await expect(page.locator('.ct-run-state')).to_have_text('Stopped')
    assert 'session_agent_stop' in [r['action'] for r in requests]
    assert not prompts


async def test_dock_resize_centers_composer_and_collapses_with_keyboard(chat):
    _, page, _, _ = chat
    await page.set_viewport_size({'width': 1440, 'height': 1000})
    await agents_fixture(page)
    await expect(page.locator('#chat-tools-dock')).to_be_hidden()
    await page.get_by_role('button', name='Tools', exact=True).click()
    await expect(page.locator('#chat-tools-dock')).to_be_visible()
    async def alignment():
        await page.wait_for_function("Math.abs(document.querySelector('#main').getBoundingClientRect().right-document.querySelector('body>footer').getBoundingClientRect().right)<2")
        box = await page.evaluate("""() => {
          const m=document.querySelector('#main').getBoundingClientRect(), c=document.querySelector('.composer').getBoundingClientRect();
          return Math.abs((m.left+m.right)/2-(c.left+c.right)/2);
        }""")
        assert box < 2
    await alignment()
    edge=page.get_by_role('separator', name='Resize tools panel')
    before=float(await edge.get_attribute('aria-valuenow'))
    await edge.focus()
    await page.keyboard.press('ArrowLeft')
    assert float(await edge.get_attribute('aria-valuenow')) > before
    await alignment()
    await expect(page.get_by_role('button', name='Send to agent', exact=True)).to_be_in_viewport()
    assert await page.locator('#chat-tools-dock').evaluate('n=>n.getBoundingClientRect().bottom') <= 1001
    await page.keyboard.press('Escape')
    await expect(page.locator('#chat-tools-dock')).to_be_hidden()
    await expect(page.locator('#cw-tools-toggle')).to_be_focused()
    assert await page.locator('#main').evaluate('n=>n.getBoundingClientRect().width') > 1000


async def test_mobile_tabs_real_optimizer_and_status_chips(chat):
    _, page, _, _ = chat
    await agents_fixture(page)
    await control_fixture(page, [])
    await page.set_viewport_size({'width': 390, 'height': 844})
    await expect(page.locator('#cn-net')).to_be_visible()
    await expect(page.locator('#cn-vision')).to_be_visible()
    await page.get_by_role('button', name='Tools', exact=True).click()
    await expect(page.get_by_role('tab', name='Dream Agents',exact=True)).to_be_focused()
    assert await page.locator('#main').evaluate('n=>n.inert')
    await page.get_by_role('tab', name='Dream Agents',exact=True).focus()
    await page.keyboard.press('ArrowRight')
    await expect(page.get_by_role('tab', name='Prompt optimizer',exact=True)).to_be_focused()
    await expect(page.locator('#chat-tools-dock #po-draft')).to_be_visible()
    assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    await page.get_by_role('button',name='Collapse tools').click()
    await expect(page.locator('#dream-prompt-optimizer')).to_be_hidden()
    await expect(page.locator('#cw-tools-toggle')).to_be_focused()


async def test_panel_switching_restores_other_tabs(chat):
    _, page, prompts, _ = chat
    await page.set_viewport_size({'width': 1440, 'height': 1000})
    await agents_fixture(page)
    await control_fixture(page, [])
    await page.get_by_role('button', name='Tools', exact=True).click()
    await expect(page.locator('#ct-agent-prompt')).to_be_visible()
    await page.get_by_role('tab', name='Metrics', exact=True).click()
    await expect(page.locator('#chat-tools-dock #railbody')).to_be_visible()
    await page.get_by_role('tab', name='Checkpoints', exact=True).click()
    await expect(page.locator('#chat-tools-dock #undobody')).to_be_visible()
    await page.get_by_role('tab', name='Design', exact=True).click()
    await expect(page.locator('#chat-tools-dock #designbody')).to_be_visible()
    await page.get_by_role('tab', name='Dream Agents', exact=True).click()
    await expect(page.locator('#ct-agent-prompt')).to_be_visible()
    await page.get_by_role('button', name='Collapse tools').click()
    await expect(page.locator('#chat-tools-dock')).to_be_hidden()
    assert not prompts


async def test_unavailable_agents_disable_send(chat):
    _, page, prompts, _ = chat
    await agents_fixture(page)
    async def unavailable(route):
        await route.fulfill(status=503,json={'error':'Agent roles are unavailable. Try refreshing.'})
    await page.route('**/api/dream-agents',unavailable)
    await page.get_by_role('button',name='Tools',exact=True).click()
    await expect(page.locator('.ct-status')).to_contain_text('Agent roles are unavailable')
    await expect(page.get_by_role('button',name='Send to agent',exact=True)).to_be_disabled()
    assert not prompts


async def test_launch_auth_failure_keeps_prompt(chat):
    _,page,prompts,_=chat
    await agents_fixture(page)
    await page.get_by_role('button',name='Tools',exact=True).click()
    await page.locator('#ct-agent-prompt').fill('Keep this prompt after authentication failure.')
    async def reject(route):
        if route.request.method=='POST':
            await route.fulfill(status=401,json={'error':'Sign in to Claude in Accounts, then try again.'})
        else:
            await route.fallback()
    await page.route('**/api/dream-agents',reject)
    await page.get_by_role('button',name='Send to agent',exact=True).click()
    await expect(page.locator('#ct-agents')).to_contain_text('Sign in to Claude')
    await expect(page.locator('#ct-agent-prompt')).to_have_value('Keep this prompt after authentication failure.')
    await expect(page.get_by_role('button', name='Open accounts', exact=True)).to_be_visible()
    assert not prompts
