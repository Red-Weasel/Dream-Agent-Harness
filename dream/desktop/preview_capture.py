"""Capture only the visible artifact in the trusted Studio document.

The native window polls an explicit markup request. Untrusted artifact frames
receive no Python bridge, token, or ability to choose a desktop capture region.
"""
from __future__ import annotations

import base64
import io
import json
import math
import re

MAX_PIXELS = 8_000_000
MAX_PNG_BYTES = 20 * 1024 * 1024
REQUEST_SCRIPT = """JSON.stringify((() => {
  const api = window.DreamPreviewMarkup;
  if (!api) return null;
  api.nativeReady();
  const request = api.captureRequest();
  const body = document.getElementById('artbody');
  const panel = document.getElementById('artpanel');
  if (!request || !body || !panel?.classList.contains('open')) return null;
  const r = body.getBoundingClientRect();
  return {...request, rect: {x:r.x,y:r.y,width:r.width,height:r.height},
    viewport: {width:innerWidth,height:innerHeight}};
})())"""


def capture_request(raw, session_id, workspace):
    """Bound and validate the native poll result before allocating pixels."""
    if not isinstance(raw, str) or len(raw) > 12_000:
        return None
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(value, dict):
        return None
    if not isinstance(value.get('id'), str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,80}', value['id']):
        return None
    identity = value.get('identity')
    if not isinstance(identity, dict) or identity.get('session_id') != session_id or identity.get('workspace') != workspace:
        return None
    for name, maximum in (('session_id', 256), ('workspace', 4096), ('key', 4096), ('digest', 100)):
        if not isinstance(identity.get(name), str) or not 1 <= len(identity[name]) <= maximum:
            return None
    if type(identity.get('version')) is not int or not 1 <= identity['version'] <= 1_000_000:
        return None
    rect, viewport = value.get('rect'), value.get('viewport')
    if not isinstance(rect, dict) or not isinstance(viewport, dict):
        return None
    numbers = [rect.get(k) for k in ('x', 'y', 'width', 'height')] + [viewport.get(k) for k in ('width', 'height')]
    if any(type(n) not in (int, float) or not math.isfinite(n) for n in numbers):
        return None
    x, y, width, height, vw, vh = numbers
    if min(x, y) < 0 or min(width, height, vw, vh) < 1 or max(vw, vh) > 8192:
        return None
    if x + width > vw + 1 or y + height > vh + 1 or width * height > MAX_PIXELS:
        return None
    return {k: value[k] for k in ('id', 'identity', 'rect', 'viewport')}


def crop_png(surface, request):
    """Crop WebKit's raster using its actual scale, including HiDPI displays."""
    import cairo

    rect, viewport = request['rect'], request['viewport']
    sx = surface.get_width() / viewport['width']
    sy = surface.get_height() / viewport['height']
    x, y = round(rect['x'] * sx), round(rect['y'] * sy)
    width, height = round(rect['width'] * sx), round(rect['height'] * sy)
    if min(width, height) < 1 or width * height > MAX_PIXELS:
        raise ValueError('The preview is too large to capture. Make the window smaller and try again.')
    if x < 0 or y < 0 or x + width > surface.get_width() or y + height > surface.get_height():
        raise ValueError('The preview moved during capture. Try again.')
    cropped = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
    context = cairo.Context(cropped)
    context.set_source_surface(surface, -x, -y)
    context.paint()
    output = io.BytesIO()
    cropped.write_to_png(output)
    data = output.getvalue()
    if len(data) > MAX_PNG_BYTES:
        raise ValueError('The preview image is too large. Make the window smaller and try again.')
    return data


class PreviewCapture:
    def __init__(self, window):
        self.window = window
        self.busy = False

    def binding(self):
        window = self.window
        return (window.address_info, window.session_id, str(window.workspace_path))

    def current(self, binding):
        window = self.window
        return (binding == self.binding() and window._trusted_studio_document()
                and window.workspace.get_visible_child_name() == 'studio')

    def poll(self):
        binding = self.binding()
        if self.busy or not self.current(binding):
            return
        self.busy = True
        self.window.studio.run_javascript(REQUEST_SCRIPT, None, self._requested, binding)

    def _requested(self, view, result, binding):
        try:
            raw = view.run_javascript_finish(result).get_js_value().to_string()
            if not self.current(binding):
                self.busy = False
                return
            request = capture_request(raw, binding[1], binding[2])
            if request is None:
                self.busy = False
                return
            import gi
            gi.require_version('WebKit2', '4.1')
            gi.require_foreign('cairo')
            from gi.repository import WebKit2
            view.get_snapshot(WebKit2.SnapshotRegion.VISIBLE, WebKit2.SnapshotOptions.NONE,
                              None, self._captured, (binding, request))
        except Exception:
            self.busy = False
            if 'request' in locals() and request is not None:
                self._deliver(binding, request, error='Preview capture is unavailable. Attach a screenshot or try again.')

    def _captured(self, view, result, data):
        binding, request = data
        try:
            surface = view.get_snapshot_finish(result)
            if not self.current(binding):
                return
            png = crop_png(surface, request)
            self._deliver(binding, request, image='data:image/png;base64,' + base64.b64encode(png).decode('ascii'))
        except Exception:
            self._deliver(binding, request, error='The preview could not be captured. Attach a screenshot or try again.')
        finally:
            self.busy = False

    def _deliver(self, binding, request, **result):
        if not self.current(binding):
            return
        payload = json.dumps({**request, **result})
        self.window.studio.run_javascript('window.DreamPreviewMarkup?.captureResult(' + payload + ')', None, None, None)


def sync_preview_capture(window):
    capture = getattr(window, '_preview_capture', None)
    if capture is None:
        capture = window._preview_capture = PreviewCapture(window)
    capture.poll()
