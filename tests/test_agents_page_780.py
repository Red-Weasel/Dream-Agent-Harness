"""DREAM-780 (the owner: [feedback]): the Agents page. The saved agents on the left; one agent's name, what it is
for, instructions, model, access, tools and skills on the right; Save, Duplicate, Delete or Reset; and "Try it",
which starts the saved agent in the open conversation. The API is a stand-in that keeps what the page posts, except
the last test, which saves through Dream's own endpoint into a private file."""
from __future__ import annotations

import asyncio
import copy
import json
import re
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.async_api import async_playwright, expect

from dream.gui.bus import EventBus
from dream.gui.dream_agents import DEFAULTS
from dream.gui.server import StudioServer

SESSION = 'agents-test'
OWN = {'id': 'role-release-notes', 'name': 'Release notes writer', 'builtin': False,
       'description': 'Turn merged work into short release notes a customer can read.',
       'instructions': 'Read the merged changes since the last tag. Write release notes in plain words: what is new, '
                       'what changed, what was fixed. One line each. Never invent a change.',
       'provider': 'anthropic', 'model': 'claude-fixture-large', 'effort': 'high', 'permission': 'plan',
       'tools_off': ['computer'], 'skills': ['code-review'], 'trigger': 'manual', 'mode': 'work'}
CHOICES = [{'key': 'machx', 'label': 'MachX', 'available': True},
           {'key': 'anthropic', 'label': 'Claude · Anthropic', 'available': True},
           {'key': 'codex', 'label': 'ChatGPT · Codex', 'available': True},
           {'key': 'grok', 'label': 'Grok · xAI', 'available': True},
           {'key': 'antigravity', 'label': 'Gemini · Antigravity', 'available': True},
           {'key': 'copilot', 'label': 'GitHub Copilot', 'available': True}]
MODELS = {'machx': ['Qwen3.8-27B'], 'anthropic': ['claude-fixture-large', 'claude-fixture-small'],
          'codex': ['codex-fixture'], 'grok': ['grok-fixture'], 'antigravity': ['gemini-fixture'],
          'copilot': ['copilot-fixture']}
SKILLS = [('code-review', 'Review a diff for correctness bugs.'), ('frontend-design', 'Design guidance for new interfaces.'),
          ('pdf', 'Read, fill and make PDF files.'), ('dataviz', 'Charts that read as one system.'),
          ('release notes', 'A name with a space: an agent cannot name it, so the picker leaves it out.'),
          ('verification-before-completion', 'Check the work before saying it is done.')]


def status(**changes):
    return {'version': 1, 'revision': 7, 'definitions': copy.deepcopy(DEFAULTS) + [copy.deepcopy(OWN)], 'removed': [],
            'definition_problems': {}, 'templates': [], 'session_id': SESSION, 'available': True, 'runs': [],
            'choices': copy.deepcopy(CHOICES), 'limits': {'max_roles': 64, 'max_runs': 128},
            'recovery': 'Only definitions persist.', **changes}


class AgentsApi:
    """Dream's /api/dream-agents as the page sees it: what was posted, and the status that comes back."""

    def __init__(self, state=None, skills=SKILLS):
        self.state, self.skills = state or status(), skills
        self.posts, self.reads, self.fail, self.down = [], 0, '', ''

    async def install(self, page):
        await page.route('**/api/dream-agents', self.agents)
        await page.route('**/api/skills', lambda route: route.fulfill(json={
            'skills': [{'name': name, 'description': about} for name, about in self.skills], 'warnings': [], 'notes': []}))
        await page.route('**/api/model-catalog**', self.catalog)
        return self

    async def catalog(self, route):
        request = route.request
        values = request.post_data_json if request.method == 'POST' else {
            key: value[0] for key, value in parse_qs(urlparse(request.url).query).items()}
        provider = values.get('provider', '')        # Chat asks for its own model list at start, with none here
        await route.fulfill(json={'ok': True, 'result': {
            'provider': provider, 'transport': values.get('transport', 'shared'), 'state': 'ready',
            'models': [{'id': ident, 'label': ident, 'efforts': ['low', 'medium', 'high'],
                        'catalog_source': 'fixture_provider'} for ident in MODELS.get(provider, [])]}})

    async def agents(self, route):
        if route.request.method == 'GET':
            self.reads += 1
            if self.down:
                await route.fulfill(status=503, json={'error': self.down})
            else:
                await route.fulfill(json=copy.deepcopy(self.state))
            return
        data = route.request.post_data_json
        self.posts.append(data)
        if self.fail:
            await route.fulfill(status=400, json={'error': self.fail})
            return
        rows = self.state['definitions']
        if data['action'] == 'save':
            row = {**data['definition'], 'id': data['definition'].get('id') or 'role-new%d' % len(self.posts)}
            row['builtin'] = any(d['id'] == row['id'] for d in DEFAULTS)
            self.state['definitions'] = ([row if d['id'] == row['id'] else d for d in rows]
                                         if any(d['id'] == row['id'] for d in rows) else rows + [row])
        elif data['action'] == 'delete':
            self.state['definitions'] = [d for d in rows if d['id'] != data['id']]
        elif data['action'] == 'reset':
            default = next(d for d in DEFAULTS if d['id'] == data['id'])
            self.state['definitions'] = [copy.deepcopy(default) if d['id'] == data['id'] else d for d in rows]
        elif data['action'] == 'launch_agent':
            self.state['runs'] = self.state['runs'] + [{
                'run_id': data['request_id'], 'role_id': data['id'], 'session_id': data['session_id'],
                'name': next(d['name'] for d in rows if d['id'] == data['id']), 'provider': data.get('provider', 'test'),
                'model': data.get('model', 'fixture'), 'effort': data.get('effort'), 'prompt': data['prompt'],
                'state': 'running'}]
        if data['action'] in ('save', 'delete', 'reset'):
            self.state['revision'] += 1
        await route.fulfill(json={'ok': True, 'result': copy.deepcopy(self.state)})


@pytest.fixture
async def studio(monkeypatch, tmp_path):
    monkeypatch.delenv('DREAM_DESKTOP_SESSION_FILE', raising=False)
    monkeypatch.setenv('DREAM_AGENTS_PATH', str(tmp_path / 'dream-agents.json'))
    server = StudioServer(EventBus(), on_control=lambda payload: None,
                          session={'provider': 'test', 'model': 'fixture', 'session_id': SESSION})
    url = await server.start()
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(args=['--disable-gpu'])
            page = await browser.new_page(viewport={'width': 1440, 'height': 1000})
            page.set_default_timeout(4000)
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.on('console', lambda message: errors.append(message.text) if message.type == 'error' else None)
            yield page, url.replace('/#', '/?companion=1#'), errors, tmp_path
            await browser.close()
    finally:
        await server.stop()


async def open_page(page, url, api=None):
    api = await (api or AgentsApi()).install(page)
    await page.goto(url)
    await expect(page.locator('#stat')).to_have_text('Ready')
    await page.locator('#dream-nav-agents').click()
    await expect(page.locator('#dream-agents-page')).to_be_visible()
    return api


