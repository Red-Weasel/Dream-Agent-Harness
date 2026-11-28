"""Detached per-user supervisor. Only fixed Dream launch/control operations are exposed."""
from __future__ import annotations
import argparse
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import select
import socket
import stat
import struct
import sys
import time
from urllib.parse import parse_qs, urlsplit
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from .registry import ACTIVE, Registry, private_dir, read_private, validate_project, validate_request, write_private
from .worker import MARK, Worker, descendant, leftover_refusal, orphan_alive, process_identity, same_process


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError('Session redirects are not permitted')


def session_get(base, token, route):
    request = Request(base + route, headers={'X-Dream-Token': token})
    with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=0.4) as response:
        body = response.read(262145)
    if len(body) > 262144:
        raise ValueError('Session response too large')
    result = json.loads(body)
    if not isinstance(result, dict):
        raise ValueError('Invalid session response')
    return result


def _served_model_id():
    """The local model loaded now, or None (dream.local.machx; imported only when a local conversation recovers)."""
    from ..local.machx import served_model_id
    return served_model_id()


ENDED = 'Conversation process ended; review before recovery'


ORPHAN_ENDED = 'Its earlier process has ended; what it last did is not known. It can be recovered now.'
ORPHAN_RUNNING = ('Its process from before Dream\'s background service restarted is still running. Dream does not '
                  'stop a process it did not start unless you ask: press Stop to end it. Recover becomes available '
                  'when that process ends.')
# DREAM-601 (owner decision): Stop, pressed on such a conversation, ends that process once it is proven to be this
# conversation's own. These say what that Stop did, or why it left the process alone.
ORPHAN_STOPPING = 'Dream has asked its earlier process to end. Recover becomes available when that process ends.'
ORPHAN_GONE = 'Its earlier process is no longer running, so there was nothing to stop. It can be recovered now.'
_UNTOUCHED = (' Dream left it alone: that process has to end on its own or be closed from the system. '
              'Recover becomes available when it ends.')
ORPHAN_REFUSED = {
    'older': 'This conversation was started by an older Dream, which did not record enough to tell its process '
             'from any other.' + _UNTOUCHED,
    'user': 'The process still running under this conversation\'s number belongs to another user.' + _UNTOUCHED,
    'unproven': 'Dream could not confirm that the process still running is this conversation\'s own.' + _UNTOUCHED,
    'refused': 'The system did not let Dream stop this conversation\'s earlier process.' + _UNTOUCHED,
}
LEFTOVER_STOPPABLE = frozenset((ORPHAN_RUNNING, ORPHAN_STOPPING))                # the window offers Stop for these
LEFTOVER_ALIVE = LEFTOVER_STOPPABLE | frozenset(ORPHAN_REFUSED.values())        # its earlier process still runs
# DREAM-610: a Stop reaches every process of the conversation that this user may signal. One it could not reach --
# something the conversation started as another user, with sudo -- is named, so nothing keeps running unsaid.
LEFT_RUNNING = 'Dream could not stop everything this conversation started.'
_LEFT_WHY = {'user': 'it runs as another user', 'refused': 'the system refused',
             'adrift': 'its parent ended first, so it is no longer provably this conversation\'s'}


def _ended_reason(row):
    """Why a conversation's process ended (DREAM-432): its own startup status when that reported an error -- which
    model was missing, which setting was refused -- else the generic line. The real reason used to be replaced by the
    generic one, and lived only in startup-status.json."""
    try:
        status = json.loads(Path(row['discovery']).with_name('startup-status.json').read_text(errors='replace')[:65536])
    except (OSError, ValueError, KeyError, TypeError):
        return ENDED
    message = status.get('message') if isinstance(status, dict) and status.get('state') == 'error' else None
    if not isinstance(message, str) or not message.strip():
        return ENDED
    return 'It could not open: ' + ' '.join(message.split())[:500]


