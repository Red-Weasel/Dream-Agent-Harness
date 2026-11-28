"""Targeted fix and recompare journeys using private, model-free browser fixtures."""
from pathlib import Path

from playwright.async_api import expect

from test_design_board_compare_ui import comparison as _comparison, compare

comparison = _comparison

SHOTS = Path('artifacts/dream383-compare-followup')


async def assert_readable_followup(page):
    contrasts = await page.locator('.dbc-changes th,.dbc-changes td').evaluate_all('''cells => {
      const rgba = color => {const channels=color.match(/[0-9.]+/g).map(Number);return channels.length===3?[...channels,1]:channels;};
      const composite = (top,bottom) => top.slice(0,3).map((c,i)=>c*top[3]+bottom[i]*(1-top[3]));
      const luminance = rgb => rgb.map(c=>{c/=255;return c<=0.04045?c/12.92:((c+0.055)/1.055)**2.4;}).reduce((v,c,i)=>v+c*[0.2126,0.7152,0.0722][i],0);
      return cells.map(cell=>{
        const layers=[];for(let n=cell;n;n=n.parentElement)layers.push(rgba(getComputedStyle(n).backgroundColor));
        const background=layers.reverse().reduce((color,layer)=>composite(layer,color),[255,255,255]);
        const foreground=composite(rgba(getComputedStyle(cell).color),background);
        const [dark,light]=[luminance(background),luminance(foreground)].sort((a,b)=>a-b);
        return {text:cell.textContent,ratio:(light+.05)/(dark+.05)};
      });
    }''')
    assert len(contrasts) >= 10
    assert all(cell['ratio'] >= 4.5 for cell in contrasts), contrasts


async def changed(page):
    await page.evaluate("fixture.html=fixture.html.replace('left:24px','left:40px').replace('20px/24px','28px/24px')")
    await compare(page)
    await page.locator('.dbc-finding summary').first.click()


async def choose_fix(page):
    await page.get_by_role('checkbox', name='Fix Welcome (title): x', exact=True).check()
    await page.get_by_role('button', name='Fix selected findings', exact=True).click()
    await expect(page.locator('.dbc-status')).to_contain_text('Selected fixes added')


async def reopen(page):
    await page.evaluate('''() => {
      fixture.cleanup();
      fixture.context.panel.replaceChildren();
      DreamBoardCompare.open(fixture.context);
    }''')
    await expect(page.locator('.dbc-status')).to_contain_text('Choose an implementation')


async def test_selected_fix_is_targeted_and_preserves_existing_draft(comparison):
    page, errors, _ = comparison
    await changed(page)
    await expect(page.get_by_role('button', name='Fix selected findings')).to_be_disabled()
    await choose_fix(page)
    text = await page.locator('#draft').input_value()
    assert text.startswith('Existing draft\n\nTargeted design implementation fix request')
    assert '"node_id":"title"' in text and '"property":"x"' in text
    assert '"property":"fontSize"' not in text and '"node_id":"action"' not in text
    assert '"expected_revision":3' in text and '"source_digest"' in text
    assert await page.evaluate('fixture.staged.length') == 1
    await expect(page.locator('.dbc-followup')).to_be_visible()
    assert errors == []


async def test_failed_staging_keeps_selection_notes_and_has_no_baseline(comparison):
    page, errors, _ = comparison
    await changed(page)
    await page.get_by_role('checkbox', name='Fix Welcome (title): x', exact=True).check()
    await page.get_by_label('Comparison notes', exact=True).fill('Keep this note.')
    await page.evaluate('fixture.failStage=true')
    await page.get_by_role('button', name='Fix selected findings').click()
    await expect(page.locator('.db-task-error')).to_contain_text('Chat is busy')
    await expect(page.get_by_role('checkbox', name='Fix Welcome (title): x', exact=True)).to_be_checked()
    await expect(page.get_by_label('Comparison notes', exact=True)).to_have_value('Keep this note.')
    await expect(page.locator('.dbc-followup')).to_be_hidden()
    assert await page.locator('#draft').input_value() == 'Existing draft'
    assert errors == []