def row(page, name):
    return page.locator('#ag-list .ag-item').filter(has=page.locator('strong', has_text=re.compile('^' + re.escape(name) + '$')))


async def test_the_agents_entry_opens_the_page_and_lists_the_saved_agents(studio):
    page, url, errors, _ = studio
    await open_page(page, url)
    order = await page.locator('#dream-nav button[id^="dream-nav-"]').evaluate_all('ns => ns.map(n => n.id)')
    assert order[order.index('dream-nav-chat') + 1] == 'dream-nav-agents'
    await expect(page.locator('#dream-nav-agents')).to_have_attribute('aria-current', 'page')
    await expect(page.locator('#dream-agents-page h1')).to_have_text('Agents')
    assert await page.locator('#ag-list .ag-item strong').all_text_contents() == [
        'Planner', 'Software engineer', 'Verifier', 'Adversarial reviewer', 'Researcher', 'Designer', 'General purpose',
        'Release notes writer']
    await expect(page.locator('#ag-list .ag-tag:visible', has_text='Ready-made')).to_have_count(7)
    await expect(row(page, 'Release notes writer').locator('.ag-tag:visible')).to_have_count(0)
    await expect(row(page, 'Verifier').locator('.ag-item-about')).to_have_text(
        'Check one piece of work against its written acceptance checks and return PASS or FAIL with evidence.')
    # The first agent is open; another opens with its own settings, in the stated order of fields.
    await expect(row(page, 'Planner')).to_have_attribute('aria-current', 'true')
    await row(page, 'Release notes writer').click()
    await expect(row(page, 'Release notes writer')).to_have_attribute('aria-current', 'true')
    await expect(row(page, 'Planner')).not_to_have_attribute('aria-current', 'true')
    form = page.locator('#ag-editor')
    await expect(form.get_by_label('Name', exact=True)).to_have_value('Release notes writer')
    await expect(form.get_by_label('Use it for', exact=True)).to_have_value(OWN['description'])
    await expect(form.get_by_label('Use it for', exact=True)).to_have_attribute('placeholder', 'What this agent is for, in one line')
    await expect(form.get_by_label('Instructions', exact=True)).to_have_value(OWN['instructions'])
    await expect(page.locator('#ag-counter')).to_have_text('%d / 16,000' % len(OWN['instructions']))
    await expect(form.get_by_role('radio', name='Choose a model', exact=True)).to_be_checked()
    await expect(form.locator('.ag-provider-pill[data-provider="anthropic"]')).to_have_attribute('aria-pressed', 'true')
    await expect(form.get_by_role('combobox', name='Model', exact=True)).to_have_value('claude-fixture-large')
    await expect(form.get_by_label('Effort', exact=True)).to_have_value('high')
    await expect(form.get_by_label('Access', exact=True)).to_have_value('plan')
    assert await form.get_by_label('Access', exact=True).locator('option').all_text_contents() == [
        'Same as the conversation', 'Read only', 'Ask before changes', 'May edit files', 'Full auto']
    # Read only is stricter than it sounds, and the page says so while it is chosen
    await expect(page.locator('#ag-access-note')).to_have_text(
        'Read only: it can read and search, but cannot run any command or test. '
        'An agent can never do more than the conversation it runs in.')
    await form.get_by_label('Access', exact=True).select_option('ask')
    await expect(page.locator('#ag-access-note')).to_have_text('An agent can never do more than the conversation it runs in.')
    await form.get_by_label('Access', exact=True).select_option('plan')
    switches = form.get_by_role('switch')
    assert await switches.evaluate_all('ns => ns.map(n => [n.getAttribute("aria-label"), n.getAttribute("aria-checked")])') == [
        ['Internet', 'true'], ['Shell commands', 'true'], ['Edit files', 'true'], ['Its own computer', 'false'],
        ['Images and media', 'true'], ['Connected apps', 'true']]
    assert await page.locator('#ag-skills .ag-chip span').all_text_contents() == ['code-review']
    labels = await form.locator('.ag-row > .ag-label').all_text_contents()
    assert labels == ['Name', 'Use it for', 'Instructions', 'Model', 'Access', 'Tools', 'Skills', 'Try it']
    assert await form.locator('.ag-actions').evaluate(
        'n => n.previousElementSibling.textContent.includes("Skills") && n.nextElementSibling.textContent.includes("Try it")')
    # A ready-made agent runs on the main conversation's model and has no skills chosen.
    await row(page, 'Verifier').click()
    await expect(form.get_by_role('radio', name='Same as the main conversation', exact=True)).to_be_checked()
    await expect(form.locator('.ag-chooser')).to_be_hidden()
    await expect(page.locator('#ag-skills-empty')).to_have_text('No skills. The agent can still find skills by itself.')
    await expect(form.get_by_role('button', name='Reset to default', exact=True)).to_be_visible()
    await expect(form.get_by_role('button', name='Delete', exact=True)).to_have_count(0)
    assert errors == []


