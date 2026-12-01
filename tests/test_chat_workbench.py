"""Owner-facing composer/bench journeys without provider requests."""
import copy

from playwright.async_api import expect

from dream.core.backends.base import Event
from test_desktop_chat import chat as _chat_fixture

from test_chat_artifact_panel import build as _build_fixture, COFFEE

chat = _chat_fixture
build = _build_fixture

CONFIG = {'orchestrator': 'machx', 'orchestrator_effort': None, 'advisors': [],
          'advisor_models': {}, 'advisor_efforts': {}, 'max_concurrency': 2,
          'timeout_seconds': 90, 'legal_review': False}
CHOICES = [{'key': key, 'label': label, 'available': True,
            'models': [{'id': model, 'label': model, 'efforts': ['low', 'high']}],
            'efforts': ['low', 'high'], 'note': 'Fixture prerequisites only',
            'monitor_available': key in {'anthropic', 'codex'}, 'posture': 'Fixture advisor posture'}
           for key, label, model in [('machx', 'Local', 'local-fixture'), ('anthropic', 'Claude', 'claude-fixture'),
                                     ('antigravity', 'Gemini', 'gemini-fixture'), ('grok', 'Grok', 'grok-fixture'),
                                     ('codex', 'Codex', 'codex-fixture')]]


async def control_fixture(page, requests):
    runs = []
    async def handle(route):
        payload = route.request.post_data_json
        requests.append(payload)
        action = payload['action']
        if action == 'agent_status':
            result = {'config': copy.deepcopy(CONFIG), 'model': 'local-fixture', 'choices': CHOICES, 'busy': False}
        elif action == 'bench_status':
            result = {'runs': runs, 'choices': CHOICES}
        elif action == 'bench_start':
            result = {**payload, 'run_id': 'fixture-run', 'state': 'queued', 'checks': 0,
                      'result': '', 'error': '', 'missed_events': 0}
            runs.append(result)
        elif action == 'bench_stop':
            result = {**runs[0], 'state': 'stopped'}
        elif action == 'agent_work':
            result = {'completed': [payload['provider']], 'main_restored': True}
        elif action == 'agent_configure':
            result = {}
        else:
            result = {'mode': 'auto', 'modes': ['auto'], 'labels': {'auto': 'Auto mode on'}}
        await route.fulfill(json={'ok': True, 'result': result})
    async def catalog(route):
        # The dialog reads each provider's models from its catalog (DREAM-423/439), not from the choices.
        from urllib.parse import parse_qs, urlparse
        req = route.request
        values = req.post_data_json if req.method == 'POST' else {
            key: value[0] for key, value in parse_qs(urlparse(req.url).query).items()}
        models = next((choice['models'] for choice in CHOICES if choice['key'] == values['provider']), [])
        await route.fulfill(json={'ok': True, 'result': {
            'provider': values['provider'], 'transport': values['transport'], 'state': 'ready',
            'models': [{**model, 'catalog_source': 'fixture_provider'} for model in models]}})
    await page.route('**/api/control', handle)
    await page.route('**/api/model-catalog**', catalog)


async def test_composer_keeps_auto_context_and_measured_counts(chat):
    srv, page, _, _ = chat
    await expect(page.locator('#cw-bench')).to_be_visible()
    await expect(page.locator('#chat-mode')).to_be_visible()
    await expect(page.locator('#cw-context')).to_be_visible()
    await expect(page.locator('#preset-pick, #preset-select')).to_have_count(0)   # gone with skill presets (DREAM-818)
    srv.bus.publish(Event('activity_counts', {'created': 2, 'edited': 4, 'deleted': 1, 'tools': 12}))
    srv.bus.publish(Event('stats', {'prompt_tokens': 2000, 'window': 10000, 'pp_ms': 100, 'gen_ms': 1000, 'gen_n': 20}))
    await expect(page.locator('#cw-counts')).to_have_text('created 2 · edited 4 · deleted 1 · tools 12')
    await expect(page.locator('#cw-context')).to_have_text('ctx 20.0%')
    await expect(page.locator('#perf')).to_contain_text('20.0 tok/s')
    color = await page.locator('#send').evaluate('n=>({background:getComputedStyle(n).backgroundColor,border:getComputedStyle(n).borderColor})')
    assert color['border'] == 'rgb(240, 96, 158)'
    assert color['background'] == 'rgb(5, 5, 5)'
    await expect(page.locator('#chat-menu')).to_be_hidden()
    await expect(page.locator('#cw-tools-toggle')).to_have_attribute('aria-label','Tools')








