"""DREAM-731: a bot has one kind of computer.

"Protected sign-in" (DREAM-313) is gone. A bot once saved in it is the ordinary computer: it is not "under the
owner's control", it can be sent work, and its engine has every tool. Ending a control session that had already
ended lets go of the hold it left. On the page there is no "Computer access" choice and no sign-in panel; one pill
under the screen says the state and offers the other one. Fake runtime and fake page API only: no Docker.
"""
import json
from pathlib import Path

import pytest
from playwright.async_api import expect

from dream.bots.computer_policy import ComputerPolicy, PROTECTED_TOOLS, protected_tool_allowed
from dream.bots.computers import Computers, ComputerConflict
from dream.bots.store import BotStore
from test_bots_computer_ui import computer_page, control, expand, wake  # noqa: F401 - fixture and helpers
from test_bots_computers import Runtime, Store
from test_bots_engine_isolation import RecordingTransport, bot_mode
from test_bots_host import eventually, setup  # noqa: F401
from test_bots_live import live  # noqa: F401
from test_bots_look import browser, frames  # noqa: F401

STATIC = Path(__file__).resolve().parents[1] / 'dream' / 'bots' / 'static'
GONE = ('Protected sign-in', 'private sign-in', 'Private sign-in', 'Website origin', 'Finish sign-in')
ONE_KIND = 'A bot has one kind of computer'


def save_as_protected(root, bot_id, revision=1):
    """What DREAM-313 left on disk for a bot switched to "Protected sign-in"."""
    folder = Path(root) / '.computer-modes'
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / (bot_id + '.json')
    path.write_text(json.dumps({'mode': 'protected', 'revision': revision}))
    return path


class OneRuntime(Runtime):
    """The neighbouring fake computer, with the calls a status, a stop, an update and an ended view make."""

    def __init__(self):
        super().__init__()
        self.stopped, self.revoked, self.updated = [], [], []
        self.revoke_error = None

    def registered(self, bot):
        return True

    async def stop(self, bot):
        self.stopped.append(bot)
        self.caps.clear()

    async def status(self, bot):
        return {'running': True, 'exists': True}

    async def revoke_session(self, bot, cap):
        if self.revoke_error is not None:
            raise self.revoke_error
        self.revoked.append(cap)
        self.caps.pop(cap, None)

    async def update(self, bot, *, ready, **kwargs):
        self.updated.append((bot, kwargs))
        ready()
        return {'updated': True, 'running': False, 'exists': True}


@pytest.fixture
def saved(tmp_path, monkeypatch):
    """A bot whose saved computer mode is "protected", on a host that has only the ordinary computer."""
    def no_second_computer(*args, **kwargs):
        raise AssertionError('A second kind of bot computer was built')
    monkeypatch.setattr('dream.bots.computer_runtime.DockerComputerRuntime', no_second_computer)
    store = BotStore(tmp_path / 'bots')
    bot = store.create('Browser', '', 'grok')
    path = save_as_protected(store.root(), bot.id, revision=3)
    runtime = OneRuntime()
    changed = []
    service = Computers(store, runtime, busy=lambda _: False, changed=changed.append)
    return bot.id, service, runtime, path, changed


# ---- the saved choice ----

@pytest.mark.parametrize('revision', [1, 3, 2**53 - 1])
def test_saved_protected_reads_as_the_ordinary_computer_keeping_its_revision(tmp_path, revision):
    save_as_protected(tmp_path, 'alpha', revision)
    assert ComputerPolicy(tmp_path).read('alpha') == {'mode': 'normal', 'revision': revision}


def test_nothing_can_be_saved_as_protected(tmp_path):
    policy = ComputerPolicy(tmp_path)
    with pytest.raises(ValueError, match=ONE_KIND):
        policy.write('alpha', 'protected', expected_revision=0)
    assert not (tmp_path / '.computer-modes').exists()
    assert policy.read('alpha') == {'mode': 'normal', 'revision': 0}
    path = save_as_protected(tmp_path, 'beta', 3)
    with pytest.raises(ValueError, match=ONE_KIND):
        policy.write('beta', 'protected', expected_revision=3)
    # Choosing the ordinary computer for it is already true: nothing is rewritten and the revision stays.
    assert policy.write('beta', 'normal', expected_revision=3) == {'mode': 'normal', 'revision': 3}
    assert json.loads(path.read_text()) == {'mode': 'protected', 'revision': 3}


