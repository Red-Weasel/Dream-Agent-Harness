"""Two separate Studio boards on one temporary workspace, without a PTY or provider."""
import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from dream.gui.deepsleep import DeepSleep, LayoutChanged


def open_board(workspace):
    return DeepSleep(lambda: workspace, lambda: '')


@pytest.mark.parametrize('action', [
    {'action': 'layout', 'node': 'one', 'x': 400},
    {'action': 'rename', 'node': 'one', 'title': 'Stale'},
    {'action': 'unlink', 'id': 'wire'},
    {'action': 'close', 'node': 'one'},
    {'action': 'create', 'provider': 'codex', 'id': 'three'},
])
async def test_stale_action_reloads_and_retains_owned_process(tmp_path, action):
    first = open_board(tmp_path)
    for key in ('one', 'two'):
        first.nodes[key] = first._node_config({'id': key, 'provider': 'codex'})
    first.save()
    second = open_board(tmp_path)
    original = second.node('one')
    process = original.process = Mock(returncode=None)
    second.start = AsyncMock()
    second.close = AsyncMock()
    second.factory.terminal_removed = Mock()
    second.factory.blocks_legacy_link = Mock(return_value=True)
    first._link('one', 'two', True, 'wire')
    await first.action({'action': 'rename', 'node': 'one', 'title': 'First edit'})
    expected = first._path().read_bytes()
    with pytest.raises(LayoutChanged, match='another window'):
        await second.action(action)
    assert first._path().read_bytes() == expected
    assert second.node('one') is original and original.process is process
    assert original.title == 'First edit' and original.layout['x'] == 40
    assert second.links == first.links and set(second.nodes) == {'one', 'two'}
    second.start.assert_not_awaited()
    second.close.assert_not_awaited()
    second.factory.terminal_removed.assert_not_called()
    process.send_signal.assert_not_called()
    await second.action({'action': 'rename', 'node': 'one', 'title': 'Reviewed edit'})
    assert open_board(tmp_path).node('one').title == 'Reviewed edit'


async def test_close_reserves_layout_until_process_stops(tmp_path):
    first = open_board(tmp_path)
    first.nodes['one'] = first._node_config({'id': 'one', 'provider': 'codex'})
    first.save()
    second = open_board(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()

    async def stop(node):
        entered.set()
        await release.wait()
        node.state = 'exited'

    first.close = stop
    closing = asyncio.create_task(first.action({'action': 'close', 'node': 'one'}))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        with pytest.raises(ValueError, match='Another window'):
            await second.action({'action': 'rename', 'node': 'one', 'title': 'Too late'})
    finally:
        release.set()
        await closing
    with pytest.raises(LayoutChanged):
        await second.action({'action': 'rename', 'node': 'one', 'title': 'Still stale'})
    assert not second.nodes and not open_board(tmp_path).nodes
