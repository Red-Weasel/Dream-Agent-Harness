"""Data-only studio validation, named versions, components and local checks.

Everything here operates on supplied design data. It does not read mapped source
files, execute prototype actions, fetch image URLs or contact a model.
"""
from __future__ import annotations

import copy
import math
import re

from .design_board import (
    BoardError, _ID, _color, _json_bytes, _keys, _number, _objects, _style,
    _subtree_locked, _text, validate_document,
)

MAX_VERSIONS = 10
MAX_VERSIONS_BYTES = 10 * 256 * 1024 + 16 * 1024
MAX_COMPONENT_HISTORY = 5
_BREAKPOINTS = {'phone', 'tablet', 'desktop'}
_ASSET_ID = re.compile(r'[0-9a-f]{64}\Z')
_BINDING_PROPERTIES = {'text', 'color', 'background', 'fontSize', 'fontFamily'}


def _safe_id(value, label='Object ID'):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise BoardError(f'{label} must be a safe ID of at most 64 characters.')
    return value


def validate_action(action):
    _keys(action, {'type', 'target_id'})
    if action['type'] not in ('navigate', 'toggle', 'dialog', 'close'):
        raise BoardError('Choose a navigation, toggle, dialog or close prototype action.')
    _safe_id(action['target_id'], 'Prototype target')


def validate_source_binding(binding):
    _keys(binding, {'path', 'component'}, {'property', 'match', 'format', 'prefix', 'suffix'})
    path = _text(binding['path'], 1024, 'Source path', empty=False)
    if (path.startswith('/') or '\\' in path or ':' in path or path != path.strip()
            or any(part in ('', '.', '..') for part in path.split('/'))
            or any(ord(char) < 32 for char in path)):
        raise BoardError('Source mappings need a plain path relative to the workspace.')
    _text(binding['component'], 120, 'Source component', empty=False)
    present = {key for key in ('property', 'match', 'format') if key in binding}
    if present and len(present) != 3:
        raise BoardError('Complete the property, source match and format mapping together.')
    if ('prefix' in binding) != ('suffix' in binding):
        raise BoardError('Source contexts must be a complete pair.')
    if 'property' in binding and (not isinstance(binding['property'], str) or binding['property'] not in _BINDING_PROPERTIES):
        raise BoardError('Unsupported mapped design property.')
    if 'match' in binding:
        _text(binding['match'], 2000, 'Exact source anchor', empty=False)
    for key in ('prefix', 'suffix'):
        if key in binding:
            if not isinstance(binding[key], str) or len(binding[key]) > 500:
                raise BoardError('Source contexts are limited to 500 characters.')
            _text(binding[key].replace('\r\n', '\n'), 500, f'Source {key}')
    if 'format' in binding and binding['format'] not in ('raw', 'html-text', 'js-string', 'css-value'):
        raise BoardError('Unsupported source anchor format.')


def validate_import_source(source):
    _keys(source, {'name', 'sha256', 'format', 'page'})
    _text(source['name'], 240, 'Imported file name', empty=False)
    if not isinstance(source['sha256'], str) or not _ASSET_ID.fullmatch(source['sha256']):
        raise BoardError('Imported source digest must be SHA-256.')
    if source['format'] not in ('png', 'jpg', 'jpeg', 'webp', 'gif', 'bmp', 'tif', 'tiff', 'svg', 'pdf', 'pptx', 'potx'):
        raise BoardError('Unsupported imported source format.')
    _number(source['page'], 1, 100000, 'Imported page', integer=True)