async def test_editing_every_field_and_saving_posts_the_exact_agent(studio):
    page, url, errors, _ = studio
    api = await open_page(page, url)
    await row(page, 'Release notes writer').click()
    form = page.locator('#ag-editor')
    save = form.get_by_role('button', name='Save', exact=True)
    await expect(save).to_be_disabled()                      # nothing to save yet
    await form.get_by_label('Name', exact=True).fill('  Changelog writer ')
    await expect(save).to_be_enabled()
    await expect(row(page, 'Changelog writer').locator('.ag-tag:visible')).to_have_text('Edited')
    await form.get_by_label('Use it for', exact=True).fill('Write the changelog for a release.')
    await form.get_by_label('Instructions', exact=True).fill('Read the merged changes.\nWrite one line for each.')
    await expect(page.locator('#ag-counter')).to_have_text('49 / 16,000')
    await form.get_by_role('radio', name='Same as the main conversation', exact=True).check()
    await expect(form.locator('.ag-chooser')).to_be_hidden()
    await form.get_by_label('Access', exact=True).select_option(label='Ask before changes')
    shell = form.get_by_role('switch', name='Shell commands', exact=True)
    await shell.click()
    await expect(shell).to_have_attribute('aria-checked', 'false')
    await form.get_by_role('switch', name='Its own computer', exact=True).press('Space')        # back on, by keyboard
    search = form.get_by_role('combobox', name='Add a skill', exact=True)
    await search.fill('pdf')
    await expect(page.locator('#ag-skill-menu [role=option]')).to_have_text(['pdfRead, fill and make PDF files.'])
    await search.press('Enter')
    await expect(page.locator('#ag-skill-menu')).to_be_hidden()              # never left open over Save
    await search.press('ArrowDown')
    await expect(page.locator('#ag-skill-menu [role=option] strong')).to_have_text(
        ['dataviz', 'frontend-design', 'verification-before-completion'])    # chosen ones and the unusable name are left out
    await page.locator('#ag-skill-menu [role=option]', has_text='dataviz').click()
    assert await page.locator('#ag-skills .ag-chip span').all_text_contents() == ['code-review', 'pdf', 'dataviz']
    await form.get_by_role('button', name='Remove code-review', exact=True).click()
    places = [await page.locator(spot).bounding_box() for spot in ('#ag-save', '#ag-duplicate', '#ag-try-task')]
    await save.click()
    await expect(page.locator('#ag-status')).to_have_text('Saved')
    await expect(page.locator('#ag-status')).to_have_attribute('role', 'status')
    assert places == [await page.locator(spot).bounding_box() for spot in ('#ag-save', '#ag-duplicate', '#ag-try-task')]   # nothing moves
    assert api.posts == [{'action': 'save', 'revision': 7, 'definition': {
        'id': 'role-release-notes', 'name': 'Changelog writer', 'description': 'Write the changelog for a release.',
        'instructions': 'Read the merged changes.\nWrite one line for each.', 'provider': '', 'model': '', 'effort': None,
        'permission': 'ask', 'tools_off': ['shell'], 'skills': ['pdf', 'dataviz'], 'trigger': 'manual', 'mode': 'work'}}]
    await expect(save).to_be_disabled()
    await expect(row(page, 'Changelog writer').locator('.ag-tag:visible')).to_have_count(0)
    # A model of its own: provider, model and effort travel together, with the next revision.
    await form.get_by_role('radio', name='Choose a model', exact=True).check()
    await form.locator('.ag-provider-pill[data-provider="anthropic"]').click()
    await form.get_by_role('combobox', name='Model', exact=True).select_option('claude-fixture-small')
    await form.get_by_label('Effort', exact=True).select_option('medium')
    await save.click()
    await expect(page.locator('#ag-status')).to_have_text('Saved')
    assert api.posts[1]['revision'] == 8
    assert {key: api.posts[1]['definition'][key] for key in ('provider', 'model', 'effort')} == {
        'provider': 'anthropic', 'model': 'claude-fixture-small', 'effort': 'medium'}
    assert errors == []


async def test_new_agent_is_saved_without_an_id_and_duplicate_copies_an_agent(studio):
    page, url, errors, _ = studio
    api = await open_page(page, url)
    form = page.locator('#ag-editor')
    await page.get_by_role('button', name='New agent', exact=True).click()
    await expect(form.get_by_label('Name', exact=True)).to_be_focused()
    await expect(row(page, 'New agent').locator('.ag-tag:visible')).to_have_text('Not saved')
    await expect(form.get_by_role('radio', name='Same as the main conversation', exact=True)).to_be_checked()
    await expect(form.get_by_label('Access', exact=True)).to_have_value('')
    assert await form.get_by_role('switch').evaluate_all('ns => ns.every(n => n.getAttribute("aria-checked") === "true")')
    # A name and instructions are asked for in plain words before anything is sent.
    await form.get_by_role('button', name='Save', exact=True).click()
    await expect(page.locator('#ag-error')).to_have_text('Give the agent a name.')
    await form.get_by_label('Name', exact=True).fill('Log reader')
    await form.get_by_role('button', name='Save', exact=True).click()
    await expect(page.locator('#ag-error')).to_have_text('Write the instructions for this agent.')
    assert api.posts == []
    await form.get_by_label('Instructions', exact=True).fill('Read the newest log and say what failed.')
    await form.get_by_role('button', name='Save', exact=True).click()
    await expect(page.locator('#ag-status')).to_have_text('Saved')
    assert api.posts == [{'action': 'save', 'revision': 7, 'definition': {
        'name': 'Log reader', 'description': '', 'instructions': 'Read the newest log and say what failed.',
        'provider': '', 'model': '', 'effort': None, 'permission': '', 'tools_off': [], 'skills': [],
        'trigger': 'manual', 'mode': 'work'}}]
    await expect(row(page, 'Log reader')).to_have_attribute('aria-current', 'true')
    await expect(row(page, 'Log reader').locator('.ag-tag:visible')).to_have_count(0)
    await expect(form.get_by_role('button', name='Delete', exact=True)).to_be_visible()     # his own agent now
    # Duplicate: a new, unsaved copy with the same settings, named "<name> copy".
    await row(page, 'Verifier').click()
    await form.get_by_role('button', name='Duplicate', exact=True).click()
    await expect(form.get_by_label('Name', exact=True)).to_have_value('Verifier copy')
    await expect(row(page, 'Verifier copy').locator('.ag-tag:visible')).to_have_text('Not saved')
    await expect(row(page, 'Verifier')).to_have_count(1)
    await form.get_by_role('button', name='Save', exact=True).click()
    await expect(page.locator('#ag-status')).to_have_text('Saved')
    verifier = next(d for d in DEFAULTS if d['id'] == 'verifier')
    assert api.posts[1] == {'action': 'save', 'revision': 8, 'definition': {
        'name': 'Verifier copy', 'description': verifier['description'], 'instructions': verifier['instructions'],
        'provider': '', 'model': '', 'effort': None, 'permission': verifier['permission'],
        'tools_off': verifier['tools_off'], 'skills': [], 'trigger': 'manual', 'mode': 'work'}}
    assert verifier['tools_off'] == ['edit']         # its "Edit files" switch is off: a verifier runs, never edits
    # A new agent he does not want is discarded without asking Dream anything.
    await page.get_by_role('button', name='New agent', exact=True).click()
    await form.get_by_role('button', name='Discard', exact=True).click()
    await expect(row(page, 'New agent')).to_have_count(0)
    assert len(api.posts) == 2 and errors == []


async def test_delete_and_reset_ask_first_in_the_page_and_post_the_right_action(studio):
    page, url, errors, _ = studio
    api = await open_page(page, url)
    dialogs = []
    page.on('dialog', lambda dialog: dialogs.append(dialog.message))
    form = page.locator('#ag-editor')
    await row(page, 'Release notes writer').click()
    await form.get_by_role('button', name='Delete', exact=True).click()
    confirm = page.get_by_role('group', name='Delete "Release notes writer"? This cannot be undone.')
    await expect(confirm).to_be_visible()
    await expect(form.get_by_role('button', name='Save', exact=True)).to_be_hidden()
    await expect(confirm.get_by_role('button', name='Cancel', exact=True)).to_be_focused()
    await page.keyboard.press('Escape')
    await expect(confirm).to_be_hidden()
    assert api.posts == []
    await form.get_by_role('button', name='Delete', exact=True).click()
    await confirm.get_by_role('button', name='Delete', exact=True).click()
    await expect(page.locator('#ag-status')).to_have_text('Deleted')
    assert api.posts == [{'action': 'delete', 'revision': 7, 'id': 'role-release-notes'}]
    await expect(row(page, 'Release notes writer')).to_have_count(0)
    await expect(row(page, 'General purpose')).to_have_attribute('aria-current', 'true')      # the next one opens
    # A ready-made agent is put back to its default, never deleted from here.
    await row(page, 'Planner').click()
    await form.get_by_label('Instructions', exact=True).fill('Changed by the owner.')
    await form.get_by_role('button', name='Reset to default', exact=True).click()
    confirm = page.get_by_role('group', name='Put "Planner" back to how it came? Your changes to it are lost.')
    await confirm.get_by_role('button', name='Reset', exact=True).click()
    await expect(page.locator('#ag-status')).to_have_text('Back to the default')
    assert api.posts[1] == {'action': 'reset', 'revision': 8, 'id': 'planner'}
    await expect(form.get_by_label('Instructions', exact=True)).to_have_value(
        next(d for d in DEFAULTS if d['id'] == 'planner')['instructions'])
    await expect(row(page, 'Planner').locator('.ag-tag-edit:visible')).to_have_count(0)
    assert dialogs == [] and errors == []


