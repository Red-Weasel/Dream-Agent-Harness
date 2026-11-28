"""Saved direct editing in Dream's real private WebKitGTK window, no model."""

from dream import config
from dream.gui.design_board import DesignBoardStore
from test_chat_artifact_webkit import desktop_build as _desktop_build

desktop_build = _desktop_build


async def test_native_board_edit_save_reopen_and_feedback(desktop_build, tmp_path, monkeypatch):
    _, wk, scripted, prompts = desktop_build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')

    async def reopen():
        await wk.js("(async () => { DreamDesignBoard.close(); await DreamDesignBoard.open(); return true; })()")

    await wk.js("(document.getElementById('dream-nav-studio').click(), true)")
    await wk.js("(document.getElementById('art-design-board').click(), true)")
    await wk.wait("document.querySelector('.db-status').textContent === 'Start a board'")
    await wk.js("([...document.querySelectorAll('#design-board button')].find(b=>b.textContent==='Start with Lucid cards').click(), true)")
    await wk.wait("document.querySelectorAll('.db-artboard').length === 3")
    await wk.js("(document.querySelector('[data-layer-id=\"agent-1-title\"]').click(), true)")
    await wk.js("""(() => {const field=document.querySelector('#design-board textarea[aria-label="Text"]');
      field.value='Native owner title';field.dispatchEvent(new Event('input',{bubbles:true}));
      field.dispatchEvent(new Event('change',{bubbles:true}));return true;})()""")
    await wk.wait("document.querySelector('.db-status').textContent === 'All changes saved'")
    store = DesignBoardStore(scripted.ws)
    assert store.state()['board']['artboards'][0]['children'][0]['children'][1]['text'] == 'Native owner title'

    await reopen()
    await wk.wait("document.querySelector('[data-node-id=\"agent-1-title\"]').textContent === 'Native owner title'")
    await wk.js("(document.querySelector('[data-layer-id=\"agent-1-title\"]').click(), true)")
    await wk.js("""(() => {const field=document.querySelector('textarea[aria-label="Design feedback"]');
      field.value='Keep this title and adjust the spacing';field.dispatchEvent(new Event('input',{bubbles:true}));
      document.querySelector('.db-ask').click();return true;})()""")
    await wk.wait("document.documentElement.dataset.dreamView === 'chat'"
                  " && !document.getElementById('design-board').hidden"
                  " && document.getElementById('design-board').classList.contains('db-beside')"
                  " && document.getElementById('input').value.includes('adjust the spacing')")
    assert prompts == []
    geometry = await wk.js("""(() => {const board=document.getElementById('design-board').getBoundingClientRect(),
      input=document.getElementById('input').getBoundingClientRect();return {board:board.left,input:input.right};})()""")
    assert geometry['input'] <= geometry['board'] - 8, geometry

    await reopen()
    await wk.wait("document.querySelector('.db-status').textContent === 'All changes saved'")
    document = store.state()['board']
    document['artboards'][0]['markup'] = [{
        'id': 'native-arrow', 'type': 'arrow', 'points': [[30, 25], [190, 75]],
        'color': '#ef77af', 'width': 3, 'node_id': 'agent-1-title',
    }]
    document['notes'] = [{
        'id': 'native-note', 'artboard_id': 'agent-1', 'node_id': 'agent-1-title',
        'text': 'Preserve this heading and adjust its color.', 'x': 210, 'y': 75,
    }]
    store.save(document, document['revision'])
    await reopen()
    await wk.wait("document.querySelector('[data-mark-id=\"native-arrow\"]') !== null"
                  " && document.querySelector('[data-note-id=\"native-note\"]') !== null")
    await wk.js("(document.querySelector('[data-node-id=\"agent-1-title\"]').click(), true)")
    await wk.wait("[...document.querySelectorAll('.db-text-tools button')].some(b=>b.textContent === 'Edit text')")
    assert prompts == []
    await wk.call('snapshot', path=str(tmp_path / 'native-webkit-board.png'))
