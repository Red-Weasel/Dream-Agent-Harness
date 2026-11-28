"""DREAM-446 / DREAM-447 in the page: working or idle is always in view, attached pictures show as thumbnails,
and on a Claude conversation the message box sends live while Claude works and says when it has read it."""
import base64

from playwright.async_api import expect

from dream.core.backends.base import Event
from test_desktop_chat import chat as _chat

chat = _chat
PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==')


async def test_working_or_idle_is_always_shown_by_the_message_box(chat):
    srv, page, _, _ = chat
    live = page.locator('#cw-live')
    await expect(live).to_have_text('Idle · waiting for your message')
    srv.bus.publish(Event('turn_start', {}))
    await expect(live).to_contain_text('Working')
    await expect(live).to_have_attribute('data-state', 'working')
    srv.bus.publish(Event('tool_use', {'id': 't1', 'name': 'run_bash', 'input': {'command': 'make'}}))
    await expect(live).to_contain_text('Using run_bash')
    box, composer = await live.bounding_box(), await page.locator('.composer').bounding_box()
    assert box and composer and box['y'] < composer['y'] and composer['y'] - box['y'] < 80     # right above the box
    srv.bus.publish(Event('result', {}))
    await expect(live).to_have_text('Idle · waiting for your message')


async def test_sent_message_shows_its_pictures_and_keeps_its_words(chat):
    srv, page, _, _ = chat
    await page.route('**/api/download**', lambda route: route.fulfill(body=PNG, content_type='image/png'))
    srv.bus.publish(Event('user', 'look at this\n\nAttached files: shot one.png, notes.txt'))
    bubble = page.locator('#stream .msg.you .body').last
    await expect(bubble).to_have_text('look at this\n\nAttached files: shot one.png, notes.txt')
    await expect(bubble.locator('img.attachment-thumb')).to_have_count(1)
    await expect(bubble.locator('img.attachment-thumb')).to_be_visible()
    assert (await bubble.locator('img.attachment-thumb').get_attribute('src')).startswith('blob:')


async def test_picked_picture_shows_a_thumbnail_before_sending(chat):
    _, page, _, _ = chat
    await page.route('**/api/upload**', lambda route: route.fulfill(json={
        'id': 'file-1', 'name': 'shot.png', 'size': len(PNG), 'path': 'uploads/shot.png'}))
    await page.locator('#file-input').set_input_files({'name': 'shot.png', 'mimeType': 'image/png', 'buffer': PNG})
    chip = page.locator('#attachments .attachment')
    await expect(chip.locator('.attachment-state')).to_have_text('Ready')
    await expect(chip.locator('img.attachment-thumb')).to_be_visible()
    await page.locator('#file-input').set_input_files({'name': 'notes.txt', 'mimeType': 'text/plain', 'buffer': b'x'})
    await expect(page.locator('#attachments .attachment')).to_have_count(2)
    await expect(page.locator('#attachments img.attachment-thumb')).to_have_count(1)


async def test_claude_conversation_sends_live_while_working_and_says_when_read(chat):
    srv, page, prompts, _ = chat
    srv.bus.publish(Event('turn_start', {}))
    await expect(page.locator('#send')).to_have_text('Queue')          # other backends: unchanged
    srv.bus.publish(Event('result', {}))
    await page.evaluate("window.DREAM_SESSION = {...window.DREAM_SESSION, provider: 'anthropic'}")
    srv.bus.publish(Event('turn_start', {}))
    await expect(page.locator('#send')).to_have_text('Send')
    await expect(page.locator('#steer')).to_be_hidden()
    bodies = []

    async def prompt(route):
        bodies.append(route.request.post_data_json)
        await route.fulfill(json={'ok': True, 'steering': {
            'id': bodies[-1].get('steering_id'), 'status': 'pending',
            'say': 'Sent. Claude reads it as soon as its current step finishes.'}})
    await page.route('**/api/prompt', prompt)
    await page.locator('#input').fill('did you check the logs?')
    await page.locator('#input').press('Enter')
    await expect(page.locator('#stream')).to_contain_text('Sent. Claude reads it as soon as its current step finishes.')
    assert len(bodies) == 1 and bodies[0]['delivery'] == 'steer' and bodies[0]['prompt'] == 'did you check the logs?'
    assert len(bodies[0]['steering_id']) == 32 and bodies[0].get('steering_target') is None
    await expect(page.locator('#input')).to_have_value('')
    srv.bus.publish(Event('steering', {'id': bodies[0]['steering_id'], 'status': 'submitted',
                                       'say': 'Claude has read your message.'}))
    await expect(page.locator('#stream')).to_contain_text('Claude has read your message.')
    assert not prompts