async def test_a_refused_save_says_why_and_keeps_the_edit(studio):
    page, url, errors, _ = studio
    api = await open_page(page, url)
    form = page.locator('#ag-editor')
    await row(page, 'Release notes writer').click()
    await form.get_by_label('Name', exact=True).fill('Verifier')
    api.fail = 'Another saved agent already has this name; names are how agents are started'
    await form.get_by_role('button', name='Save', exact=True).click()
    alert = page.locator('#ag-error')
    await expect(alert).to_have_text(api.fail)
    await expect(alert).to_have_attribute('role', 'alert')
    await expect(form.get_by_label('Name', exact=True)).to_have_value('Verifier')
    await expect(form.get_by_role('button', name='Save', exact=True)).to_be_enabled()
    # The list changed elsewhere: the page reads it again by itself, so the next Save carries the new revision.
    api.fail, reads = 'Agent definitions changed; refresh before saving', api.reads
    api.state['revision'] = 12
    await form.get_by_role('button', name='Save', exact=True).click()
    await expect(alert).to_have_text('Agent definitions changed; refresh before saving The list has been read again: try once more.')
    assert api.reads == reads + 1
    api.fail = ''
    await form.get_by_label('Name', exact=True).fill('Changelog writer')
    await form.get_by_role('button', name='Save', exact=True).click()
    await expect(page.locator('#ag-status')).to_have_text('Saved')
    await expect(alert).to_have_text('')
    assert [post['revision'] for post in api.posts] == [7, 7, 12]
    assert not [e for e in errors if 'status of 400' not in e]


async def test_an_unsaved_edit_stays_with_its_agent(studio):
    page, url, errors, _ = studio
    api = await open_page(page, url)
    form = page.locator('#ag-editor')
    await row(page, 'Researcher').click()
    await form.get_by_label('Use it for', exact=True).fill('Find the facts and say where they came from.')
    await row(page, 'Designer').click()
    await expect(form.get_by_label('Name', exact=True)).to_have_value('Designer')
    await expect(row(page, 'Researcher').locator('.ag-tag-edit:visible')).to_have_text('Edited')
    await page.locator('#dream-nav-chat').click()                     # leaving the page keeps it too
    await expect(page.locator('#dream-agents-page')).to_be_hidden()
    await page.locator('#dream-nav-agents').click()
    await row(page, 'Researcher').click()
    await expect(form.get_by_label('Use it for', exact=True)).to_have_value('Find the facts and say where they came from.')
    await form.get_by_role('button', name='Discard changes', exact=True).click()
    await expect(form.get_by_label('Use it for', exact=True)).to_have_value(
        'Investigate questions, compare evidence, and produce sourced conclusions.')
    await expect(row(page, 'Researcher').locator('.ag-tag-edit:visible')).to_have_count(0)
    assert api.posts == [] and errors == []


async def test_an_agent_has_at_most_twelve_skills_and_the_last_one_can_be_removed(studio):
    page, url, errors, _ = studio
    names = ['skill-%02d' % number for number in range(1, 14)]
    state = status()
    state['definitions'][-1]['skills'] = names[:12]
    api = await open_page(page, url, AgentsApi(state, [(name, 'A fixture skill.') for name in names]))
    form = page.locator('#ag-editor')
    await row(page, 'Release notes writer').click()
    search = form.get_by_role('combobox', name='Add a skill', exact=True)
    await expect(page.locator('#ag-skills .ag-chip')).to_have_count(12)
    await expect(search).to_be_disabled()
    await expect(search).to_have_attribute('placeholder', 'An agent can have 12 skills at most')
    await form.get_by_role('button', name='Remove skill-03', exact=True).click()
    await expect(search).to_be_enabled()
    await expect(search).to_be_focused()
    await expect(page.locator('#ag-skill-menu')).to_be_hidden()          # arriving by focus does not open the list
    await search.fill('13')
    await search.press('Enter')
    await expect(page.locator('#ag-skills .ag-chip')).to_have_count(12)
    await expect(search).to_be_disabled()
    await form.get_by_role('button', name='Save', exact=True).click()
    await expect(page.locator('#ag-status')).to_have_text('Saved')
    assert api.posts[0]['definition']['skills'] == names[:2] + names[3:12] + ['skill-13']
    # The only skill of an agent, removed: the plain line comes back.
    await row(page, 'Planner').click()
    await search.click()
    await page.locator('#ag-skill-menu [role=option]').first.click()
    await expect(page.locator('#ag-skills-empty')).to_be_hidden()
    await form.get_by_role('button', name='Remove skill-01', exact=True).click()
    await expect(page.locator('#ag-skills-empty')).to_be_visible()
    await expect(page.locator('#ag-skills')).to_be_hidden()
    await expect(row(page, 'Planner').locator('.ag-tag-edit:visible')).to_have_count(0)      # back to what is saved
    assert errors == []


async def test_try_it_starts_the_saved_agent_and_waits_for_a_save_or_a_conversation(studio):
    page, url, errors, _ = studio
    api = await open_page(page, url)
    form = page.locator('#ag-editor')
    await row(page, 'Verifier').click()
    start = form.get_by_role('button', name='Start in this conversation', exact=True)
    await expect(start).to_be_enabled()
    await start.click()
    await expect(page.locator('#ag-try-error')).to_have_text('Write the task first.')
    await form.get_by_label('Try it', exact=True).fill('Check the release notes against the merged work.')
    await start.click()
    await expect(page.locator('#ag-try-note')).to_have_text('Started. It appears under Workspace tools, Dream Agents.')
    assert len(api.posts) == 1
    post = api.posts[0]
    assert re.fullmatch('[0-9a-f]{32}', post.pop('request_id'))
    assert post == {'action': 'launch_agent', 'id': 'verifier', 'session_id': SESSION,
                    'prompt': 'Check the release notes against the merged work.'}
    await expect(form.get_by_label('Try it', exact=True)).to_have_value('')
    # An edit that is not saved: the saved agent would not be the one on screen, so it waits.
    await form.get_by_label('Name', exact=True).fill('Strict verifier')
    await expect(start).to_be_disabled()
    await expect(page.locator('#ag-try-note')).to_have_text('Save first')
    await form.get_by_role('button', name='Discard changes', exact=True).click()
    await expect(start).to_be_enabled()
    # A refusal from Dream is said next to the button.
    api.fail = 'Stop or inspect the unconfirmed agent before starting another'
    await form.get_by_label('Try it', exact=True).fill('Again.')
    await start.click()
    await expect(page.locator('#ag-try-error')).to_have_text(api.fail)
    await expect(form.get_by_label('Try it', exact=True)).to_have_value('Again.')
    # No conversation open: nothing can be started.
    api.fail = ''
    api.state.update(available=False, session_id=None)
    await page.locator('#dream-nav-home').click()
    await page.locator('#dream-nav-agents').click()
    await expect(start).to_be_disabled()
    await expect(page.locator('#ag-try-note')).to_have_text('Open a conversation to start an agent.')
    assert len(api.posts) == 2
    assert not [e for e in errors if 'status of 400' not in e]