async def test_successful_ack_before_modal_cleanup_restores_baseline(comparison):
    page, errors, _ = comparison
    await changed(page)
    await page.evaluate('''() => {
      const stage=fixture.context.stage;
      fixture.context.stage=async data=>{await stage(data);data.onAccepted();fixture.cleanup();return true;};
    }''')
    await page.get_by_role('checkbox', name='Fix Welcome (title): x', exact=True).check()
    await page.get_by_role('button', name='Fix selected findings').click()
    await reopen(page)
    await expect(page.locator('.dbc-followup')).to_be_visible()
    await expect(page.locator('.dbc-followup')).to_contain_text('1 requested properties')
    assert await page.evaluate('fixture.staged.length') == 1
    assert errors == []


async def test_recompare_refreshes_same_artifact_and_shows_before_after(comparison):
    page, errors, _ = comparison
    await changed(page)
    await choose_fix(page)
    await reopen(page)
    await page.evaluate('''() => {
      fixture.html=fixture.html.replace('left:40px','left:24px').replace('background:transparent','background:rgb(100,20,20)'); fixture.changedDigest=true;
      const request=fixture.context.request;
      fixture.context.request=async (...args)=>{
        const data=await request(...args);
        if(args[0]==='compare/sources')data.sources=[{id:'other',version:99,title:'Unrelated',path:'other.html'},{id:'a1',version:3,title:'Welcome app',path:'page.html'}];
        return data;
      };
    }''')
    await page.get_by_role('button', name='Recompare current artifact').click()
    await expect(page.locator('.dbc-progress-summary')).to_contain_text('1/1 requested properties now within tolerance')
    await expect(page.locator('.dbc-progress-summary')).to_contain_text('Source digest changed')
    await expect(page.locator('.dbc-progress-summary')).to_contain_text('2 newly measured differences')
    await expect(page.locator('.dbc-changes')).to_contain_text('40')
    calls = await page.evaluate('fixture.calls.filter(c=>c.path==="compare/prepare").map(c=>c.payload.source)')
    assert calls[-1] == {'kind': 'artifact', 'id': 'a1', 'version': 3}
    assert all(c.get('id') != 'other' for c in calls)
    SHOTS.mkdir(parents=True, exist_ok=True)
    await page.locator('.dbc-changes').scroll_into_view_if_needed()
    await assert_readable_followup(page)
    await page.screenshot(path=str(SHOTS / 'desktop-before-after.png'))
    await page.set_viewport_size({'width': 430, 'height': 900})
    await page.locator('.dbc-changes').scroll_into_view_if_needed()
    await assert_readable_followup(page)
    await page.screenshot(path=str(SHOTS / 'mobile-before-after.png'))
    assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    assert errors == []


async def test_missing_and_ambiguous_layers_never_report_resolved(comparison):
    page, errors, _ = comparison
    await changed(page)
    await choose_fix(page)
    await page.evaluate('fixture.html=fixture.html.replace(\'data-dream-node-id="title"\',\'data-dream-node-id="gone"\').replace("Welcome","Gone")')
    await page.get_by_role('button', name='Recompare current artifact').click()
    await expect(page.locator('.dbc-changes')).to_contain_text('Not verified (unmatched)')
    await expect(page.locator('.dbc-progress-summary')).to_contain_text('0/1 requested properties')
    await page.evaluate('''fixture.html=fixture.html.replace('data-dream-node-id="gone"','data-dream-node-id="title"').replace('data-dream-node-id="action"','data-dream-node-id="title"')''')
    await page.get_by_role('button', name='Recompare current artifact').click()
    await expect(page.locator('.dbc-changes')).to_contain_text('Not verified (ambiguous)')
    await expect(page.locator('.dbc-progress-summary')).to_contain_text('0/1 requested properties')
    assert errors == []


async def test_unavailable_artifact_retains_baseline_without_selecting_other(comparison):
    page, errors, _ = comparison
    await changed(page)
    await choose_fix(page)
    await page.evaluate('''() => {
      const request=fixture.context.request;
      fixture.context.request=async (...args)=>{
        const data=await request(...args); if(args[0]==='compare/sources')data.sources=[{id:'other',version:99,path:'page.html'}];return data;
      };
    }''')
    count = await page.evaluate('fixture.calls.filter(c=>c.path==="compare/prepare").length')
    await page.get_by_role('button', name='Recompare current artifact').click()
    await expect(page.locator('.db-task-error')).to_contain_text('original artifact is unavailable')
    await expect(page.locator('.dbc-followup')).to_be_visible()
    assert await page.evaluate('fixture.calls.filter(c=>c.path==="compare/prepare").length') == count
    assert errors == []