class Host:
    def __init__(self, python, cwd, state_root, worker_factory=Worker, served_model=None):
        self.python = str(Path(python).absolute())
        self.cwd = str(Path(cwd).resolve(strict=True))
        self.registry = Registry(state_root)
        self.root = self.registry.root
        self.worker_factory = worker_factory  # injectable locally for model-free integration tests; never RPC
        # DREAM-432: which local model is loaded now (injectable for tests the same way); see the recover branch.
        self.served_model = served_model or _served_model_id
        self.workers = {}
        self.addresses = {}
        self.running = True
        self.socket = None
        self.last_poll = 0.0
        self.poll_index = 0
        self.legacy_activity = set()     # (id, backend pid) of workers started before /api/activity existed
        self.left_behind = {}            # DREAM-610: per conversation, the processes its last Stop could not signal

    def _launch(self, row, source=None):
        validate_project(row)
        folder = private_dir(private_dir(self.root / 'sessions') / row['id'])
        launch = private_dir(folder / str(row['generation']))
        request = dict(row['request'])
        request.pop('title', None)
        request.pop('source_conversation_id', None)
        write_private(launch / 'request.json', json.dumps(request).encode())
        env = dict(os.environ)
        for key in ('DREAM_DEEPSLEEP_NODE_ID', 'DREAM_WORKSPACE_RECOVER_SESSION', 'DREAM_BOT_ID'):
            env.pop(key, None)
        env.update(DREAM_GUI='1', DREAM_GUI_PORT='0', DREAM_DESKTOP_SESSION_FILE=str(launch / 'session.json'),
                   DREAM_WORKSPACE_SESSION_ID=row['id'], DREAM_WORKSPACE_HOST='1',
                   DREAM_WORKSPACE_STATE_ROOT=str(self.root), PYTHONUNBUFFERED='1')
        # Explicit application import root, independent of the selected project cwd.
        env['PYTHONPATH'] = self.cwd
        env['PYTHONSAFEPATH'] = '1'
        # DREAM-601: a mark only this launch's process carries. Saved with its birth below, it lets a later host
        # prove a leftover process is this conversation's worker before the owner's Stop signals it.
        mark = secrets.token_hex(16)
        env[MARK] = mark
        if source:
            env['DREAM_WORKSPACE_RECOVER_SESSION'] = source
        command = [self.python, '-m', 'dream.desktop.startup', 'run', str(launch / 'request.json'),
                   str(launch / 'startup-status.json')]
        try:
            worker = self.worker_factory(command, row['workspace'], env)
        except (OSError, ValueError):
            self.registry.update(row, state='failed', error='Could not start the conversation process', worker_pid=None)
            raise ValueError('Could not start the conversation process') from None
        self.workers[row['id']] = worker
        self.addresses.pop(row['id'], None)
        self.left_behind.pop(row['id'], None)
        self.registry.update(row, state='starting', error=None, worker_pid=worker.proc.pid,
                             worker_identity=worker.identity, worker_mark=mark,
                             discovery=str(launch / 'session.json'), exit_code=None)

    def _binding(self, row):
        validate_project(row)
        worker = self.workers.get(row['id'])
        if worker is None or worker.proc.poll() is not None or process_identity(worker.proc.pid) != worker.identity:
            raise ValueError('Conversation process is not running')
        data = json.loads(read_private(row['discovery'], 8192))
        pid = data.get('pid')
        if type(pid) is not int or not descendant(pid, worker.proc.pid):
            raise ValueError('Session process does not belong to this conversation')
        identity = process_identity(pid)
        old = self.addresses.get(row['id'])
        if old and old['identity'] != identity:
            raise ValueError('Session process identity changed')
        url = urlsplit(data['url'])
        token = (parse_qs(url.fragment).get('token') or [''])[0]
        if (url.scheme != 'http' or url.hostname != '127.0.0.1' or not url.port or url.username
                or url.password or not token or len(token) > 256 or url.path not in ('', '/')):
            raise ValueError('Invalid local session address')
        base = f'http://127.0.0.1:{url.port}'
        if old and (old['base'] != base or old['token'] != token):
            raise ValueError('Backend session origin or capability changed')
        session = session_get(base, token, '/api/session')
        if session.get('workspace') != row['workspace']:
            raise ValueError('Session workspace does not match its owner')
        session_id = session.get('session_id')
        if not isinstance(session_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', session_id):
            raise ValueError('Invalid backend session identity')
        binding = {'base': base, 'token': token, 'backend_pid': pid, 'identity': identity,
                   'session_id': session_id, 'workspace': row['workspace'], 'discovery': row['discovery']}
        self.addresses[row['id']] = binding
        if row.get('session_id') != session_id:
            self.registry.update(row, session_id=session_id, context_revision=row.get('context_revision', 0) + 1)
        return binding

    def _activity(self, binding):
        """The worker's cheap liveness answer (DREAM-505).

        /api/runtime assembles a whole status report and often cannot answer inside the probe's 0.4 s while a
        turn is running, so a busy conversation kept showing Ready and the host stalled on it. A worker started
        before the route existed answers 404 once and is then asked the old way."""
        key = (binding['session_id'], binding['backend_pid'])
        if key not in self.legacy_activity:
            try:
                return session_get(binding['base'], binding['token'], '/api/activity')
            except HTTPError as exc:
                if exc.code != 404:
                    raise
                self.legacy_activity.add(key)
        return session_get(binding['base'], binding['token'], '/api/runtime')

    def _note_orphans(self):
        """DREAM-565: a conversation whose process outlived the service that started it cannot be recovered
        until that process ends, and this service will not signal it by itself. Say so on the conversation
        itself and take the notice off once the process has gone. Read-only, and at most every five seconds
        (DREAM-601: every poll while a process the owner's Stop signalled has not gone yet)."""
        now = time.monotonic()
        if not getattr(self, 'leftover_stopping', False) and now - getattr(self, 'orphans_checked', float('-inf')) < 5:
            return
        self.orphans_checked = now
        self.leftover_stopping = False
        sessions = (getattr(self.registry, 'data', None) or {}).get('sessions') or {}
        for row in list(sessions.values()):
            if row.get('state') != 'recoverable':
                continue
            alive = orphan_alive(row.get('worker_identity'))
            if alive and row.get('error') not in LEFTOVER_ALIVE:
                self.registry.update(row, error=ORPHAN_RUNNING)
            elif not alive and row.get('error') in LEFTOVER_ALIVE:
                left = self._left_running(row['id'])
                self.registry.update(row, error=f'{ORPHAN_ENDED} {left}' if left else ORPHAN_ENDED)
            elif alive and row.get('error') == ORPHAN_STOPPING:
                self.leftover_stopping = True

    def _left_running(self, ident, outcome=None):
        """DREAM-610: plain words for the processes this conversation's Stop could not signal and that still run,
        or None. `outcome` is what Worker.signal_tree answered for a Stop just made; it is kept so the same can
        be said once the conversation itself has ended."""
        kept = getattr(self, 'left_behind', None)
        if kept is None:
            return None
        if outcome is not None:
            # DREAM-630 (Codex 14b): merged, not replaced. A second Stop no longer finds a survivor that has been
            # re-parented away from the root; it is forgotten only once it is seen gone.
            fresh = [(birth, why) for birth, why in outcome if why in _LEFT_WHY]
            kept[ident] = [(birth, why) for birth, why in kept.get(ident, ())
                           if orphan_alive(birth) and all(birth != other for other, _ in fresh)] + fresh
        left = [(birth, why) for birth, why in kept.get(ident, ()) if orphan_alive(birth)]
        if not left:
            return None
        listing = ', '.join(f"process {birth['pid']} ({_LEFT_WHY[why]})" for birth, why in left[:8])
        return f'{LEFT_RUNNING} Left running: {listing}. That has to be closed from the system.'

    def _stop_leftover(self, row):
        """DREAM-601 (owner decision): Stop, pressed on a conversation whose process an earlier service left
        running, ends that process. Reached only from that explicit request -- never at start-up, from a poll or
        when listing -- and only once the process is proven to be this conversation's worker (leftover_refusal).
        It is then signalled exactly as a worker this host owns. Otherwise nothing is signalled and the
        conversation says why."""
        saved = row.get('worker_identity')
        refusal = leftover_refusal(saved, row['id'], row.get('worker_mark'))
        if refusal:
            self.registry.update(row, error=ORPHAN_GONE if refusal == 'gone' else ORPHAN_REFUSED[refusal])
            return
        outcome = Worker.signal_tree(saved['pid'], saved)
        root = next((why for birth, why in outcome if birth['pid'] == saved['pid']), 'gone')
        # DREAM-630 (Codex 14b): what the descendants answered is kept before anything else is decided, and said
        # with either ending (it was dropped when the process itself had just gone or refused the signal).
        left = self._left_running(row['id'], [(birth, why) for birth, why in outcome if birth['pid'] != saved['pid']])
        if root != 'signalled':
            # DREAM-610: the proof held a moment ago, but the process itself could not be signalled after all.
            said = ORPHAN_GONE if root == 'gone' else ORPHAN_REFUSED[root]
            self.registry.update(row, error=f'{said} {left}' if left else said)
            return
        self.leftover_stopping = True         # _note_orphans now looks at every poll until it has gone
        self.registry.update(row, error=ORPHAN_STOPPING)

    def poll(self):
        if getattr(self, 'unsaved', False):
            try:
                self.registry.save()
                self.unsaved = False
            except (OSError, ValueError):
                pass
        self._note_orphans()
        candidates = [ident for ident, worker in self.workers.items() if worker.proc.poll() is None]
        probe = candidates[self.poll_index % len(candidates)] if candidates else None
        self.poll_index += 1
        for ident, worker in list(self.workers.items()):
            worker.read()
            row = self.registry.row(ident)
            code = worker.proc.poll()
            if code is not None:
                if row['state'] in ACTIVE:
                    try:
                        # DREAM-610: a stopped conversation keeps saying what its Stop could not reach.
                        self.registry.update(row, state='stopped' if row['state'] == 'stopping' else 'recoverable',
                                             error=self._left_running(ident) if row['state'] == 'stopping'
                                             else _ended_reason(row), exit_code=code, worker_pid=None)
                    except (OSError, ValueError):
                        # DREAM-557: the exit is recorded in memory but could not be written to disk (a full
                        # disk). The save is tried again at each poll; the other conversations stay supervised.
                        self.unsaved = True
                worker.close()
                self.addresses.pop(ident, None)
                continue
            if row['state'] == 'stopping' or ident != probe:
                continue
            try:
                binding = self._binding(row)
                runtime = self._activity(binding)
                if runtime.get('workspace') != row['workspace']:
                    raise ValueError('Runtime workspace does not match')
                run = runtime.get('run')
                state = ('waiting' if run.get('approval_pending') else 'running') if isinstance(run, dict) and not run.get('finished') else 'ready'
                held = run.get('held') if isinstance(run, dict) and state == 'running' and isinstance(run.get('held'), dict) else None
                if row['state'] != state or row.get('held') != held:       # DREAM-714: a stated wait rides with the state
                    self.registry.update(row, state=state, error=None, held=held)
            except (OSError, ValueError, KeyError, TypeError):
                # Never destroy a live worker just because its UI endpoint is temporarily unavailable.
                pass

    def _receipt(self, key, payload):
        if key is None:
            return None, None
        if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', key):
            raise ValueError('Invalid request identity')
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        previous = self.registry.data['requests'].get(key)
        if previous:
            if previous['digest'] != digest:
                raise ValueError('Request identity was already used for another operation')
            return digest, self.registry.public(self.registry.row(previous['id']))
        return digest, None

    def dispatch(self, message):
        operation = message.get('op')
        if operation == 'ping':
            return {'version': 1, 'pid': os.getpid()}
        if operation == 'list':
            return {'sessions': [self.registry.public(r) for r in self.registry.data['sessions'].values()],
                    'selection': self.registry.data['selection']}
        if operation in ('create', 'recover'):
            key = message.get('request_id')
            digest, prior = self._receipt(key, {k: v for k, v in message.items() if k != 'request_id'})
            if prior:
                return prior
            before = json.loads(json.dumps(self.registry.data))
            if operation == 'create':
                request, identity = validate_request(message.get('request'))
                ident = secrets.token_hex(12)
                choice = request['choice']
                row = {'id': ident, 'generation': 1, 'workspace': identity[0], 'device': identity[1],
                       'inode': identity[2], 'project_id': identity[3], 'request': request,
                       'title': request.get('title') or 'New conversation', 'provider': choice['provider'],
                       'transport': 'http' if choice['provider'] in ('machx', 'openai', 'xai') else 'shared' if choice.get('shared_signin') else 'native',
                       'model': choice.get('model'), 'effort': request.get('effort'), 'session_id': None,
                       'state': 'starting', 'updated_at': time.time(), 'worker_pid': None, 'error': None}
                self.registry.data['sessions'][ident] = row
                source = request.get('source_conversation_id')
            else:
                if type(message.get('generation')) is not int:
                    raise ValueError('Conversation generation is required')
                row = self.registry.row(message.get('id'), message.get('generation'))
                validate_project(row)
                if row['state'] in ACTIVE or (row['id'] in self.workers and self.workers[row['id']].proc.poll() is None):
                    raise ValueError('Stop the existing process before recovery')
                # An abandoned host may have left a process alive. Never duplicate uncertain actions.
                previous_identity = row.get('worker_identity')
                if previous_identity and same_process(process_identity(previous_identity['pid']), previous_identity):
                    raise ValueError('Previous process may still be running; recovery is blocked until it exits')
                # DREAM-432: a conversation is a working session, not bound to the agent it started with. What a
                # recovery resumes is its saved text (session_recovery restores owner-visible prose, never tool calls),
                # so it continues on whichever agent is chosen: `choice` from the window (Claude Code, Codex, Grok, a
                # local model), else a local conversation on the local model loaded now. A strict match made every
                # Recover fail ("The running model changed or stopped") once another model was loaded, and each failed
                # attempt opened as a blank page.
                choice = row['request'].get('choice') or {}
                chosen = message.get('choice')
                if chosen is not None:
                    request, _identity = validate_request({'workspace': row['workspace'], 'choice': chosen,
                                                           **({'effort': message['effort']} if message.get('effort') else {})})
                    choice = request['choice']
                    kept = {k: v for k, v in row['request'].items() if k not in ('choice', 'effort', 'limits', 'limits_preview')}
                    row['request'] = {**kept, **request, 'workspace': row['request']['workspace']}
                    row.update(provider=choice['provider'], model=choice.get('model'), effort=request.get('effort'),
                               transport='http' if choice['provider'] in ('machx', 'openai', 'xai')
                               else 'shared' if choice.get('shared_signin') else 'native')
                elif choice.get('kind') == 'attach' and choice.get('provider') == 'machx':
                    current = self.served_model()
                    if not current:
                        raise ValueError('No local model is running. Choose an agent to continue this conversation with')
                    if current != choice.get('model'):
                        choice = {k: v for k, v in choice.items() if k != 'local_options'}  # the earlier load's settings
                        choice['model'] = current
                        row['request'] = {**row['request'], 'choice': choice}
                        row['model'] = current
                # DREAM-788: a conversation created from a saved one whose first start never reported its own session
                # is recovered from that saved one, not from nothing.
                source = row.get('session_id') or row['request'].get('source_conversation_id')
                row['generation'] += 1
                row['state'] = 'starting'
            if key:
                self.registry.data['requests'][key] = {'digest': digest, 'id': row['id']}
            try:
                self.registry.check_capacity()
                self.registry.save()  # intent committed before spawning; uncertain spawns never replay
            except (ValueError, OSError):
                self.registry.data = before
                raise
            self._launch(row, source)
            return self.registry.public(row)
        if operation == 'shutdown':
            if any(w.proc.poll() is None for w in self.workers.values()):
                raise ValueError('Stop all conversations before shutting down the host')
            self.running = False
            return {'stopped': True}
        if operation == 'terminal' and type(message.get('generation')) is int:
            # DREAM-610: a viewer's read names the process generation it shows, and is checked here, in the same
            # step that reads the output. One made just after Recover replaced that process used to be answered
            # from the new process, at a position that belonged to the old one.
            if self.registry.row(message.get('id'))['generation'] != message['generation']:
                return {'text': '', 'next': 0, 'trimmed': False, 'replaced': True}
        row = self.registry.row(message.get('id'), message.get('generation'))
        if operation == 'status':
            # DREAM-601: `selected` lets a terminal viewer fetch output less often while its conversation is not
            # the one on screen. A viewer that gets no such field (an older host) keeps the usual rate.
            selected = (self.registry.data.get('selection') or {}).get('id') == row['id']
            return {**self.registry.public(row), 'selected': selected}
        if operation == 'rename':
            # DREAM-435: every conversation was "New conversation"; the owner names them. Any state.
            title = message.get('title')
            title = ' '.join(title.split()) if isinstance(title, str) else ''
            if not title or len(title) > 120 or any(ord(c) < 32 for c in title):
                raise ValueError('A name needs 1 to 120 characters')
            self.registry.update(row, title=title)
            return self.registry.public(row)
        if operation == 'delete':
            # DREAM-435: a stopped conversation leaves the list. Its saved transcript stays in Dream's database
            # (the chat's /resume picker lists it); its folder under sessions/ is left as it is.
            if type(message.get('generation')) is not int:
                raise ValueError('Conversation generation is required')
            worker = self.workers.get(row['id'])
            if row['state'] in ACTIVE or (worker and worker.proc.poll() is None):
                raise ValueError('Stop this conversation before deleting it')
            if worker:
                worker.close()
            self.workers.pop(row['id'], None)        # poll() reads the registry row of every worker it holds
            self.addresses.pop(row['id'], None)
            self.left_behind.pop(row['id'], None)
            data = self.registry.data
            del data['sessions'][row['id']]
            data['requests'] = {key: value for key, value in data['requests'].items() if value.get('id') != row['id']}
            if (data.get('selection') or {}).get('id') == row['id']:
                data['selection'] = None
            self.registry.save()
            return {'deleted': row['id']}
        if operation == 'select':
            if message.get('view') not in ('chat', 'nested'):
                raise ValueError('Unsupported conversation view')
            self.registry.data['selection'] = {'id': row['id'], 'view': message['view']}
            self.registry.save()
            return self.registry.data['selection']
        if operation == 'attach':
            if type(message.get('generation')) is not int:
                raise ValueError('Conversation generation is required')
            return self._binding(row)
        if operation == 'terminal':
            after = message.get('after', 0)
            if type(after) is not int or after < 0:
                raise ValueError('Invalid terminal cursor')
            worker = self.workers.get(row['id'])
            return worker.terminal(after) if worker else {'text': '', 'next': 0, 'trimmed': after > 0}
        if operation in ('stop', 'input', 'resize'):
            if message.get('generation') is None:
                raise ValueError('Conversation generation is required')
            worker = self.workers.get(row['id'])
            if operation == 'stop':
                if worker and worker.proc.poll() is None:
                    self.registry.update(row, state='stopping')
                    left = self._left_running(row['id'], worker.stop() or ())
                    if left:
                        self.registry.update(row, error=left)
                elif worker is None and row['state'] == 'recoverable' and message.get('leftover') is True:
                    self._stop_leftover(row)
                elif worker is None and orphan_alive(row.get('worker_identity')):
                    # DREAM-557: its process outlived the host that started it. This host does not signal a
                    # process it did not start (the crash fence) unless the request says the owner asked for
                    # exactly that (DREAM-601, above). It used to return as if nothing were wrong; now the
                    # conversation says why Recover does nothing yet.
                    if row.get('error') not in LEFTOVER_ALIVE:
                        self.registry.update(row, error=ORPHAN_RUNNING)
                return self.registry.public(row)
            validate_project(row)
            if operation == 'resize':
                if worker is None:
                    raise ValueError('Conversation process is not running')
                worker.resize(message.get('rows'), message.get('cols'))
                return {'accepted': True}
            data = message.get('data')
            if not isinstance(data, str) or len(data) > 16384 or worker is None:
                raise ValueError('Invalid terminal input')
            worker.input(data)
            return {'accepted': True}
        raise ValueError('Unsupported workspace operation')

    def serve(self):
        lock_path = self.root / 'host.lock'
        if lock_path.exists() or lock_path.is_symlink():
            read_private(lock_path)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        self.lock = os.fdopen(fd, 'r+')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        auth_path = self.root / 'auth'
        try:
            self.capability = read_private(auth_path, 128).decode()
        except FileNotFoundError:
            self.capability = secrets.token_hex(32)
            write_private(auth_path, self.capability.encode())
        socket_path = self.root / 'host.sock'
        if socket_path.exists() or socket_path.is_symlink():
            info = socket_path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError('Unsafe workspace socket')
            socket_path.unlink()
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.socket.bind(str(socket_path))
        os.chmod(socket_path, 0o600)
        self.socket.listen(128)   # DREAM-505: 16 overflowed during one slow probe and refused live viewers
        self.registry.abandoned()
        try:
            while self.running:
                if time.monotonic() - self.last_poll > 0.5:
                    try:
                        self.poll()
                    except (OSError, ValueError, KeyError, TypeError):
                        pass      # DREAM-557: one bad poll must not end the supervision of every conversation
                    self.last_poll = time.monotonic()
                for worker in self.workers.values():
                    worker.read()
                if not select.select([self.socket], [], [], 0.05)[0]:
                    continue
                connection, _ = self.socket.accept()
                with connection:
                    connection.settimeout(1)
                    try:
                        _, uid, _ = struct.unpack('3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                        if uid != os.getuid():
                            raise ValueError('Unauthorized workspace client')
                        data = bytearray()
                        while b'\n' not in data:
                            chunk = connection.recv(65536)
                            if not chunk or len(data) + len(chunk) > 131072:
                                raise ValueError('Invalid workspace request')
                            data.extend(chunk)
                        message = json.loads(data.split(b'\n', 1)[0])
                        if not isinstance(message, dict) or not isinstance(message.get('auth'), str) or not hmac.compare_digest(message.pop('auth'), self.capability):
                            raise ValueError('Unauthorized workspace client')
                        result = {'ok': True, 'result': self.dispatch(message)}
                    except (OSError, ValueError, KeyError, TypeError) as exc:
                        result = {'ok': False, 'error': str(exc) if isinstance(exc, ValueError) else 'Workspace operation unavailable'}
                    try:
                        connection.sendall(encode_reply(result))
                    except OSError:
                        pass  # losing a GUI response must not kill its backend
        finally:
            self.socket.close()
            socket_path.unlink(missing_ok=True)
            for worker in self.workers.values():
                worker.close()
            self.lock.close()


def encode_reply(result) -> bytes:
    """One reply line, as UTF-8 (DREAM-557). Written with ASCII escapes, each character outside the basic plane
    took twelve bytes, and a full terminal buffer of them passed the viewer's 2 MiB limit; as UTF-8 the largest
    possible buffer stays under it. A lone surrogate cannot be encoded and is replaced, never raised."""
    return json.dumps(result, ensure_ascii=False).encode('utf-8', 'replace') + b'\n'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--python', required=True)
    parser.add_argument('--cwd', required=True)
    parser.add_argument('--state-root', required=True)
    args = parser.parse_args()
    Host(args.python, args.cwd, args.state_root).serve()


if __name__ == '__main__':
    main()