def test_a_saved_protected_bot_keeps_every_tool(tmp_path):
    from types import SimpleNamespace
    save_as_protected(tmp_path, 'alpha', 2)
    bot = SimpleNamespace(root=tmp_path, home=tmp_path / 'alpha')
    engine = SimpleNamespace(bot=bot, _bot_computer_policy=ComputerPolicy(tmp_path).read('alpha'))
    for name in ['run_bash', 'read_file', 'computer_shell', 'computer_files', 'computer_action', 'computer_observe',
                 'message_bot', 'app__read', 'task', 'browse', *PROTECTED_TOOLS]:
        assert protected_tool_allowed(engine, name), name


async def test_setting_the_mode_accepts_only_the_ordinary_computer(saved):
    bot, service, runtime, path, _ = saved
    for mode in ('protected', 'Protected', '', None, 'sandbox'):
        with pytest.raises(ValueError, match=ONE_KIND):
            await service.action(bot, {'op': 'set_mode', 'mode': mode, 'expected_revision': 3})
    with pytest.raises(ValueError, match=ONE_KIND):
        await service.action(bot, {'op': 'set_mode', 'mode': 'normal', 'expected_revision': '3'})
    with pytest.raises(ComputerConflict, match='changed'):
        await service.action(bot, {'op': 'set_mode', 'mode': 'normal', 'expected_revision': 0})
    result = await service.action(bot, {'op': 'set_mode', 'mode': 'normal', 'expected_revision': 3})
    assert result['mode'] == 'normal' and result['mode_revision'] == 3
    assert not runtime.stopped and bot not in service._taking
    assert json.loads(path.read_text()) == {'mode': 'protected', 'revision': 3}


async def test_finish_sign_in_is_not_an_operation(saved):
    bot, service, runtime, _, _ = saved
    cap = await service.action(bot, {'op': 'session', 'control': True})
    with pytest.raises(ValueError, match='Unknown computer operation'):
        await service.action(bot, {'op': 'complete_login', 'capability': cap['capability'],
                                   'origin': 'https://portal.example'})
    # The refusal is not a release: the owner's control session is as it was.
    assert service.controlled(bot) and runtime.caps == {cap['capability']: True}


# ---- a bot saved as "protected" works ----

async def test_a_saved_protected_bot_is_not_under_owner_control_and_uses_the_ordinary_computer(saved):
    bot, service, runtime, _, _ = saved
    assert not service.controlled(bot)
    assert service.selection(bot) == {'mode': 'normal', 'revision': 3}
    assert service._runtime(bot) is runtime
    status = await service.action(bot, {'op': 'status'})
    assert status['mode'] == 'normal' and status['mode_revision'] == 3
    assert status['login_required'] is False and status['human_control'] is False
    # Its agent has the whole computer, not page controls only, and nothing waits for a sign-in.
    done = await service.agent_action(bot, 'execute', {'command': 'echo fixture'})
    assert done['code'] == 0 and runtime.calls[-1][0][1] == ['bash', '-lc', 'echo fixture']
    assert await service.agent_action(bot, 'observe', {}) == b'fixture-png'
    view = await service.action(bot, {'op': 'session'})
    assert await service.screen(bot, view['capability']) == b'fixture-png'
    assert not service.controlled(bot)
    assert service._protected_runtime is None


