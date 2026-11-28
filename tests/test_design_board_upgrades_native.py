"""New board tasks in the actual private WebKitGTK shell without a model."""
from dream import config
from dream.gui.design_board import DesignBoardStore
from dream.tools import context
from dream.tools.design_tools import edit_design_board
from test_chat_artifact_webkit import desktop_build as _desktop_build

desktop_build = _desktop_build


async def test_native_selection_templates_model_review_and_source_handoff(desktop_build, tmp_path, monkeypatch):
    _, wk, scripted, prompts = desktop_build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    store = DesignBoardStore(scripted.ws)
    store.create('lucid', 0)
    await wk.js("(document.getElementById('dream-nav-studio').click(), document.getElementById('art-design-board').click(), true)")
    await wk.wait("document.querySelectorAll('.db-artboard').length===3")
    await wk.js("""(() => {for(const [id,shift] of [['agent-1-eyebrow',false],['agent-1-title',true]]){
      const layer=document.querySelector('[data-layer-id="'+id+'"]');
      if(!layer)return false;layer.dispatchEvent(new MouseEvent('click',{bubbles:true,shiftKey:shift}));}return true;})()""")
    await wk.wait("document.querySelector('.db-selection-count').textContent==='2 selected'")
    await wk.js("(document.querySelector('[data-layer-id=\"agent-1-title\"]').click(), true)")
    await wk.wait("document.querySelector('.db-selection-count').textContent==='1 selected'")
    await wk.js("""(() => {const buttons=[...document.querySelectorAll('#design-board button')];
      buttons.find(b=>b.textContent==='More').click();buttons.find(b=>b.textContent==='Templates & styles').click();return true;})()""")
    await wk.wait("document.querySelector('#design-board dialog[aria-label=\"Templates & styles\"]')?.open")
    await wk.js("""(() => {const panel=document.querySelector('#design-board dialog');
      panel.querySelector('[aria-label="Template name"]').value='Native title template';
      [...panel.querySelectorAll('button')].find(b=>b.textContent==='Save template').click();return true;})()""")
    await wk.wait("document.querySelector('.db-template-item')?.textContent.includes('Native title template')")
    assert store.state()['library'][0]['name'] == 'Native title template'
    await wk.js("([...document.querySelectorAll('#design-board dialog button')].find(b=>b.textContent==='Close panel').click(),true)")
    board = store.state()['board']
    with context.bind_context(context.ToolContext(store=None, working=None, browser=None,
                                               session_id='s1', workspace=scripted.ws, emit=scripted.funnel)):
        changed = await edit_design_board.handler({'expected_revision': board['revision'], 'operations': [
            {'op': 'set_text', 'id': 'agent-1-title', 'text': 'Native model revision'},
        ]})
    assert not changed.get('is_error'), changed
    await wk.wait("document.querySelector('.db-review-banner')?.textContent.includes('Dream changed')")
    await wk.js("([...document.querySelectorAll('.db-review-banner button')].find(b=>b.textContent==='Review').click(),true)")
    await wk.wait("[...document.querySelectorAll('.db-review-banner button')].some(b=>b.textContent==='Before')")
    await wk.js("([...document.querySelectorAll('.db-review-banner button')].find(b=>b.textContent==='Before').click(),true)")
    await wk.wait("document.querySelector('[data-node-id=\"agent-1-title\"]').textContent==='Builder'")
    await wk.js("([...document.querySelectorAll('.db-review-banner button')].find(b=>b.textContent==='After').click(),true)")
    await wk.wait("document.querySelector('[data-node-id=\"agent-1-title\"]').textContent==='Native model revision'")
    await wk.js("([...document.querySelectorAll('.db-review-banner button')].find(b=>b.textContent==='Keep changes').click(),true)")
    await wk.wait("document.querySelector('.db-review-banner').hidden")
    await wk.js("""(() => {document.querySelector('[data-layer-id="agent-1-title"]').click();
      [...document.querySelectorAll('#design-board button')].find(b=>b.textContent==='More').click();
      [...document.querySelectorAll('#design-board button')].find(b=>b.textContent==='Implement this design').click();return true;})()""")
    await wk.wait("document.querySelector('#design-board dialog[aria-label=\"Implement this design\"]')?.open")
    await wk.js("""(() => {const panel=document.querySelector('#design-board dialog');
      const input=panel.querySelector('[aria-label="Source file or component (optional)"]');input.value='AgentCard';
      input.dispatchEvent(new Event('input',{bubbles:true}));document.getElementById('input').value='Keep this draft';
      [...panel.querySelectorAll('button')].find(b=>b.textContent==='Add implementation to chat').click();return true;})()""")
    await wk.wait("document.getElementById('input').value.includes('Keep this draft\\n\\n') && document.getElementById('input').value.includes('expected_revision')")
    assert prompts == []