def validate_node_extensions(node):
    if 'frame' in node:
        frame = node['frame']
        _keys(frame, {'x', 'y', 'width', 'height'})
        for axis in ('x', 'y'):
            _number(frame[axis], -8192, 8192, f'Frame {axis}')
        for dimension in ('width', 'height'):
            _number(frame[dimension], 1, 8192, f'Frame {dimension}')
    if 'responsive' in node:
        _keys(node['responsive'], (), _BREAKPOINTS)
        for style in node['responsive'].values():
            _style(style)
    if 'source_binding' in node:
        validate_source_binding(node['source_binding'])
    if 'component' in node:
        component = node['component']
        _keys(component, {'id', 'state', 'version', 'node_ids'})
        _safe_id(component['id'], 'Component ID')
        _safe_id(component['state'], 'Component state')
        _number(component['version'], 1, 2**53 - 1, 'Component version', integer=True)
        if not isinstance(component['node_ids'], dict) or not 1 <= len(component['node_ids']) <= 400:
            raise BoardError('A component needs a bounded source-to-instance ID map.')
        for source, instance in component['node_ids'].items():
            _safe_id(source, 'Component source ID')
            _safe_id(instance, 'Component instance ID')
        if len(set(component['node_ids'].values())) != len(component['node_ids']):
            raise BoardError('Component instance IDs must be distinct.')
    if node.get('type') != 'image':
        if 'image' in node:
            raise BoardError('Only image objects have image configuration.')
        return
    _keys(node['image'], {'asset_id', 'alt', 'fit'}, {'crop'})
    image = node['image']
    if not isinstance(image['asset_id'], str) or not _ASSET_ID.fullmatch(image['asset_id']):
        raise BoardError('Images must reference a local imported asset digest.')
    _text(image['alt'], 500, 'Image alternative text')
    if image['fit'] not in ('cover', 'contain', 'fill'):
        raise BoardError('Choose cover, contain or fill for image fit.')
    if 'crop' in image:
        crop = image['crop']
        _keys(crop, {'x', 'y', 'width', 'height'})
        for axis in ('x', 'y'):
            _number(crop[axis], 0, 1, f'Crop {axis}')
        for dimension in ('width', 'height'):
            _number(crop[dimension], 0.001, 1, f'Crop {dimension}')
        if crop['x'] + crop['width'] > 1.000000001 or crop['y'] + crop['height'] > 1.000000001:
            raise BoardError('The crop rectangle must stay inside the image.')


def validate_document_references(document):
    objects = _objects(document)
    owners = {}
    def visit(node, owner):
        owners[node['id']] = owner
        for child in node.get('children', []):
            visit(child, owner)
    for artboard in document['artboards']:
        visit(artboard, artboard['id'])
    for identifier, (node, parent, _) in objects.items():
        action = node.get('control', {}).get('action')
        if action:
            target = objects.get(action['target_id'])
            if target is None:
                raise BoardError('A prototype target no longer exists; remove or change its action first.')
            if action['type'] == 'navigate':
                if target[1] is not None:
                    raise BoardError('Navigation actions must target an artboard.')
            elif target[1] is None or owners[target[0]['id']] != owners[identifier]:
                raise BoardError('Toggle and dialog actions target objects in the same artboard.')
            elif action['type'] in ('dialog', 'close') and target[0].get('type') != 'group':
                raise BoardError('Dialog and close actions must target a group.')
        if 'component' in node:
            if parent is None:
                raise BoardError('Component instances belong inside artboards.')
            subtree = set()
            def collect(item):
                subtree.add(item['id'])
                for child in item.get('children', []):
                    collect(child)
            collect(node)
            values = set(node['component']['node_ids'].values())
            # Owners may remove children; their historical IDs remain in the map
            # so sync can preserve those deliberate removals.
            if node['id'] not in values or any(value in objects and value not in subtree for value in values):
                raise BoardError('Component ID mappings cannot point outside their instance.')


def version_summary(versions):
    return [{key: entry[key] for key in ('id', 'name', 'revision', 'created_at')} for entry in versions]


def validate_versions(versions):
    if not isinstance(versions, list) or len(versions) > MAX_VERSIONS:
        raise BoardError('Keep at most 10 named versions. Delete one before saving another.')
    if len(_json_bytes(versions)) > MAX_VERSIONS_BYTES:
        raise BoardError('Named versions exceed their storage limit.')
    ids = set()
    for version in versions:
        _keys(version, {'id', 'name', 'revision', 'created_at', 'document'})
        _safe_id(version['id'], 'Version ID')
        if version['id'] in ids:
            raise BoardError('Named version IDs must be distinct.')
        ids.add(version['id'])
        _text(version['name'], 120, 'Version name', empty=False)
        _number(version['revision'], 1, 2**53 - 1, 'Version revision', integer=True)
        _text(version['created_at'], 64, 'Version timestamp', empty=False)
        if not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?\+00:00', version['created_at']):
            raise BoardError('Named versions require a UTC timestamp.')
        validated = validate_document(version['document'])
        if validated['revision'] != version['revision']:
            raise BoardError('Named version revision does not match its document.')
    return copy.deepcopy(versions)


