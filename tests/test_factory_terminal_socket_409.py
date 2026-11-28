"""Retained terminal snapshots have process-generation identity, not task authority."""
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from dream.gui.deepsleep import Node, layout


@pytest.fixture
def socket_server(monkeypatch):
    monkeypatch.delenv('DREAM_DEEPSLEEP_NODE_ID', raising=False)
    node = Node('terminal', 'codex', '', 'Fixture', layout({}), state='ready',
                output='Retained output', launch_generation=7)
    inputs = []
    def input_packet(n, value):
        inputs.append(value)
        # Finish the fixture socket even on the old, unsafe dispatch path.
        raise ValueError('Fixture input reached its process')
    board = SimpleNamespace(node=lambda _: node, input=input_packet,
                            resize=lambda *args: None)
    server = StudioServer(EventBus())
    server._deepsleep = board
    return server, node, inputs


def attach(client, server):
    return client.websocket_connect('ws://127.0.0.1/ws/deepsleep/terminal', headers={'origin': 'http://127.0.0.1'})


def hello(ws, server):
    ws.send_json({'token': server.token})
    return ws.receive_json(), ws.receive_json()


def test_snapshot_marker_covers_reload_and_resets_with_process_generation(socket_server):
    server, node, _ = socket_server
    with TestClient(server.app, base_url='http://127.0.0.1') as client:
        with attach(client, server) as ws:
            state, output = hello(ws, server)
            assert state['snapshot_pending'] is True
            assert output['data'] == 'Retained output' and output['snapshot'] is True
            assert output['reattach'] is False and output['launch_generation'] == 7
            assert output['segments'] == [{'sequence': 0, 'data': 'Retained output'}]
        with attach(client, server) as ws:
            assert hello(ws, server)[1]['reattach'] is True
        node.launch_generation = 8
        node.output = ''
        with attach(client, server) as ws:
            output = hello(ws, server)[1]
            assert output['data'] == '' and output['snapshot'] is True and output['reattach'] is False


def test_old_socket_never_delivers_input_to_replacement_process(socket_server):
    server, node, inputs = socket_server
    with TestClient(server.app, base_url='http://127.0.0.1') as client:
        with attach(client, server) as ws:
            hello(ws, server)
            node.launch_generation += 1
            ws.send_json({'type': 'input', 'data': 'old prompt\n'})
            with pytest.raises(WebSocketDisconnect):
                ws.receive_json()
    assert inputs == []


def test_retained_output_has_stable_segments_and_bounded_reply_identity(monkeypatch):
    from dream.gui import deepsleep
    monkeypatch.setattr(deepsleep, 'TERMINAL_LIMIT', 12)
    node = Node('terminal', 'codex', '', 'Fixture', layout({}), launch_generation=7)
    first = node.record_output('old\x1b[6n')
    assert first['sequence'] == 1 and first['launch_generation'] == 7
    assert node.claim_terminal_reply(1, 0) is True
    assert node.claim_terminal_reply(1, 0) is False
    second = node.record_output('offline\x1b[6n')
    assert second['sequence'] == 2
    assert node.terminal_snapshot() == [{'sequence': 2, 'data': 'offline\x1b[6n'}]
    assert node.output == 'offline\x1b[6n' and node.terminal_output_truncated
    with pytest.raises(ValueError, match='retained'):
        node.claim_terminal_reply(1, 1)
    assert node.claim_terminal_reply(2, 0) is True


@pytest.mark.parametrize('uncertain_write', [False, True])
def test_terminal_query_reply_is_deduplicated_before_pty_dispatch(socket_server, uncertain_write):
    import threading
    server, node, _ = socket_server
    node.record_output('\x1b[6n')
    received, fenced = [], threading.Event()
    def dispatch(n, data):
        received.append(data)
        if uncertain_write:
            raise ValueError('Fixture write result is uncertain')
    server._deepsleep.input = dispatch
    server._deepsleep.resize = lambda *args: fenced.set()
    reply = {'type': 'terminal_reply', 'launch_generation': 7,
             'sequence': 1, 'ordinal': 0, 'data': '\x1b[1;1R'}
    with TestClient(server.app, base_url='http://127.0.0.1') as client:
        with attach(client, server) as ws:
            hello(ws, server)
            ws.send_json(reply)
            if uncertain_write:
                with pytest.raises(WebSocketDisconnect):
                    ws.receive_json()
            else:
                ws.send_json(reply)
                ws.send_json({'type': 'resize', 'cols': 80, 'rows': 24})
                assert fenced.wait(2)
        with attach(client, server) as ws:
            hello(ws, server)
            fenced.clear()
            ws.send_json(reply)
            ws.send_json({'type': 'resize', 'cols': 80, 'rows': 24})
            assert fenced.wait(2)
    assert received == ['\x1b[1;1R']