async def test_loading_problem_offers_retry_and_a_broken_agent_says_what_is_wrong(studio):
    page, url, errors, _ = studio
    api = AgentsApi(status(definition_problems={'researcher': 'The selected model does not support this effort. Choose provider default.'}))
    api.down = 'Agents are unavailable. Try again.'
    await open_page(page, url, api)
    await expect(page.locator('#ag-load-problem')).to_have_text('Agents are unavailable. Try again.')
    await expect(page.locator('#ag-editor')).to_be_hidden()
    api.down = ''
    await page.get_by_role('button', name='Retry', exact=True).click()
    await expect(page.locator('#ag-editor')).to_be_visible()
    await expect(page.locator('#ag-load-problem')).to_be_hidden()
    await expect(page.locator('#ag-problem')).to_be_hidden()
    await row(page, 'Researcher').click()
    await expect(page.locator('#ag-problem')).to_have_text('The selected model does not support this effort. Choose provider default.')
    assert await page.locator('#ag-problem').evaluate('n => n === n.parentElement.firstElementChild')
    assert not [e for e in errors if 'status of 503' not in e]


@pytest.mark.parametrize('width,height', [(2559, 1349), (1280, 800)])
async def test_the_page_holds_at_the_owners_window_and_at_1280(studio, width, height):
    page, url, errors, _ = studio
    await page.set_viewport_size({'width': width, 'height': height})
    await open_page(page, url)
    await row(page, 'Release notes writer').click()
    await expect(page.locator('#ag-editor .model-catalog-status')).to_contain_text('Provider catalog loaded.')
    facts = await page.evaluate("""() => {
      const page = document.querySelector('#dream-agents-page'), box = page.getBoundingClientRect();
      const inside = n => { const r = n.getBoundingClientRect(); return r.width === 0 || (r.left >= box.left - 0.5 && r.right <= box.right + 0.5); };
      const named = n => !!(n.getAttribute('aria-label') || n.getAttribute('aria-labelledby') || (n.labels && n.labels.length) || n.textContent.trim());
      const controls = [...page.querySelectorAll('button,input,select,textarea')].filter(n => n.offsetParent !== null);
      const side = document.querySelector('.ag-side').getBoundingClientRect(), main = document.querySelector('.ag-main');
      return {
        doc: document.documentElement.scrollWidth <= innerWidth, page: page.scrollWidth <= page.clientWidth + 1,
        main: main.scrollWidth <= main.clientWidth + 1, side: Math.round(side.width),
        outside: controls.filter(n => !inside(n)).map(n => n.id || n.className), unnamed: controls.filter(n => !named(n)).map(n => n.id || n.className),
        clipped: [...page.querySelectorAll('.ag-label,.ag-seg-item span,.ag-switch-text strong,.ag-buttons button,.ag-start,.ag-new')].filter(n => n.scrollWidth > n.clientWidth + 1).map(n => n.textContent),
        rows: [...page.querySelectorAll('.ag-row > .ag-label')].map(n => Math.round(n.getBoundingClientRect().left)),
        fields: [...page.querySelectorAll('.ag-row > .ag-control')].map(n => Math.round(n.getBoundingClientRect().left)),
        textarea: document.querySelector('#ag-instructions').rows, save: Math.round(document.querySelector('#ag-save').getBoundingClientRect().left),
      };
    }""")
    assert facts['doc'] and facts['page'] and facts['main'], facts
    assert facts['outside'] == [] and facts['unnamed'] == [] and facts['clipped'] == [], facts
    assert len(set(facts['rows'])) == 1 and len(set(facts['fields'])) == 1, facts       # one grid: labels in a column, fields in a column
    assert facts['save'] == facts['fields'][0] and facts['textarea'] >= 16, facts
    assert facts['side'] == (320 if width > 1400 else 280), facts
    # The focus ring is the pink of the rest of Dream, and Save is the one filled action.
    await page.locator('#ag-name').focus()
    await page.keyboard.press('Tab')
    assert await page.locator('#ag-about').evaluate('n => getComputedStyle(n).outlineColor') == 'rgb(240, 96, 158)'
    await page.locator('#ag-name').fill('Changed')
    assert await page.locator('#ag-save').evaluate('n => getComputedStyle(n).backgroundColor') == 'rgb(240, 96, 158)'
    assert await page.locator('#ag-duplicate').evaluate('n => getComputedStyle(n).backgroundColor') == 'rgba(0, 0, 0, 0)'
    assert errors == []


