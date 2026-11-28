"""Isolated JSON Schema evaluator. Invoked as a script with Python -I.

No Dream configuration, credential, plugin or model code is imported here.
This is resource containment for data evaluation, not a host-code sandbox.
"""
import json
import sys


class _ReferenceError(ValueError):
    pass


# DREAM-513: a refused instance used to leave this process as the single word 'instance', so a
# wrong field name, a wrong type and an extra field read the same and the model guessed again.
# The explanation is built only from this vocabulary: a rule from RULES, names the schema
# declares, schema-side limits, and the KEYS of a refused object. Argument values can carry
# secrets; none is ever copied into the reply.
RULES = frozenset({
    'required', 'type', 'additionalProperties', 'unevaluatedProperties', 'enum', 'const', 'pattern', 'format',
    'minimum', 'maximum', 'exclusiveMinimum', 'exclusiveMaximum', 'multipleOf',
    'minLength', 'maxLength', 'minItems', 'maxItems', 'minProperties', 'maxProperties',
    'items', 'additionalItems', 'unevaluatedItems', 'contains', 'uniqueItems',
    'anyOf', 'oneOf', 'allOf', 'not', 'dependencies', 'dependentRequired',
})
LIMIT_RULES = frozenset({
    'minimum', 'maximum', 'exclusiveMinimum', 'exclusiveMaximum', 'multipleOf',
    'minLength', 'maxLength', 'minItems', 'maxItems', 'minProperties', 'maxProperties',
})
MAX_NAMES = 12     # names in any one list
MAX_NAME = 60      # characters of one name
MAX_PATH = 16      # path parts, counted upward from the failing value
MAX_DETAIL = 400   # serialized characters of every name in one reply
MAX_REPLY = 1000   # the parent stops reading at 1024 bytes


def clean_name(value, limit=MAX_NAME):
    """One bounded printable line from a schema name or a typed key; '' when none is left."""
    if not isinstance(value, str):
        return ''
    # str.isprintable is False for control, format, surrogate and line-separator characters.
    text = ''.join(c for c in value[:4 * limit] if c.isprintable())
    if len(text) > limit or (text and len(value) > 4 * limit):
        return text[:limit - 3] + '...'
    return text


def short_scalar(value):
    """Whether one schema-side enum option or limit is small enough to show verbatim."""
    if value is None or isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return -1e15 < value < 1e15  # also False for NaN and the infinities
    return isinstance(value, str) and len(value) <= 40 and clean_name(value) == value


def _detail(error, purpose):
    left = MAX_DETAIL
    more = []

    def keep(value, limit=MAX_NAME):
        nonlocal left
        text = clean_name(value, limit)
        cost = len(json.dumps(text))
        if not text or cost > left:
            return ''
        left -= cost
        return text

    def names(key, values):
        kept = []
        for value in values:
            text = keep(value) if len(kept) < MAX_NAMES else ''
            if not text:
                more.append(key)  # rendered as "and more" so a cut list never reads as complete
                break
            kept.append(text)
        return kept

    rule = error.validator if error.validator in RULES else None
    value, node, instance = error.validator_value, error.schema, error.instance
    detail = {}
    # The disclosure rule of tool_validation._location: an instance key joins the path only
    # when the schema path declares it under "properties". Map keys can be user data.
    schema_path = list(error.absolute_schema_path)
    declared = {schema_path[index + 1] for index, part in enumerate(schema_path[:-1]) if part == 'properties'}
    parts = list(error.absolute_path)
    if len(parts) > MAX_PATH:
        parts = parts[-MAX_PATH:]
        more.append('path')
    path = [part if type(part) is int else (keep(part) or None) if part in declared else None for part in parts]
    if rule in ('required', 'additionalProperties') and isinstance(node, dict) and isinstance(instance, dict):
        # A misspelt field breaks both rules at once. Whichever the validator met first, say
        # both, so one reply is enough to correct the call.
        required = node.get('required')
        if isinstance(required, list):
            missing = names('missing', [name for name in required if isinstance(name, str) and name not in instance])
            if missing:
                detail['missing'] = missing
        if node.get('additionalProperties') is False:
            properties = node.get('properties')
            properties = properties if isinstance(properties, dict) else {}
            # Keys only, never instance[key]. A closed object's keys are field names the caller
            # typed; the keys of a tool's own output are remote data and stay unnamed.
            if purpose == 'input' and 'patternProperties' not in node:
                unexpected = names('unexpected', [key for key in instance if key not in properties])
                if unexpected:
                    detail['unexpected'] = unexpected
            detail['allowed'] = names('allowed', properties)
    types = value if rule == 'type' else None
    if rule == 'anyOf' and isinstance(value, list) and value and all(
            isinstance(branch, dict) and 'type' in branch and set(branch) <= {'type', 'title', 'description'}
            for branch in value):
        # An optional field is usually spelled anyOf[{type: X}, {type: null}]: name the types.
        rule, types = 'type', [name for branch in value
                               for name in (branch['type'] if isinstance(branch['type'], list) else [branch['type']])]
    if types is not None:
        expected = names('expected', list(dict.fromkeys(types if isinstance(types, list) else [types])))
        if expected:
            detail['expected'] = expected
    elif rule == 'enum' and isinstance(value, list) and 0 < len(value) <= MAX_NAMES and all(map(short_scalar, value)):
        cost = len(json.dumps(value))
        if cost <= left:
            left -= cost
            detail['options'] = list(value)
    elif rule in LIMIT_RULES and type(value) in (int, float) and short_scalar(value):
        detail['limit'] = value
    elif rule == 'pattern' and isinstance(value, str) and len(value) <= 80 and clean_name(value, 80) == value:
        shown = keep(value, 80)
        if shown:
            detail['pattern'] = shown
    elif rule == 'format':
        shown = keep(value, 40)
        if shown:
            detail['format'] = shown
    if rule:
        detail['rule'] = rule
    if path:
        detail['path'] = path
    if more:
        detail['more'] = more
    return detail


