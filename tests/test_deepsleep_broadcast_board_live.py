"""@everyone, post to the message board (the owner, 2026-10-11), on real Dream terminals.

Three real Dream terminal processes, the "Software Development" skill preset active (as on the owner's machine) and
a controlled model server, no GPU. The owner sends one @everyone message from the Message Board asking each terminal
to post "checking in" on the board. Expected: each terminal receives it once, posts once with ram_post, finishes without
an error, and nothing else is sent anywhere."""
import json

from dream import config
from playwright.async_api import expect
from test_deepsleep_direct_links_live import LinkModel, _text
from test_deepsleep_live_integration import eventually, factory_page, live_factory


class BoardModel(LinkModel):
    """A request to post on the board -> one ram_post call; its tool result -> 'Posted.'; anything else -> text."""

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.requests.append(payload)
        messages = payload.get('messages', [])
        last = messages[-1] if messages else {}
        users = [_text(m) for m in messages if m.get('role') == 'user']
        tools = [t.get('function', {}).get('name', '') for t in payload.get('tools') or []]
        self.server.tool_lists.append(tools)
        if last.get('role') == 'tool':
            self.server.tool_results.append(_text(last))
            delta, finish = {'role': 'assistant', 'content': 'Posted.'}, 'stop'
        elif users and 'message board' in users[-1]:
            name = next((n for n in tools if n.endswith('ram_post')), 'ram_post')
            call = {'index': 0, 'id': 'call_post', 'type': 'function',
                    'function': {'name': name, 'arguments': json.dumps({'text': 'checking in'})}}
            delta, finish = {'role': 'assistant', 'tool_calls': [call]}, 'tool_calls'
        else:
            delta, finish = {'role': 'assistant', 'content': 'Ready.'}, 'stop'
        chunks = [dict(id='fixture', object='chat.completion.chunk', model='controlled-model',
                       choices=[{'index': 0, 'delta': delta, 'finish_reason': None}]),
                  dict(id='fixture', object='chat.completion.chunk', model='controlled-model',
                       choices=[{'index': 0, 'delta': {}, 'finish_reason': finish}],
                       usage={'prompt_tokens': 10, 'completion_tokens': 3, 'total_tokens': 13})]
        self._send(''.join('data: ' + json.dumps(c) + '\n\n' for c in chunks).encode() + b'data: [DONE]\n\n', 'text/event-stream')


async def test_everyone_posts_once_to_the_board_under_a_narrow_preset(tmp_path, monkeypatch):
    root, workspace = tmp_path / 'runtime', tmp_path / 'workspace'
    (root / 'data' / 'config').mkdir(parents=True)
    workspace.mkdir()
    (root / 'data' / 'config' / 'presets.json').write_text(
        json.dumps({'active': 'Software Development'}))
    monkeypatch.setattr(config, 'DATA_DIR', root / 'data')
    monkeypatch.setattr(config, 'MEMORY_DIR', root / 'memory')
    async with live_factory(
        root, workspace, monkeypatch, 'board-broadcast',
        handler=BoardModel, tool_lists=[], tool_results=[],
    ) as (server, url, http):
        board = server._board()
        ids = []
        for title in ('Claude', 'Codex', 'Grok'):
            node = await board.create({'provider': 'machx', 'title': title})
            await eventually(lambda: node.state == 'ready' and node.address, 40)
            await eventually(lambda: 'you' in node.output, 30)
            board.input(node, '/preset\r')
            await eventually(lambda: 'Skill preset: Software Development this session' in node.output)
            ids.append(node.id)
        async with factory_page(url, 1700, 1050) as (page, errors):
            await expect(page.locator('.ds-node[data-state="ready"]')).to_have_count(3)
            await page.get_by_role(
                'button', name='Message Board: show connections and delivery activity', exact=True).click()
            await page.get_by_role('textbox', name='Board channel message', exact=True).fill(
                '@everyone post checking in to the message board')
            await page.get_by_role('button', name='Send board channel message', exact=True).click()
            await eventually(
                lambda: sum(r['state'] == 'completed' for r in board.receipts.values()) == 3, 60)
            assert not errors
        posts = board.snapshot()['board']['posts']
        assert len(posts) == 3 and len({post['author'] for post in posts}) == 3, posts
        assert {post['node'] for post in posts} == set(ids)
        assert {p['text'] for p in posts} == {'checking in'}
        assert len(http.tool_results) == 3, http.tool_results
        assert all('Posted #' in result for result in http.tool_results), http.tool_results
        assert not any('No such tool' in result or 'is_error' in result
                       for result in http.tool_results)
        assert len(board.receipts) == 3
        assert {receipt['target'] for receipt in board.receipts.values()} == set(ids)
        assert all(r['state'] == 'completed' and not r.get('error')
                   for r in board.receipts.values())
