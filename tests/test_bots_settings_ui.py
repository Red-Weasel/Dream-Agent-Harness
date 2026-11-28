"""Saved settings through real isolated ASGI host; private CPU Chromium only."""
import re

from playwright.async_api import expect
from test_bots_host import setup, eventually
from test_bots_live import live, create
from test_bots_look import browser, open_page
from dream.bots import settings


async def prefs(page, view='general'):
    await page.evaluate("v => DreamBots.act('prefs', {view:v})", view)


async def test_saved_appearance_system_and_failed_save(live, tmp_path):
    page = live
    await prefs(page)
    await page.get_by_role('radio', name='Light', exact=True).click()
    await expect(page.locator('#dream-bots')).to_have_attribute('data-theme', 'light')
    await expect(page.get_by_role('radio',name='Light',exact=True)).to_be_focused()
    assert settings.read()['preferences']['theme'] == 'light'
    await page.get_by_role('radio', name='Black', exact=True).click()
    await expect(page.locator('#dream-bots')).to_have_attribute('data-accent', 'black')
    await page.emulate_media(color_scheme='light')
    await page.get_by_role('radio', name='System', exact=True).click()
    await expect(page.get_by_role('radio', name='System', exact=True)).to_have_attribute('aria-checked', 'true')
    await page.emulate_media(color_scheme='dark')
    await expect(page.locator('#dream-bots')).to_have_attribute('data-theme', 'dark')
    page.fail_action = 'preferences'
    await page.get_by_role('radio', name='Light', exact=True).click()
    await expect(page.get_by_role('alert').filter(has_text='Could not confirm')).to_be_visible()
    assert settings.read()['preferences']['theme'] == 'system'
    await expect(page.get_by_role('radio', name='System', exact=True)).to_have_attribute('aria-checked', 'true')
    page.fail_action = None
    await page.get_by_role('radio', name='Light', exact=True).click()
    await expect(page.locator('#dream-bots')).to_have_attribute('data-theme', 'light')
    for width,height in [(1440,900),(390,844)]:
        await page.set_viewport_size({'width':width,'height':height})
        await page.screenshot(path=str(tmp_path / f'dream308-general-{width}.png'))
        assert await page.locator('.bt-dialog-body').evaluate('''n => [...n.children].filter(c=>c.getClientRects().length).every((c,i,a)=>!i || a[i-1].getBoundingClientRect().bottom <= c.getBoundingClientRect().top + 1)''')
        assert await page.locator('.bt-dialog-body .bt-drow').evaluate_all('''ns => ns.every(n => n.querySelector('.bt-grow').getBoundingClientRect().bottom <= n.getBoundingClientRect().bottom)''')
        assert await page.locator('.bt-dialog-body').evaluate('n=>n.scrollWidth<=n.clientWidth+1')
    await page.reload()
    await page.wait_for_function('!!window.DreamBots')
    await expect(page.locator('#dream-bots')).to_have_attribute('data-theme', 'light')
    await expect(page.locator('#dream-bots')).to_have_attribute('data-accent', 'black')


async def test_limits_persist_failed_draft_and_search_keyboard(live, tmp_path):
    page = live
    await prefs(page,'models')
    search = page.get_by_role('searchbox', name='Search Claude models')
    await search.fill('no such model')
    await expect(page.get_by_text('No matching models.',exact=False)).to_be_visible()
    selected = await page.get_by_role('combobox',name='Claude model',exact=True).input_value()
    await search.press('Escape')
    await expect(page.get_by_role('dialog',name='Settings')).to_be_visible()
    await expect(search).to_have_value('')
    await search.press('ArrowDown')
    await expect(page.get_by_role('combobox',name='Claude model',exact=True)).to_be_focused()
    assert await page.get_by_role('combobox',name='Claude model',exact=True).input_value() == selected
    await page.get_by_role('searchbox',name='Search providers',exact=True).fill('Grok')
    form = page.get_by_role('form',name='Grok limits')
    await form.get_by_role('spinbutton',name='Grok context budget').fill('32768')
    await form.get_by_role('spinbutton',name='Grok output limit').fill('2048')
    page.fail_action = 'default-limits'
    await form.get_by_role('button',name='Save limits').click()
    await expect(form.get_by_role('alert')).to_contain_text('draft is kept')
    await expect(form.get_by_role('spinbutton',name='Grok context budget')).to_have_value('32768')
    page.push()
    await expect(form.get_by_role('spinbutton',name='Grok context budget')).to_have_value('32768')
    page.fail_action = None
    await form.get_by_role('button',name='Save limits').click()
    await expect(form.get_by_role('status')).to_contain_text('Limits saved')
    assert settings.read()['engines']['grok']['context_window'] == 32768
    assert settings.read()['engines']['grok']['max_output_tokens'] == 2048
    await page.get_by_role('searchbox',name='Search providers',exact=True).fill('Codex')
    await expect(page.get_by_role('spinbutton',name='Codex output limit')).to_be_disabled()
    await expect(page.get_by_text('This provider owns the output limit.',exact=False)).to_be_visible()
    await page.get_by_role('searchbox',name='Search providers',exact=True).fill('')
    for width,height in [(1440,900),(390,844)]:
        await page.set_viewport_size({'width':width,'height':height})
        await page.screenshot(path=str(tmp_path / f'dream308-models-{width}.png'))
        assert await page.locator('.bt-dialog-body').evaluate('n=>n.scrollWidth<=n.clientWidth+1')