async def test_main_model_switch_retains_roster_and_is_explicit(chat):
    _, page, _, _ = chat
    requests = []
    await control_fixture(page, requests)
    await page.locator('#cw-main-model').click()
    dialog = page.locator('#cw-dialog')
    await dialog.get_by_label('Main provider').select_option('anthropic')
    await dialog.get_by_label('Model', exact=True).select_option('claude-fixture')
    await dialog.get_by_label('Effort', exact=True).select_option('high')
    assert not any(p['action'] == 'agent_configure' for p in requests)
    await dialog.get_by_role('button', name='Use as main').click()
    payload = next(p for p in requests if p['action'] == 'agent_configure')
    assert payload['config']['orchestrator'] == 'anthropic'
    assert payload['config']['orchestrator_effort'] == 'high'
    assert payload['model'] == 'claude-fixture' and payload['config']['advisors'] == []




async def test_mobile_composer_and_model_panel_fit(chat):
    _, page, _, _ = chat
    await page.set_viewport_size({'width': 390, 'height': 900})
    requests = []
    await control_fixture(page, requests)
    await page.locator('#cw-main-model').click()
    assert await page.locator('#cw-dialog').evaluate('n=>n.scrollWidth<=n.clientWidth+1')
    await page.locator('#cw-dialog .cw-close').click()
    boxes = await page.locator('#cw-bench').evaluate('n=>({left:n.getBoundingClientRect().left,right:n.getBoundingClientRect().right})')
    assert boxes['left'] >= 0 and boxes['right'] <= 391
    assert await page.locator('#cw-main-model').is_visible()
    await page.screenshot(path='/tmp/dream324-composer-390.png')


async def test_rendered_workbench_preview_and_busy_controls(build):
    scripted, page, _, _ = build
    await page.set_viewport_size({'width': 1440, 'height': 1000})
    requests = []
    await control_fixture(page, requests)
    await scripted.turn('Build a memory overview', [('write_file', {'path': 'page.html', 'content': COFFEE})])
    await page.locator('.artcard .go').last.click()
    await expect(page.locator('#artbody iframe')).to_be_visible()
    scripted.funnel(Event('thinking_delta', 'Checking the selected references and the project context budget.'))
    scripted.funnel(Event('text_delta', 'The page is ready. I am checking that its instructions match the project.'))
    scripted.funnel(Event('activity_counts', {'created': 1, 'edited': 3, 'deleted': 0, 'tools': 8}))
    scripted.funnel(Event('stats', {'prompt_tokens': 12000, 'window': 128000, 'pp_ms': 120, 'gen_ms': 1000, 'gen_n': 27}))
    scripted.funnel(Event('session_agent_activity', {'session_id': 's1', 'run_id': 'visual-review', 'provider': 'anthropic',
        'model': 'Fixture Claude', 'effort': 'high', 'mode': 'monitor', 'state': 'waiting', 'checks': 1, 'max_checks': 5,
        'prompt': 'Check for errors and drift.', 'result': 'No finding at the last checkpoint.', 'error': '', 'missed_events': 0}))
    await expect(page.locator('.cw-task')).to_be_visible()
    await page.wait_for_function("getComputedStyle(document.querySelector('#artpanel')).opacity==='1' && Array.from(document.querySelectorAll('#stream>.msg,#stream>.cw-task')).every(n=>getComputedStyle(n).opacity==='1')")
    assert await page.locator('#artpanel').evaluate('n=>n.getBoundingClientRect().width>=388')
    await page.screenshot(path='/tmp/dream324-chat-1440.png')
    await page.locator('#cw-main-model').click()
    await expect(page.locator('#cw-dialog')).to_be_visible()
    await page.screenshot(path='/tmp/dream324-main-picker-1440.png')
    await page.locator('#cw-dialog .cw-close').click()
    await page.set_viewport_size({'width': 390, 'height': 900})
    await expect(page.locator('#stop')).to_be_visible()
    await expect(page.locator('#steer')).to_be_visible()
    assert await page.locator('.composer').evaluate('n=>n.scrollWidth<=n.clientWidth+1')
    await page.screenshot(path='/tmp/dream324-chat-busy-390.png')




