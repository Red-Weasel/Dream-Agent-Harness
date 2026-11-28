"""Independent photographic support checks for the decorative fiber animation.

These measure the original pixels, never the generated confidence scores. The
browser checks use a model-free real Studio page and traverse many travel phases.
"""
from collections import Counter
import hashlib
import json
import math
from pathlib import Path

from PIL import Image
import pytest

from dream.core.backends.base import Event
import test_chat_fibers

fibers = test_chat_fibers.fibers

ROOT = Path(__file__).resolve().parents[1]
ART = ROOT / 'dream/gui/static/dream-fibers.png'
GUIDES = ROOT / 'dream/gui/static/chat-fiber-paths.js'


def load_guides():
    assert GUIDES.is_file(), 'Missing image-derived fiber paths: approximate cubics are not sufficient'
    text = GUIDES.read_text()
    return json.loads(text[text.index('{'):text.rindex('}') + 1])


@pytest.fixture(scope='module')
def source_pixels():
    with Image.open(ART) as image:
        return image.convert('RGB').copy()


def blue(image, x, y):
    """Bilinear source sampling independent of path generator and browser code."""
    x = min(image.width - 1, max(0, x))
    y = min(image.height - 1, max(0, y))
    ix, iy = int(x), int(y)
    nx, ny = min(ix + 1, image.width - 1), min(iy + 1, image.height - 1)
    fx, fy = x - ix, y - iy
    return ((image.getpixel((ix, iy))[2] * (1 - fx) + image.getpixel((nx, iy))[2] * fx) * (1 - fy)
            + (image.getpixel((ix, ny))[2] * (1 - fx) + image.getpixel((nx, ny))[2] * fx) * fy)


def supported(image, points):
    points = list(points)
    levels = [blue(image, x, y) for x, y in points]
    # Thin and defocused fibers have different optical widths. Test several
    # cross-fiber offsets against actual source pixels, with no metadata input.
    ridges = [max(level - (blue(image, x, y - width) + blue(image, x, y + width)) / 2
                  for width in (4, 8, 16))
              for (x, y), level in zip(points, levels)]
    return {'count': len(points),
            'dark_fraction': sum(level < 16 for level in levels) / len(points),
            'ridge_fraction': sum(value >= 1.5 for value in ridges) / len(points)}


def dense_points(points):
    for a, b in zip(points, points[1:]):
        steps = max(1, math.ceil(math.hypot(b[0] - a[0], b[1] - a[1])))
        for step in range(steps):
            t = step / steps
            yield a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t
    yield points[-1][0], points[-1][1]


def test_every_dense_guide_follows_a_visible_continuous_photographic_ridge(source_pixels):
    data = load_guides()
    assert data['version'] == 1 and (data['width'], data['height']) == source_pixels.size
    assert data['imageSha256'] == hashlib.sha256(ART.read_bytes()).hexdigest()
    assert len(data['paths']) >= 28
    assert len({path['id'] for path in data['paths']}) == len(data['paths'])
    assert len({path['group'] for path in data['paths']}) == 4
    for path in data['paths']:
        points = path['points']
        assert len(points) >= 20
        assert all(len(point) == 3 and all(math.isfinite(v) for v in point) for point in points)
        assert all(0 <= x < data['width'] and 0 <= y < data['height'] and 0 <= strength <= 1 for x, y, strength in points)
        center = data['width'] / 2
        direction = 1 if points[0][0] < center else -1
        assert all(0 < direction * (b[0] - a[0]) <= 8 for a, b in zip(points, points[1:]))
        # A path can bend along a strand, but cannot switch across a band of them.
        assert all(abs(b[1] - a[1]) <= 4 * abs(b[0] - a[0]) for a, b in zip(points, points[1:]))
        assert abs(points[-1][0] - center) < abs(points[0][0] - center)
        evidence = supported(source_pixels, dense_points(points))
        assert evidence['dark_fraction'] <= .01, (path['id'], evidence)
        assert evidence['ridge_fraction'] >= .90, (path['id'], evidence)


async def test_visible_beads_follow_source_pixels_at_many_phases(fibers, source_pixels):
    _, page, _, errors = fibers
    scenes = await page.evaluate('Array.from({length:100},(_,i)=>DreamFibers.sample(i*137,1))')
    positions = [(bead['x'] * source_pixels.width, bead['y'] * source_pixels.height) for scene in scenes
                 for bead in scene['beads'] if bead['opacity'] > .08]
    assert len(positions) > 8000, 'Alignment must not be achieved by hiding most beads'
    evidence = supported(source_pixels, positions)
    assert evidence['dark_fraction'] <= .01, evidence
    assert evidence['ridge_fraction'] >= .90, evidence
    assert not errors


