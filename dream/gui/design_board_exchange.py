"""Bounded data-only exchange, detached templates and visual revision summaries.

No file paths are imported, no URLs fetched, and no application source is edited.
The store owns locking and persistence; these helpers only transform validated data.
"""
from __future__ import annotations

import copy
from uuid import uuid4

from .design_board import (
    BoardError, MAX_DOCUMENT_BYTES, _ID, _json_bytes, _keys, _objects, _style,
    _text, validate_document,
)

MAX_EXCHANGE_BYTES = MAX_DOCUMENT_BYTES + 64 * 1024
MAX_LIBRARY_BYTES = 1024 * 1024
MAX_LIBRARY_ENTRIES = 24


def parse_import(value):
    if len(_json_bytes(value)) > MAX_EXCHANGE_BYTES:
        raise BoardError('Recovery document exceeds 320 KiB.')
    drafts = []
    if isinstance(value, dict) and 'board' in value:
        _keys(value, {'board', 'unapplied_option_drafts'}, {'recovery_format'})
        if value.get('recovery_format', 'dream-design-board-recovery-v1') != 'dream-design-board-recovery-v1':
            raise BoardError('Unsupported recovery format.')
        drafts = value['unapplied_option_drafts']
        document = validate_document(value['board'])
    else:
        document = validate_document(value)
    if not isinstance(drafts, list) or len(drafts) > 400:
        raise BoardError('Recovery drafts must be a bounded list.')
    objects = _objects(document)
    seen = set()
    for draft in drafts:
        _keys(draft, {'node_id', 'options_text'})
        identifier = draft['node_id']
        if not isinstance(identifier, str) or identifier in seen or identifier not in objects:
            raise BoardError('Each recovery draft must identify a different existing control.')
        node = objects[identifier][0]
        if node.get('type') != 'control' or node['control']['kind'] not in ('select', 'radio'):
            raise BoardError('Option drafts belong to select or radio controls.')
        _text(draft['options_text'], 32000, 'Unapplied options')
        seen.add(identifier)
    if len(_json_bytes(drafts)) > 64 * 1024:
        raise BoardError('Recovery option drafts exceed 64 KiB.')
    return document, copy.deepcopy(drafts)


def counts(document):
    return {'artboard_count': len(document['artboards']),
            'node_count': len(_objects(document)) - len(document['artboards']),
            'note_count': len(document['notes'])}


def selected_roots(document, identifiers):
    if (not isinstance(identifiers, list) or not 1 <= len(identifiers) <= 400
            or any(not isinstance(identifier, str) for identifier in identifiers)
            or len(set(identifiers)) != len(identifiers)):
        raise BoardError('Select 1–400 distinct object IDs.')
    objects = _objects(document)
    if any(identifier not in objects for identifier in identifiers):
        raise BoardError('A selected object no longer exists.')
    selected = set(identifiers)
    roots = []
    # Traversal order preserves original visual sibling order regardless of click order.
    for identifier, (node, parent, _) in objects.items():
        if identifier not in selected:
            continue
        ancestor = parent
        while ancestor and ancestor['id'] not in selected:
            ancestor = objects[ancestor['id']][1]
        if ancestor is None:
            roots.append(node)
    return roots


def snapshot(document, target_ids=None):
    source = copy.deepcopy(document)
    source['revision'] = 0
    if target_ids is None or target_ids == []:
        return source, 'board'
    roots = selected_roots(document, target_ids)
    artboard_ids = {item['id'] for item in document['artboards']}
    selected = {node['id'] for node in roots}
    if selected <= artboard_ids:
        source['artboards'] = [item for item in source['artboards'] if item['id'] in selected]
        source['notes'] = [note for note in source['notes'] if note['artboard_id'] in selected]
        return validate_document(source), 'artboards'
    if selected & artboard_ids:
        raise BoardError('Save artboards or objects as a template, not both together.')
    objects = _objects(document)
    owners = set()
    for node in roots:
        ancestor = node
        while objects[ancestor['id']][1] is not None:
            ancestor = objects[ancestor['id']][1]
        owners.add(ancestor['id'])
    if len(owners) != 1:
        raise BoardError('Reusable object selections must belong to one artboard.')
    artboard = next(item for item in source['artboards'] if item['id'] in owners)
    if 'reference' in artboard:
        raise BoardError('Referenced artifacts cannot become editable object templates.')
    artboard['children'] = copy.deepcopy(roots)
    source['artboards'] = [artboard]
    included = set(_objects(source)) - owners
    source['notes'] = [note for note in source['notes'] if note.get('node_id') in included]
    if 'markup' in artboard:
        artboard['markup'] = [mark for mark in artboard['markup'] if mark.get('node_id') in included]
    return validate_document(source), 'nodes'


def fresh_copy(document):
    result = copy.deepcopy(document)
    mapping = {}
    def assign(item):
        old = item['id']
        item['id'] = 'copy-' + uuid4().hex
        mapping[old] = item['id']
        for child in item.get('children', []):
            assign(child)
        for mark in item.get('markup', []):
            assign(mark)
    for artboard in result['artboards']:
        assign(artboard)
    for note in result['notes']:
        assign(note)
    for item in result['notes'] + [mark for board in result['artboards'] for mark in board.get('markup', [])]:
        for key in ('node_id', 'artboard_id'):
            if key in item:
                item[key] = mapping[item[key]]
    for node, _, _ in _objects(result).values():
        action = node.get('control', {}).get('action')
        if action and action['target_id'] in mapping:
            action['target_id'] = mapping[action['target_id']]
        if 'component' in node:
            node['component']['node_ids'] = {key: mapping.setdefault(value, 'copy-' + uuid4().hex)
                for key, value in node['component']['node_ids'].items()}
    return result