async def test_a_saved_protected_bot_updates_its_desktop_with_the_revision_it_shows(saved):
    bot, service, runtime, _, _ = saved
    shown = (await service.action(bot, {'op': 'status'}))['mode_revision']
    payload = {'op': 'update', 'expected_revision': shown, 'acknowledge_disposable_state': True,
               'expected_image_id': 'sha256:' + '1' * 64, 'expected_available_image_id': 'sha256:' + '2' * 64}
    result = await service.action(bot, payload)
    assert result == {'updated': True, 'running': False, 'exists': True, 'mode': 'normal', 'mode_revision': 3}
    assert [call[0] for call in runtime.updated] == [bot]
    assert not service.controlled(bot)


async def test_deleting_a_saved_protected_bot_stops_the_ordinary_computer_only(saved):
    bot, service, runtime, _, changed = saved
    await service.detach(bot)
    assert runtime.stopped == [bot] and service._protected_runtime is None
    assert bot in changed and not service._locks


async def test_a_saved_protected_bot_can_be_sent_work_alone_and_in_a_group(setup):
    solo = setup.store.create('Solo', '', 'claude')
    first = setup.store.create('First', '', 'claude')
    second = setup.store.create('Second', '', 'claude')
    for bot in (solo, second):
        save_as_protected(setup.store.root(), bot.id)
        assert not setup.host.computers.controlled(bot.id)
    await setup.host.send(solo.id, 'Start work')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts == ['Start work'])
    group = setup.host.create_group('Pair', [first.id, second.id])
    await setup.host.send_group(group, 'Do shared work')
    await eventually(lambda: len(setup.fleet) == 3 and all(engine.prompts for engine in setup.fleet))
    assert {engine.kwargs['bot'].name for engine in setup.fleet} == {'Solo', 'First', 'Second'}
    assert [row['text'] for row in setup.host._groups[group]['messages'] if row.get('who') == 'you'] == ['Do shared work']


async def test_engine_of_a_saved_protected_bot_starts_alone_with_its_whole_tool_set(tmp_path, monkeypatch):
    from dream.core.engine import Engine
    store = BotStore(tmp_path / 'bots')
    bot = store.create('Browser', '', 'codex')
    save_as_protected(store.root(), bot.id)
    engine = Engine(provider='codex', model='fixture', bot=bot_mode(bot), workspace=bot.work())
    monkeypatch.setattr(engine, '_bot_transport', lambda: RecordingTransport('saved-protected'))
    try:
        await engine.start()            # used to refuse: "Protected browser requires the shared Bots host"
        assert engine._bot_computer_policy == {'mode': 'normal', 'revision': 1}
        assert 'message_bot' in engine.tool_names and not set(engine.tool_names) <= PROTECTED_TOOLS
        assert 'Protected browser' not in engine._assembled_system_prompt
        assert 'Finish sign-in' not in engine._assembled_system_prompt
        assert protected_tool_allowed(engine, 'run_bash')
    finally:
        await engine.stop(consolidate=False)


# ---- ending a control session that had already ended ----

@pytest.mark.parametrize('ended', ['expired', 'reported invalid', 'computer gone'])
async def test_ending_an_ended_control_session_releases_the_hold(ended):
    runtime = OneRuntime()
    changed = []
    service = Computers(Store(), runtime, busy=lambda _: False, changed=changed.append)
    held = await service.action('alpha', {'op': 'session', 'control': True})
    assert service.controlled('alpha')
    if ended == 'expired':
        runtime.caps.pop(held['capability'])                # validate_session now raises
    elif ended == 'reported invalid':
        runtime.validate_session = lambda bot, cap, control=False: {'valid': False}
    else:
        runtime.revoke_error = OSError('fixture: the computer restarted')
    del changed[:]
    result = await service.action('alpha', {'op': 'end_session', 'capability': held['capability']})
    assert result == {'released': True}
    assert not service.controlled('alpha') and 'alpha' not in service._human
    assert changed == ['alpha']                             # the bot's waiting work is woken
    runtime.__dict__.pop('validate_session', None)
    runtime.revoke_error = None
    again = await service.action('alpha', {'op': 'session', 'control': True})
    assert again['control'] and again['capability'] != held['capability'] and service.controlled('alpha')