async def test_hidden_stream_and_tools_keep_interruptions_failures_and_approvals(live):
    page = live
    bot = await create(page)
    await prefs(page)
    await page.get_by_role('switch',name='Stream replies',exact=True).click()
    await expect(page.get_by_role('switch',name='Stream replies',exact=True)).to_have_attribute('aria-checked','false')
    await page.get_by_role('switch',name='Show tool activity',exact=True).click()
    await expect(page.get_by_role('switch',name='Show tool activity',exact=True)).to_have_attribute('aria-checked','false')
    await page.get_by_role('button',name='Close settings').click()
    host = page.setup.host
    partial = host._log_new(bot.id, {'t':'msg','who':'bot','text':'Unfinished reply','streaming':True})
    host._log_new(bot.id, {'t':'tool','text':'Ordinary tool','arg':'input','input':'{}','result':'ok','failed':False})
    host._log_new(bot.id, {'t':'tool','text':'Failed tool','arg':'input','input':'{}','result':'Refused','failed':True})
    host._log_new(bot.id, {'t':'tool','text':'Legacy tool','arg':'input','input':'{}','result':'Unknown old result'})
    host._log_new(bot.id, {'t':'approval','title':'Approval remains','text':'Please approve','state':'pending','actions':['allow','deny']})
    page.push()
    await expect(page.get_by_text('Unfinished reply',exact=True)).to_have_count(0)
    await expect(page.get_by_text('Ordinary tool',exact=True)).to_have_count(0)
    await expect(page.get_by_text('Failed tool',exact=True)).to_be_visible()
    await expect(page.get_by_text('Legacy tool',exact=True)).to_be_visible()
    await expect(page.get_by_role('button',name='Allow once',exact=True)).to_be_visible()
    partial.pop('streaming')
    page.push()
    await expect(page.get_by_text('Unfinished reply',exact=True)).to_be_visible()
    final = host._log_new(bot.id, {'t':'msg','who':'bot','text':'More partial','streaming':True})
    page.push()
    await expect(page.get_by_text('More partial',exact=True)).to_have_count(0)
    final.pop('streaming'); final['text'] = 'Completed reply'
    page.push()
    await expect(page.get_by_text('Completed reply',exact=True)).to_be_visible()


async def test_static_sample_settings_work_without_transport(browser):
    page = await open_page(browser,'?prefs=general')
    await page.get_by_role('radio',name='Light',exact=True).click()
    await expect(page.locator('#dream-bots')).to_have_attribute('data-theme','light')
    await page.get_by_role('switch',name='Ask before purchases',exact=True).click()
    await expect(page.get_by_role('switch',name='Ask before purchases',exact=True)).to_have_attribute('aria-checked','false')
    assert not page.trouble


async def test_damaged_settings_are_visible_and_do_not_get_overwritten(live):
    from dream.bots import paths
    page = live
    paths.runner_settings().parent.mkdir(parents=True, exist_ok=True)
    paths.runner_settings().write_text('{invalid')
    page.push()
    await prefs(page)
    await expect(page.get_by_role('alert').filter(has_text='Saved settings need attention')).to_be_visible()
    await page.get_by_role('radio',name='Light',exact=True).click()
    await expect(page.get_by_role('alert').filter(has_text='Could not confirm')).to_be_visible()
    assert paths.runner_settings().read_text() == '{invalid'
    await prefs(page,'models')
    await expect(page.get_by_role('alert').filter(has_text='Saved settings need attention')).to_be_visible()


async def test_model_search_changes_saved_model_and_per_bot_choice(live):
    page = live
    bot = await create(page)
    store = page.setup.store
    default_model = 'grok-4.7-fast'
    override_model = 'grok-4.5'

    await prefs(page, 'models')
    await page.get_by_role('searchbox', name='Search providers', exact=True).fill('Grok')
    select = page.get_by_role('combobox', name='Grok model', exact=True)
    await expect(select.locator(f'option[value="{default_model}"]:enabled')).to_have_count(1)
    await expect(select).to_have_value('grok-4.7')
    search = page.get_by_role('searchbox', name='Search Grok models', exact=True)
    await search.fill('Grok 4.7 Fast')
    await expect(select.locator('option')).to_have_text(['Grok 4.7 (current)', 'Grok 4.7 Fast'])
    await select.select_option(default_model)
    await eventually(lambda: settings.read()['engines']['grok']['model'] == default_model)
    await expect(select).to_have_value(default_model)
    await expect(page.locator('[data-key="prefs:limit:grok:context_window"]')).to_be_visible()

    await page.get_by_role('button', name='Close settings', exact=True).click()
    await page.evaluate("DreamBots.act('panel', {view: 'engine'})")
    await page.locator('[data-key="engine:grok"]').click()
    await eventually(lambda: store.get(bot.id).engine == 'grok')
    model = page.get_by_role('combobox', name='Model', exact=True)
    await expect(model.locator('option[value=""]')).to_have_text('Use the default (Grok 4.7 Fast)')
    await expect(model.locator(f'option[value="{override_model}"]:enabled')).to_have_count(1)
    per_bot_search = page.get_by_role('searchbox', name='Search Models', exact=True)
    await per_bot_search.fill('Grok 4.5')
    await expect(model.locator('option')).to_have_text(
        ['Use the default (Grok 4.7 Fast) (current)', 'Grok 4.5'])
    await model.select_option(override_model)
    await eventually(lambda: store.get(bot.id).model == override_model)
    await expect(model).to_have_value(override_model)
    assert settings.read()['engines']['grok']['model'] == default_model


