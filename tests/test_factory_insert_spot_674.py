"""DREAM-674: every "+" on a Factory cord can be clicked: none sits under a card, and one whose middle is free stays
in the middle."""
from playwright.async_api import expect

from test_deepsleep_ui import board_page  # noqa: F401
from test_factory_nodes import board  # noqa: F401
from test_factory_workflow_ui import Node, act, layout, sync, workflow_page  # noqa: F401

COVER = """() => [...document.querySelectorAll('#dream-deepsleep .ds-wire-insert')].map(b => {
  const r = b.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2, top = document.elementFromPoint(x, y);
  return {label: b.getAttribute('aria-label'), x, y, onTop: top === b, under: top ? (top.closest('article')?.getAttribute('aria-label') || top.className) : null,
          left: parseFloat(b.style.left), topPx: parseFloat(b.style.top)};
})"""


async def test_no_insert_button_is_under_a_card_and_the_covered_one_works(workflow_page):
    page, board, api, errors, failure = workflow_page
    board.nodes['reviewer'] = Node('reviewer', 'codex', '', 'Reviewer', layout({'x': 740, 'y': 80}),
                                   state='ready', address=('http://127.0.0.1:1', 'fixture'), profile='dream')
    await board.action({'action': 'link', 'source': 'terminal', 'target': 'reviewer', 'auto_forward': True})
    legacy_id = next(iter(board.links))
    # the new operation is set diagonally below its source: the middle between the cord's ends falls on its own card
    await act(board, {'action': 'factory_insert', 'edge_kind': 'terminal', 'link_id': legacy_id,
                      'expected_source': 'terminal', 'expected_target': 'reviewer',
                      'node': {'id': 'format', 'kind': 'prompt', 'title': 'Format', 'prompt': 'Review: {{input}}', 'config': {},
                               'layout': {'x': 350, 'y': 590, 'width': 280, 'height': 190}}})
    await sync(page)
    insert = page.get_by_label('Insert operation between Builder and Format', exact=True)
    await expect(insert).to_be_visible()
    rows = await page.evaluate(COVER)
    assert len(rows) >= 2 and all(row['onTop'] for row in rows), [row for row in rows if not row['onTop']]
    assert {row['label'] for row in rows} >= {'Insert operation between Builder and Format'}
    await insert.click(timeout=4000)
    await expect(page.get_by_role('dialog', name='Insert operation', exact=True)).to_be_visible()
    assert not errors