@pytest.mark.parametrize('capability', ['watch', 'unknown-capability', '', None, 'x' * 600])
async def test_only_the_session_that_holds_control_can_end_it_after_it_ended(capability):
    runtime = OneRuntime()
    service = Computers(Store(), runtime, busy=lambda _: False)
    view = await service.action('alpha', {'op': 'session'})
    held = await service.action('alpha', {'op': 'session', 'control': True})
    if capability == 'watch':
        capability = view['capability']
        runtime.caps.pop(capability)                        # an ended watch session is not the owner's hold
    with pytest.raises(ValueError):
        await service.action('alpha', {'op': 'end_session', 'capability': capability})
    assert service.controlled('alpha') and service._human['alpha'][0] == held['capability']
    assert runtime.caps[held['capability']] is True


async def test_a_bot_takes_work_again_after_its_ended_control_session_is_released(setup):
    runtime = OneRuntime()
    setup.host.computers.runtime = runtime
    bot = setup.store.create('Worker', '', 'claude')
    held = await setup.host.computers.action(bot.id, {'op': 'session', 'control': True})
    with pytest.raises(ValueError, match='Release control'):
        await setup.host.send(bot.id, 'Refused work')
    runtime.caps.clear()                                    # the session ended on the computer's side first
    assert await setup.host.computers.action(bot.id, {'op': 'end_session', 'capability': held['capability']}) == {'released': True}
    await setup.host.send(bot.id, 'Start work')
    await eventually(lambda: setup.fleet and setup.fleet[0].prompts == ['Start work'])


# ---- the page ----

@pytest.mark.parametrize('name', ['bots-live.js', 'bots.css'])
def test_the_page_files_do_not_speak_of_protected_sign_in(name):
    text = (STATIC / name).read_text()
    for gone in GONE:
        assert gone not in text, gone


async def no_sign_in_controls(page):
    card = page.locator('.bt-computer')
    await expect(page.get_by_role('combobox', name='Computer access')).to_have_count(0)
    await expect(page.get_by_label('Computer access')).to_have_count(0)
    await expect(page.get_by_text('Computer access')).to_have_count(0)
    await expect(card.locator('select, input, textarea, form, details, summary')).to_have_count(0)
    shown = (await page.locator('#dream-bots').inner_text()).lower()
    for gone in (*GONE, 'computer access', 'sandbox computer', 'bot browser'):
        assert gone.lower() not in shown, gone


async def test_no_computer_access_choice_or_sign_in_panel_asleep_watching_or_in_control(computer_page):
    page = computer_page
    await expect(page.get_by_role('button', name='Wake computer', exact=True)).to_be_visible()
    await no_sign_in_controls(page)
    await expand(page)
    await no_sign_in_controls(page)
    await control(page)
    await no_sign_in_controls(page)
    dialog = page.get_by_role('dialog', name='Scout computer', exact=True)
    await expect(dialog.get_by_role('button')).to_have_count(3)        # Fit screen, minimize, the pill's button
    assert not any(c['op'] in {'set_mode', 'complete_login'} for c in page.computer_calls)


async def test_one_pill_under_the_screen_says_the_state_and_offers_the_other(computer_page):
    page = computer_page
    await wake(page)
    pill = page.locator('.bt-computer-pillbar')
    await expect(pill).to_be_hidden()                                   # the preview has no pill
    await page.get_by_role('button', name='Open computer', exact=True).click()
    dialog = page.get_by_role('dialog', name='Scout computer', exact=True)
    await expect(dialog.locator('.bt-computer-pillbar')).to_be_visible()
    state, toggle = pill.locator('.bt-computer-state'), pill.locator('button')
    await expect(pill.locator(':scope > *')).to_have_count(2)
    await expect(state).to_have_text('Watching')
    await expect(toggle).to_have_text('Take control')
    await expect(toggle).to_have_accessible_name('Take control')
    await expect(toggle).to_have_attribute('aria-pressed', 'false')
    await page.locator('.bt-computer-screen').evaluate('n => n.decode()')
    await frames(page)
    screen, bar = await page.locator('.bt-computer-screen').bounding_box(), await pill.bounding_box()
    assert bar['y'] >= screen['y'] + screen['height'] - 1, (screen, bar)   # under the picture
    await toggle.click()
    await expect(state).to_have_text('You’re in control')
    await expect(toggle).to_have_text('Stop')
    await expect(toggle).to_have_accessible_name('Stop controlling and watch')
    await expect(toggle).to_have_attribute('aria-pressed', 'true')
    await expect(page.get_by_role('button', name='Watch', exact=True)).to_have_count(0)
    await toggle.click()
    await expect(state).to_have_text('Watching')
    await expect(toggle).to_have_text('Take control')
    await expect(toggle).to_be_enabled()
    assert [c['control'] for c in page.computer_calls if c['op'] == 'session'] == [False, True, False]


