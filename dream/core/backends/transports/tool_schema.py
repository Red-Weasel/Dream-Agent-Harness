"""Object-root wire projections; canonical tool validation stays with the executor.

Claude rejects root composition keywords. xAI rejects root union branches that
lack their own object type. Flatten only the advertised schema, retain every
parameter, and carry the exact removed constraints as model guidance. This is
not an execution schema: callers must continue validating the canonical schema.
"""
from __future__ import annotations

from copy import deepcopy
import json
from typing import Any

_COMBINATORS = ('allOf', 'anyOf', 'oneOf')


def object_tool_schema(schema: dict[str, Any], *, name: str) -> dict[str, Any]:
    """Copy a tool schema into an object envelope accepted by Claude and xAI.

    Ordinary schemas and nested property schemas are unchanged. Root conjunctions
    keep their required fields; alternatives require only fields common to every
    branch. Branch constraints remain explicit in the description and canonical
    local validation, including exclusivity and negation. Complex referenced or
    scalar roots fail locally instead of silently losing parameters.
    """
    result = deepcopy(schema)
    if not any(key in result for key in _COMBINATORS):
        return result
    budget = [256]

    def flatten(node: dict, depth: int = 0) -> dict:
        budget[0] -= 1
        if depth > 16 or budget[0] < 0:
            raise ValueError(f'Tool {name}: root schema composition exceeds the supported limit.')
        if not isinstance(node, dict) or node.get('type', 'object') != 'object' or '$ref' in node:
            raise ValueError(f'Tool {name}: root schema branches must be self-contained objects.')
        if depth and any(key in node for key in (
            '$defs', 'definitions', '$id', '$anchor', '$dynamicRef', '$dynamicAnchor',
            'if', 'then', 'else', 'dependentSchemas', 'dependencies', 'patternProperties',
        )):
            raise ValueError(f'Tool {name}: root schema branch uses declarations that cannot be flattened safely.')
        out = deepcopy(node)
        properties = out.setdefault('properties', {})
        if not isinstance(properties, dict):
            raise ValueError(f'Tool {name}: schema properties must be an object.')
        required = set(out.get('required', []))
        for keyword in _COMBINATORS:
            if keyword not in out:
                continue
            branches = out.pop(keyword)
            if not isinstance(branches, list) or not branches:
                raise ValueError(f'Tool {name}: {keyword} must contain schema branches.')
            projected = [flatten(branch, depth + 1) for branch in branches]
            branch_required = [set(branch.get('required', [])) for branch in projected]
            required.update(set.union(*branch_required) if keyword == 'allOf'
                            else set.intersection(*branch_required))
            names = {key for branch in projected for key in branch['properties']}
            for key in sorted(names):
                candidates = []
                for branch in projected:
                    if key in branch['properties']:
                        candidates.append(branch['properties'][key])
                    else:
                        extra = branch.get('additionalProperties', True)
                        if extra is False:
                            if keyword == 'allOf':
                                raise ValueError(f'Tool {name}: root allOf forbids a branch-defined property.')
                            continue
                        candidates.append({} if extra is True else extra)
                if key in properties:
                    # The root restriction applies to every alternative. Keeping it
                    # preserves its bounds; branch-specific restrictions stay below
                    # in the original composition guidance and local validation.
                    continue
                unique = []
                for candidate in candidates:
                    if candidate not in unique:
                        unique.append(candidate)
                if keyword != 'allOf' and {} in unique:
                    properties[key] = {}
                elif len(unique) == 1:
                    properties[key] = unique[0]
                elif keyword == 'allOf' and len([value for value in unique if value != {}]) == 1:
                    properties[key] = next(value for value in unique if value != {})
                elif keyword == 'allOf':
                    # Do not substitute a union for intersecting definitions, or
                    # introduce a nested allOf unsupported by xAI's compiler.
                    raise ValueError(f'Tool {name}: conflicting property definitions in root allOf.')
                else:
                    properties[key] = {'anyOf': unique}
        out['type'] = 'object'
        if required:
            out['required'] = sorted(required)
        elif 'required' in out:
            out['required'] = []
        return out

    result = flatten(result)
    constraints = {key: schema[key] for key in _COMBINATORS if key in schema}
    guidance = ('Argument combinations must also satisfy these JSON Schema constraints '
                '(Dream validates them before execution): ' +
                json.dumps(constraints, ensure_ascii=False, sort_keys=True, separators=(',', ':')))
    result['description'] = '\n\n'.join(part for part in (result.get('description', ''), guidance) if part)
    return result