async def test_the_page_saves_through_dreams_own_endpoint(studio):
    """No stand-in for /api/dream-agents here: what the page posts is what the saved-agents store accepts."""
    page, url, errors, folder = studio
    await page.route('**/api/skills', lambda route: route.fulfill(json={
        'skills': [{'name': name, 'description': about} for name, about in SKILLS], 'warnings': [], 'notes': []}))
    await page.goto(url)
    await expect(page.locator('#stat')).to_have_text('Ready')
    await page.locator('#dream-nav-agents').click()
    await expect(page.locator('#ag-list .ag-item strong')).to_have_text([d['name'] for d in DEFAULTS])
    form = page.locator('#ag-editor')
    await page.get_by_role('button', name='New agent', exact=True).click()
    await form.get_by_label('Name', exact=True).fill('Log reader')
    await form.get_by_label('Use it for', exact=True).fill('Read the newest log and say what failed.')
    await form.get_by_label('Instructions', exact=True).fill('Open the newest log file. Report the first failure and its cause.')
    await form.get_by_label('Access', exact=True).select_option(label='Read only')
    await form.get_by_role('switch', name='Internet', exact=True).click()
    await form.get_by_role('combobox', name='Add a skill', exact=True).fill('code')
    await form.get_by_role('combobox', name='Add a skill', exact=True).press('Enter')
    await form.get_by_role('button', name='Save', exact=True).click()
    await expect(page.locator('#ag-status')).to_have_text('Saved')
    kept = json.loads((folder / 'dream-agents.json').read_text())
    saved = kept['definitions'][-1]
    assert saved.pop('id').startswith('role-') and kept['revision'] == 1
    assert saved == {'name': 'Log reader', 'provider': '', 'model': '', 'effort': None,
                     'instructions': 'Open the newest log file. Report the first failure and its cause.',
                     'trigger': 'manual', 'mode': 'work', 'builtin': False,
                     'description': 'Read the newest log and say what failed.', 'permission': 'plan',
                     'tools_off': ['internet'], 'skills': ['code-review']}
    await expect(row(page, 'Log reader')).to_have_attribute('aria-current', 'true')
    # The same name twice is refused by Dream, in its own words.
    await page.get_by_role('button', name='New agent', exact=True).click()
    await form.get_by_label('Name', exact=True).fill('log reader')
    await form.get_by_label('Instructions', exact=True).fill('Anything.')
    await form.get_by_role('button', name='Save', exact=True).click()
    await expect(page.locator('#ag-error')).to_have_text('Another saved agent already has this name; names are how agents are started')
    await form.get_by_role('button', name='Discard', exact=True).click()
    # Reset and Delete reach the store too.
    await row(page, 'Log reader').click()
    await form.get_by_role('button', name='Delete', exact=True).click()
    await page.locator('#ag-confirm-yes').click()
    await expect(page.locator('#ag-status')).to_have_text('Deleted')
    kept = json.loads((folder / 'dream-agents.json').read_text())
    assert [d['id'] for d in kept['definitions']] == [d['id'] for d in DEFAULTS] and kept['revision'] == 2
    assert not [e for e in errors if 'status of 400' not in e]


# --- what the phase 2 gate found --------------------------------------------------------------------------

async def test_what_the_gate_found_the_hidden_form_answers_to_no_other_pages_labels(studio):
    """The page's form is in every Studio page, hidden. Its provider group was labelled "Provider", so other
    pages' own "Provider" fields became ambiguous (five tests on two other pages failed)."""
    page, url, errors, _ = studio
    await AgentsApi().install(page)
    await page.goto(url)
    await expect(page.locator('#stat')).to_have_text('Ready')
    names = await page.locator('#dream-agents-page [aria-label]').evaluate_all('ns => ns.map(n => n.getAttribute("aria-label"))')
    assert 'Provider' not in names and "This agent's provider" in names
    assert await page.locator('#dream-agents-page').get_by_label('Provider', exact=True).count() == 0


@pytest.mark.parametrize('width', [1280, 2559])
async def test_what_the_gate_found_the_delete_question_wraps_and_never_scrolls_the_page_sideways(studio, width):
    page, url, errors, _ = studio
    await page.set_viewport_size({'width': width, 'height': 800 if width == 1280 else 1349})
    long = {**copy.deepcopy(OWN), 'id': 'role-long', 'name': 'A' + 'very long name ' * 5 + 'end', 'description': 'x'}
    assert len(long['name']) <= 80
    state = status()
    state['definitions'].append(long)
    await open_page(page, url, AgentsApi(state))
    form = page.locator('#ag-editor')
    for name, button in ((long['name'], 'Delete'), ('Adversarial reviewer', 'Reset to default')):
        await row(page, name).click()
        await form.get_by_role('button', name=button, exact=True).click()
        await expect(page.locator('#ag-confirm')).to_be_visible()
        facts = await page.evaluate("""() => { const main = document.querySelector('#dream-agents-page .ag-main'),
            box = document.querySelector('#ag-confirm').getBoundingClientRect(), edge = main.getBoundingClientRect();
            const buttons = [...document.querySelectorAll('#ag-confirm button')].map(b => b.getBoundingClientRect());
            return {scroll: main.scrollWidth - main.clientWidth, left: main.scrollLeft,
                    inside: buttons.every(b => b.left >= edge.left - 1 && b.right <= edge.right + 1 && b.width > 20),
                    wide: box.right <= edge.right + 1}; }""")
        assert facts == {'scroll': 0, 'left': 0, 'inside': True, 'wide': True}, (width, name, facts)
        await page.locator('#ag-confirm-no').click()
    assert errors == []


@pytest.mark.parametrize('size', [(1280, 800), (2559, 1349)])
async def test_what_the_gate_found_a_control_reached_by_keyboard_is_never_under_the_action_bar(studio, size):
    page, url, errors, _ = studio
    await page.set_viewport_size({'width': size[0], 'height': size[1]})
    await open_page(page, url)
    for name in ('Verifier', 'Release notes writer'):
        await row(page, name).click()
        await page.locator('#ag-name').focus()
        hidden = []
        for _ in range(40):
            await page.keyboard.press('Tab')
            await page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
            fact = await page.evaluate("""() => { const el = document.activeElement, bar = document.querySelector('#dream-agents-page .ag-actions');
                if (!el || !document.querySelector('#ag-editor').contains(el)) return null;
                if (bar.contains(el)) return {id: el.id || el.className, covered: 0};
                const r = el.getBoundingClientRect(), b = bar.getBoundingClientRect(), main = document.querySelector('#dream-agents-page .ag-main').getBoundingClientRect();
                const stuck = Math.abs(b.bottom - main.bottom) < 2;      // the bar is at the bottom edge, over the content
                const covered = stuck ? Math.max(0, Math.min(r.bottom, b.bottom) - Math.max(r.top, b.top)) : 0;
                const below = Math.max(0, r.bottom - main.bottom);       // or pushed off the bottom of the editor
                return {id: el.id || el.getAttribute('aria-label') || el.className, covered: Math.round(covered), below: Math.round(below), tall: Math.round(r.height)}; }""")
            if fact is None:
                break
            if fact.get('covered', 0) > 2 or fact.get('below', 0) > max(2, fact.get('tall', 0) - 120):
                hidden.append(fact)
        assert hidden == [], (size, name, hidden)
    # and the first row of the list shows its whole focus ring
    await row(page, 'Planner').focus()
    gap = await page.evaluate("""() => { const item = document.querySelector('#ag-list .ag-item').getBoundingClientRect(),
        list = document.querySelector('#ag-list').getBoundingClientRect(); return item.top - list.top; }""")
    assert gap >= 4, gap
    assert errors == []


