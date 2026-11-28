"""Studio journeys in the private desktop WebKitGTK view, without a model."""
import base64
import io
import json

from PIL import Image

from dream import config
from dream.gui.design_board import DesignBoardStore
from dream.tools import context
from dream.tools.registry import _BASE_TOOLS
from test_chat_artifact_webkit import desktop_build as _desktop_build

desktop_build = _desktop_build


async def button(wk, name, scope='#design-board'):
    await wk.wait("""(() => {
      const button = [...document.querySelectorAll(%s + ' button')].find(
        b => b.textContent.trim() === %s && !b.disabled && b.getClientRects().length);
      if (!button) return false;
      button.click();
      return true;
    })()""" % (json.dumps(scope), json.dumps(name)))


async def field(wk, label, value):
    assert await wk.js("""(() => {const e=document.querySelector('[aria-label='+CSS.escape(%s)+']');
      if(!e)return false;e.value=%s;e.dispatchEvent(new Event('input',{bubbles:true}));
      e.dispatchEvent(new Event('change',{bubbles:true}));return true;})()"""
                       % (json.dumps(label), json.dumps(value))), label


async def more(wk, name):
    await button(wk, 'More')
    await button(wk, name, '.db-more-menu')


async def open_board(wk):
    await wk.js("(document.getElementById('dream-nav-studio').click(),document.getElementById('art-design-board').click(),true)")
    await wk.wait("document.querySelector('.db-status')?.textContent==='All changes saved'")


async def saved(wk):
    await wk.wait("document.querySelector('.db-status')?.textContent==='All changes saved'")


async def test_native_image_upload_tool_geometry_responsive_and_review(
    desktop_build, tmp_path, monkeypatch,
):
    _, wk, scripted, prompts = desktop_build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    store = DesignBoardStore(scripted.ws)
    store.create('blank', 0)
    await open_board(wk)
    await more(wk, 'Import files')
    stream = io.BytesIO()
    Image.new('RGB', (320, 200), '#7947a8').save(stream, format='PNG')
    encoded = base64.b64encode(stream.getvalue()).decode()
    await wk.js("""(() => {const bytes=Uint8Array.from(atob(%s),c=>c.charCodeAt(0));
      const transfer=new DataTransfer();transfer.items.add(new File([bytes],'native.png',{type:'image/png'}));
      const input=document.querySelector('[aria-label="Design file"]');input.files=transfer.files;
      input.dispatchEvent(new Event('change',{bubbles:true}));return true;})()""" % json.dumps(encoded))
    before = store.path.read_bytes()
    await button(wk, 'Preview file')
    await wk.wait("[...document.querySelectorAll('.db-task-dialog button')].some(b=>b.textContent==='Add to board'&&!b.disabled)")
    assert store.path.read_bytes() == before
    await button(wk, 'Add to board')
    await wk.wait("!document.querySelector('.db-task-dialog') && [...document.querySelectorAll('.db-image img')].some(i=>i.complete&&i.naturalWidth===320)")
    original = store.state()['board']
    node = original['artboards'][-1]['children'][0]
    tool = next(tool for tool in _BASE_TOOLS if tool.name == 'edit_design_board')
    with context.bind_context(context.ToolContext(
        store=None, working=None, browser=None,
        session_id='s1', workspace=scripted.ws, emit=scripted.funnel,
    )):
        result = await tool.handler({'expected_revision': original['revision'], 'operations': [
            {'op': 'set_image', 'id': node['id'], 'image': {'alt': 'Native reviewed image', 'fit': 'contain'}},
            {'op': 'set_frame', 'id': node['id'], 'frame': {'x': 30, 'y': 40, 'width': 210, 'height': 130}},
            {'op': 'set_responsive', 'id': node['id'], 'breakpoint': 'phone', 'style': {'opacity': 0.5}},
        ]})
    assert not result.get('is_error'), result
    selector = json.dumps('[data-node-id="' + node['id'] + '"]')
    await wk.wait("document.querySelector(%s+' img')?.alt==='Native reviewed image'" % selector)
    assert await wk.js("[getComputedStyle(document.querySelector(%s)).left,"
                       "getComputedStyle(document.querySelector(%s)).width]"
                       % (selector, selector)) == ['30px', '210px']
    await button(wk, 'Review', '.db-review-banner')
    await button(wk, 'Before', '.db-review-banner')
    await wk.wait("document.querySelector(%s+' img')?.alt==='native.png'" % selector)
    await button(wk, 'After', '.db-review-banner')
    await wk.wait("document.querySelector(%s+' img')?.alt==='Native reviewed image'" % selector)
    await button(wk, 'Keep changes', '.db-review-banner')
    await wk.wait("document.querySelector('.db-review-banner').hidden")
    persisted = store.path.read_bytes()
    await field(wk, 'Display size', 'phone')
    await wk.wait("getComputedStyle(document.querySelector(%s)).opacity==='0.5'" % selector)
    await field(wk, 'Display size', 'base')
    await wk.wait("getComputedStyle(document.querySelector(%s)).opacity==='1'" % selector)
    assert store.path.read_bytes() == persisted
    await wk.call('snapshot', path=str(tmp_path / 'native-reviewed-image.png'))
    assert prompts == []


