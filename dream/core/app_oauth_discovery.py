"""Source-bound Apps OAuth discovery only; never registers or authorizes a client.

Raw resource/issuer identities remain private and exact. Public disclosure is
explicitly allowlisted. A successful result describes supported metadata, not a
connected account, an issued token, or guaranteed dynamic registration access.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from .. import config, mcp_registry
from .app_oauth_http import DiscoveryHTTP, HTTPResult, OAuthDiscoveryError, validate_url, MAX_BODY, MAX_HEADERS, MAX_FIELDS

DISCOVERY_TIMEOUT = 20.0
MAX_REQUESTS = 8
MAX_ISSUERS = 16
MAX_SCOPES = 128
MAX_SCOPE_LENGTH = 256
MAX_DEPTH = 16
MAX_NODES = 4096
_TOKEN = r"[!#$%&'*+.^_`|~0-9A-Za-z-]+"
_PARAM = re.compile(r'(' + _TOKEN + r')\s*=\s*("(?:[^"\\]|\\.)*"|' + _TOKEN + r')\Z')


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise OAuthDiscoveryError('OAuth metadata contains duplicate keys.')
        result[key] = value
    return result


def _constant(_):
    raise OAuthDiscoveryError('OAuth metadata contains invalid numbers.')


def decode_metadata(raw):
    if not isinstance(raw, bytes) or len(raw) > MAX_BODY:
        raise OAuthDiscoveryError('OAuth metadata exceeds its byte limit.')
    try:
        text = raw.decode('utf-8', errors='strict')
    except UnicodeError:
        raise OAuthDiscoveryError('OAuth metadata must use UTF-8.') from None
    depth = nodes = 0
    quoted = escaped = scalar = False
    for byte in raw:
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:
                escaped = True
            elif byte == 34:
                quoted = False
        elif byte == 34:
            quoted = True
            nodes += 1
            scalar = False
        elif byte in (91, 123):
            depth += 1
            nodes += 1
            scalar = False
        elif byte in (93, 125):
            depth -= 1
            scalar = False
        elif byte in (9, 10, 13, 32, 44, 58):
            scalar = False
        elif not scalar:
            scalar = True
            nodes += 1
        if depth > MAX_DEPTH or nodes > MAX_NODES:
            raise OAuthDiscoveryError('OAuth metadata exceeds its structure limit.')
    try:
        # Passing a string is deliberate: json.loads(bytes) auto-detects UTF-16
        # and UTF-32, whose zero bytes can desynchronize a UTF-8 lexical budget.
        value = json.loads(text, object_pairs_hook=_pairs, parse_constant=_constant)
        if not isinstance(value, dict):
            raise ValueError
        pending = [(value, 1)]
        visited = 0
        while pending:
            item, level = pending.pop()
            visited += 1
            if visited > MAX_NODES or isinstance(item, (dict, list)) and level > MAX_DEPTH:
                raise ValueError
            if isinstance(item, float) and not math.isfinite(item):
                raise ValueError
            if isinstance(item, str):
                item.encode('utf-8')
            elif isinstance(item, dict):
                pending.extend((key, level + 1) for key in item)
                pending.extend((child, level + 1) for child in item.values())
            elif isinstance(item, list):
                pending.extend((child, level + 1) for child in item)
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise OAuthDiscoveryError('OAuth metadata is invalid.') from None


def _segments(value):
    parts = []
    start = 0
    quoted = escaped = False
    for i, char in enumerate(value):
        if ord(char) < 32 and char != '\t' or ord(char) >= 127:
            raise OAuthDiscoveryError('OAuth authentication challenge is invalid.')
        if escaped:
            escaped = False
        elif quoted and char == '\\':
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif char == ',' and not quoted:
            parts.append(value[start:i].strip())
            start = i + 1
    if quoted or escaped:
        raise OAuthDiscoveryError('OAuth authentication challenge is invalid.')
    parts.append(value[start:].strip())
    return parts


def parse_bearer_challenges(headers):
    """Parse auth-param lists without treating quoted commas as challenges.

    Relevant parameters must come from a single Bearer challenge. They cannot
    be combined across alternatives, even when realms happen to match.
    Non-Bearer token68 challenges are ignored without interpreting their tokens.
    """
    selected = {}
    bearer_fields = []
    if len(headers) > MAX_FIELDS or sum(len(k) + len(v) + 4 for k, v in headers) > MAX_HEADERS:
        raise OAuthDiscoveryError('OAuth response headers exceed their limit.')
    for header, value in headers:
        if header.lower() != 'www-authenticate':
            continue
        scheme = None
        seen = set()
        for segment in _segments(value):
            if not segment:
                continue
            parameter = _PARAM.fullmatch(segment)
            if parameter is None:
                challenge = re.fullmatch(r'(' + _TOKEN + r')(?:[ \t]+(.+))?', segment)
                if not challenge:
                    raise OAuthDiscoveryError('OAuth authentication challenge is invalid.')
                scheme = challenge[1].lower()
                seen = set()
                if scheme == 'bearer':
                    bearer_fields.append({})
                rest = challenge[2]
                if rest is None:
                    continue
                parameter = _PARAM.fullmatch(rest)
                if parameter is None:
                    if scheme == 'bearer' or not re.fullmatch(r'[A-Za-z0-9\-._~+/]+=*', rest):
                        raise OAuthDiscoveryError('OAuth authentication challenge is invalid.')
                    continue
            if scheme is None:
                raise OAuthDiscoveryError('OAuth authentication challenge is invalid.')
            name, text = parameter[1].lower(), parameter[2]
            if name in seen:
                raise OAuthDiscoveryError('OAuth authentication challenge is ambiguous.')
            seen.add(name)
            if text.startswith('"'):
                text = re.sub(r'\\(.)', r'\1', text[1:-1])
            if scheme == 'bearer':
                bearer_fields[-1][name] = text
            if scheme == 'bearer' and name in ('resource_metadata', 'scope'):
                if name in selected:
                    raise OAuthDiscoveryError('OAuth authentication challenge is ambiguous.')
                selected[name] = text
    if len({fields.get('realm') for fields in bearer_fields}) > 1:
        raise OAuthDiscoveryError('OAuth authentication challenge is ambiguous.')
    if sum(bool({'resource_metadata', 'scope'} & fields.keys()) for fields in bearer_fields) > 1:
        raise OAuthDiscoveryError('OAuth authentication challenge is ambiguous.')
    return selected


def _scopes(value, *, challenge=False):
    if challenge:
        if not isinstance(value, str):
            raise OAuthDiscoveryError('OAuth scopes are invalid.')
        value = value.split(' ') if value else []
    if not isinstance(value, list) or len(value) > MAX_SCOPES:
        raise OAuthDiscoveryError('OAuth scopes exceed their limit or are invalid.')
    result = []
    for scope in value:
        if (not isinstance(scope, str) or not 1 <= len(scope) <= MAX_SCOPE_LENGTH
                or any(ord(c) < 33 or ord(c) > 126 or c in ('"', '\\') for c in scope)):
            raise OAuthDiscoveryError('OAuth scopes exceed their limit or are invalid.')
        if scope not in result:
            result.append(scope)
    return tuple(result)


def _string_list(data, key, *, default=None):
    value = data.get(key, default)
    if (not isinstance(value, list) or len(value) > 128
            or any(not isinstance(x, str) or len(x) > 256 for x in value)):
        raise OAuthDiscoveryError('Authorization metadata omits required supported capabilities.')
    return value


@dataclass(frozen=True, repr=False)
class OAuthDescriptor:
    resource: str
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str | None
    scopes: tuple[str, ...]
    supports_refresh: bool
    resource_metadata_url: str
    resource_source: str
    authorization_metadata_url: str
    _bound: mcp_registry.BoundConfig = field(compare=False)
    authorization_response_iss_parameter_supported: bool = False


@dataclass(frozen=True, repr=False)
class DiscoveryResult:
    descriptor: OAuthDescriptor | None
    _resource_host: str
    _scopes: tuple[str, ...]
    _choices: tuple[tuple[str, str], ...]

    def public(self):
        descriptor = self.descriptor
        return {'resource_host': self._resource_host,
                'authorization_host': urlsplit(descriptor.authorization_endpoint).hostname if descriptor else None,
                'scopes': list(self._scopes),
                'issuer_choices': [{'id': identifier, 'host': host} for identifier, host in self._choices],
                'requires_issuer_choice': descriptor is None,
                'registration': {'client_id_entry': True,
                                 'dynamic_advertised': bool(descriptor and descriptor.registration_endpoint), 'cimd_configured': False}}


def _root_origin(bound):
    if (not isinstance(bound, mcp_registry.BoundConfig) or not bound._origin_valid
            or not re.fullmatch(r'[0-9a-f]{32}', dict.get(bound, 'connection_id', ''))
            or not re.fullmatch(r'[0-9a-f]{32}', dict.get(bound, 'revision', ''))
            or bound.get('transport') not in ('http', 'sse')):
        return False
    expected = Path(os.path.abspath(config.MCP_CONFIG_PATH))
    return bound._origin.path == str(expected) and bound._origin.canonical == str(expected.resolve())


@dataclass(frozen=True, repr=False)
class _ResourceCandidate:
    url: str
    resource: str
    source: str


def _prm_candidates(resource, challenge):
    if 'resource_metadata' in challenge:
        return (_ResourceCandidate(challenge['resource_metadata'], resource, 'challenge'),)
    parsed = urlsplit(resource)
    root = parsed.scheme + '://' + parsed.netloc
    path_url = root + '/.well-known/oauth-protected-resource' + parsed.path
    candidates = [_ResourceCandidate(path_url, resource, 'path')]
    root_url = root + '/.well-known/oauth-protected-resource'
    if path_url != root_url:
        candidates.append(_ResourceCandidate(root_url, root, 'root'))
    return tuple(candidates)


def _issuer_candidates(issuer):
    parsed = urlsplit(issuer)
    root = parsed.scheme + '://' + parsed.netloc
    path = '' if parsed.path == '/' else parsed.path
    candidates = [root + '/.well-known/oauth-authorization-server' + path,
                  root + '/.well-known/openid-configuration' + path]
    if path:
        candidates.append(issuer.rstrip('/') + '/.well-known/openid-configuration')
    return tuple(dict.fromkeys(candidates))


async def discover_connection(identifier, expected_revision, *, issuer_id=None, client=None):
    """Discover a current managed root connection; all injected dependencies are host-only."""
    try:
        async with asyncio.timeout(DISCOVERY_TIMEOUT):
            bound = await mcp_registry.snapshot_connection(identifier, expected_revision)
            if not await asyncio.to_thread(_root_origin, bound) or bound['revision'] != expected_revision:
                raise OAuthDiscoveryError('OAuth discovery requires a managed root HTTP or SSE connection.')

            async def authorize():
                if (not await asyncio.to_thread(_root_origin, bound)
                        or not await mcp_registry.check_current(bound)):
                    raise OAuthDiscoveryError('Connection changed. Restart OAuth discovery.')

            await authorize()
            resource = bound['url']
            validate_url(resource, role='resource', resource_url=resource)
            http = client if client is not None else DiscoveryHTTP()
            count = 0

            async def get(url, role, *, headers_only=False):
                nonlocal count
                if count >= MAX_REQUESTS:
                    raise OAuthDiscoveryError('OAuth discovery exceeds its request limit.')
                validate_url(url, role=role, resource_url=resource)
                await authorize()
                count += 1
                # Enforce a deadline even for host-injected request clients.
                from .app_oauth_http import REQUEST_TIMEOUT
                async with asyncio.timeout(REQUEST_TIMEOUT):
                    response = await http.get(url, role=role, resource_url=resource,
                                              authorize=authorize, headers_only=headers_only)
                await authorize()
                if not isinstance(response, HTTPResult):
                    raise OAuthDiscoveryError('OAuth discovery response is invalid.')
                if (len(response.headers) > MAX_FIELDS or
                        sum(len(k) + len(v) + 4 for k, v in response.headers) > MAX_HEADERS
                        or len(response.body) > MAX_BODY):
                    raise OAuthDiscoveryError('OAuth discovery response exceeds its limit.')
                if 300 <= response.status < 400:
                    raise OAuthDiscoveryError('OAuth discovery does not follow redirects.')
                if any(k.lower() == 'content-encoding' and v.lower() != 'identity' for k, v in response.headers):
                    raise OAuthDiscoveryError('Compressed OAuth metadata is unsupported.')
                return response

            probe = await get(resource, 'resource', headers_only=True)
            if not (200 <= probe.status < 300 or probe.status in (401, 405)):
                raise OAuthDiscoveryError('Protected resource discovery probe failed.')
            challenge = parse_bearer_challenges(probe.headers)
            prm = None
            expected_resource = resource
            for candidate in _prm_candidates(resource, challenge):
                expected_resource = candidate.resource
                response = await get(candidate.url, 'resource_metadata')
                if response.status in (404, 410) and candidate.source != 'challenge':
                    continue
                if response.status != 200:
                    raise OAuthDiscoveryError('Protected resource metadata is unavailable.')
                prm = decode_metadata(response.body)
                if prm.get('resource') != expected_resource:
                    raise OAuthDiscoveryError('Protected resource metadata has a mismatched resource identity.')
                break
            if prm is None:
                raise OAuthDiscoveryError('Protected resource metadata is unavailable.')
            scopes = (_scopes(challenge['scope'], challenge=True) if 'scope' in challenge
                      else _scopes(prm.get('scopes_supported', [])))
            issuers = prm.get('authorization_servers')
            if (not isinstance(issuers, list) or not 1 <= len(issuers) <= MAX_ISSUERS
                    or any(not isinstance(x, str) for x in issuers) or len(set(issuers)) != len(issuers)):
                raise OAuthDiscoveryError('Protected resource authorization servers are invalid.')
            choices = []
            by_id = {}
            for issuer in issuers:
                parsed = validate_url(issuer, role='authorization_metadata', resource_url=resource)
                opaque = hashlib.sha256((bound['revision'] + '\0' + expected_resource + '\0' + issuer).encode()).hexdigest()
                by_id[opaque] = issuer
                choices.append((opaque, parsed.hostname))
            if issuer_id is not None and issuer_id not in by_id:
                raise OAuthDiscoveryError('Choose a currently advertised authorization server.')
            if len(issuers) > 1 and issuer_id is None:
                return DiscoveryResult(None, urlsplit(expected_resource).hostname, scopes, tuple(choices))
            issuer = by_id[issuer_id] if issuer_id is not None else issuers[0]
            authorization = None
            for url in _issuer_candidates(issuer):
                response = await get(url, 'authorization_metadata')
                if response.status in (404, 410):
                    continue
                if response.status != 200:
                    raise OAuthDiscoveryError('Authorization server metadata is unavailable.')
                authorization = decode_metadata(response.body)
                break
            if authorization is None:
                raise OAuthDiscoveryError('Authorization server metadata is unavailable.')
            if authorization.get('issuer') != issuer:
                raise OAuthDiscoveryError('Authorization metadata has a mismatched issuer identity.')
            iss_supported = authorization.get('authorization_response_iss_parameter_supported', False)
            if type(iss_supported) is not bool:
                raise OAuthDiscoveryError('Authorization response issuer capability is invalid.')
            if ('code' not in _string_list(authorization, 'response_types_supported')
                    or 'none' not in _string_list(authorization, 'token_endpoint_auth_methods_supported')
                    or 'S256' not in _string_list(authorization, 'code_challenge_methods_supported')
                    or 'authorization_code' not in _string_list(authorization, 'grant_types_supported', default=['authorization_code'])):
                raise OAuthDiscoveryError('Authorization server must support public authorization code clients with S256.')
            endpoints = []
            for key in ('authorization_endpoint', 'token_endpoint', 'registration_endpoint'):
                endpoint = authorization.get(key)
                if endpoint is None and key == 'registration_endpoint':
                    endpoints.append(None)
                    continue
                validate_url(endpoint, role='authorization_metadata', resource_url=resource)
                endpoints.append(endpoint)
            await authorize()
            descriptor = OAuthDescriptor(expected_resource, issuer, *endpoints, scopes,
                'refresh_token' in authorization.get('grant_types_supported', []),
                candidate.url, candidate.source, url, bound, iss_supported)
            return DiscoveryResult(descriptor, urlsplit(expected_resource).hostname, scopes, tuple(choices))
    except asyncio.CancelledError:
        raise
    except OAuthDiscoveryError:
        raise
    except TimeoutError:
        raise OAuthDiscoveryError('OAuth discovery timed out.') from None
    except Exception:
        raise OAuthDiscoveryError('OAuth discovery could not complete. Reload connection settings and retry.') from None
