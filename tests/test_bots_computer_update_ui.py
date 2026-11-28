"""Explicit computer replacement journeys against a fake API, never real Docker."""
import pytest
from playwright.async_api import expect

from test_bots_computer_ui import computer_page as computer_page
from test_bots_host import setup as setup
from test_bots_live import live as live
from test_bots_look import browser as browser

OLD = 'sha256:' + 'a' * 64
NEW = 'sha256:' + 'b' * 64
ACK = 'I understand: home files and browser profiles are kept; other files and installed software inside this bot desktop are replaced.'
STOP = 'Stop this computer and close its apps. Unsaved work may be lost.'


@pytest.fixture
async def update_page(computer_page):
    page = computer_page
    page.update_status = dict(exists=True, running=False, mode='normal', mode_revision=3,
                             human_control=False, image_id=OLD, available_image_id=NEW,
                             image_update_available=True, update_pending=False)
    page.update_calls = []
    page.update_error = None
    page.stop_error = None
    page.status_error_after_update = False
    page.update_completed = False

    async def serve(route):
        if route.request.method != 'POST':
            return await route.fallback()
        value = route.request.post_data_json
        op = value['op']
        if op == 'status':
            if page.update_completed and page.status_error_after_update:
                return await route.fulfill(status=503, json={'error': 'Status temporarily unavailable.'})
            return await route.fulfill(json=page.update_status)
        if op == 'start':
            page.update_status['running'] = True
        if op == 'session' and page.update_status['update_pending']:
            return await route.fulfill(status=409, json={'error': 'Computer update needs inspection.'})
        if op == 'stop':
            page.update_calls.append(value)
            if page.stop_error:
                return await route.fulfill(status=409, json={'error': page.stop_error})
            page.update_status['running'] = False
            return await route.fulfill(json={'state': 'stopped'})
        if op == 'update':
            page.update_calls.append(value)
            if page.update_error:
                return await route.fulfill(status=409, json={'error': page.update_error})
            assert value == dict(op='update', expected_revision=3, expected_image_id=OLD,
                                 expected_available_image_id=NEW, acknowledge_disposable_state=True)
            page.update_status.update(image_id=NEW, image_update_available=False)
            page.update_completed = True
            # A real replacement receipt does not say who has control: the page checks the status separately.
            receipt = {key: value for key, value in page.update_status.items() if key != 'human_control'}
            return await route.fulfill(json=dict(receipt, updated=True))
        await route.fallback()

    await page.route('**/api/computer/**', serve)
    await reload_status(page)
    return page


async def reload_status(page):
    # Hide/show checks status without starting or replacing the computer.
    dialog = page.get_by_role('dialog', name='Desktop version', exact=True)
    if await dialog.count():
        await dialog.get_by_role('button', name='Close', exact=True).click()
    await page.get_by_role('tab', name='Instructions', exact=True).click()
    await page.get_by_role('tab', name='Overview', exact=True).click()
    await page.get_by_role('button', name='Desktop version', exact=True).click()
    await expect(dialog).to_be_visible()


async def test_update_requires_explicit_ack_and_keeps_computer_stopped(update_page):
    page = update_page
    await expect(page.get_by_text('It does not update your PC or connect to a cloud server.', exact=False)).to_be_visible()
    await expect(page.get_by_text('Files and software outside that home folder are replaced.', exact=False)).to_be_visible()
    update = page.get_by_role('button', name='Update bot desktop', exact=True)
    await expect(update).to_be_disabled()
    assert not page.update_calls
    await page.get_by_role('checkbox', name=ACK, exact=True).check()
    await update.click()
    await expect(page.get_by_text('Computer updated. Home files and browser profiles were kept. Wake when ready.', exact=True)).to_be_visible()
    await expect(page.locator('button[aria-label="Wake computer"]')).to_be_enabled()
    assert [c['op'] for c in page.update_calls] == ['update']
    assert not any(c['op'] == 'start' for c in page.computer_calls)


@pytest.mark.parametrize('status_fails', [False, True])
async def test_update_receipt_then_status_check_never_replays_the_update(update_page, status_fails):
    page = update_page
    page.status_error_after_update = status_fails
    await page.get_by_role('checkbox', name=ACK, exact=True).check()
    await page.get_by_role('button', name='Update bot desktop', exact=True).click()
    if status_fails:
        await expect(page.get_by_role('dialog').get_by_text('Update completed, but computer status could not be checked.', exact=False)).to_be_visible()
        await expect(page.get_by_text('Computer updated. Home files and browser profiles were kept.', exact=True)).to_be_visible()
        page.status_error_after_update = False
        await page.get_by_role('button', name='Check computer status', exact=True).click()
    else:
        await expect(page.get_by_text('Computer updated. Home files and browser profiles were kept. Wake when ready.', exact=True)).to_be_visible()
    await expect(page.locator('button[aria-label="Wake computer"]')).to_be_enabled()
    await expect(page.get_by_role('button', name='Update bot desktop', exact=True)).not_to_be_visible()
    await page.get_by_role('dialog').get_by_role('button', name='Close', exact=True).click()
    await expect(page.get_by_role('dialog')).to_have_count(0)
    await expect(page.get_by_role('button', name='Desktop version', exact=True)).to_be_enabled()
    assert [c['op'] for c in page.update_calls] == ['update']
    assert not any(c['op'] == 'start' for c in page.computer_calls)


