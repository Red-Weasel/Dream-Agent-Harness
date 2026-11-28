"""One explicit provider reconnect request; no terminal input or prompt replay.

The GTK caller supplies its current authenticated session binding and calls this
on a worker thread. This helper deliberately does not retry ambiguous outcomes.
"""
from __future__ import annotations

import json
import re
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

_BASE = re.compile(r'http://127\.0\.0\.1:([0-9]{1,5})')
_MAX_RESPONSE = 32768


class RecoveryError(Exception):
    """Safe owner-facing recovery guidance, without transport credentials."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _message(value, token: str) -> str:
    if not isinstance(value, str):
        return ''
    # Never display a credential echoed by an error, or terminal control bytes.
    value = ''.join(char for char in value.replace(token, '[redacted]') if char.isprintable() or char.isspace())
    return ' '.join(value.split())[:1200]


def _decode(response):
    body = response.read(_MAX_RESPONSE + 1)
    if len(body) > _MAX_RESPONSE:
        raise ValueError('oversized response')
    result = json.loads(body)
    if not isinstance(result, dict):
        raise ValueError('invalid response')
    return result


def reconnect_provider(address: tuple[str, str], session_id: str) -> str:
    """Request reconnect of exactly this session, returning confirmed metadata only.

    A positive response confirms the control operation, not authentication or
    successful provider-session resumption. No new/fresh conversation is requested.
    """
    if not isinstance(address, tuple) or len(address) != 2:
        raise RecoveryError('No session address. Type /reconnect in Terminal.')
    base, token = address
    match = _BASE.fullmatch(base) if isinstance(base, str) else None
    if (not match or not 0 < int(match.group(1)) < 65536
            or not isinstance(token, str) or not 1 <= len(token) <= 256
            or not all(33 <= ord(char) <= 126 for char in token)
            or not isinstance(session_id, str) or not 1 <= len(session_id) <= 256
            or any(ord(char) < 32 for char in session_id)):
        raise RecoveryError('Invalid session binding. Type /reconnect in Terminal.')
    payload = {'action': 'connection_reconnect', 'session_id': session_id, 'fresh': False}
    request = Request(base + '/api/control', data=json.dumps(payload).encode('utf-8'),
                      headers={'Content-Type': 'application/json', 'x-dream-token': token}, method='POST')
    try:
        # Never inherit system proxy routing or follow a redirect with the token.
        with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=30) as response:
            data = _decode(response)
    except HTTPError as error:
        try:
            detail = _message(_decode(error).get('error'), token) if error.code == 400 else ''
        except (OSError, ValueError, TypeError):
            detail = ''
        finally:
            error.close()
        if detail:
            raise RecoveryError('Reconnect was not confirmed: ' + detail) from None
        if error.code in (401, 403):
            raise RecoveryError('Session control authorization failed. Type /reconnect in Terminal; no retry was sent.') from None
        raise RecoveryError('Reconnect outcome unconfirmed. Check Terminal before retrying; no automatic retry was sent.') from None
    except (OSError, ValueError, TypeError):
        raise RecoveryError('Reconnect outcome unconfirmed. Check Terminal before retrying; no automatic retry was sent.') from None
    result = data.get('result')
    if (data.get('ok') is not True or not isinstance(result, dict)
            or result.get('session_id') != session_id or result.get('prompt_replayed') is not False):
        raise RecoveryError('Reconnect response did not confirm this session. Check Terminal before retrying.')
    message = _message(result.get('message'), token)
    return message or 'Provider connection re-opened; authentication and conversation resumption are not yet verified. No prompt was replayed.'