async def test_limit_boundary_safety_preferences_and_failed_model_selection(live):
    page = live
    await prefs(page)
    for label,key in [('Ask before sending external email','ask_before_external_email'),('Ask before purchases','ask_before_purchases'),('Flag unexpected actions','flag_unexpected_actions')]:
        await page.get_by_role('switch',name=label,exact=True).click()
        await expect(page.get_by_role('switch',name=label,exact=True)).to_have_attribute('aria-checked','false')
        assert settings.read()['preferences'][key] is False
    await prefs(page,'models')
    await page.get_by_role('searchbox',name='Search providers',exact=True).fill('Grok')
    form = page.get_by_role('form',name='Grok limits')
    await form.get_by_role('spinbutton',name='Grok context budget').fill('4096')
    await form.get_by_role('spinbutton',name='Grok output limit').fill('3073')
    await form.get_by_role('button',name='Save limits').click()
    await expect(form.get_by_role('alert')).to_contain_text('at least 1,024')
    await form.get_by_role('spinbutton',name='Grok output limit').fill('3072')
    await form.get_by_role('button',name='Save limits').click()
    await expect(form.get_by_role('status')).to_contain_text('Limits saved')
    assert settings.read()['engines']['grok']['max_output_tokens'] == 3072
    select = page.get_by_role('combobox',name='Grok model',exact=True)
    original = await select.input_value()
    choices = await select.locator('option').evaluate_all('ns=>ns.map(n=>n.value)')
    page.fail_action = 'default-model'
    await select.select_option(next(v for v in choices if v != original))
    await expect(select).to_have_value(original)
    assert settings.read()['engines']['grok']['model'] is None


async def test_local_limits_without_model_choices_save_reload_and_restore_defaults(live, tmp_path):
    page = live
    assert page.setup.host.snapshot()['MODELS']['local']['choices'] == []
    await prefs(page, 'models')
    await page.get_by_role('searchbox', name='Search providers', exact=True).fill('Local')
    form = page.get_by_role('form', name='Local limits')
    context = form.get_by_role('spinbutton', name='Local context budget', exact=True)
    output = form.get_by_role('spinbutton', name='Local output limit', exact=True)
    await expect(context).to_be_enabled()
    await expect(output).to_be_enabled()
    await context.fill('32768')
    await output.fill('2048')
    await form.get_by_role('button', name='Save limits').click()
    await expect(form.get_by_role('status')).to_contain_text('Limits saved')
    assert settings.read()['engines']['local']['context_window'] == 32768
    assert settings.read()['engines']['local']['max_output_tokens'] == 2048
    snapshot = page.setup.host.snapshot()['MODELS']['local']
    assert snapshot['context_window'] == 32768 and snapshot['max_output_tokens'] == 2048
    await page.reload()
    await page.wait_for_function('!!window.DreamBots')
    await prefs(page, 'models')
    await page.get_by_role('searchbox', name='Search providers', exact=True).fill('Local')
    await expect(context).to_have_value('32768')
    await expect(output).to_have_value('2048')
    for width, height in [(1440, 900), (390, 844)]:
        await page.set_viewport_size({'width': width, 'height': height})
        await page.evaluate('new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))')
        assert await page.locator('.bt-dialog-body').evaluate('n=>n.scrollWidth<=n.clientWidth+1')
        assert await form.evaluate('''n => {
            const box=n.getBoundingClientRect();
            return [...n.querySelectorAll('input,button')].every(c => {
                const r=c.getBoundingClientRect();
                return r.left>=box.left && r.right<=box.right+1 && r.width>0 && r.height>0;
            });
        }''')
        await page.screenshot(path=str(tmp_path / f'dream308-local-limits-{width}.png'))
    await context.fill('')
    await output.fill('')
    await form.get_by_role('button', name='Save limits').click()
    await expect(form.get_by_role('status')).to_contain_text('Limits saved')
    assert settings.read()['engines']['local']['context_window'] is None
    assert settings.read()['engines']['local']['max_output_tokens'] is None
    page.push()
    await expect(context).to_have_value('')
    await expect(output).to_have_value('')
    assert page.setup.fleet == []  # No engine or model was started to configure its limits.