async def test_what_the_gate_found_typing_while_a_save_is_on_its_way_is_kept(studio):
    page, url, errors, _ = studio
    api = AgentsApi()
    await api.install(page)

    async def slow(route):
        if route.request.method == 'POST':
            await asyncio.sleep(0.8)
        await api.agents(route)
    await page.route('**/api/dream-agents', slow)
    await page.goto(url)
    await expect(page.locator('#stat')).to_have_text('Ready')
    await page.locator('#dream-nav-agents').click()
    await row(page, 'Release notes writer').click()
    form = page.locator('#ag-editor')
    await form.get_by_label('Name', exact=True).fill('Release notes')
    await form.get_by_role('button', name='Save', exact=True).click()
    await form.get_by_label('Use it for', exact=True).fill('Typed while the save was on its way.')
    await expect(page.locator('#ag-status')).to_have_text('Saved. What you typed since is not saved yet.')
    await expect(form.get_by_label('Use it for', exact=True)).to_have_value('Typed while the save was on its way.')
    await expect(form.get_by_label('Name', exact=True)).to_have_value('Release notes')
    await expect(row(page, 'Release notes').locator('.ag-tag:visible')).to_have_text('Edited')
    await expect(form.get_by_role('button', name='Save', exact=True)).to_be_enabled()
    assert api.posts[0]['definition']['name'] == 'Release notes'
    assert api.posts[0]['definition']['description'] == OWN['description']        # what was sent is what was saved
    await form.get_by_role('button', name='Save', exact=True).click()
    await expect(page.locator('#ag-status')).to_have_text('Saved')
    assert api.posts[1]['definition']['description'] == 'Typed while the save was on its way.'
    assert errors == []


async def test_what_the_gate_found_a_dropped_connection_is_said_in_plain_words(studio):
    page, url, errors, _ = studio
    api = await open_page(page, url)
    await row(page, 'Release notes writer').click()
    form = page.locator('#ag-editor')
    await form.get_by_label('Name', exact=True).fill('Release notes')
    await page.unroute('**/api/dream-agents')
    await page.route('**/api/dream-agents', lambda route: route.abort())
    await form.get_by_role('button', name='Save', exact=True).click()
    await expect(page.locator('#ag-error')).to_have_text('Dream did not answer. Check that it is still running, then try again.')
    await expect(form.get_by_label('Name', exact=True)).to_have_value('Release notes')      # nothing is lost
    assert 'Failed to fetch' not in await page.locator('#dream-agents-page').inner_text()
    assert api.posts == []


# --- the phase 2 gate, second round -----------------------------------------------------------------------

async def _slow_saves(page, api, seconds=0.8):
    async def slow(route):
        if route.request.method == 'POST':
            await asyncio.sleep(seconds)
        await api.agents(route)
    await page.route('**/api/dream-agents', slow)


async def test_round_two_typing_during_a_save_is_kept_when_another_agent_is_opened_before_the_answer(studio):
    page, url, errors, _ = studio
    api = AgentsApi()
    await api.install(page)
    await _slow_saves(page, api)
    await page.goto(url)
    await expect(page.locator('#stat')).to_have_text('Ready')
    await page.locator('#dream-nav-agents').click()
    form = page.locator('#ag-editor')
    about = form.get_by_label('Use it for', exact=True)
    await row(page, 'Researcher').click()
    await about.fill('First text, saved.')
    await form.get_by_role('button', name='Save', exact=True).click()
    await about.fill('Second text, typed while the save was on its way.')
    await row(page, 'Designer').click()                         # before the answer
    await expect(row(page, 'Researcher').locator('.ag-tag:visible', has_text='Edited')).to_be_visible()
    await expect.poll(lambda: len(api.posts)).to_be(1) if hasattr(expect, 'poll') else await page.wait_for_timeout(1200)
    await page.wait_for_timeout(1200)                           # the answer has come
    assert api.posts[0]['definition']['description'] == 'First text, saved.'
    await expect(row(page, 'Researcher').locator('.ag-tag:visible', has_text='Edited')).to_be_visible()
    await row(page, 'Researcher').click()
    await expect(about).to_have_value('Second text, typed while the save was on its way.')
    await expect(form.get_by_role('button', name='Save', exact=True)).to_be_enabled()
    # a new agent the same way: one saved agent, and what was typed since is an edit of it
    await page.get_by_role('button', name='New agent', exact=True).click()
    await form.get_by_label('Name', exact=True).fill('Log reader')
    await form.get_by_label('Instructions', exact=True).fill('Read the newest log.')
    await form.get_by_role('button', name='Save', exact=True).click()
    await about.fill('Typed after Save on a new agent.')
    await row(page, 'Designer').click()
    await page.wait_for_timeout(1300)
    await expect(row(page, 'Log reader')).to_have_count(1)
    await expect(row(page, 'Log reader').locator('.ag-tag:visible', has_text='Edited')).to_be_visible()
    await row(page, 'Log reader').click()
    await expect(about).to_have_value('Typed after Save on a new agent.')
    assert [post['definition']['name'] for post in api.posts if post['action'] == 'save'] == ['Researcher', 'Log reader']
    assert errors == []


@pytest.mark.parametrize('size', [(1000, 700), (1280, 800), (390, 800)])
async def test_round_two_a_message_beside_the_buttons_keeps_a_readable_width(studio, size):
    page, url, errors, _ = studio
    await page.set_viewport_size({'width': size[0], 'height': size[1]})
    api = await open_page(page, url)
    await row(page, 'Researcher').click()
    form = page.locator('#ag-editor')
    await form.get_by_label('Use it for', exact=True).fill('Changed.')
    api.fail = ('An agent named "Researcher" exists already and the list changed while this was open; refresh Agents '
                'and try again with another name.')
    await form.get_by_role('button', name='Save', exact=True).click()
    await expect(page.locator('#ag-error')).to_contain_text('exists already')
    facts = await page.evaluate("""() => { const note = document.querySelector('#dream-agents-page .ag-notes').getBoundingClientRect(),
        bar = document.querySelector('#dream-agents-page .ag-actions').getBoundingClientRect(),
        page = document.querySelector('#dream-agents-page');
        return {note: Math.round(note.width), bar: Math.round(bar.height), sideways: page.scrollWidth - page.clientWidth,
                doc: document.documentElement.scrollWidth - document.documentElement.clientWidth}; }""")
    assert facts['note'] >= 200 and facts['bar'] <= 260 and facts['sideways'] <= 0 and facts['doc'] <= 0, (size, facts)
    await expect(form.get_by_label('Name', exact=True)).to_be_visible()
    assert errors == [] or all('400' in e for e in errors), errors


# --- the phase 2 gate, third round ------------------------------------------------------------------------

SPOTS = ('#ag-save', '#ag-duplicate', '#ag-delete', '#ag-try-task', '#dream-agents-page .ag-actions', '#ag-name')


async def _places(page):
    return [await page.locator(spot).bounding_box() for spot in SPOTS]


