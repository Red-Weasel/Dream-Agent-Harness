"""A provider's light from its own terminal (the owner, 2026-10-11; restored as DREAM-684, hardened as DREAM-688): a
CLI such as Antigravity has no sign-in status command, so its header light turns green when one of its Factory
terminals has reached Dream through its own tools (the board or a link), or completed a request, within the last
fifteen minutes: an agent running there proves the account works. It is a separate fact beside `status`, which stays
Dream's own sign-in."""
import asyncio
import time
import uuid

from starlette.testclient import TestClient

from dream.gui.bus import EventBus
from dream.gui.deepsleep import ID, Node, layout
from dream.gui.server import StudioServer


def server(tmp_path, monkeypatch):
    from dream import config
    monkeypatch.setattr(config, 'MEMORY_DIR', tmp_path / 'memory')
    (tmp_path / 'ws').mkdir()
    srv = StudioServer(EventBus(), session={'workspace': str(tmp_path / 'ws'), 'session_id': 's1'})
    pane = Node('gem1', 'antigravity', '', 'Gemini', layout({}), state='ready', profile='native')
    srv._board().nodes['gem1'] = pane
    return srv, pane


def rows(client, srv):
    found = client.get('/api/accounts', headers={'X-Dream-Token': srv.token}).json()['accounts']
    assert found and all(row['status'] != 'signed_in' for row in found)      # no Dream sign-in here: status is untouched
    return {('antigravity' if row['provider'] == 'gemini' else row['provider']): row for row in found}


def working(client, srv):
    by_row = {key: (row.get('terminal') or {}).get('working') is True for key, row in rows(client, srv).items()}
    light = client.get('/api/accounts/terminals', headers={'X-Dream-Token': srv.token}).json()['terminals']
    assert {key for key, on in by_row.items() if on} == set(light)           # the light read agrees with the full one
    return by_row


def test_a_gemini_pane_that_used_its_tools_turns_the_light_green(tmp_path, monkeypatch):
    srv, pane = server(tmp_path, monkeypatch)
    with TestClient(srv.app, base_url='http://127.0.0.1') as client:
        assert working(client, srv)['antigravity'] is False                      # running, but no proof yet
        reply = client.post('/api/deepsleep/bridge', headers={'X-Dream-Token': pane.bridge_token}, json={'operation': 'list'})
        assert reply.status_code == 200
        assert working(client, srv)['antigravity'] is True
        assert working(client, srv)['grok'] is False                             # only that provider's light
        proof = rows(client, srv)['antigravity']['terminal']
        assert 890 <= proof['expires_in'] <= 900 and 'Factory terminal' in proof['detail']
        pane.tools_used_at = time.monotonic() - 600                              # ten minutes on: five left
        assert 295 <= rows(client, srv)['antigravity']['terminal']['expires_in'] <= 300
        pane.tools_used_at = time.monotonic() - 901                              # fifteen minutes on: amber again
        assert working(client, srv)['antigravity'] is False


def test_a_refused_key_proves_nothing(tmp_path, monkeypatch):
    srv, pane = server(tmp_path, monkeypatch)
    with TestClient(srv.app, base_url='http://127.0.0.1') as client:
        assert client.post('/api/deepsleep/bridge', headers={'X-Dream-Token': 'not-the-key-0123456789'},
                           json={'operation': 'list'}).status_code == 401
        assert working(client, srv)['antigravity'] is False


def test_a_computer_started_minutes_ago_proves_nothing(tmp_path, monkeypatch):
    """2026-10-12: the monotonic clock counts from boot. A pane that never used its tools held 0.0, and a completed
    receipt without its time counted as 0 -- so for fifteen minutes after boot both read as 'within the last fifteen
    minutes' and every light turned green (the full suite's first minutes after a restart)."""
    import types
    from dream.gui import server as server_module
    srv, pane = server(tmp_path, monkeypatch)
    clock = types.SimpleNamespace(**{name: getattr(time, name) for name in dir(time) if not name.startswith('_')})
    clock.monotonic = lambda: 120.0                                              # two minutes after boot
    monkeypatch.setattr(server_module, 'time', clock)
    with TestClient(srv.app, base_url='http://127.0.0.1') as client:
        assert working(client, srv)['antigravity'] is False                      # no tools used yet
        # completed by this provider, time unknown: it is the missing time, nothing else, that proves nothing
        srv._board().receipts['r1'] = {'state': 'completed', 'target': 'gem1', '_provider': 'antigravity'}
        assert working(client, srv)['antigravity'] is False
        srv._board().receipts['r1']['_completed_at'] = None
        assert working(client, srv)['antigravity'] is False
        srv._board().receipts['r2'] = {'state': 'completed', 'target': 'gem1', '_completed_at': 0.0,
                                       '_provider': 'antigravity'}              # a real time, two minutes ago
        assert working(client, srv)['antigravity'] is True