@pytest.mark.parametrize('leave', ['Stop controlling and watch', 'Minimize computer'])
async def test_leaving_control_after_the_session_already_ended_is_not_an_error(computer_page, leave):
    page = computer_page
    await expand(page)
    await control(page)
    capability = [cap for cap, granted in page.capabilities.items() if granted][-1]
    page.computer_failure = 'end_session'               # the fake server: 409, that capability is already gone
    await page.get_by_role('button', name=leave, exact=True).click()
    if leave == 'Minimize computer':
        await expect(page.get_by_role('dialog')).to_have_count(0)
        await expect(page.get_by_role('button', name='Open computer', exact=True)).to_be_enabled()
    else:
        await expect(page.locator('.bt-computer-state')).to_have_text('Watching')
        await expect(page.get_by_role('button', name='Take control', exact=True)).to_be_enabled()
    await expect(page.locator('.bt-computer-screen')).to_be_visible()
    assert await page.locator('.bt-computer [role=alert]').all_text_contents() == ['']
    await expect(page.locator('.bt-computer [role=alert]')).to_be_hidden()
    await expect(page.get_by_role('button', name='Retry computer', exact=True)).to_be_hidden()
    assert any(c['op'] == 'end_session' and c.get('capability') == capability for c in page.computer_calls)
    assert [c for c in page.computer_calls if c['op'] == 'session'][-1]['control'] is False
    assert not any(c['op'] in {'stop', 'release_all'} for c in page.computer_calls)
    assert [c['op'] for c in page.computer_calls].count('start') == 1


@pytest.mark.parametrize('status,message', [
    ({'mode': 'protected', 'mode_revision': 1}, 'Invalid computer status.'),
    ({'mode': 'normal', 'mode_revision': -1}, 'Invalid computer status.'),
    ({'mode': 'normal'}, 'Invalid computer status.'),
])
async def test_the_page_accepts_only_the_ordinary_computer_in_a_status(computer_page, status, message):
    page = computer_page
    await expect(page.get_by_role('button', name='Wake computer', exact=True)).to_be_visible()

    async def serve(route):
        value = route.request.post_data_json if route.request.method == 'POST' else {}
        if value.get('op') == 'status':
            return await route.fulfill(json={'running': False, 'exists': True, 'human_control': False, **status})
        await route.fallback()

    await page.route('**/api/computer/**', serve)
    await page.get_by_role('tab', name='Instructions', exact=True).click()
    await page.get_by_role('tab', name='Overview', exact=True).click()
    await expect(page.locator('.bt-computer [role=alert]')).to_have_text(message)
    await expect(page.get_by_role('button', name='Retry computer', exact=True)).to_be_visible()
    await expect(page.get_by_role('button', name='Wake computer', exact=True)).to_be_hidden()
    assert not any(c['op'] in {'start', 'session'} for c in page.computer_calls)


