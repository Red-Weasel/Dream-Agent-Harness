"""The native WebKit renderer keeps excluded image pixels outside every crop fit."""
import io
import json

from PIL import Image

from dream import config
from dream.gui.design_board import DesignBoardStore
from dream.gui.design_board_files import BoardFileStore
from test_chat_artifact_webkit import desktop_build as _desktop_build

desktop_build = _desktop_build


async def test_native_crop_geometry_excludes_original_red_pixels_for_each_fit(
    desktop_build, tmp_path, monkeypatch,
):
    _, wk, scripted, prompts = desktop_build
    monkeypatch.setattr(config, 'VAR_DIR', tmp_path / 'private')
    image = Image.new('RGB', (400, 200), '#ff0000')
    image.paste('#0000ff', (100, 0, 300, 200))
    source = io.BytesIO()
    image.save(source, format='PNG')
    document = BoardFileStore(scripted.ws).import_file(
        source.getvalue(), 'stripes.png')['document']
    node = document['artboards'][0]['children'][0]
    node['frame'] = {'x': 20, 'y': 20, 'width': 240, 'height': 120}
    node['image'].update(crop={'x': .25, 'y': 0, 'width': .5, 'height': 1}, fit='contain')
    store = DesignBoardStore(scripted.ws)
    node = store.append_document(document, 0)['board']['artboards'][0]['children'][0]
    await wk.js("(document.getElementById('dream-nav-studio').click(),"
                "document.getElementById('art-design-board').click(),true)")
    await wk.wait('document.querySelector(".db-image img")?.complete'
                  '&&document.querySelector(".db-image img")?.naturalWidth===400')
    await wk.js("(document.querySelector('[data-layer-id=" + node['id'] + "]').click(),true)")
    selector = '[data-node-id="' + node['id'] + '"]'
    svg_selector = selector + ' .db-image-content > svg'
    for fit, aspect in [('contain', 'xMidYMid meet'), ('cover', 'xMidYMid slice'), ('fill', 'none')]:
        await wk.js('''(() => {const input=document.querySelector('[aria-label="Image fit"]');
          input.value=%s;input.dispatchEvent(new Event('change',{bubbles:true}));return true;})()'''
                    % json.dumps(fit))
        await wk.wait('document.querySelector(".db-status")?.textContent==="All changes saved"')
        await wk.wait('document.querySelector(%s)?.getAttribute("preserveAspectRatio")===%s'
                      % (json.dumps(svg_selector), json.dumps(aspect)))
        await wk.js('new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
        rect = await wk.js('''(() => {const r=document.querySelector(%s).getBoundingClientRect();
          return [r.x,r.y,r.width,r.height,innerWidth];})()''' % json.dumps(selector))
        path = tmp_path / ('native-crop-' + fit + '.png')
        await wk.call('snapshot', path=str(path))
        with Image.open(path) as snapshot:
            ratio = snapshot.width / rect[4]
            left, top, width, height = [round(value * ratio) for value in rect[:4]]
            raw = snapshot.convert('RGB').crop(
                (left + 3, top + 3, left + width - 3, top + height - 3)).tobytes()
            colors = list(zip(raw[::3], raw[1::3], raw[2::3], strict=True))
            red = sum(r > 200 and g < 40 and b < 40 for r, g, b in colors)
            blue = sum(b > 200 and r < 40 and g < 40 for r, g, b in colors)
        assert red == 0 and blue > 100, (fit, red, blue)
    assert prompts == []