async def test_native_named_versions_compare_cancel_restore_and_undo(
    desktop_build, tmp_path, monkeypatch,
):
    _, wk, scripted, prompts = desktop_build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    store = DesignBoardStore(scripted.ws)
    store.create('lucid', 0)
    await open_board(wk)
    await more(wk, 'Named versions')
    await field(wk, 'Version name', 'Native baseline')
    await button(wk, 'Save version')
    await wk.wait("[...document.querySelectorAll('.db-task-dialog button')].some(b=>b.textContent==='Compare')")
    await button(wk, 'Close panel')
    await wk.js("(document.querySelector('[data-layer-id=\"agent-1-title\"]').click(),true)")
    await field(wk, 'Text', 'Native revised heading')
    await saved(wk)
    revised = store.state()['board']
    before = store.path.read_bytes()
    await more(wk, 'Named versions')
    await button(wk, 'Compare', '.db-task-dialog')
    await button(wk, 'Saved version', '.db-review-banner')
    await wk.wait("document.querySelector('[data-node-id=\"agent-1-title\"]').textContent==='Builder'")
    assert store.path.read_bytes() == before
    await button(wk, 'Current board', '.db-review-banner')
    await wk.wait("document.querySelector('[data-node-id=\"agent-1-title\"]').textContent==='Native revised heading'")
    await wk.js("""(() => {
      const fetch = window.fetch.bind(window);
      window.restoreCalls = [];
      window.fetch = (url, options) => {
        if (url === '/api/design-board' && options?.body) {
          const payload = JSON.parse(options.body);
          if (payload.action === 'version_restore') window.restoreCalls.push(payload);
        }
        return fetch(url, options);
      };
      window.confirmCalls = 0;
      window.confirm = () => (++window.confirmCalls, false);
      return true;
    })()""")
    await button(wk, 'Restore this version', '.db-review-banner')
    assert await wk.js('[window.confirmCalls, window.restoreCalls.length]') == [1, 0]
    assert store.path.read_bytes() == before
    await wk.js('(window.confirm=()=>true,true)')
    await button(wk, 'Restore this version', '.db-review-banner')
    await wk.wait("document.querySelector('[data-node-id=\"agent-1-title\"]').textContent==='Builder'")
    restored = store.state()['board']
    assert restored['revision'] > revised['revision']
    assert restored['artboards'][0]['children'][0]['children'][1]['text'] == 'Builder'
    await wk.wait("document.querySelector('[aria-label=\"Undo board edit\"]:not(:disabled)') !== null")
    await wk.js("(document.querySelector('[aria-label=\"Undo board edit\"]').click(),true)")
    await wk.wait("document.querySelector('[data-node-id=\"agent-1-title\"]').textContent==='Native revised heading'")
    undone = store.state()['board']
    assert undone['revision'] > restored['revision']
    assert undone['artboards'][0]['children'][0]['children'][1]['text'] == 'Native revised heading'
    assert prompts == []


async def test_native_prototype_reset_and_checks_stage_only_a_chat_draft(desktop_build, tmp_path, monkeypatch):
    _, wk, scripted, prompts = desktop_build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    store = DesignBoardStore(scripted.ws)
    document = store.create('blank', 0)['board']
    document['artboards'][0]['children'] = [
        {'id': 'content', 'type': 'group', 'name': 'Preview content', 'locked': False, 'style': {}, 'children': [
            {'id': 'heading', 'type': 'text', 'name': 'Low contrast heading', 'locked': False,
             'text': 'Temporary dialog', 'style': {'color': '#111118', 'background': '#111118'}}]},
        {'id': 'toggle', 'type': 'control', 'name': 'Toggle', 'locked': False, 'style': {},
         'control': {'kind': 'button', 'label': 'Toggle content', 'action': {'type': 'toggle', 'target_id': 'content'}}},
        {'id': 'dialog', 'type': 'control', 'name': 'Dialog', 'locked': False, 'style': {},
         'control': {'kind': 'button', 'label': 'Open dialog', 'action': {'type': 'dialog', 'target_id': 'content'}}},
    ]
    store.save(document, 1)
    await open_board(wk)
    before = store.path.read_bytes()
    await button(wk, 'Preview')
    await button(wk, 'Toggle content', '.db-world')
    await wk.wait("document.querySelector('[data-node-id=\"content\"]').getBoundingClientRect().width===0")
    await button(wk, 'Open dialog', '.db-world')
    await wk.wait("document.querySelector('[aria-label=\"Prototype dialog\"]')?.textContent.includes('Temporary dialog')")
    await button(wk, 'Dismiss preview')
    await button(wk, 'Reset preview')
    await wk.wait("document.querySelector('[data-node-id=\"content\"]').getBoundingClientRect().width>0")
    await button(wk, 'Edit')
    await wk.js("(document.getElementById('input').value='Existing owner draft',true)")
    await more(wk, 'Check design')
    await wk.wait("[...document.querySelectorAll('.db-task-dialog button')].some(b=>b.textContent==='Show layer')")
    await button(wk, 'Ask Dream to review')
    await wk.wait("document.getElementById('input').value.startsWith('Existing owner draft\\n\\n')")
    draft = await wk.js("document.getElementById('input').value")
    assert 'heading' in draft and 'read_design_board' in draft
    assert store.path.read_bytes() == before and prompts == []