def _rgb(value):
    if not isinstance(value, str) or value == 'transparent':
        return None
    _color(value)
    digits = value[1:]
    if len(digits) in (3, 4):
        digits = ''.join(char * 2 for char in digits)
    if len(digits) == 8 and digits[6:].lower() != 'ff':
        return None  # Contrast needs compositing; do not report a false exact ratio.
    return [int(digits[index:index + 2], 16) / 255 for index in (0, 2, 4)]


def _luminance(rgb):
    linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4 for value in rgb]
    return sum(value * coefficient for value, coefficient in zip(linear, (0.2126, 0.7152, 0.0722)))


def design_checks(document, breakpoint='base'):
    if not isinstance(breakpoint, str) or breakpoint not in _BREAKPOINTS | {'base'}:
        raise BoardError('Choose base, phone, tablet or desktop for design checks.')
    checks = []
    def add(node, artboard, code, message, severity='warning'):
        checks.append({'id': node['id'], 'artboard_id': artboard['id'], 'code': code,
                       'severity': severity, 'message': message})
    def visit(node, artboard, inherited, bounds):
        typography = {key: inherited[key] for key in ('color', 'fontSize', 'fontWeight', 'fontFamily') if key in inherited}
        style = {**typography, **node.get('style', {}), **node.get('responsive', {}).get(breakpoint, {})}
        backdrop = style.get('background', 'transparent')
        background = inherited.get('_background') if backdrop == 'transparent' else _rgb(backdrop)
        style['_background'] = background
        style['_opaque'] = inherited.get('_opaque', True) and style.get('opacity', 1) == 1
        text = node.get('text', '')
        if text and style['_opaque']:
            foreground = _rgb(style.get('color', '#eeeeF4'))
            if foreground is not None and background is not None:
                a, b = sorted((_luminance(foreground), _luminance(background)))
                ratio = (b + 0.05) / (a + 0.05)
                size = style.get('fontSize', 16)
                weight = style.get('fontWeight', 400)
                bold = weight == 'bold' or isinstance(weight, (int, float)) and weight >= 700
                threshold = 3 if size >= 24 or size >= 18.66 and bold else 4.5
                if ratio < threshold:
                    add(node, artboard, 'contrast', f'Text contrast is approximately {ratio:.2f}:1; aim for {threshold}:1.')
        frame = copy.deepcopy(node.get('frame'))
        if frame:
            for dimension in ('width', 'height'):
                if type(style.get(dimension)) in (int, float):
                    frame[dimension] = style[dimension]
        if frame and bounds:
            if (frame['x'] < 0 or frame['y'] < 0 or frame['x'] + frame['width'] > bounds[0]
                    or frame['y'] + frame['height'] > bounds[1]):
                add(node, artboard, 'outside-parent', 'This object extends beyond its parent bounds.')
        if text and frame:
            size = style.get('fontSize', 16)
            padding = style.get('padding', 0)
            chars_per_line = max(1, (frame['width'] - 2 * padding) / (size * 0.55))
            lines = sum(max(1, math.ceil(len(line) / chars_per_line)) for line in text.split('\n'))
            if lines * size * 1.25 + 2 * padding > frame['height']:
                add(node, artboard, 'text-fit-estimate', 'Text may overflow this frame; verify with the selected font in Preview.', 'info')
        if node.get('type') == 'image' and not node['image']['alt'].strip():
            add(node, artboard, 'image-alt', 'Add alternative text, or confirm this image is decorative.')
        if node.get('type') == 'control' and not node['control']['label'].strip():
            add(node, artboard, 'control-label', 'Give this control a visible, descriptive label.')
        child_bounds = list(bounds) if bounds else [None, None]
        for index, dimension in enumerate(('width', 'height')):
            if frame:
                child_bounds[index] = frame[dimension]
            elif type(style.get(dimension)) in (int, float) and style[dimension] > 0:
                child_bounds[index] = style[dimension]
        for child in node.get('children', []):
            visit(child, artboard, style, child_bounds)
    for artboard in document['artboards']:
        inherited = {'_background': _rgb(artboard['background'])}
        for node in artboard['children']:
            visit(node, artboard, inherited, ({'phone': 390, 'tablet': 768, 'desktop': 1280}.get(breakpoint, artboard['width']), artboard['height']))
    return checks


