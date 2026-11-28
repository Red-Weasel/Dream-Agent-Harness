"""Peer receipts retain their provenance and never settle an owner's message."""
from __future__ import annotations

import pytest
from playwright.async_api import expect

from test_nested_drawer import lanes
from test_nested_messages import accepted, held_control, row
from test_nested_view import open_nested, shot, studio  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [1440, 720])
async def test_peer_receipts_are_escaped_and_leave_owner_pending_alone(studio, width):
    async with studio(width=width) as s:
        page = await open_nested(s)
        lanes(s, 2, {})
        bodies = []
        replies = await held_control(s, bodies)
        win = page.locator('.nd-win[data-run-id="r-1"]')
        await win.get_by_label('Message 1 writer', exact=True).fill('Owner note')
        await win.get_by_role('button', name='Send to 1 writer', exact=True).click()
        await replies.put(accepted('r-1', 1))
        await expect(win.locator('.nd-say-wait')).to_have_text('1 waiting')

        text = 'Received peer message from <img src=x onerror=alert(1)>: "Finding A"'
        s.srv.bus.publish(row('r-1', 'peer_message_received', text))
        await expect(win.locator('.nd-headline')).to_have_text(text)
        await expect(win.locator('.nd-say-wait')).to_have_text('1 waiting')
        await page.locator('.nd-pips .nd-pip[data-run-id="r-1"]').click()
        peer = page.locator('#nd-detail .nd-e-peer')
        await expect(peer).to_have_count(1)
        await expect(peer.locator('.nd-badge')).to_have_text('Peer message')
        await expect(peer).to_contain_text(text)
        assert await peer.locator('img').count() == 0

        lost = 'Peer message from researcher not delivered: worker stopped before its next request.'
        s.srv.bus.publish(row('r-1', 'peer_message_undelivered', lost))
        await expect(peer).to_have_count(2)
        await expect(peer.nth(1)).to_contain_text(lost)
        await expect(win.locator('.nd-say-wait')).to_have_text('1 waiting')
        await expect(page.locator('#nd-detail .nd-state')).to_have_text('Working')
        await s.page.wait_for_function("document.getElementById('nd-drawer').getBoundingClientRect().right <= innerWidth + 1")
        geometry = await page.locator('#nd-drawer').evaluate('e => ({right:e.getBoundingClientRect().right, width:innerWidth})')
        assert geometry['right'] <= geometry['width'] + 1, geometry
        await shot(s.page, f'nested-peer-{width}.png')

        s.srv.bus.publish(row('r-1', 'message_received', 'Received your message: "Owner note"'))
        await expect(win.locator('.nd-say-wait')).to_have_text('')
        owner = page.locator('#nd-detail .nd-e-msg:not(.nd-e-peer)')
        await expect(owner.locator('.nd-badge')).to_have_text('Your message')
        assert s.errors == []


async def test_peer_receipt_before_owner_ack_does_not_reduce_owner_queue(studio):
    async with studio() as s:
        page = await open_nested(s)
        lanes(s, 1, {})
        replies = await held_control(s, [])
        win = page.locator('.nd-win[data-run-id="r-1"]')
        await win.get_by_label('Message 1 writer', exact=True).fill('Still waiting')
        await win.get_by_role('button', name='Send to 1 writer', exact=True).click()
        s.srv.bus.publish(row('r-1', 'peer_message_received', 'Received peer message from researcher.'))
        await expect(win.locator('.nd-headline')).to_contain_text('from researcher')
        await replies.put(accepted('r-1', 1))
        await expect(win.locator('.nd-say-wait')).to_have_text('1 waiting')
        s.srv.bus.publish(row('r-1', 'message_received', 'Received your message.'))
        await expect(win.locator('.nd-say-wait')).to_have_text('')
        assert s.errors == []
