"""Host-only OAuth publication through the existing connection registry.

This publishes settings only. The broker must obtain the actual publication
receipt and activate its staged grant afterwards. No switch or bot allowance is
changed here, and JSON actions cannot provide a preparation or guard callback.
"""
from __future__ import annotations

import asyncio
import copy

from .. import mcp_registry
from .app_oauth_discovery import _root_origin


async def publish_authorization(preparation, bound, current, *, store):
    if not isinstance(bound, mcp_registry.BoundConfig) or not callable(current):
        raise mcp_registry.RegistryError('Authorization publication requires a current managed connection.')
    # The store verifies staged state, immutable head and exact original intent.
    proposed = await store.publication_candidate(preparation)
    original = copy.deepcopy(proposed)
    reference = original.pop('oauth_ref', None)
    original['revision'] = dict.get(bound, 'revision')
    if (reference != preparation.oauth_ref or original.get('headers') or original.get('credential_ref')
            or original.get('connection_id') != dict.get(bound, 'connection_id')
            or mcp_registry.effective(original) != dict(bound)):
        raise mcp_registry.RegistryError('Authorization does not match this connection.')

    def guard():
        return current() is True and _root_origin(bound) and mcp_registry._current(bound)

    def transform(document):
        matches = [i for i, row in enumerate(document['servers'])
                   if isinstance(row, dict) and row.get('connection_id') == original['connection_id']]
        if len(matches) != 1 or document['servers'][matches[0]] != original:
            raise mcp_registry.RegistryError('Connection changed before authorization publication.')
        document['servers'][matches[0]] = copy.deepcopy(proposed)
        return {'affected': [original['name']]}

    result, cancelled = await mcp_registry.publish_async(bound._origin.path, transform, guard=guard)
    if cancelled:
        # Config publication can have completed; the broker still owns fencing.
        raise asyncio.CancelledError
    if result.get('cleanup_warning'):
        raise mcp_registry.PublicationUncertain(
            'Authorization settings were written, but durability is uncertain. The grant was not activated; reload before retrying.')
    return result