def settle(board, pane, state='completed'):
    """A prompt typed in the terminal, reported by the terminal's own host: the board's real settling."""
    key = uuid.uuid4().hex
    assert ID.fullmatch(key)
    asyncio.run(board._settle(pane, {'id': key, 'source': 'owner', 'target': pane.id, 'root_id': key, 'visited': [],
                                     'hops': 0, 'state': state, 'result': 'done'}))
    return board.receipts[key]


def test_a_request_the_terminal_really_completed_is_credited_to_its_provider_even_if_the_id_is_reused(tmp_path, monkeypatch):
    srv, pane = server(tmp_path, monkeypatch)
    board = srv._board()
    with TestClient(srv.app, base_url='http://127.0.0.1') as client:
        record = settle(board, pane)
        assert record['state'] == 'completed' and record['_provider'] == 'antigravity'      # stamped when it completed
        assert working(client, srv)['antigravity'] is True
        # the terminal is closed and its id is given to a Codex terminal within the fifteen minutes
        board.nodes['gem1'] = Node('gem1', 'codex', '', 'Codex', layout({}), state='ready', profile='native')
        lit = working(client, srv)
        assert lit['antigravity'] is True and lit['codex'] is False                 # Codex is not credited with it
        failed = settle(board, board.nodes['gem1'], state='failed')
        assert failed['state'] == 'failed' and working(client, srv)['codex'] is False    # a failed request proves nothing
        record['_completed_at'] = time.monotonic() - 901
        assert working(client, srv)['antigravity'] is False


def test_removing_a_terminal_does_not_erase_what_it_just_proved(tmp_path, monkeypatch):
    srv, pane = server(tmp_path, monkeypatch)
    board = srv._board()
    with TestClient(srv.app, base_url='http://127.0.0.1') as client:
        client.post('/api/deepsleep/bridge', headers={'X-Dream-Token': pane.bridge_token}, json={'operation': 'list'})
        assert working(client, srv)['antigravity'] is True
        used = pane.tools_used_at
        asyncio.run(board.action({'action': 'close', 'node': 'gem1'}))             # the board's real removal
        assert 'gem1' not in board.nodes and board.tools_used_by_removed == {'antigravity': used}
        assert working(client, srv)['antigravity'] is True
        board.tools_used_by_removed['antigravity'] = time.monotonic() - 901       # and it still runs out
        assert working(client, srv)['antigravity'] is False


def test_the_light_read_needs_the_local_token_and_changes_no_sign_in(tmp_path, monkeypatch):
    srv, pane = server(tmp_path, monkeypatch)
    with TestClient(srv.app, base_url='http://127.0.0.1') as client:
        assert client.get('/api/accounts/terminals').status_code == 401
        assert client.get('/api/accounts/terminals', headers={'X-Dream-Token': srv.token,
                                                              'Origin': 'https://elsewhere.example'}).status_code == 403
        pane.tools_used_at = time.monotonic()
        reply = client.get('/api/accounts/terminals', headers={'X-Dream-Token': srv.token})
        assert reply.status_code == 200 and reply.headers['cache-control'] == 'no-store'
        assert set(reply.json()['terminals']) == {'antigravity'}
        row = rows(client, srv)['antigravity']
        assert row['status'] != 'signed_in' and row['terminal']['working'] is True     # beside the sign-in, never instead


def test_the_time_left_is_rounded_up_so_the_page_never_relights_a_proof_it_let_expire(tmp_path, monkeypatch):
    srv, pane = server(tmp_path, monkeypatch)
    with TestClient(srv.app, base_url='http://127.0.0.1') as client:
        pane.tools_used_at = time.monotonic() - (900 - 1.8)                      # 1.8 s left: said as 2, not as 1
        assert rows(client, srv)['antigravity']['terminal']['expires_in'] == 2
        pane.tools_used_at = time.monotonic() - (900 - 0.6)
        assert rows(client, srv)['antigravity']['terminal']['expires_in'] == 1
        pane.tools_used_at = time.monotonic() - 900.5
        assert 'terminal' not in rows(client, srv)['antigravity']
