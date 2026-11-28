"""The shipped editor recovers a real storage-lock rejection without losing drafts."""
from urllib.parse import urlsplit

from playwright.async_api import expect

from dream import config
from dream.gui import design_board as board_module
from dream.gui.design_board import DesignBoardStore
from test_design_board_integration import board_home, select_title, build as _build
from test_design_board_lock_contention import held

build = _build


def save_response(response):
    request = response.request
    return (urlsplit(response.url).path == '/api/design-board'
            and request.method == 'POST'
            and request.post_data_json.get('action') == 'save')


async def test_busy_autosave_retains_latest_draft_and_explicit_retry_commits_once(
        build, tmp_path, monkeypatch):
    scripted, page, prompts, errors = build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    monkeypatch.setattr(board_module, 'LOCK_WAIT_SECONDS', 0.08)
    store = DesignBoardStore(scripted.ws)
    initial = store.create('lucid', 0)['board']
    saved_bytes = store.path.read_bytes()
    await board_home(page)
    await select_title(page)
    responses = []
    page.on('response', lambda response: responses.append(response) if save_response(response) else None)
    text = page.get_by_label('Text', exact=True)
    title = page.locator('[data-node-id="agent-1-title"]')
    alert = page.locator('.db-alert')
    retry = alert.get_by_role('button', name='Retry save', exact=True)

    # Another process owns only this fixture's private board lock. The browser
    # reaches the real HTTP endpoint and its real bounded flock failure path.
    with held(store.root / store._lock_name):
        async with page.expect_response(save_response) as rejected:
            await text.fill('Keep my unsaved card title')
            await text.press('Tab')
        response = await rejected.value
        assert response.status == 503
        assert response.headers['retry-after'] == '1'
        assert 'busy' in (await response.json())['error'].lower()
        await expect(alert).to_be_visible()
        await expect(alert).to_contain_text('Your draft remains here')
        await expect(retry).to_be_enabled()
        await expect(text).to_have_value('Keep my unsaved card title')
        await expect(title).to_have_text('Keep my unsaved card title')
        assert store.path.read_bytes() == saved_bytes

        # Further editing after failure must keep the latest draft, without an
        # automatic retry storm or replay when storage becomes available again.
        await text.fill('Latest title after the busy response')
        await text.press('Tab')
        await page.wait_for_timeout(450)
        assert len(responses) == 1
        assert store.path.read_bytes() == saved_bytes

    async with page.expect_response(save_response) as recovered:
        await retry.click()
    response = await recovered.value
    assert response.status == 200
    await expect(page.locator('.db-status')).to_have_text('All changes saved')
    await expect(alert).not_to_be_visible()
    await expect(title).to_have_text('Latest title after the busy response')
    state = store.state()['board']
    assert state['revision'] == initial['revision'] + 1
    assert state['artboards'][0]['children'][0]['children'][1]['text'] == 'Latest title after the busy response'
    await page.wait_for_timeout(450)
    assert [response.status for response in responses] == [503, 200]
    assert store.state()['board'] == state
    assert prompts == [] and errors == []
