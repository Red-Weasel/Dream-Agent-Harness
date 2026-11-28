"""Pure standard-library JSON guards shared by HTTP and isolated stdio framing."""
from __future__ import annotations

import json
import math

MAX_FRAME_BYTES = 8 * 1024 * 1024
MAX_REQUEST_BYTES = 1024 * 1024
MAX_DEPTH = 32
MAX_NODES = 100_000
# Tool catalogs combine many individually bounded schemas in one receive frame.
# Keep outbound requests and ordinary document validation at the smaller budget.
MAX_RECEIVE_NODES = 200_000
MAX_SCHEMA_BYTES = 128 * 1024
MAX_CATALOG_BYTES = 4 * 1024 * 1024


class ProtocolLimitError(ValueError):
    """A fixed, secret-free description of a refused document or frame."""


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolLimitError('Duplicate JSON keys are not supported.')
        result[key] = value
    return result


def _constant(_):
    raise ProtocolLimitError('Non-finite JSON numbers are not supported.')


def validate_tree(value, *, max_nodes=MAX_NODES):
    pending = [(value, 0)]
    nodes = 0
    while pending:
        item, depth = pending.pop()
        nodes += 1
        if depth > MAX_DEPTH or nodes > max_nodes:
            raise ProtocolLimitError('JSON structure exceeds the nesting or node limit.')
        if isinstance(item, (dict, list, tuple)) and len(item) > max_nodes:
            raise ProtocolLimitError("JSON structure exceeds the node limit.")
        if isinstance(item, float) and not math.isfinite(item):
            raise ProtocolLimitError("Non-finite JSON numbers are not supported.")
        if isinstance(item, str):
            if len(item) > MAX_FRAME_BYTES:
                raise ProtocolLimitError("JSON string exceeds the byte limit.")
            try:
                item.encode("utf-8")
            except UnicodeError:
                raise ProtocolLimitError("JSON strings must be valid Unicode.") from None
        if isinstance(item, dict):
            if any(not isinstance(k, str) or len(k) > MAX_FRAME_BYTES for k in item):
                raise ProtocolLimitError('JSON object keys must be bounded strings.')
            try:
                for key in item:
                    key.encode("utf-8")
            except UnicodeError:
                raise ProtocolLimitError("JSON keys must be valid Unicode.") from None
            pending.extend((v, depth + 1) for v in item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend((v, depth + 1) for v in item)


def decode_json(data: bytes, limit: int = MAX_FRAME_BYTES, *, max_nodes=MAX_NODES):
    if len(data) > limit:
        raise ProtocolLimitError('JSON document exceeds the byte limit.')
    # Reject deeply nested input before the recursive JSON parser allocates it.
    depth = 0
    quoted = escaped = False
    for byte in data:
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:
                escaped = True
            elif byte == 34:
                quoted = False
        elif byte == 34:
            quoted = True
        elif byte in (91, 123):
            depth += 1
            if depth > MAX_DEPTH:
                raise ProtocolLimitError('JSON structure exceeds the nesting limit.')
        elif byte in (93, 125):
            depth -= 1
    try:
        value = json.loads(data, object_pairs_hook=_pairs, parse_constant=_constant)
        validate_tree(value, max_nodes=max_nodes)
        return value
    except (ValueError, UnicodeError, RecursionError) as exc:
        if isinstance(exc, ProtocolLimitError):
            raise
        raise ProtocolLimitError('Invalid JSON document.') from None