def validate_component_entry(entry):
    _keys(entry, {'id', 'name', 'kind', 'version', 'states', 'history'})
    _number(entry['version'], 1, 2**53 - 1, 'Component definition version', integer=True)
    def states(value):
        if not isinstance(value, dict) or not 1 <= len(value) <= 8:
            raise BoardError('A component supports 1–8 named states.')
        for name, document in value.items():
            _safe_id(name, 'State name')
            valid = validate_document(document)
            if len(valid['artboards']) != 1 or len(valid['artboards'][0]['children']) != 1:
                raise BoardError('Each component state needs exactly one root object.')
            if any('component' in node for node, _, _ in _objects(valid).values()):
                raise BoardError('Component definitions cannot contain linked instances.')
    states(entry['states'])
    history = entry['history']
    if not isinstance(history, list) or len(history) > MAX_COMPONENT_HISTORY:
        raise BoardError('Component history exceeds its limit.')
    seen = set()
    for previous in history:
        _keys(previous, {'version', 'states'})
        _number(previous['version'], 1, entry['version'] - 1, 'Earlier component version', integer=True)
        if previous['version'] in seen:
            raise BoardError('Component history versions must be distinct.')
        seen.add(previous['version'])
        states(previous['states'])


def _remap_tree(root, mapping, *, remove_components=False):
    result = copy.deepcopy(root)
    def visit(node):
        node['id'] = mapping.get(node['id'], node['id'])
        action = node.get('control', {}).get('action')
        if action:
            action['target_id'] = mapping.get(action['target_id'], action['target_id'])
        if 'component' in node:
            if remove_components:
                node.pop('component')
            else:
                node['component']['node_ids'] = {key: mapping.get(value, value)
                                                for key, value in node['component']['node_ids'].items()}
        for child in node.get('children', []):
            visit(child)
    visit(result)
    return result


def component_snapshot(document, target_id):
    from .design_board_exchange import snapshot

    if not isinstance(target_id, str):
        raise BoardError('Select one object or group to define a component.')
    objects = _objects(document)
    if target_id not in objects or objects[target_id][1] is None:
        raise BoardError('Select an object or group inside an artboard.')
    selected, selection_type = snapshot(document, [target_id])
    if selection_type != 'nodes':
        raise BoardError('Components need an object or group selection.')
    root = selected['artboards'][0]['children'][0]
    component = root.get('component')
    reverse = {value: key for key, value in component['node_ids'].items()} if component else {}
    selected['artboards'][0]['children'] = [_remap_tree(root, reverse, remove_components=True)]
    for annotation in selected['notes'] + selected['artboards'][0].get('markup', []):
        if 'node_id' in annotation:
            annotation['node_id'] = reverse.get(annotation['node_id'], annotation['node_id'])
    return validate_document(selected)


def normalize_component_root(document, identifier):
    result = copy.deepcopy(document)
    root = result['artboards'][0]['children'][0]
    old_id = root['id']
    if old_id == identifier:
        return result
    result['artboards'][0]['children'] = [_remap_tree(root, {old_id: identifier})]
    for annotation in result['notes'] + result['artboards'][0].get('markup', []):
        if annotation.get('node_id') == old_id:
            annotation['node_id'] = identifier
    return validate_document(result)