@pytest.mark.parametrize('size', [(1280, 800), (1440, 1000), (2559, 1349), (1000, 700)])
@pytest.mark.parametrize('name', ['Verifier', 'Release notes writer'])
async def test_round_three_no_message_moves_a_control(studio, size, name):
    """"Saved" took a row of its own at 1280 on a ready-made agent and the buttons jumped 26px. A message has its
    own strip above the bar now: saved, refused, or long, it moves nothing."""
    page, url, errors, _ = studio
    await page.set_viewport_size({'width': size[0], 'height': size[1]})
    api = await open_page(page, url)
    await row(page, name).click()
    form = page.locator('#ag-editor')
    about = form.get_by_label('Use it for', exact=True)
    await about.fill('Changed once.')
    before = await _places(page)
    await page.locator('#ag-save').click()
    await expect(page.locator('#ag-status')).to_have_text('Saved')
    after = await _places(page)
    assert [b['y'] for b in after] == [b['y'] for b in before] and after[4]['height'] == before[4]['height'], (size, name)
    assert after[:3] == before[:3], (size, name)                  # Save, Duplicate and Reset or Delete: not a pixel
    await about.fill('Changed twice.')                           # the message goes: still nothing moves
    assert [b['y'] for b in await _places(page)] == [b['y'] for b in before]
    api.fail = 'The list of agents changed while this was open, so nothing was saved; refresh Agents and try again. ' * 2
    await page.locator('#ag-save').click()
    await expect(page.locator('#ag-error')).to_contain_text('nothing was saved')
    refused = await _places(page)
    assert [b['y'] for b in refused] == [b['y'] for b in before] and refused[4]['height'] == before[4]['height']
    # and the message itself is readable and in its own place: wide, inside the bar, under the buttons, over nothing
    facts = await _message_facts(page)
    assert facts['wide'] >= 200 and facts['inside'] and facts['under'] and facts['covers'] == [], (size, name, facts)
    assert errors == [] or all('400' in e for e in errors), errors


# --- the phase 2 gate, fourth round -----------------------------------------------------------------------

async def _message_facts(page):
    """Where the message is, and every control of the editor that it lies over (there must be none)."""
    return await page.evaluate("""() => { const note = document.querySelector('#dream-agents-page .ag-notes'),
        n = note.getBoundingClientRect(), bar = document.querySelector('#dream-agents-page .ag-actions').getBoundingClientRect(),
        text = [...note.children].find(c => c.textContent).getBoundingClientRect(),
        buttons = [...document.querySelectorAll('#dream-agents-page .ag-actions button')].filter(b => getComputedStyle(b).visibility !== 'hidden' && b.offsetParent).map(b => b.getBoundingClientRect());
        const covers = [...document.querySelectorAll('#ag-editor :is(input,textarea,select,button,[role=switch])')]
          .filter(c => c.offsetParent && getComputedStyle(c).visibility !== 'hidden')
          .filter(c => !c.closest('.ag-actions'))
          .filter(c => { const r = c.getBoundingClientRect();
            const meets = box => r.bottom > box.top + 0.5 && r.top < box.bottom - 0.5 && r.right > box.left + 0.5 && r.left < box.right - 0.5;
            return meets(n) && !meets(bar); })       // over a control where the bar itself is not: never
          .map(c => c.id || c.getAttribute('aria-label') || c.textContent.trim().slice(0, 30));
        return {wide: Math.round(text.width), inside: n.top >= bar.top - 0.5 && n.bottom <= bar.bottom + 0.5,
                under: buttons.every(b => b.bottom <= n.top + 0.5), covers, tall: Math.round(n.height),
                scrolls: note.scrollHeight > note.clientHeight + 1}; }""")


@pytest.mark.parametrize('size', [(2559, 1349), (1280, 800), (1000, 700), (390, 800)])
async def test_round_four_a_message_lies_over_no_control_wherever_the_bar_is(studio, size):
    """The message floated above the bar and lay over the "Add a skill" field whenever the bar was at its natural
    place (always, at 2559x1349). Its place is inside the bar now, there whether or not anything is said."""
    page, url, errors, _ = studio
    await page.set_viewport_size({'width': size[0], 'height': size[1]})
    api = await open_page(page, url)
    await row(page, 'Verifier').click()
    form = page.locator('#ag-editor')
    skill = page.locator('#ag-skill-search')
    empty = await page.locator('#dream-agents-page .ag-actions').bounding_box()
    await form.get_by_label('Use it for', exact=True).fill('Changed.')
    for where in ('top', 'end'):                                  # the bar over scrolled content, and at its natural place
        await page.evaluate("""where => { for (const s of [document.querySelector('#dream-agents-page .ag-main'), document.querySelector('#dream-agents-page'), document.scrollingElement])
            if (s) s.scrollTop = where === 'end' ? s.scrollHeight : 0; }""", where)
        api.fail = 'The list of agents changed while this was open, so nothing was saved; refresh Agents and try again. ' * 3
        await page.locator('#ag-save').click()
        await expect(page.locator('#ag-error')).to_contain_text('nothing was saved')
        facts = await _message_facts(page)
        assert facts['covers'] == [] and facts['inside'] and facts['under'] and facts['tall'] <= 40, (size, where, facts)
        assert facts['wide'] >= 200 and facts['scrolls'], (size, where, facts)      # all of a long message can be read
        bar = await page.locator('#dream-agents-page .ag-actions').bounding_box()
        assert bar['height'] == empty['height'], (size, where)   # the same bar, message or not
        if where == 'end':
            # the field the strip used to cover: in view, on top, usable, and typing in it leaves the message alone
            await skill.scroll_into_view_if_needed()
            assert await skill.evaluate("""el => { const r = el.getBoundingClientRect();
                const top = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
                return top === el || el.contains(top); }"""), (size, 'the skills field is covered')
            await skill.click()
            await skill.fill('pdf')
            await expect(page.locator('#ag-skill-menu [role=option]').first).to_be_visible()
            await skill.press('Escape')
    assert errors == [] or all('400' in e for e in errors), errors


# --- after the hand-over ----------------------------------------------------------------------------------

async def test_the_chat_command_menu_lists_build_and_opens_the_agents_page(studio):
    """Neither was in the chat's "/" menu, so neither could be found from the chat."""
    page, url, errors, _ = studio
    await AgentsApi().install(page)
    await page.goto(url)
    await expect(page.locator('#stat')).to_have_text('Ready')
    commands = await page.evaluate("""async () => { const token = new URLSearchParams(location.hash.slice(1)).get('token') || '';
        return (await (await fetch('/api/commands', {headers: {'X-Dream-Token': token}})).json()).commands; }""")
    build = next(c for c in commands if c['name'] == 'build')
    assert build['kind'] == 'command' and build['insert'] == '/build ' and 'verifier' in build['description']
    agents = next(c for c in commands if c['name'] == 'Agents')
    assert agents == {'name': 'Agents', 'kind': 'workspace', 'description': 'Build and edit your saved agents.',
                      'action': 'navigate', 'view': 'agents'}
    names = [c['name'] for c in commands]
    assert names.index('build') < names.index('sandman') and names.index('Agents') < names.index('Skills')
    await page.locator('#input').fill('/agents')
    option = page.get_by_role('option').filter(has_text='Build and edit your saved agents.')
    await expect(option).to_be_visible()
    await option.click()
    await expect(page.locator('#dream-agents-page')).to_be_visible()
    await expect(page.locator('#dream-nav-agents')).to_have_attribute('aria-current', 'page')
    await expect(page.locator('#ag-list .ag-item')).to_have_count(8)
    assert errors == []