async def test_wide_dock_alignment_neutral_floating_text_and_reduced_motion(chat):
    srv, page, _, _ = chat
    await page.set_viewport_size({'width': 1920, 'height': 1080})
    await page.locator('#input').fill('Review the memory implementation with a long multiline request.\nKeep evidence visible.')
    await page.locator('#send').click()
    srv.bus.publish(Event('thinking_delta', 'Reading the implementation and checking its tests.'))
    srv.bus.publish(Event('text_delta', 'The retrieval path needs a freshness check.'))
    srv.bus.publish(Event('result', {}))
    await expect(page.locator('#stream .msg.dream')).to_contain_text('freshness check')
    look = await page.evaluate("""() => {
      const q=s=>document.querySelector(s), r=s=>q(s).getBoundingClientRect(), cs=s=>getComputedStyle(q(s));
      return {dock:r('#cw-dock').toJSON(),composer:r('.composer').toJSON(),bench:r('#cw-bench').toJSON(),
        canvas:cs('#main').backgroundColor, composerColor:cs('.composer').backgroundColor,
        user:cs('.msg.you .body').backgroundColor,reply:cs('.msg.dream').backgroundColor,
        replyImage:cs('.msg.dream').backgroundImage,stop:cs('#stop').backgroundColor};
    }""")
    assert look['canvas'] in {'rgb(0, 0, 0)', 'rgba(0, 0, 0, 0)'}
    assert look['composerColor'] == 'rgb(5, 5, 5)'
    assert look['user'] == look['reply'] == 'rgba(0, 0, 0, 0)' and look['replyImage'] == 'none'
    assert look['dock']['width'] <= 820
    assert abs(look['composer']['x'] - look['bench']['x'] + 12) <= 1
    assert abs(look['composer']['right'] - look['bench']['right'] - 12) <= 1
    await page.wait_for_function("Array.from(document.querySelectorAll('#stream>.msg')).every(n=>getComputedStyle(n).opacity==='1')")
    await page.screenshot(path='/tmp/dream325-chat-1920.png')
    await page.emulate_media(reduced_motion='reduce')
    srv.bus.publish(Event('turn_start', {}))
    srv.bus.publish(Event('thinking_delta', 'Another checkpoint'))
    await expect(page.locator('#cw-phase')).to_have_text('Thinking')
    assert await page.locator('#cw-phase').evaluate("n=>getComputedStyle(n,'::before').animationName") == 'none'
    await page.set_viewport_size({'width': 390, 'height': 844})
    await expect(page.locator('#steer')).to_be_visible()
    assert await page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    assert await page.locator('.composer').evaluate('n=>n.scrollWidth<=n.clientWidth+1')
    await page.screenshot(path='/tmp/dream325-chat-390.png')


async def test_empty_state_and_long_model_fit_with_mobile_hit_areas(chat):
    srv, page, _, _ = chat
    await page.set_viewport_size({'width': 1920, 'height': 1080})
    srv.bus.publish(Event('hello', {'session_id': 'chat-test', 'provider': 'machx',
        'model': 'Qwen3.8-Flash-Next-UD-Q4_K_XL-00001-of-00004', 'workspace': '/fixture/workspace'}))
    await expect(page.locator('#cw-main-model')).to_have_text('Qwen3.8-Flash-Next ⌄')
    assert '00001' in await page.locator('#cw-main-model').get_attribute('title')
    await page.locator('#input').focus()
    box = await page.locator('.composer').bounding_box()
    assert box['y'] > 1080 * .75 and box['y'] + box['height'] <= 1080
    await page.screenshot(path='/tmp/dream325-empty-1920.png')
    await page.set_viewport_size({'width': 390, 'height': 844})
    targets = ['#attach', '#cw-tools-toggle', '#chat-mode', '#cw-main-model', '#cw-context', '#send', '.cw-provider']
    for selector in targets:
        for locator in await page.locator(selector).all():
            size = await locator.bounding_box()
            assert size['width'] >= 44 and size['height'] >= 44, (selector, size)
    assert await page.locator('.composer').evaluate('n=>n.scrollWidth<=n.clientWidth+1')
    await page.screenshot(path='/tmp/dream325-empty-390.png')