async def test_a_status_that_loses_its_mode_asks_for_a_retry(computer_page):
    page = computer_page
    await expect(page.get_by_role('button', name='Wake computer', exact=True)).to_be_visible()
    answer = {'running': False, 'exists': True, 'human_control': False, 'mode': 'normal', 'mode_revision': 2}
    served = []

    async def serve(route):
        value = route.request.post_data_json if route.request.method == 'POST' else {}
        if value.get('op') == 'status':
            served.append(dict(answer))
            return await route.fulfill(json=served[-1])
        await route.fallback()

    await page.route('**/api/computer/**', serve)
    await page.get_by_role('tab', name='Instructions', exact=True).click()
    await page.get_by_role('tab', name='Overview', exact=True).click()
    await eventually(lambda: served)
    await expect(page.get_by_role('button', name='Wake computer', exact=True)).to_be_enabled()
    await expect(page.locator('.bt-computer [role=alert]')).to_be_hidden()
    del answer['mode'], answer['mode_revision']
    await page.get_by_role('tab', name='Instructions', exact=True).click()
    await page.get_by_role('tab', name='Overview', exact=True).click()
    await expect(page.locator('.bt-computer [role=alert]')).to_have_text('Computer status is unavailable. Retry to check it.')
    await expect(page.get_by_role('button', name='Retry computer', exact=True)).to_be_visible()


async def test_the_bar_above_the_screen_is_as_wide_as_the_picture_at_the_owners_window(computer_page):
    page = computer_page
    page.computer_viewer = True

    async def viewer(route):
        await route.fulfill(content_type='text/html', body='<p>Interactive desktop fixture</p>')

    await page.route('**/api/computer/*/view/*', viewer)
    await page.set_viewport_size({'width': 2554, 'height': 1338})
    await expand(page)
    screen = page.locator('.bt-computer-screen')
    await screen.evaluate('n => n.decode()')
    await frames(page)
    dialog = page.get_by_role('dialog', name='Scout computer', exact=True)
    toolbar = dialog.locator('.bt-computer-toolbar')
    picture, bar = await screen.bounding_box(), await toolbar.bounding_box()
    assert picture['width'] > 1000 and picture['width'] / picture['height'] == pytest.approx(1280 / 800, abs=.01)
    surface = await dialog.locator('.bt-computer-viewport').bounding_box()
    assert picture['width'] < surface['width'] - 4, 'this window must be the case where the picture is narrower than its pane'
    assert bar['x'] == pytest.approx(picture['x'], abs=2), (bar, picture)
    assert bar['x'] + bar['width'] == pytest.approx(picture['x'] + picture['width'], abs=2), (bar, picture)
    token = await dialog.evaluate("n => n.style.getPropertyValue('--bt-screen-w')")
    assert token.endswith('px') and float(token[:-2]) == pytest.approx(picture['width'], abs=1), token
    fit = await dialog.get_by_role('button', name='Fit screen', exact=True).bounding_box()
    close = await dialog.get_by_role('button', name='Minimize computer', exact=True).bounding_box()
    name = await toolbar.locator('b').bounding_box()
    assert close['width'] == pytest.approx(32, abs=.5) and close['height'] == pytest.approx(32, abs=.5)
    middle = bar['y'] + bar['height'] / 2
    for part in (fit, close, name):
        assert part['y'] + part['height'] / 2 == pytest.approx(middle, abs=2), (part, bar)
    assert fit['y'] + fit['height'] / 2 == pytest.approx(close['y'] + close['height'] / 2, abs=2)
    # The name is at the picture's left edge, the two buttons at its right edge, all inside the bar.
    assert bar['x'] <= name['x'] <= bar['x'] + 16
    assert fit['x'] + fit['width'] <= close['x'] and close['x'] + close['width'] <= bar['x'] + bar['width']
    assert bar['x'] + bar['width'] - (close['x'] + close['width']) <= 16
    # In control the live view has the picture's place and size, and the bar does not move.
    await control(page)
    remote = page.locator('.bt-computer-remote')
    await expect(remote).to_be_visible()
    await frames(page)
    live_view = await remote.bounding_box()
    for key in ('x', 'y', 'width', 'height'):
        assert live_view[key] == pytest.approx(picture[key], abs=2), (key, live_view, picture)
    moved = await toolbar.bounding_box()
    for key in ('x', 'y', 'width', 'height'):
        assert moved[key] == pytest.approx(bar[key], abs=1), (key, moved, bar)
    assert not page.errors
