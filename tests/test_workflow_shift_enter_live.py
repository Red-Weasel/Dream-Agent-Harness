"""Browser key → authenticated PTY → real Dream multiline draft, local HTTP only."""
from test_deepsleep_live_integration import (
    NORMAL_BUFFER_CAPTURE,
    eventually,
    factory_page,
    live_factory,
    terminal_card,
    workflow_input_ready,
)


async def test_workflow_shift_enter_inserts_newline_without_submitting(tmp_path, monkeypatch):
    runtime, workspace = tmp_path / 'runtime', tmp_path / 'sample-repo'
    runtime.mkdir()
    workspace.mkdir()
    async with live_factory(
        runtime, workspace, monkeypatch, 'shift-enter-fixture',
    ) as (server, url, http):
        node = await server._board().create({
            'provider': 'machx', 'profile': 'dream', 'model': 'controlled-model',
        })
        await eventually(lambda: node.state == 'ready')
        async with factory_page(url, 1400, 950, capture=NORMAL_BUFFER_CAPTURE) as (page, errors):
            card = terminal_card(page, node)
            await workflow_input_ready(card)
            await page.wait_for_function('window.terminals?.length && transcript().includes("you ›")')
            await card.locator('.xterm-helper-textarea').focus()
            await page.keyboard.type('FIRST_LINE_284')
            await page.keyboard.press('Shift+Enter')
            await page.keyboard.type('SECOND_LINE_284')
            await page.wait_for_function('transcript().includes("SECOND_LINE_284")')
            text = await page.evaluate('transcript()')
            lines = text.splitlines()
            first = next(i for i, line in enumerate(lines) if 'FIRST_LINE_284' in line)
            second = next(i for i, line in enumerate(lines) if 'SECOND_LINE_284' in line)
            assert second > first, text
            assert http.requests == [], 'Shift+Enter must not submit the first line'
            await card.screenshot(path=str(tmp_path / 'workflow-shift-enter-draft.png'))

            await page.keyboard.press('Enter')
            await eventually(lambda: len(http.requests) > 0)
            await page.wait_for_function('transcript().includes("Fixture verified.")')
            assert len(http.requests) == 1
            users = [message for message in http.requests[0]['messages'] if message.get('role') == 'user']
            owner_text, separator, metadata = users[-1]['content'].partition('\n\n')
            assert owner_text == 'FIRST_LINE_284\nSECOND_LINE_284'
            assert separator and metadata.startswith('[Dream runtime context for this turn]\n')
            assert metadata.endswith('\n\n[id:m0001]')
            assert not errors
    assert node.process.returncode is not None and node.master is None
