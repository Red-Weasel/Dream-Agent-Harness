"""Real authenticated skill saves, pasted metadata and draft recovery, without inference."""
from playwright.async_api import expect

from test_desktop_chat import chat  # noqa: F401
from dream import config
from dream.skills import editor
from test_skill_editor import body


async def test_paste_save_reopen_edit_and_keyboard_with_real_backend(chat, tmp_path, monkeypatch):
    monkeypatch.setenv('DREAM_SKILL_DIRS', str(tmp_path / 'empty'))
    _, page, prompts, _ = chat
    pasted = ('name: anti-slop-ui\ndescription: Front-end UI/UX design discipline.\n---\n\n'
              '# Anti-Slop UI\n\nUse real content and test the error state.\n\n'
              '```bash\npython scripts/slop_scan.py .\n```\n\n'
              '<script>window.skillExecuted=true</script>\n')
    await page.locator('#dream-nav-skills').click()
    await page.get_by_role('button', name='New skill', exact=True).click()
    markdown = page.get_by_label('Skill Markdown', exact=True)
    await markdown.fill(pasted)
    await expect(page.get_by_label('Skill name', exact=True)).to_have_value('anti-slop-ui')
    await page.get_by_role('button', name='Save skill', exact=True).focus()
    await page.keyboard.press('Enter')
    await expect(page.locator('#dream-skills-page > .library-status')).to_contain_text('Added the missing opening ---')
    await expect(markdown).to_have_value('---\n' + pasted)
    assert editor.read('anti-slop-ui')['content'] == '---\n' + pasted
    await page.reload()
    await page.locator('#dream-nav-skills').click()
    await page.locator('[data-key="anti-slop-ui"]').click()
    await expect(markdown).to_have_value('---\n' + pasted)
    revised = '---\n' + pasted + '\nKeep focus visible.\n'
    await markdown.fill(revised)
    await page.get_by_role('button', name='Save skill', exact=True).click()
    await expect(page.locator('#dream-skills-page > .library-status')).to_contain_text('Skill saved')
    assert editor.read('anti-slop-ui')['content'] == revised
    for width in (1440, 390):
        await page.set_viewport_size({'width': width, 'height': 1000})
        await markdown.scroll_into_view_if_needed()
        assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        await page.screenshot(path=f'/tmp/dream325-skill-saved-{width}.png')
    assert await page.evaluate('window.skillExecuted === undefined')
    assert not (config.DATA_DIR / 'config' / 'presets.json').exists()
    assert prompts == []


async def test_invalid_metadata_shows_inline_error_and_keeps_draft(chat, tmp_path, monkeypatch):
    monkeypatch.setenv('DREAM_SKILL_DIRS', str(tmp_path / 'empty'))
    _, page, prompts, _ = chat
    await page.locator('#dream-nav-skills').click()
    await page.get_by_role('button', name='New skill', exact=True).click()
    await page.get_by_label('Skill name', exact=True).fill('example')
    malformed = 'name: example\ndescription: [unclosed\n---\n\nKeep every word.'
    markdown = page.get_by_label('Skill Markdown', exact=True)
    await markdown.fill(malformed)
    await page.get_by_role('button', name='Save skill', exact=True).click()
    await expect(page.locator('.library-editor [role="alert"]')).to_contain_text('Invalid YAML')
    await expect(markdown).to_have_value(malformed)
    await expect(page.get_by_role('button', name='Save skill', exact=True)).to_be_enabled()
    assert not (config.DATA_DIR / 'skills' / 'example').exists()
    await page.screenshot(path='/tmp/dream325-skill-save-error.png')
    await markdown.fill(body(text='Keep every word.'))
    await page.get_by_role('button', name='Save skill', exact=True).click()
    await expect(page.locator('#dream-skills-page > .library-status')).to_contain_text('Skill saved')
    assert editor.read('example')['content'] == body(text='Keep every word.')
    assert prompts == []


async def test_real_override_preserves_installed_original_and_support_file(chat, tmp_path, monkeypatch):
    external = tmp_path / 'installed'
    package = external / 'example'
    package.mkdir(parents=True)
    original = body(text='Read [notes](notes.md).')
    (package / 'SKILL.md').write_text(original)
    (package / 'notes.md').write_text('Preserved reference')
    monkeypatch.setenv('DREAM_SKILL_DIRS', str(external))
    _, page, prompts, _ = chat
    await page.locator('#dream-nav-skills').click()
    await page.locator('[data-key="example"]').click()
    changed = original + '\nReview actual output.\n'
    await page.get_by_label('Skill Markdown', exact=True).fill(changed)
    await page.get_by_role('button', name='Save skill', exact=True).click()
    await expect(page.locator('#dream-skills-page > .library-status')).to_contain_text('Skill saved')
    assert (package / 'SKILL.md').read_text() == original
    assert (config.DATA_DIR / 'skills/example/notes.md').read_text() == 'Preserved reference'
    assert editor.read('example')['content'] == changed
    assert not (config.DATA_DIR / 'config' / 'presets.json').exists()
    assert prompts == []