@pytest.mark.parametrize('width,count', [(1440, 210), (390, 105)])
async def test_visible_population_is_balanced_and_travel_is_continuous(fibers, width, count):
    _, page, _, errors = fibers
    await page.set_viewport_size({'width': width, 'height': 960 if width > 700 else 844})
    await page.wait_for_function('(n)=>DreamFibers.snapshot().beadCount===n', arg=count)
    paths = load_guides()['paths']
    frames = await page.evaluate('Array.from({length:80},(_,i)=>[DreamFibers.sample(i*173,1),DreamFibers.sample(i*173+1,1)])')
    groups = Counter()
    quadrants = Counter()
    movement = 0
    speeds = {}
    for before, after in frames:
        painted = before['beads'][:count]
        assert len(painted) == count
        frame_groups = Counter(paths[b['pathIndex']]['group'] for b in painted)
        assert len(frame_groups) == 4
        assert max(frame_groups.values()) - min(frame_groups.values()) <= 1
        groups.update(paths[b['pathIndex']]['group'] for b in painted if b['opacity'] > .08)
        # Verify actual positions as well as labels: relabeling clustered paths
        # cannot make an uneven scene pass this coverage check.
        quadrants.update((b['x'] < .5, b['y'] < .5) for b in painted if b['opacity'] > .08)
        for a, b in zip(painted, after['beads'][:count]):
            assert a['pathIndex'] == b['pathIndex']
            if b['progress'] < a['progress']:
                continue  # Reset is faded at the two ends, not a lateral jump.
            dx, dy = (b['x'] - a['x']) * 2048, (b['y'] - a['y']) * 1158
            distance = math.hypot(dx, dy)
            assert 0 < distance < 3, (a, b)
            assert abs(b['x'] - .5) <= abs(a['x'] - .5) + 1e-9
            speeds.setdefault(a['pathIndex'], []).append(distance)
            movement += 1
    assert movement >= count * 75
    assert max(groups.values()) / min(groups.values()) < 1.35
    assert len(quadrants) == 4
    assert max(quadrants.values()) / min(quadrants.values()) < 1.35
    # Arc-length motion should not speed up and stall merely because the fiber bends.
    assert all(max(values) / min(values) < 1.12 for values in speeds.values())
    assert not errors


@pytest.mark.parametrize('asset', ['missing', 'invalid-point', 'discontinuous', 'wrong-dimensions'])
async def test_unavailable_or_invalid_guides_keep_static_art_without_invented_paths(fibers, asset):
    _, page, _, errors = fibers
    async def guide(route):
        if asset == 'missing':
            await route.fulfill(status=404, body='')
        else:
            # Matched dimensions ensure point/gap cases reach geometry admission.
            data = load_guides()
            if asset == 'wrong-dimensions':
                data['width'] -= 1
            else:
                points = [[0, 500, 1], [100, 500, 1]]
                if asset == 'invalid-point':
                    points[1][0] = float('nan')
                data['paths'] = [{'id': 'bad', 'group': 'left-upper', 'points': points}]
            await route.fulfill(content_type='application/javascript',
                                body='window.DreamFiberPaths=' + json.dumps(data) + ';')
    await page.route('**/chat-fiber-paths.js*', guide)
    await page.reload()
    await page.wait_for_function('window.DreamFibers?.snapshot().ready')
    scene = await page.evaluate('DreamFibers.seek(8000,1)')
    assert scene['beads'] == [] and scene['filaments'] == []
    await page.evaluate('DreamFibers.resume();window.dispatchEvent(new CustomEvent("dream:work-state",{detail:{working:true}}))')
    await page.wait_for_timeout(100)
    state = await page.evaluate('DreamFibers.snapshot()')
    assert not state['imageAligned'] and not state['running']
    if asset in ('invalid-point', 'discontinuous'):
        assert state['rejectedPaths'] == 1, 'Bad geometry must reach per-path admission'
    assert await page.locator('.dream-fibers img').evaluate('i=>i.complete&&i.naturalWidth>0')
    assert not errors


async def test_destroy_removes_animation_and_cannot_restart_from_events(fibers):
    server, page, _, errors = fibers
    await test_chat_fibers.report(server, page)
    server.bus.publish(Event('turn_start', {}))
    await page.wait_for_function('DreamFibers.snapshot().running&&DreamFibers.snapshot().frames>1')
    frozen = await page.evaluate("""()=>{
        window.retiredFibers=DreamFibers;
        retiredFibers.destroy();
        return retiredFibers.snapshot();
    }""")
    assert await page.evaluate('window.DreamFibers===undefined')
    assert await page.locator('.dream-fibers').count() == 0
    assert not await page.locator('.split').evaluate("n=>n.classList.contains('dream-fibers-ready')")
    await page.evaluate("""()=>{
        document.documentElement.dataset.dreamView='home';
        window.dispatchEvent(new CustomEvent('dream:work-state',{detail:{working:true}}));
        document.dispatchEvent(new Event('visibilitychange'));
        window.dispatchEvent(new Event('resize'));
    }""")
    await page.set_viewport_size({'width': 1000, 'height': 800})
    await page.evaluate("""()=>{
        document.documentElement.dataset.dreamView='chat';
        window.dispatchEvent(new Event('pageshow'));
        window.dispatchEvent(new CustomEvent('dream:work-state',{detail:{working:true}}));
        document.dispatchEvent(new Event('visibilitychange'));
    }""")
    await page.wait_for_timeout(180)
    after = await page.evaluate('retiredFibers.snapshot()')
    assert after['frames'] == frozen['frames']
    assert after['elapsedMs'] == frozen['elapsedMs']
    assert not after['running']
    assert await page.evaluate('window.DreamFibers===undefined')
    assert await page.locator('.dream-fibers').count() == 0
    assert not errors
