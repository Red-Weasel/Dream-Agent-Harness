import asyncio

import pytest

from dream.gui.deepsleep import ChildRefused, DeepSleep, Node, layout


@pytest.mark.parametrize(('failure', 'polled', 'changed', 'expected'), [
    (TimeoutError, 'completed', False, 'completed'),
    (ChildRefused, 'completed', False, 'completed'),
    (None, 'completed', True, 'completed'),
    (None, 'running', True, 'interrupted'),
    (None, 'running', False, 'running'),
])
async def test_late_ack_respects_polled_receipt(tmp_path, monkeypatch, failure, polled, changed, expected):
    entered, release = asyncio.Event(), asyncio.Event()
    forwarded = []

    def request(url, token, envelope):
        forwarded.append(envelope)
        return {'id': envelope['id'], 'state': 'queued'}

    async def transport(function, url, token, envelope, **kwargs):
        if envelope['target'] == 'source':
            entered.set()
            await release.wait()
            if failure is not None:
                raise failure('No acknowledgement')
            return {'id': envelope['id'], 'state': 'queued'}
        return function(url, token, envelope, **kwargs)

    monkeypatch.setattr('dream.gui.deepsleep.asyncio.to_thread', transport)
    board = DeepSleep(lambda: tmp_path, lambda: '', child_request=request)
    for key in ('source', 'next'):
        node = Node(key, 'codex', '', key, layout({}), state='ready')
        node.address = ('http://127.0.0.1:1', 'fixture-token')
        board.nodes[key] = node
    await board.action({'action': 'link', 'source': 'source', 'target': 'next', 'auto_forward': True})

    send = asyncio.create_task(board.send('source', 'first task', message_id='first'))
    receipt = {'id': 'first', 'state': polled, 'result': 'answer' if polled == 'completed' else ''}
    try:
        await asyncio.wait_for(entered.wait(), 1)
        await board._settle(board.nodes['source'], receipt)
        if changed:
            board.nodes['source'].launch_generation += 1
    finally:
        release.set()
        outcome = await send
    await board._settle(board.nodes['source'], receipt)

    assert outcome['state'] == expected
    assert board.receipts['first']['state'] == expected
    expected_forwards = [('next', 'answer')] if polled == 'completed' else []
    assert [(row['target'], row['prompt']) for row in forwarded] == expected_forwards