@pytest.mark.parametrize('error', ['Computer changed. Reload before updating.', 'Update failed; inspect the computer before retrying.'])
async def test_update_failure_never_replays_and_requires_new_ack(update_page, error):
    page = update_page
    page.update_error = error
    await page.get_by_role('checkbox', name=ACK, exact=True).check()
    await page.get_by_role('button', name='Update bot desktop', exact=True).click()
    await expect(page.get_by_role('dialog').get_by_text(error, exact=True)).to_be_visible()
    await page.get_by_role('button', name='Check computer status', exact=True).click()
    await expect(page.get_by_role('checkbox', name=ACK, exact=True)).to_be_enabled()
    await expect(page.get_by_role('checkbox', name=ACK, exact=True)).not_to_be_checked()
    await expect(page.get_by_role('button', name='Update bot desktop', exact=True)).to_be_disabled()
    assert [c['op'] for c in page.update_calls] == ['update']


@pytest.mark.parametrize('available,pending', [(None, False), (False, False), (True, True)])
async def test_unavailable_or_pending_update_cannot_run(update_page, available, pending):
    page = update_page
    page.update_status.update(image_update_available=available, update_pending=pending)
    await reload_status(page)
    await expect(page.get_by_role('button', name='Update bot desktop', exact=True)).not_to_be_visible()
    wake = page.locator('button[aria-label="Wake computer"]')
    if pending:
        await expect(wake).to_be_disabled()
        await expect(page.get_by_text('Computer update needs inspection.', exact=False)).to_be_visible()
    else:
        await expect(wake).to_be_enabled()
    assert not page.update_calls


async def test_stale_image_requires_new_acknowledgement(update_page):
    page = update_page
    await page.get_by_role('checkbox', name=ACK, exact=True).check()
    page.update_status['available_image_id'] = 'sha256:' + 'c' * 64
    await page.get_by_role('button', name='Check computer status', exact=True).click()
    await expect(page.get_by_role('checkbox', name=ACK, exact=True)).not_to_be_checked()
    await expect(page.get_by_role('button', name='Update bot desktop', exact=True)).to_be_disabled()
    assert not page.update_calls


@pytest.mark.parametrize('field,value', [('image_id', None), ('available_image_id', 'invalid'), ('human_control', True)])
async def test_unverified_identity_or_control_blocks_update(update_page, field, value):
    page = update_page
    page.update_status[field] = value
    await page.get_by_role('button', name='Check computer status', exact=True).click()
    await expect(page.get_by_role('checkbox', name=ACK, exact=True)).to_be_disabled()
    await expect(page.get_by_role('button', name='Update bot desktop', exact=True)).to_be_disabled()
    assert not page.update_calls


async def test_stop_is_explicit_before_update_and_busy_refusal_is_visible(update_page):
    page = update_page
    await page.get_by_role('dialog').get_by_role('button', name='Close', exact=True).click()
    await page.get_by_role('button', name='Wake computer', exact=True).click()
    await page.get_by_role('button', name='Desktop version', exact=True).click()
    stop = page.get_by_role('button', name='Stop computer', exact=True)
    await expect(stop).to_be_disabled()
    await expect(page.get_by_role('button', name='Update bot desktop', exact=True)).to_be_disabled()
    page.stop_error = 'Stop the bot first. It is using its computer.'
    await page.get_by_role('checkbox', name=STOP, exact=True).check()
    await stop.click()
    await expect(page.get_by_role('dialog').get_by_text(page.stop_error, exact=True)).to_be_visible()
    assert page.update_status['running'] is True
    page.stop_error = None
    await page.get_by_role('checkbox', name=STOP, exact=True).check()
    await stop.click()
    await expect(page.locator('button[aria-label="Wake computer"]')).to_be_enabled()
    await expect(page.get_by_role('checkbox', name=ACK, exact=True)).to_be_enabled()
    assert [c['op'] for c in page.update_calls] == ['stop', 'stop']


async def test_pending_running_computer_can_be_stopped_without_clearing_pending(update_page):
    page = update_page
    page.update_status.update(running=True, update_pending=True)
    await page.get_by_role('button', name='Check computer status', exact=True).click()
    await expect(page.get_by_role('dialog').get_by_text('Computer update needs inspection.', exact=True)).to_be_visible()
    stop = page.get_by_role('button', name='Stop computer', exact=True)
    await expect(stop).to_be_disabled()
    await page.get_by_role('checkbox', name=STOP, exact=True).check()
    await stop.click()
    await expect(page.locator('button[aria-label="Wake computer"]')).to_be_disabled()
    await expect(page.get_by_role('button', name='Update bot desktop', exact=True)).not_to_be_visible()
    assert page.update_status['running'] is False
    assert page.update_status['update_pending'] is True
    assert page.update_calls == [{'op': 'stop'}]


@pytest.mark.parametrize('width,height', [(1440, 1000), (390, 844)])
async def test_update_dialog_fits_and_action_is_reachable(update_page, width, height):
    page = update_page
    await page.set_viewport_size({'width': width, 'height': height})
    await page.get_by_role('checkbox', name=ACK, exact=True).check()
    action = page.get_by_role('button', name='Update bot desktop', exact=True)
    await action.scroll_into_view_if_needed()
    bounds = await action.bounding_box()
    assert bounds and 0 <= bounds['x'] and bounds['x'] + bounds['width'] <= width
    assert 0 <= bounds['y'] and bounds['y'] + bounds['height'] <= height
    await page.screenshot(path=f'/tmp/dream-computer-update-{width}.png')
    await action.click()
    await expect(page.get_by_text('Computer updated. Home files and browser profiles were kept. Wake when ready.', exact=True)).to_be_visible()
