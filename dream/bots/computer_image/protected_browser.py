#!/usr/bin/env python3
"""Fixed protected-browser broker; never accepts JavaScript or CDP from callers.

The gateway owns readiness and serializes calls. This helper owns page binding.
It protects the selected Bot's supplied tools, not a hostile controlling host.
Only authenticated page content is shared; passwords, input values, frames,
browser internals and profiles are outside the agent-facing interface.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import secrets
import sys
import time
from urllib.parse import urlsplit

try:
    from . import page_browser as page
except ImportError:  # Executed as an image-local script.
    import page_browser as page


class Refused(ValueError):
    """Deliberately carries no page, URL or CDP diagnostics."""


def configure_profile(home):
    """Only initialize/reuse a dedicated protected profile; never adopt a normal one."""
    profile = Path(home) / '.protected-browser-profile'
    marker = profile / '.dream-protected-v1'
    if profile.is_symlink() or (profile.exists() and any(profile.iterdir()) and not marker.is_file()):
        raise Refused()
    profile.mkdir(mode=0o700, exist_ok=True)
    default = profile / 'Default'
    if default.is_symlink():
        raise Refused()
    default.mkdir(mode=0o700, exist_ok=True)
    prefs = default / 'Preferences'
    if prefs.is_symlink():
        raise Refused()
    content = json.loads(prefs.read_text()) if prefs.exists() else {}
    if not isinstance(content, dict):
        raise Refused()
    content['credentials_enable_service'] = False
    content.setdefault('profile', {})['password_manager_enabled'] = False
    content.setdefault('autofill', {}).update(profile_enabled=False, credit_card_enabled=False)
    temporary = default / '.dream-protected-preferences'
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(content, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, prefs)
    marker.touch(mode=0o600, exist_ok=True)


def https_origin(value, *, exact=False):
    if not isinstance(value, str) or len(value) > 8192 or any(ord(c) < 33 for c in value):
        raise Refused()
    try:
        url = urlsplit(value)
        if url.scheme != 'https' or not url.hostname or url.username is not None or url.password is not None:
            raise Refused()
        if '\\' in value or '%' in url.netloc:
            raise Refused()
        host = url.hostname.encode('idna').decode('ascii').lower()
        host = '[' + host + ']' if ':' in host else host
        port = url.port
        origin = 'https://' + host + (':' + str(port) if port not in (None, 443) else '')
        if exact and value != origin:
            raise Refused()
        return origin
    except (ValueError, UnicodeError):
        raise Refused() from None


# All mutation and page inspection happen in this isolated world. The page can
# change DOM nodes, but cannot replace these functions or the private reference map.
HELPERS = r'''
(() => {
  if (globalThis.__dreamProtected) return true;
  const refs = new Map();
  const nonce = crypto.randomUUID();
  let snapshot = '';
  const sensitive = el => el.matches('input[type=password],input[autocomplete*="password" i],input[autocomplete*="one-time-code" i]');
  const visible = el => {
    const s = getComputedStyle(el), r = el.getBoundingClientRect();
    return s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0' && r.width > 0 && r.height > 0;
  };
  function gate(origin, expected) {
    const url = new URL(location.href);
    if (location.origin !== origin || url.protocol !== 'https:' || url.username || url.password ||
        document.visibilityState !== 'visible' || !document.hasFocus() || (expected && expected !== nonce) ||
        !['interactive','complete'].includes(document.readyState) ||
        document.querySelector('input[type=password],input[autocomplete*="password" i],input[autocomplete*="one-time-code" i],iframe,frame')) {
      throw new Error('Protected page unavailable');
    }
  }
  function fingerprint(el) {
    return [el.tagName, el.getAttribute('type'), el.getAttribute('href'), el.getAttribute('formaction'),
            el.form?.getAttribute('action'), el.getAttribute('autocomplete')].join('\n');
  }
  function allowedDestination(value, origin) {
    const u = new URL(value, location.href);
    return u.origin === origin && u.protocol === 'https:' && !u.username && !u.password;
  }
  globalThis.__dreamProtected = {
    inspect(origin, expected) { gate(origin, expected); return {nonce}; },
    snapshot(origin, expected, id) {
      gate(origin, expected); refs.clear(); snapshot = id;
      const elements = [];
      for (const el of document.querySelectorAll('a,button,input,textarea,select,summary,[role=button]')) {
        if (!visible(el) || sensitive(el) || el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
        if (el.tagName === 'INPUT' && !['text','search','email','url','tel','number','checkbox','radio','submit','button'].includes(el.type)) continue;
        const ref = 'p' + crypto.randomUUID();
        refs.set(ref, {el, fingerprint:fingerprint(el)});
        const name = (el.getAttribute('aria-label') || Array.from(el.labels || []).map(x=>x.textContent).join(' ') ||
                      el.getAttribute('placeholder') || (['INPUT','TEXTAREA','SELECT'].includes(el.tagName) ? '' : el.innerText) || '').slice(0,200);
        elements.push({ref, tag:el.tagName.toLowerCase(), name});
        if (elements.length >= 80) break;
      }
      // Clone only visible text; form values and iframe bodies are never serialized.
      const text = [];
      const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
      let length = 0;
      while (walker.nextNode() && length < 12000) {
        const n = walker.currentNode, p = n.parentElement;
        if (!p || p.closest('input,textarea,select,script,style,noscript,[contenteditable]') || !visible(p)) continue;
        const t = n.textContent.trim(); if (t) { text.push(t); length += t.length; }
      }
      return {ok:true, snapshot_id:id, origin, title:(document.title || '').slice(0,200),
              elements, tree:text.join('\n').slice(0,12000)};
    },
    act(origin, expected, id, action) {
      gate(origin, expected);
      if (snapshot !== id) throw new Error('Stale snapshot');
      const record = refs.get(action.ref), el = record?.el;
      if (!el || !el.isConnected || !visible(el) || el.disabled || sensitive(el) ||
          el.getAttribute('aria-disabled') === 'true' || fingerprint(el) !== record.fingerprint) throw new Error('Stale reference');
      if (action.kind === 'click') {
        if ((el.closest('a') && !allowedDestination(el.closest('a').href, origin)) ||
            (el.form && !allowedDestination(el.formAction || el.form.action, origin))) throw new Error('Unapproved destination');
        el.click();
      } else if (action.kind === 'fill') {
        if (!['INPUT','TEXTAREA'].includes(el.tagName) || (el.tagName === 'INPUT' && !['text','search','email','url','tel','number'].includes(el.type))) throw new Error('Unsupported field');
        const proto = el.tagName === 'INPUT' ? HTMLInputElement.prototype : HTMLTextAreaElement.prototype;
        Object.getOwnPropertyDescriptor(proto,'value').set.call(el,action.text);
        el.dispatchEvent(new Event('input',{bubbles:true}));
        el.dispatchEvent(new Event('change',{bubbles:true}));
      } else if (action.kind === 'select') {
        if (el.tagName !== 'SELECT' || !Array.from(el.options).some(o=>o.value === action.text)) throw new Error('Unsupported option');
        el.value = action.text; el.dispatchEvent(new Event('change',{bubbles:true}));
      } else throw new Error('Unsupported action');
      return {ok:true};
    },
    navigate(origin, expected, url) {
      gate(origin, expected);
      if (!allowedDestination(url,origin)) throw new Error('Unapproved destination');
      location.assign(url); return {ok:true};
    }
  }; return true;
})()
'''


def evaluate(client, session, expression):
    try:
        return page.eval_json(client, session, expression)
    except Exception:
        raise Refused() from None


def helper(client, session, method, *args):
    return evaluate(client, session, 'globalThis.__dreamProtected.' + method + '(' +
                    ','.join(json.dumps(a) for a in args) + ')')


def identity(client, session):
    target = client.call('Target.getTargetInfo', session_id=session)['targetInfo']['targetId']
    frame = client.call('Page.getFrameTree', session_id=session)['frameTree']['frame']
    return {'target': target, 'loader': frame['loaderId']}


def prepare(client, session, origin, binding=None):
    current = identity(client, session)
    if binding and any(current[k] != binding.get(k) for k in ('target', 'loader')):
        raise Refused()
    page.ensure_world(client, session)
    evaluate(client, session, HELPERS)
    result = helper(client, session, 'inspect', origin, binding.get('nonce') if binding else None)
    return {**current, 'nonce': result['nonce'], 'origin': origin}


def settle(client, session, origin, previous, *, new_document=False):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        try:
            current = identity(client, session)
            if current['target'] != previous['target']:
                raise Refused()
            if new_document and current['loader'] == previous['loader']:
                time.sleep(.05)
                continue
            # No text or URLs leave the helper before this approved-origin guard.
            binding = prepare(client, session, origin)
            return binding
        except (Refused, KeyError, RuntimeError):
            time.sleep(.1)
    raise Refused()


def _dispatch(client, command, args, binding=None):
    if command not in ('complete', 'navigate', 'snapshot', 'act') or not isinstance(args, dict):
        raise Refused()
    origin = https_origin(args.get('origin') if command == 'complete' else (binding or {}).get('origin'), exact=True)
    if command == 'complete' and set(args) != {'origin'}:
        raise Refused()
    if command == 'snapshot' and args:
        raise Refused()
    if command == 'navigate' and (set(args) != {'url'} or https_origin(args['url']) != origin):
        raise Refused()
    if command == 'act':
        if set(args) != {'snapshot_id', 'actions'} or not isinstance(args['snapshot_id'], str) or args['snapshot_id'] != (binding or {}).get('snapshot_id'):
            raise Refused()
        if not isinstance(args['actions'], list) or not 1 <= len(args['actions']) <= 24:
            raise Refused()
        for action in args['actions']:
            if not isinstance(action, dict) or action.get('kind') not in ('click', 'fill', 'select'):
                raise Refused()
            expected = {'kind', 'ref'} if action['kind'] == 'click' else {'kind', 'ref', 'text'}
            if set(action) != expected or not isinstance(action['ref'], str) or not re.fullmatch(r'p[0-9a-f-]{36}', action['ref']):
                raise Refused()
            if action['kind'] != 'click' and (not isinstance(action['text'], str) or len(action['text']) > 8000 or '\0' in action['text']):
                raise Refused()
    # Use a world name distinct from the unrestricted manual helper.
    page.WORLD_NAME = 'dream-protected-browser-v1'
    session = page.attach_page(client)
    if command == 'complete':
        before = identity(client, session)
        page.ensure_world(client, session)
        # Only inspect origin here: login fields must disappear after reload.
        check = evaluate(client, session, '(() => {const u=new URL(location.href);return {origin:u.origin,credentials:!!(u.username||u.password)}})()')
        if check != {'origin': origin, 'credentials': False}:
            raise Refused()
        client.call('Page.reload', {'ignoreCache': True}, session_id=session)
        binding = settle(client, session, origin, before, new_document=True)
        return {'binding': binding, 'result': {'ready': True, 'origin': origin}}
    binding = prepare(client, session, origin, binding)
    if command == 'navigate':
        helper(client, session, 'navigate', origin, binding['nonce'], args['url'])
        binding = settle(client, session, origin, binding, new_document=True)
    elif command == 'act':
        completed = 0
        for action in args['actions']:
            helper(client, session, 'act', origin, binding['nonce'], args['snapshot_id'], action)
            completed += 1
            # Let a click's navigation commit, then discard every remaining old
            # reference if it changed the document. A same-origin destination can
            # continue without another login; foreign destinations still refuse.
            if action['kind'] == 'click':
                time.sleep(.15)
            current = identity(client, session)
            if current != {k: binding[k] for k in ('target', 'loader')}:
                binding = settle(client, session, origin, binding)
                break
            binding = prepare(client, session, origin, binding)
    snapshot_id = secrets.token_hex(16)
    result = helper(client, session, 'snapshot', origin, binding['nonce'], snapshot_id)
    if command == 'act':
        result['completed'] = completed
        result['remaining'] = len(args['actions']) - completed
    binding['snapshot_id'] = snapshot_id
    return {'binding': binding, 'result': result}


def dispatch(client, command, args, binding=None):
    try:
        return _dispatch(client, command, args, binding)
    except Exception:
        raise Refused() from None


def main(argv):
    client = None
    try:
        if len(argv) == 2 and argv[1] == 'configure-profile':
            configure_profile(os.environ['HOME'])
            return 0
        if len(argv) != 3:
            raise Refused()
        payload = json.loads(argv[2])
        if not isinstance(payload, dict) or set(payload) != {'args', 'binding'}:
            raise Refused()
        client = page.CdpClient(page.discover_ws_url(9222))
        client.connect()
        result = dispatch(client, argv[1], payload['args'], payload['binding'])
        print(json.dumps(result))
        return 0
    except Exception:
        print(json.dumps({'error': 'Protected page unavailable; use manual sign-in to approve the page again'}))
        return 1
    finally:
        if client:
            client.close()


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
