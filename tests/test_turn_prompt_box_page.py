"""The prompt optimizer's buttons inside a Dream terminal on the DeepSleep page are clickable (the owner, 2026-10-11:
[feedback]). A real Dream terminal on a controlled model server, no GPU:
[ Skip next ] and [ Optimizer ] on the prompt box's line flip their switches when clicked, idle and while a turn
works, and the rewrite's [S] Send sends it."""
import threading

from test_deepsleep_live_integration import (
    eventually,
    factory_page,
    live_factory,
    terminal_card,
    workflow_input_ready,
)
from test_turn_prompt_box_pty import REWRITTEN, TurnModel

CAPTURE = '''
window.fixtureTerminals=[];const BaseTerminal=window.Terminal;
window.Terminal=class extends BaseTerminal{constructor(...args){super(...args);fixtureTerminals.push(this);}};
window.bufferText=()=>{const b=fixtureTerminals[0].buffer.active;
  return Array.from({length:b.length},(_,j)=>b.getLine(j).translateToString(true)).join('\\n');};
window.cellOf=text=>{const t=fixtureTerminals[0],b=t.buffer.active;
  for(let r=t.rows-1;r>=0;r--){const i=(b.getLine(b.viewportY+r)?.translateToString(true)||'').lastIndexOf(text);
    if(i>=0){const s=t.element.querySelector('.xterm-screen').getBoundingClientRect();
      return {x:s.left+(i+text.length/2)*s.width/t.cols, y:s.top+(r+.5)*s.height/t.rows};}}
  return null;};'''


async def click_text(page, text):
    """Click the terminal cell that currently contains the button."""
    await page.wait_for_function('text => cellOf(text) !== null', arg=text)
    point, previous = await page.evaluate('text => cellOf(text)', text), None
    # A tile still fitting its terminal moves the text, and a redraw can take it away for a moment (a full run under
    # load): wait until it is found at the same place twice, at most 20 s.
    for _ in range(80):
        if point is not None and point == previous:
            break
        await page.wait_for_timeout(250)
        point, previous = await page.evaluate('text => cellOf(text)', text), point
    assert point is not None and point == previous, f'{text!r} did not come to rest in the terminal'
    point = await page.evaluate('text => cellOf(text)', text)
    assert point is not None, f'{text!r} disappeared before the click'
    await page.mouse.click(point['x'], point['y'])


async def test_the_terminals_optimizer_buttons_and_send_are_clickable(tmp_path, monkeypatch):
    monkeypatch.setenv('DREAM_PROMPT_OPTIMIZER', '1')
    runtime, workspace = tmp_path / 'runtime', tmp_path / 'sample-repo'
    runtime.mkdir()
    workspace.mkdir()
    (workspace / 'notes.txt').write_text('fixture notes')
    async with live_factory(
        runtime, workspace, monkeypatch, 'box-buttons', handler=TurnModel,
        main_seen=threading.Event(), release_turn=threading.Event(),
    ) as (server, url, http):
        node = await server._board().create({
            'provider': 'machx', 'profile': 'dream', 'model': 'controlled-model',
        })
        await eventually(lambda: node.state == 'ready', 60)
        async with factory_page(url, 1400, 900, capture=CAPTURE, timeout=20000) as (page, errors):
            card = terminal_card(page, node)
            await workflow_input_ready(card)
            await page.wait_for_function(
                'fixtureTerminals.length===1 && cellOf("[ Skip next: off ]")!==null', timeout=60000)
            await click_text(page, '[ Skip next: off ]')
            await page.wait_for_function('cellOf("[ Skip next: on ]")!==null')
            await click_text(page, '[ Skip next: on ]')
            await page.wait_for_function('cellOf("[ Skip next: off ]")!==null')
            await card.locator('.xterm-helper-textarea').focus()
            await page.keyboard.type('tidy the notes please')
            await page.keyboard.press('Enter')
            await click_text(page, '[S] Send')
            await eventually(http.main_seen.is_set, 20)

            await click_text(page, '[ Optimizer: on ]')
            await page.wait_for_function('''() => {
                const t = fixtureTerminals[0], b = t.buffer.active;
                const lines = Array.from({length: t.rows}, (_, i) =>
                    b.getLine(b.viewportY + i)?.translateToString(true) || '');
                const row = lines.findLastIndex(line => line.includes('type here: Enter sends it to the agent now'));
                return row >= 0 && lines[row + 1]?.includes('[ Optimizer: off ]');
            }''')
            http.release_turn.set()
            await page.wait_for_function('bufferText().includes("Done.")', timeout=30000)
            await page.wait_for_function('''() => {
                const b = fixtureTerminals[0].buffer.active;
                const prompt = b.getLine(b.baseY + b.cursorY)?.translateToString(true).trim();
                return prompt === 'you ›' &&
                    b.getLine(b.baseY + b.cursorY + 1)?.translateToString(true).includes('[ Optimizer: off ]');
            }''')
            assert not errors
        assert any(REWRITTEN in str(message.get('content'))
                   for request in http.requests for message in request.get('messages', [])
                   if message.get('role') == 'user')