def _check_schema_closure(schema, validator_type, specifications):
    from jsonschema import validators
    from referencing import Registry, Resource

    root = Resource.from_contents(schema, default_specification=specifications[validator_type])
    pending = [(root, Registry().resolver_with_root(root), validator_type, True)]
    seen = set()
    steps = 0
    while pending:
        resource, resolver, inherited, check_root = pending.pop()
        steps += 1
        if steps > 100_000 or len(pending) > 100_000:
            raise MemoryError
        node = resource.contents
        dialect = (validators.validator_for(node, default=None)
                   if isinstance(node, dict) and '$schema' in node else inherited)
        if dialect not in specifications:
            raise ValueError('unsupported dialect')
        # referencing currently exposes dynamic scope but not its current base
        # URI publicly. Include that base in cycle identity, never resolver-object
        # identity, so repeated local recursion terminates without losing scope.
        scope = (resolver._base_uri, frozenset(uri for uri, _ in resolver.dynamic_scope()))
        identity = (id(node), dialect, scope)
        if identity in seen:
            continue
        seen.add(identity)
        # A JSON pointer may select a schema under any key, including const.
        # Root metaschema checking does not check those selected targets.
        # Root metaschema validation already checks ordinary nested schemas.
        # Rechecking each subtree makes large catalogs quadratic. Reference
        # targets and explicit dialect boundaries need their own root check.
        if check_root or (isinstance(node, dict) and '$schema' in node):
            dialect.check_schema(node)
        if isinstance(node, dict):
            for key in ('$ref', '$dynamicRef', '$recursiveRef'):
                if key not in node:
                    continue
                ref = node[key]
                if not isinstance(ref, str) or not ref.startswith('#'):
                    raise _ReferenceError
                resolved = resolver.lookup(ref)
                target = Resource.from_contents(resolved.contents, default_specification=specifications[dialect])
                # lookup already entered the target's scope. Applying $id again
                # here would change relative reference resolution.
                pending.append((target, resolved.resolver, dialect, True))
        # The reference library owns dialect-specific child keywords. Literal
        # enum/const/examples remain data unless a reference selects them.
        for child in resource.subresources():
            pending.append((child, resolver.in_subresource(child), dialect, False))


def _evaluate(request):
    from jsonschema import validators
    from referencing import Registry
    from referencing.jsonschema import DRAFT4, DRAFT6, DRAFT7, DRAFT201909, DRAFT202012

    specifications = {validators.Draft4Validator: DRAFT4, validators.Draft6Validator: DRAFT6,
                      validators.Draft7Validator: DRAFT7, validators.Draft201909Validator: DRAFT201909,
                      validators.Draft202012Validator: DRAFT202012}
    schema = request['schema']
    validator_type = validators.validator_for(schema, default=None) if (
        isinstance(schema, dict) and '$schema' in schema) else validators.Draft202012Validator
    if validator_type not in specifications:
        return 'schema', None
    _check_schema_closure(schema, validator_type, specifications)
    if request['purpose'] == 'schema':
        return 'valid', None
    # This registry cannot retrieve resources. Evolving into a nested dialect
    # keeps the same registry, so no lazy reference can fetch a remote URL.
    validator = validator_type(schema, registry=Registry())
    error = next(validator.iter_errors(request['value']), None)
    if error is None:
        return 'valid', None
    try:
        detail = _detail(error, request['purpose'])
    except Exception:
        detail = None  # DREAM-513: the refusal stands; only its explanation is lost.
    return 'instance', detail


def main():
    try:
        import resource
        # Catalog discovery checks many individually bounded schemas once at startup.
        cpu_seconds = 8 if sys.argv[1:] == ['--catalog'] else 2
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
        resource.setrlimit(resource.RLIMIT_AS, (384 * 1024 * 1024, 384 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ImportError, OSError, ValueError):
        sys.stdout.write(json.dumps({'kind': 'unavailable'}))
        return
    detail = None
    try:
        raw = sys.stdin.buffer.read(8 * 1024 * 1024 + 128 * 1024 + 1024)
        request = json.loads(raw)
        if request['purpose'] == 'schemas':
            kind = 'valid'
            for schema in request['schema']:
                kind, _ = _evaluate({'schema': schema, 'value': None, 'purpose': 'schema'})
                if kind != 'valid':
                    break
        else:
            kind, detail = _evaluate(request)
    except MemoryError:
        kind = 'limit'
    except Exception as exc:
        # Never serialize exception messages, schema fields or argument values.
        from referencing.exceptions import Unresolvable
        kind = 'reference' if isinstance(exc, (Unresolvable, _ReferenceError)) else 'schema'
    reply = json.dumps({'kind': kind})
    if kind == 'instance' and detail:
        # DREAM-513: 'kind' stays the whole verdict and 'detail' only explains it, so a reader
        # of 'kind' alone is unaffected. A detail that cannot fit the parent's bounded read is
        # left out whole, never cut into invalid JSON.
        try:
            explained = json.dumps({'kind': kind, 'detail': detail})
        except (TypeError, ValueError):
            explained = ''
        if 0 < len(explained) <= MAX_REPLY:
            reply = explained
    sys.stdout.write(reply)


if __name__ == '__main__':
    main()