async def test_agent_stream_permissions_stop_and_error_keep_partial_output(chat):
    srv,page,prompts,_=chat
    requests=[]
    row={'session_id':'chat-test','run_id':'a'*32,'agent_session_id':'worker-session','provider':'anthropic',
         'name':'Researcher','model':'exact-model','effort':'high','state':'waiting_for_approval',
         'prompt':'Inspect project evidence','result':'Partial findings remain visible.','error':'',
         'usage':{'input_tokens':200,'output_tokens':30},'tool_count':1,
         'events':[{'id':'e1','t':'tool','text':'Read project','input':'{"path":"README.md"}','result':'Evidence'},
                   {'id':'e2','t':'approval','tool':'Run command','command':'pwd','state':'pending','actions':['allow','deny']}]}
    async def control(route):
        payload=route.request.post_data_json
        if not payload['action'].startswith('session_agent_'):
            await route.fallback()
            return
        requests.append(payload)
        if payload['action']=='session_agent_answer':
            row['events'][1]['state']='allowed'
            row['state']='running'
        elif payload['action']=='session_agent_stop':
            row['state']='stopped'
        await route.fulfill(json={'ok':True,'result':copy.deepcopy(row)})
    await page.route('**/api/control',control)
    srv.bus.publish(Event('session_agent_activity',copy.deepcopy(row)))
    card=page.locator('.cw-task')
    await expect(card).to_contain_text('exact-model · high · 1 tool calls · 200 in / 30 out')
    await card.get_by_role('button',name='Allow once',exact=True).click()
    assert requests[0]=={'action':'session_agent_answer','run_id':'a'*32,'session_id':'chat-test','event_id':'e2','value':'allow'}
    await card.get_by_role('button',name='Stop agent',exact=True).click()
    await expect(card.get_by_role('button',name='Stop agent',exact=True)).to_be_hidden()
    row.update(state='failed',error='Authentication token expired (401). Sign in again. <img src=x onerror=alert(1)>')
    srv.bus.publish(Event('session_agent_activity',copy.deepcopy(row)))
    await expect(card).to_contain_text('Partial findings remain visible.')
    await expect(card).to_contain_text('Authentication token expired')
    await expect(card.get_by_role('button',name='Open accounts',exact=True)).to_be_visible()
    await expect(card.locator('img')).to_have_count(0)
    await page.screenshot(path='/tmp/dream401-agent-stream.png')
    assert not prompts


async def test_agent_stale_updates_cannot_restore_permission_and_followup_keeps_draft(chat):
    srv,page,_,_=chat
    row={'session_id':'chat-test','run_id':'b'*32,'name':'Builder','provider':'codex','state':'completed',
         'revision':5,'result':'Completed evidence','events':[]}
    srv.bus.publish(Event('session_agent_activity',row))
    card=page.locator('.cw-task')
    await card.locator('summary').first.click()
    await expect(card).to_contain_text('Completed evidence')
    srv.bus.publish(Event('session_agent_activity',{**row,'revision':4,'state':'waiting_for_approval','events':[
        {'id':'e-old','t':'approval','tool':'Old command','state':'pending','actions':['allow']}] }))
    await expect(card.locator('.cw-task-state')).to_have_text('Finished')
    await expect(card.get_by_role('button',name='Allow once',exact=True)).to_have_count(0)
    requests=[]
    async def reject(route):
        payload=route.request.post_data_json
        if payload['action']!='session_agent_message':
            await route.fallback()
            return
        requests.append(payload)
        await route.fulfill(status=401,json={'error':'Authentication expired. Open accounts.'})
    await page.route('**/api/control',reject)
    await card.get_by_label('Follow-up for this agent').fill('Keep this follow-up')
    await card.get_by_role('button',name='Send to agent',exact=True).click()
    await expect(card).to_contain_text('Your draft is kept')
    await expect(card.get_by_label('Follow-up for this agent')).to_have_value('Keep this follow-up')
    await card.get_by_role('button',name='Send to agent',exact=True).click()
    await expect(card.get_by_role('button',name='Send to agent',exact=True)).to_be_enabled()
    assert len(requests)==2 and requests[0]['message_id']==requests[1]['message_id']
    assert requests[0]['run_id']=='b'*32 and requests[0]['session_id']=='chat-test'
    await page.screenshot(path='/tmp/dream401-agent-followup.png')


