"""S2 polish: one round-action family, one top-bar pill family, a list gutter the scrollbar cannot cover, no
overflow at 1100 and 390 px, and WCAG AA text contrast for the shared theme tokens."""
import re
from pathlib import Path

from playwright.async_api import expect
from test_desktop_chat import chat  # noqa: F401
from test_workspace_library_ui import library  # noqa: F401
from test_skills_workspace_ui import selection
from test_chat_tools_dock import agents_fixture

THEME = Path(__file__).resolve().parents[1] / 'dream/gui/static/theme.css'
SHAPE = "e => {const c = getComputedStyle(e); return [c.width, c.height, c.borderRadius, c.borderTopWidth, c.fontSize, c.fontFamily]}"
PILL = "e => {const c = getComputedStyle(e); return [c.height, c.borderRadius, c.borderTopColor, c.backgroundColor, c.fontSize, c.fontWeight, c.paddingLeft]}"


def _tokens():
    block = re.search(r'html\.dream-design\{(--bg0:[^}]*)\}', THEME.read_text()).group(1)
    return dict(re.findall(r'--([\w-]+):(#[0-9a-f]{6})', block))


def _ratio(a, b):
    def lum(h):
        c = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        c = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in c]
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]
    hi, lo = sorted([lum(a), lum(b)], reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_theme_text_tokens_meet_wcag_aa():
    t = _tokens()
    surfaces = ['bg0', 'bg', 'bg2', 'panel', 'raised', 'plum']
    for text in ['fg', 'dim', 'faint', 'ember', 'ember-soft', 'violet', 'violet-soft']:
        for s in surfaces:
            assert _ratio(t[text], t[s]) >= 4.5, (text, s, round(_ratio(t[text], t[s]), 2))
    assert _ratio(t['ember-ink'], t['ember']) >= 4.5                  # dark text on the ember primary button


async def test_round_actions_and_pills_are_one_family_and_the_gutter_holds(selection):
    page, state, writes, prompts = selection
    rows = [
        {'name': name, 'description': 'Fixture skill', 'enabled': True}
        for name in ['writing', *(f'fixture-{i:02}' for i in range(24))]
    ]
    await page.route('**/api/skills', lambda route: route.fulfill(json={'skills': rows}))
    await page.locator('#dream-nav-skills').click()
    await page.get_by_label('Skill profile', exact=True).select_option('Legal')
    assert state['names'] == [] and writes == []
    await page.get_by_role('button', name='Apply profile', exact=True).click()
    view = page.locator('#dream-skills-page')
    toggle = view.locator('.skills-table .library-list [data-assign="writing"]')
    await expect(toggle).to_have_accessible_name('Deactivate writing')

    sizes = [(2549, 1337), (1100, 800), (390, 844)]
    for width, height in sizes:
        await page.set_viewport_size({'width': width, 'height': height})
        await expect(toggle).to_have_attribute('aria-pressed', 'true')
        shape = await toggle.evaluate(SHAPE)
        size = '44px' if width == 390 else '34px'
        assert shape[:4] == [size, size, '50%', '1px'], (width, shape)
        await toggle.click()
        await expect(toggle).to_have_accessible_name('Activate writing')
        await expect(toggle).to_have_attribute('aria-pressed', 'false')
        assert await toggle.evaluate(SHAPE) == shape
        await toggle.click()
        await expect(toggle).to_have_accessible_name('Deactivate writing')
        await expect(toggle).to_have_attribute('aria-pressed', 'true')
        overflow, padding, clearance = await toggle.evaluate('''b => {
            const cell = b.closest('.skills-active-cell'), list = b.closest('.library-list');
            const right = list.getBoundingClientRect().left + list.clientLeft + list.clientWidth;
            return [list.scrollHeight > list.clientHeight, parseFloat(getComputedStyle(cell).paddingRight),
                    right - b.getBoundingClientRect().right];
        }''')
        assert overflow and padding >= 10 and clearance >= 10, (width, padding, clearance)
        assert await view.evaluate('e => e.scrollWidth <= e.clientWidth'), width
        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth'), width
    assert [w['names'] for w in writes] == [['writing'], [], ['writing'], [], ['writing'], [], ['writing']]

    await page.locator('#dream-nav-chat').click()
    assert await page.evaluate('Boolean(window.DreamToolsDock)')
    requests = await agents_fixture(page)
    for width, height in sizes:
        await page.set_viewport_size({'width': width, 'height': height})
        for bar in ('body > header', '#dream-workbar', '#dream-workspace-tools>summary'):
            await expect(page.locator(bar)).to_be_hidden()
        await page.get_by_role('button', name='Tools', exact=True).click()
        dock = page.locator('#chat-tools-dock')
        tabs = dock.get_by_role('tab')
        for label in ('Dream Agents', 'Prompt optimizer', 'Design', 'Checkpoints', 'Metrics'):
            await expect(dock.get_by_role('tab', name=label, exact=True)).to_have_count(1)
        selected = dock.get_by_role('tab', name='Dream Agents', exact=True)
        await expect(selected).to_have_attribute('aria-selected', 'true')
        await page.mouse.move(0, 0)
        await expect(selected).to_have_css('border-top-color', 'rgb(240, 96, 158)')
        tab_items = await tabs.all()
        # DREAM-780: the tab strip is flat: 6px corners, a quiet grey edge, no fill until chosen.
        for tab in tab_items[1:]:
            await expect(tab).to_have_css('border-top-color', 'rgb(42, 42, 42)')
        shapes = [await tab.evaluate(PILL) for tab in tab_items]
        assert shapes[0][1] == '6px'
        assert shapes[0][3] == 'rgb(22, 22, 22)'
        assert all(shape[:2] + shape[4:] == shapes[0][:2] + shapes[0][4:] for shape in shapes)
        assert all(shape == shapes[1] for shape in shapes[1:])
        assert all(shape[2:4] == ['rgb(42, 42, 42)', 'rgba(0, 0, 0, 0)'] for shape in shapes[1:])
        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth'), width
        await dock.get_by_role('button', name='Collapse tools', exact=True).click()
        await expect(dock).to_be_hidden()
        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth'), width
    assert prompts == [] and requests == []