def place_inserted_node(node, parent, offset=0):
    """Give new unpositioned objects a frame only in an existing free layout."""
    if not isinstance(node, dict):
        raise BoardError('New objects require a design object, not another value.')
    siblings = parent.get('children', [])
    free = parent.get('layout') == 'free' or (parent.get('type') == 'group' and siblings
                                             and all('frame' in child for child in siblings))
    if not free or 'frame' in node:
        return
    style = node.get('style')
    _style(style)
    default_height = 180 if node.get('type') == 'group' else {
        'radio': 150, 'textarea': 120}.get(node.get('control', {}).get('kind'), 64)
    def dimension(name, default):
        value = style.get(name)
        return value if type(value) in (int, float) and 1 <= value <= 8192 else default
    step = 24 + ((len(siblings) + offset) % 6) * 16
    node['frame'] = {'x': step, 'y': step, 'width': dimension('width', 240),
                     'height': dimension('height', default_height)}
    style.pop('width', None)
    style.pop('height', None)


def component_insert(document, entry, parent_id, state_name):
    from .design_board_exchange import fresh_copy

    _safe_id(state_name, 'State name')
    if state_name not in entry['states']:
        raise BoardError('That component state does not exist.')
    result = copy.deepcopy(document)
    objects = _objects(result)
    if not isinstance(parent_id, str) or parent_id not in objects:
        raise BoardError('Choose a destination artboard or group.')
    parent, _, locked = objects[parent_id]
    if locked or 'children' not in parent or 'reference' in parent:
        raise BoardError('Choose an unlocked, editable destination artboard or group.')
    owner = parent
    while objects[owner['id']][1] is not None:
        owner = objects[owner['id']][1]
    original = entry['states'][state_name]
    imported = fresh_copy(original)
    old_root = original['artboards'][0]['children'][0]
    new_root = imported['artboards'][0]['children'][0]
    mapping = {}
    def pair(old, new):
        mapping[old['id']] = new['id']
        for left, right in zip(old.get('children', []), new.get('children', [])):
            pair(left, right)
    pair(old_root, new_root)
    new_root['component'] = {'id': entry['id'], 'state': state_name,
                             'version': entry['version'], 'node_ids': mapping}
    new_root = _remap_tree(new_root, {imported['artboards'][0]['id']: owner['id']})
    place_inserted_node(new_root, parent)
    parent['children'].append(new_root)
    for note in imported['notes']:
        note['artboard_id'] = owner['id']
    result['notes'].extend(imported['notes'])
    if imported['artboards'][0].get('markup'):
        owner.setdefault('markup', []).extend(imported['artboards'][0]['markup'])
    return validate_document(result), new_root['id']


_MISSING = object()


def _copy_value(value):
    return _MISSING if value is _MISSING else copy.deepcopy(value)


def _merge_value(base, current, updated):
    """Three-way property merge: local differences win over definition updates."""
    if current == base:
        return _copy_value(updated)
    if updated == base or current is _MISSING or updated is _MISSING:
        return _copy_value(current)
    if all(isinstance(value, dict) for value in (base, current, updated)):
        merged = {}
        for key in base.keys() | current.keys() | updated.keys():
            value = _merge_value(base.get(key, _MISSING), current.get(key, _MISSING), updated.get(key, _MISSING))
            if value is not _MISSING:
                merged[key] = value
        return merged
    return _copy_value(current)