async def test_agent_interruption_review_can_leave_task_unfinished(chat):
    srv,page,_,_=chat
    row={'session_id':'chat-test','run_id':'c'*32,'name':'Researcher','provider':'anthropic',
         'state':'interrupted','revision':1,'result':'Saved partial work','events':[
             {'id':'review:e4','t':'recovery','turn_id':'e4','revision':3,'text':'Interrupted work needs review.'}]}
    requests=[]
    async def control(route):
        payload=route.request.post_data_json
        if payload['action']!='session_agent_answer':
            await route.fallback()
            return
        requests.append(payload)
        if payload['value']=='review':
            result={'run_id':row['run_id'],'session_id':'chat-test','review':{'turn_id':'e4','revision':3,
                'original_request':'Research sources','actions':[],'progress':[], 'unresolved_actions':[],
                'legacy':False,'resume_blocked_reason':''}}
        else:
            result={**row,'state':'stopped','revision':2,'events':[]}
        await route.fulfill(json={'ok':True,'result':result})
    await page.route('**/api/control',control)
    srv.bus.publish(Event('session_agent_activity',row))
    card=page.locator('.cw-task')
    await expect(card).to_have_attribute('open', '')
    await card.get_by_role('button',name='Review interrupted work',exact=True).click()
    await expect(card).to_contain_text('Research sources')
    await expect(card.get_by_role('button',name='Leave unfinished',exact=True)).to_be_disabled()
    await card.get_by_label('Recovery instructions').fill('Reviewed the saved work. I will start a different task.')
    await card.get_by_label('Leave this task unfinished.',exact=False).check()
    await page.screenshot(path='/tmp/dream401-agent-recovery.png')
    await card.get_by_role('button',name='Leave unfinished',exact=True).click()
    await expect(card.locator('.cw-task-state')).to_have_text('Stopped')
    await expect(card.get_by_label('Follow-up for this agent')).to_be_visible()
    assert requests[-1]['event_id']=='review:e4' and requests[-1]['review']=={
        'expected_revision':3,'owner_note':'Reviewed the saved work. I will start a different task.',
        'acknowledge_unfinished':True}


async def test_interrupted_admission_without_review_frame_can_be_closed(chat):
    srv,page,_,_=chat
    requests=[]
    row={'session_id':'chat-test','run_id':'f'*32,'agent_session_id':None,'provider':'anthropic',
         'name':'Builder','model':'exact-model','state':'interrupted','revision':1,
         'prompt':'Explicit task','result':'','error':'Delivery is unconfirmed. Stop before continuing.',
         'events':[],'tool_count':0,'usage':{}}
    async def control(route):
        payload=route.request.post_data_json
        if payload.get('action')!='session_agent_stop':
            await route.fallback()
            return
        requests.append(payload)
        await route.fulfill(json={'ok':True,'result':{**row,'revision':2,'state':'stopped','error':''}})
    await page.route('**/api/control',control)
    srv.bus.publish(Event('session_agent_activity',copy.deepcopy(row)))
    card=page.locator('.cw-task')
    await expect(card.get_by_role('button',name='Stop agent',exact=True)).to_be_visible()
    await expect(card.get_by_label('Follow-up for this agent')).to_be_hidden()
    await card.get_by_role('button',name='Stop agent',exact=True).click()
    await expect(card.locator('.cw-task-state')).to_have_text('Stopped')
    await expect(card.get_by_label('Follow-up for this agent')).to_be_visible()
    assert requests==[{'action':'session_agent_stop','session_id':'chat-test','run_id':'f'*32}]