async def test_identity_switch_clears_baseline_and_keyboard_mobile_selection(comparison):
    page, errors, _ = comparison
    await page.set_viewport_size({'width': 430, 'height': 900})
    await changed(page)
    checkbox = page.get_by_role('checkbox', name='Fix Welcome (title): x', exact=True)
    await checkbox.focus()
    await page.keyboard.press('Space')
    await expect(checkbox).to_be_checked()
    await page.get_by_role('button', name='Clear selection').click()
    await expect(checkbox).not_to_be_checked()
    await choose_fix(page)
    SHOTS.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(SHOTS / 'mobile-selected-fix.png'))
    assert await page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    await page.evaluate("window.dispatchEvent(new CustomEvent('dream:session'))")
    await reopen(page)
    await expect(page.locator('.dbc-followup')).to_be_hidden()
    assert errors == []


async def test_uploaded_html_requires_replacement_and_screenshot_has_no_fix(comparison):
    page, errors, _ = comparison
    html = await page.evaluate("fixture.html.replace('left:24px','left:40px')")
    await page.get_by_label('Implementation evidence', exact=True).select_option('html')
    await page.get_by_label('Implementation file', exact=True).set_input_files({'name': 'before.html', 'mimeType': 'text/html', 'buffer': html.encode()})
    await page.get_by_role('button', name='Compare implementation', exact=True).click()
    await expect(page.locator('.dbc-status')).to_contain_text('Comparison ready')
    await page.locator('.dbc-finding summary').first.click()
    await choose_fix(page)
    await page.get_by_role('button', name='Compare replacement HTML').click()
    await expect(page.locator('.db-task-error')).to_contain_text('Choose a replacement HTML file')
    await page.get_by_label('Implementation file', exact=True).set_input_files({'name': 'after.html', 'mimeType': 'text/html', 'buffer': html.replace('left:40px', 'left:24px').encode()})
    await page.get_by_role('button', name='Compare replacement HTML').click()
    await expect(page.locator('.dbc-progress-summary')).to_contain_text('1/1 requested properties now within tolerance')
    await page.get_by_label('Implementation evidence', exact=True).select_option('image')
    await expect(page.get_by_role('button', name='Fix selected findings')).to_be_disabled()
    assert errors == []


async def test_unchanged_source_is_still_different_and_changed_root_has_no_progress(comparison):
    page, errors, _ = comparison
    await changed(page)
    await choose_fix(page)
    await page.get_by_role('button', name='Recompare current artifact').click()
    await expect(page.locator('.dbc-changes')).to_contain_text('Still differs')
    await expect(page.locator('.dbc-progress-summary')).to_contain_text('Source digest unchanged')
    await page.get_by_label('Implementation root selector (optional)', exact=True).fill('[data-dream-node-id="title"]')
    await page.get_by_role('button', name='Compare implementation', exact=True).click()
    await expect(page.locator('.dbc-status')).to_contain_text('Comparison ready')
    await expect(page.locator('.dbc-changes')).to_be_empty()
    assert errors == []


async def test_same_session_metadata_refresh_keeps_baseline(comparison):
    page, errors, _ = comparison
    await changed(page)
    await choose_fix(page)
    await page.evaluate("window.DREAM_SESSION={workspace:'/fixture',session_id:'s1'};window.dispatchEvent(new Event('dream:session'))")
    await reopen(page)
    await expect(page.locator('.dbc-followup')).to_be_visible()
    await page.evaluate("fixture.context.identity.expected_revision=4")
    await reopen(page)
    await expect(page.locator('.dbc-followup')).to_be_hidden()
    assert errors == []


async def test_temporary_baseline_expires_without_touching_chat_draft(comparison):
    page, errors, _ = comparison
    await changed(page)
    await choose_fix(page)
    draft = await page.locator('#draft').input_value()
    await page.evaluate('''() => {const now=Date.now;Date.now=()=>now()+31*60*1000;}''')
    await page.get_by_role('button', name='Recompare current artifact').click()
    await expect(page.locator('.db-task-error')).to_contain_text('temporary baseline expired')
    await expect(page.locator('.dbc-followup')).to_be_hidden()
    await reopen(page)
    await expect(page.locator('.dbc-followup')).to_be_hidden()
    assert await page.locator('#draft').input_value() == draft
    assert errors == []