def insert_snapshot(document, entry, parent_id=None):
    result = copy.deepcopy(document)
    imported = fresh_copy(entry['document'])
    if entry['selection_type'] != 'nodes':
        # Retain relative composition and place the new boards to the right.
        if result['artboards'] and imported['artboards']:
            right = max(board['x'] + board['width'] for board in result['artboards'])
            left = min(board['x'] for board in imported['artboards'])
            for board in imported['artboards']:
                board['x'] += right + 40 - left
        result['artboards'].extend(imported['artboards'])
        result['notes'].extend(imported['notes'])
        inserted = [item['id'] for item in imported['artboards']]
    else:
        objects = _objects(result)
        if not isinstance(parent_id, str) or parent_id not in objects:
            raise BoardError('Choose an artboard or group for this object template.')
        parent, _, locked = objects[parent_id]
        if locked:
            raise BoardError('The destination or its parent is locked.')
        if 'reference' in parent or 'children' not in parent:
            raise BoardError('Choose an editable artboard or group.')
        owner = parent
        while objects[owner['id']][1] is not None:
            owner = objects[owner['id']][1]
        if 'reference' in owner:
            raise BoardError('Referenced artifacts are read-only.')
        from .design_board_studio import _remap_tree, place_inserted_node
        children = [_remap_tree(child, {imported['artboards'][0]['id']: owner['id']})
                    for child in imported['artboards'][0]['children']]
        for index, child in enumerate(children):
            place_inserted_node(child, parent, index)
        parent['children'].extend(children)
        inserted = [item['id'] for item in children]
        for note in imported['notes']:
            note['artboard_id'] = owner['id']
        result['notes'].extend(imported['notes'])
        marks = imported['artboards'][0].get('markup', [])
        if marks:
            owner.setdefault('markup', []).extend(marks)
    return validate_document(result), inserted


def validate_library(library):
    if not isinstance(library, list) or len(library) > MAX_LIBRARY_ENTRIES:
        raise BoardError('A workspace library can contain at most 24 templates, styles and components.')
    if len(_json_bytes(library)) > MAX_LIBRARY_BYTES:
        raise BoardError('The workspace template library exceeds 1 MiB.')
    seen = set()
    for entry in library:
        _keys(entry, {'id', 'name', 'kind'}, {'selection_type', 'document', 'style', 'version', 'states', 'history'})
        identifier = entry['id']
        if not isinstance(identifier, str) or not _ID.fullmatch(identifier) or identifier in seen:
            raise BoardError('Templates require distinct safe IDs.')
        seen.add(identifier)
        _text(entry['name'], 120, 'Template name', empty=False)
        if entry['kind'] == 'board':
            _keys(entry, {'id', 'name', 'kind', 'selection_type', 'document'})
            if entry['selection_type'] not in ('board', 'artboards', 'nodes'):
                raise BoardError('Unknown template selection type.')
            validated = validate_document(entry['document'])
            if entry['selection_type'] == 'nodes' and (len(validated['artboards']) != 1
                    or 'reference' in validated['artboards'][0]):
                raise BoardError('Object templates need exactly one editable artboard.')
        elif entry['kind'] == 'component':
            from .design_board_studio import validate_component_entry
            validate_component_entry(entry)
        elif entry['kind'] == 'style':
            _keys(entry, {'id', 'name', 'kind', 'style'})
            _style(entry['style'])
            if not entry['style']:
                raise BoardError('A saved style needs at least one property.')
        else:
            raise BoardError('Unknown template kind.')
    return copy.deepcopy(library)


def library_summary(library):
    result = []
    for entry in library:
        summary = {key: entry[key] for key in ('id', 'name', 'kind')}
        if entry['kind'] == 'board':
            summary.update(counts(entry['document']), selection_type=entry['selection_type'])
        elif entry['kind'] == 'component':
            summary.update(version=entry['version'], states=list(entry['states']))
        else:
            summary['style'] = copy.deepcopy(entry['style'])
        result.append(summary)
    return result


def change_summary(before, after):
    def flatten(document):
        result = {'@board': {'title': document['title'], 'artboards': [b['id'] for b in document['artboards']]}}
        for identifier, (node, parent, _) in _objects(document).items():
            result[identifier] = {key: copy.deepcopy(value) for key, value in node.items()
                                  if key not in ('children', 'markup')}
            if 'children' in node:
                result[identifier]['children'] = [child['id'] for child in node['children']]
            result[identifier]['parent_id'] = parent['id'] if parent else None
        for note in document['notes']:
            result[note['id']] = copy.deepcopy(note)
        for artboard in document['artboards']:
            for mark in artboard.get('markup', []):
                result[mark['id']] = {**copy.deepcopy(mark), 'artboard_id': artboard['id']}
        return result
    old, new = flatten(before), flatten(after)
    return [{'id': identifier, 'kind': 'added' if identifier not in old else 'removed' if identifier not in new else 'changed',
             'before': old.get(identifier), 'after': new.get(identifier)}
            for identifier in sorted(old.keys() | new.keys()) if old.get(identifier) != new.get(identifier)]