def _merge_node(base, current, updated):
    if current is _MISSING:
        return _MISSING  # An owner-deleted object stays deleted.
    if updated is _MISSING:
        return _MISSING if current == base else copy.deepcopy(current)
    if base is _MISSING:
        return copy.deepcopy(current)
    if current == base:
        return copy.deepcopy(updated)
    if current.get('type') != updated.get('type'):
        raise BoardError('This state changes an overridden object type. Detach the instance or insert that state anew.')
    fields = (base.keys() | current.keys() | updated.keys()) - {'id', 'children', 'component'}
    result = {'id': current['id']}
    for field in fields:
        value = _merge_value(base.get(field, _MISSING), current.get(field, _MISSING), updated.get(field, _MISSING))
        if value is not _MISSING:
            result[field] = value
    if 'children' in current:
        old = {node['id']: node for node in base.get('children', [])}
        live = {node['id']: node for node in current.get('children', [])}
        new = {node['id']: node for node in updated.get('children', [])}
        # Definition reorder is accepted only if the owner left the old order intact.
        order = list(new) if list(live) == list(old) else list(live)
        order.extend(identifier for identifier in new if identifier not in order and identifier not in old)
        order.extend(identifier for identifier in live if identifier not in order)
        children = []
        for identifier in order:
            if identifier not in old and identifier not in live:
                children.append(copy.deepcopy(new[identifier]))
                continue
            child = _merge_node(old.get(identifier, _MISSING), live.get(identifier, _MISSING), new.get(identifier, _MISSING))
            if child is not _MISSING:
                children.append(child)
        result['children'] = children
    return result


def component_sync(document, entry, target_id, state_name=None):
    from uuid import uuid4

    result = copy.deepcopy(document)
    objects = _objects(result)
    if target_id not in objects:
        raise BoardError('A selected instance no longer exists.')
    root, parent, locked = objects[target_id]
    if parent is None or 'component' not in root or root['component']['id'] != entry['id']:
        raise BoardError('Select a linked instance of this component.')
    if locked or _subtree_locked(root):
        raise BoardError('Unlock the instance and its contents before syncing.')
    link = root['component']
    previous = entry if link['version'] == entry['version'] else next(
        (item for item in entry['history'] if item['version'] == link['version']), None)
    if previous is None or link['state'] not in previous['states']:
        raise BoardError('The original definition has expired. Detach this instance or insert a new one.')
    state_name = link['state'] if state_name is None else _safe_id(state_name, 'State name')
    if state_name not in entry['states']:
        raise BoardError('That component state does not exist.')
    owner = parent
    while objects[owner['id']][1] is not None:
        owner = objects[owner['id']][1]
    base_board = previous['states'][link['state']]['artboards'][0]
    updated_board = entry['states'][state_name]['artboards'][0]
    base = base_board['children'][0]
    updated = _remap_tree(updated_board['children'][0], {updated_board['id']: base_board['id']})
    # Named states may be authored from another object; retain the instance root.
    if updated['id'] != base['id']:
        updated = _remap_tree(updated, {updated['id']: base['id']}, remove_components=True)
    mapping = copy.deepcopy(link['node_ids'])
    owner_added = set()
    def owner_nodes(node):
        if node['id'] not in mapping.values():
            owner_added.add(node['id'])
        for child in node.get('children', []):
            owner_nodes(child)
    owner_nodes(root)
    reverse = {value: key for key, value in mapping.items()}
    reverse[owner['id']] = base_board['id']
    canonical = _remap_tree(root, reverse, remove_components=True)
    merged = _merge_node(base, canonical, updated)
    def assign(node):
        # Owner-added objects retain IDs; new definition nodes get fresh instance IDs.
        if node['id'] not in mapping:
            mapping[node['id']] = node['id'] if node['id'] in owner_added else 'copy-' + uuid4().hex
        for child in node.get('children', []):
            assign(child)
    assign(merged)
    replacement = _remap_tree(merged, {**mapping, base_board['id']: owner['id']})
    replacement['component'] = {'id': entry['id'], 'state': state_name,
                                 'version': entry['version'], 'node_ids': mapping}
    old_ids = set()
    new_ids = set()
    def collect(node, target):
        target.add(node['id'])
        for child in node.get('children', []):
            collect(child, target)
    collect(root, old_ids)
    collect(replacement, new_ids)
    removed = old_ids - new_ids
    # Preserve owner annotations: deleting their targets requires an explicit edit.
    if any(note.get('node_id') in removed for note in result['notes']) or any(
            mark.get('node_id') in removed for artboard in result['artboards'] for mark in artboard.get('markup', [])):
        raise BoardError('Sync would remove an annotated object. Move its notes or detach the instance first.')
    parent['children'][parent['children'].index(root)] = replacement
    return validate_document(result)
