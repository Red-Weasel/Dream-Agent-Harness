"""Persistent, owner-run instruction graph beside the existing terminal workspace."""
from __future__ import annotations

import asyncio
import copy
import fcntl
import hashlib
import json
import math
import os
import secrets
import tempfile
from pathlib import Path

LIMIT = 2 * 1024 * 1024
ACTIVE = {'sending', 'queued', 'running', 'uncertain'}


class FactoryConflict(ValueError):
    pass


class FactoryNodes:
    def __init__(self, board):
        self.board = board
        self.nodes, self.links, self.runs = {}, {}, {}
        self.revision = 0
        self.lock = asyncio.Lock()
        self.disk_hash = None
        self.storage_error = None
        self._load()
        from .factory_runtime import FactoryRuntime
        self.runtime = FactoryRuntime(self)

    def _path(self):
        ws = self.board.workspace()
        if ws is None:
            raise ValueError('Open a workspace before building a Factory.')
        path = Path(ws) / '.dream' / 'factory.json'
        if path.parent.is_symlink() or path.is_symlink():
            raise ValueError('Factory storage must stay inside this workspace.')
        return path

    def _load(self):
        self.nodes, self.links, self.runs, self.revision = {}, {}, {}, 0
        self.flow_links, self.wire_overrides, self.workflow_runs = {}, {}, {}
        try:
            path = self._path()
            if not path.exists():
                self.disk_hash = None
                return
            if path.stat().st_size > LIMIT:
                raise ValueError('Factory file exceeds its storage limit.')
            raw_bytes = path.read_bytes()
            self.disk_hash = hashlib.sha256(raw_bytes).hexdigest()
            data = json.loads(raw_bytes)
            if not isinstance(data, dict) or data.get('version') not in (1, 2):
                raise ValueError('Invalid Factory format.')
            revision = data['revision']
            if type(revision) is not int or revision < 0:
                raise ValueError('Invalid Factory revision.')
            nodes, links, runs = data['nodes'], data['links'], data['runs']
            if not isinstance(nodes, list) or len(nodes) > 64 or not isinstance(links, list) or len(links) > 128 or not isinstance(runs, list) or len(runs) > 256:
                raise ValueError('Invalid Factory collections.')
            self.revision = revision
            for raw in nodes:
                node = self._config(raw)
                if node['id'] in self.nodes or node['id'] in self.board.nodes:
                    raise ValueError('Duplicate Factory identifier.')
                node['approved_revision'] = raw.get('approved_revision') if type(raw.get('approved_revision')) is int else None
                self.nodes[node['id']] = node
            for raw in links:
                if raw.get('kind') == 'flow':
                    self._flow_link(raw['source'], raw['target'], raw.get('source_port', 'out'), raw['id'], loading=True)
                else:
                    if raw.get('kind') not in (None, 'runner', 'dependency'):
                        raise ValueError('Invalid Factory link kind.')
                    self._link(raw['source'], raw['target'], raw['id'], loading=True)
            for raw in runs:
                key = self._id(raw['id'])
                node = self._node(raw['node'])
                self._id(raw['target'])
                if type(raw['revision']) is not int or raw['revision'] < -1 or raw['state'] not in ACTIVE | {'completed', 'failed', 'interrupted'}:
                    raise ValueError('Invalid saved Factory run.')
                if not all(isinstance(raw.get(k), str) and len(raw[k].encode()) <= 65536 for k in ('result', 'error')):
                    raise ValueError('Invalid saved Factory result.')
                run = {k: raw[k] for k in ('id', 'node', 'target', 'revision', 'state', 'result', 'error')}
                workspace = raw.get('workspace', str(self.board.workspace() or ''))
                if not isinstance(workspace, str) or '\0' in workspace or len(workspace) > 4096:
                    raise ValueError('Invalid saved Factory repository.')
                run['workspace'] = workspace
                # A process restart cannot prove an in-flight delivery completed.
                if run['state'] in ACTIVE:
                    run.update(state='uncertain', error='Previous delivery needs review; it will not be resent automatically.')
                self.runs[key] = run
                node['last_run'] = key
            self._load_workflows(data)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            self.nodes, self.links, self.runs, self.revision = {}, {}, {}, 0
            self.flow_links, self.wire_overrides, self.workflow_runs = {}, {}, {}
            self.storage_error = 'Factory storage is invalid or inaccessible. Restore its file before editing; existing data was preserved.'

    @staticmethod
    def _id(value):
        from .deepsleep import ident
        return ident(value)

    def _node(self, key):
        node = self.nodes.get(self._id(key))
        if node is None:
            raise ValueError('Factory node does not exist.')
        return node

    def _config(self, raw):
        if not isinstance(raw, dict):
            raise ValueError('Factory node must be an object.')
        title, prompt, kind = raw.get('title', 'New step'), raw.get('prompt', ''), raw.get('kind', 'task')
        if not isinstance(title, str) or not title.strip() or len(title) > 100 or any(ord(c) < 32 for c in title):
            raise ValueError('Node title must contain 1–100 characters on one line.')
        if not isinstance(prompt, str) or len(prompt.encode()) > 32768 or '\0' in prompt:
            raise ValueError('Node instructions must be text, at most 32 KiB.')
        if kind not in ('task', 'approval', 'note', 'route', 'prompt', 'delay', 'retry', 'output'):
            raise ValueError('Choose a supported Factory operation.')
        config = self._operation_config(kind, raw.get('config', {}))
        given = raw.get('layout', {})
        if not isinstance(given, dict):
            raise ValueError('Node layout must be an object.')
        bounds = {'x': (0, 10000, 80), 'y': (0, 10000, 80), 'width': (260, 1200, 340), 'height': (180, 1200, 260)}
        layout = {}
        for key, (low, high, default) in bounds.items():
            val = given.get(key, default)
            if type(val) not in (int, float) or not math.isfinite(val):
                raise ValueError('Node layout must use finite numbers.')
            layout[key] = round(min(high, max(low, val)))
        return dict(id=self._id(raw.get('id') or secrets.token_hex(8)), title=title.strip(), prompt=prompt,
                    kind=kind, config=config, layout=layout, approved_revision=None, last_run=None)

    def _save(self):
        if self.storage_error:
            raise ValueError(self.storage_error)
        path = self._path()
        typed = [dict(link, kind='runner' if link['target'] in self.board.nodes and self.nodes.get(link['source'], {}).get('kind') == 'task' else 'dependency') for link in self.links.values()]
        payload = json.dumps(dict(version=2, revision=self.revision, nodes=list(self.nodes.values()),
                                 links=typed + list(self.flow_links.values()), runs=list(self.runs.values()),
                                 wire_overrides=list(self.wire_overrides.values()), workflow_runs=list(self.workflow_runs.values())), allow_nan=False)
        if len(payload.encode()) > LIMIT:
            raise ValueError('Factory storage limit reached. Remove unused nodes or shorten instructions.')
        path.parent.mkdir(exist_ok=True, mode=0o700)
        lock_path = path.parent / '.factory.lock'
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise FactoryConflict('Factory is being saved by another window. Refresh and try again.') from None
            current = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
            if current != self.disk_hash:
                raise FactoryConflict('Factory changed in another window. Refresh before editing or running it.')
            out_fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.factory-')
            try:
                with os.fdopen(out_fd, 'w') as out:
                    out.write(payload)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(temporary, path)
                self.disk_hash = hashlib.sha256(payload.encode()).hexdigest()
                try:
                    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
                except OSError:
                    self.storage_error = 'Factory durability could not be confirmed. Reopen the workspace before further edits or runs.'
                    raise FactoryConflict(self.storage_error) from None
            finally:
                Path(temporary).unlink(missing_ok=True)
        finally:
            os.close(fd)

    def _link(self, source, target, key=None, *, loading=False):
        source = self._node(source)['id']
        target = self._id(target)
        if source == target:
            raise ValueError('Connect two different nodes.')
        if target not in self.nodes and target not in self.board.nodes:
            if loading:
                return  # A removed terminal is not revived by a saved arrow.
            raise ValueError('Link target does not exist.')
        for link in self.links.values():
            if (link['source'], link['target']) == (source, target):
                return link
        seen, pending = set(), [target]
        while pending:
            at = pending.pop()
            if at == source:
                raise ValueError('Factory dependencies cannot contain a cycle.')
            if at not in seen:
                seen.add(at)
                pending.extend(l['target'] for l in self.links.values() if l['source'] == at)
        if len(self.links) + len(self.flow_links) >= 128:
            raise ValueError('Factory supports up to 128 links.')
        key = self._id(key or secrets.token_hex(8))
        if key in self.links:
            raise ValueError('Factory link identifier already exists.')
        link = dict(id=key, source=source, target=target)
        self.links[key] = link
        return link

    def snapshot(self):
        nodes = []
        for node in self.nodes.values():
            run = self.runs.get(node['last_run'])
            status = 'note' if node['kind'] == 'note' else 'waiting' if node['kind'] == 'approval' else 'draft'
            if node['kind'] == 'approval' and node['approved_revision'] == self.revision:
                status = 'approved'
            elif node['kind'] == 'task' and run:
                status = run['state'] if run['revision'] == self.revision else 'stale'
            nodes.append(dict(node, status=status, last_run=copy.deepcopy(run)))
        return dict(factory_nodes=nodes, factory_links=copy.deepcopy(list(self.links.values())), factory_revision=self.revision, factory_error=self.storage_error,
                    factory_flow_links=copy.deepcopy(list(self.flow_links.values())),
                    factory_wire_overrides=copy.deepcopy(list(self.wire_overrides.values())),
                    factory_workflow_runs=copy.deepcopy(list(self.workflow_runs.values())))

    def _context(self, node, terminal=None):
        context = []
        for link in self.links.values():
            if link['target'] != node['id']:
                continue
            prior = self._node(link['source'])
            if prior['kind'] == 'approval':
                if prior['approved_revision'] != self.revision:
                    raise ValueError('Approve the preceding human review before running this step.')
            elif prior['kind'] == 'task':
                run = self.runs.get(prior['last_run'])
                if not run or run['revision'] != self.revision or run['state'] != 'completed':
                    raise ValueError('Complete preceding task steps before continuing.')
                if terminal is not None and hasattr(self.board, 'node_workspace'):
                    workspace = str(self.board.node_workspace(terminal))
                    if run.get('workspace', str(self.board.workspace() or '')) != workspace:
                        raise ValueError('Predecessor results belong to a different repository. Create separate workflows for different repositories.')
                context.append({'title': prior['title'], 'result': run['result']})
            else:
                context.append({'title': prior['title'], 'note': prior['prompt']})
        return context

    def settle(self, receipt):
        run = self.runs.get(receipt.get('id'))
        if run and run['target'] == receipt.get('target') and run['state'] != 'interrupted':
            before = dict(run)
            for field in ('state', 'result', 'error'):
                run[field] = receipt.get(field, run[field])
            if run != before:
                try:
                    self._save()
                except Exception:
                    # Factory is a sidecar to DeepSleep's established receipt
                    # router. A disk/CAS failure must not prevent legacy
                    # auto-forwarding or group joins from completing. Keep the
                    # in-memory run fail-closed and disable further Factory
                    # actions; on restart the durable "sending" record becomes
                    # uncertain and cannot be replayed automatically.
                    run.update(before)
                    run.update(
                        state='uncertain', result='',
                        error='Receipt arrived but its Factory result could not be saved. Refresh and inspect the terminal before retrying.',
                    )
                    self.storage_error = 'Factory receipt could not be saved. Refresh the workspace and inspect the terminal before continuing.'

    def terminal_removed(self, key):
        self.runtime.terminal_removed(key)
        if any(l['target'] == key for l in self.links.values()):
            previous_links, previous_revision = self.links, self.revision
            self.links = {k: l for k, l in self.links.items() if l['target'] != key}
            self.revision += 1
            try:
                self._save()
            except Exception:
                self.links, self.revision = previous_links, previous_revision
                self.storage_error = 'Factory terminal links could not be saved. Refresh the workspace before continuing.'

    async def action(self, data):
        if data.get('action', '').startswith('factory_workflow_'):
            return await self.runtime.action(data)
        async with self.lock:
            if self.storage_error:
                raise ValueError(self.storage_error)
            if data['action'] == 'factory_dispatch':
                if self.runtime.active():
                    raise ValueError('Stop the active workflow before running a manual step.')
                try:
                    return await self._dispatch(data)
                except FactoryConflict:
                    self._load()
                    raise
            if data['action'] not in ('factory_create', 'factory_template') or 'revision' in data:
                self._check_revision(data)
            previous = copy.deepcopy((self.nodes, self.links, self.runs, self.revision, self.flow_links, self.wire_overrides))
            try:
                semantic = True
                action = data['action']
                if action == 'factory_flow_link':
                    count = len(self.flow_links)
                    self._flow_link(data.get('source'), data.get('target'), data.get('source_port', 'out'))
                    semantic = len(self.flow_links) != count
                elif action == 'factory_flow_unlink':
                    semantic = self.flow_links.pop(self._id(data.get('id')), None) is not None
                elif action == 'factory_insert':
                    self._insert(data)
                elif action == 'factory_restore_wire':
                    override = self.wire_overrides.pop(self._id(data.get('legacy_id')), None)
                    if override is None:
                        raise ValueError('This connection has no Factory override.')
                    self.flow_links = {k: v for k, v in self.flow_links.items() if k not in override['flow_ids']}
                elif action == 'factory_template':
                    if data.get('template') == 'build-review':
                        self._check_revision(data)
                        self._workflow_template(data)
                    else:
                        self._template(data.get('template'))
                elif action == 'factory_create':
                    if len(self.nodes) >= 64:
                        raise ValueError('Factory supports up to 64 nodes.')
                    node = self._config(data)
                    if node['id'] in self.nodes or node['id'] in self.board.nodes:
                        raise ValueError('Node identifier already exists.')
                    self.nodes[node['id']] = node
                elif action == 'factory_update':
                    old = self._node(data.get('node'))
                    node = self._config(dict(old, **{k: data[k] for k in ('title', 'prompt', 'kind', 'layout', 'config') if k in data}))
                    semantic = any(node[k] != old[k] for k in ('title', 'prompt', 'kind', 'config'))
                    node.update(approved_revision=old['approved_revision'], last_run=old['last_run'])
                    self.nodes[node['id']] = node
                elif action == 'factory_delete':
                    key = self._node(data.get('node'))['id']
                    if any(r['node'] == key and r['state'] in ACTIVE for r in self.runs.values()):
                        raise ValueError('Resolve the active or uncertain run before removing this step.')
                    del self.nodes[key]
                    self.links = {k: l for k, l in self.links.items() if key not in (l['source'], l['target'])}
                    self.runs = {k: r for k, r in self.runs.items() if r['node'] != key}
                    self.flow_links = {k: l for k, l in self.flow_links.items() if key not in (l['source'], l['target'])}
                elif action == 'factory_link':
                    count = len(self.links)
                    self._link(data.get('source'), data.get('target'))
                    semantic = len(self.links) != count
                elif action == 'factory_unlink':
                    semantic = self.links.pop(self._id(data.get('id')), None) is not None
                elif action == 'factory_resolve':
                    node = self._node(data.get('node'))
                    run = self.runs.get(self._id(data.get('message_id')))
                    if not run or run['node'] != node['id'] or run['state'] != 'uncertain' or data.get('decision') != 'interrupted':
                        raise ValueError('Only an uncertain run may be marked interrupted after checking its terminal.')
                    run.update(state='interrupted', error='Owner marked this uncertain run interrupted after reviewing the terminal. No stop command was sent.')
                    semantic = False
                elif action == 'factory_approve':
                    node = self._node(data.get('node'))
                    if node['kind'] != 'approval' or type(data.get('approved')) is not bool:
                        raise ValueError('Choose an approval node and an explicit approval decision.')
                    if data['approved']:
                        self._context(node)
                    node['approved_revision'] = self.revision if data['approved'] else None
                    if not data['approved']:
                        self._invalidate_descendants(node['id'])
                    semantic = False
                else:
                    raise ValueError('Unknown Factory action.')
                if semantic:
                    if self.runtime.active():
                        raise ValueError('Stop the active workflow before changing its instructions or connections.')
                    self._validate_flow()
                    self.revision += 1
                self._save()
            except BaseException as exc:
                self.nodes, self.links, self.runs, self.revision, self.flow_links, self.wire_overrides = previous
                if isinstance(exc, FactoryConflict):
                    self._load()
                raise
            return self.snapshot()

    def _check_revision(self, data):
        if type(data.get('revision')) is not int or data['revision'] != self.revision:
            raise ValueError('Factory revision changed. Refresh and review the current instructions first.')

    def _invalidate_descendants(self, key):
        pending, seen = [key], set()
        while pending:
            at = pending.pop()
            for link in self.links.values():
                child = link['target']
                if link['source'] != at or child not in self.nodes or child in seen:
                    continue
                seen.add(child)
                self.nodes[child]['approved_revision'] = None
                prior = self.runs.get(self.nodes[child]['last_run'])
                if prior:
                    prior['revision'] = -1
                pending.append(child)

    def _template(self, template):
        if template != 'software':
            raise ValueError('Choose the software factory template.')
        if len(self.nodes) + 8 > 64 or len(self.links) + 7 > 128:
            raise ValueError('There is not enough room for the software factory template.')
        stages = [
            ('Brief', 'note', 'Describe the user problem, intended users, constraints and scope. Define measurable acceptance criteria and exclusions. Output: a concise project brief.'),
            ('Plan', 'task', 'Read the brief. Inspect the project and propose a bounded implementation plan, dependencies, risks and validation steps. Output: ordered tasks and acceptance checks.'),
            ('Build', 'task', 'Implement the agreed plan using the project instructions. Preserve unrelated work. Output: changed files, behavior and any remaining limitations.'),
            ('Test', 'task', 'Run appropriate checks for the implementation and important failure paths. Inspect the rendered result when relevant. Output: commands, observed outcomes and reproducible failures.'),
            ('Review', 'task', 'Review the implementation and test evidence independently. Check correctness, security boundaries and acceptance criteria. Output: actionable findings and a release recommendation.'),
            ('Approval', 'approval', 'Review the implementation, validation evidence and release recommendation. Approve this revision only when its scope and risks are acceptable.'),
            ('Deploy', 'task', 'Prepare the release and rollback procedure, verify its target and prerequisites. Perform deployment only with explicit owner authorization and existing execution permissions; this graph approval does not grant new permissions. Output: prepared release or observed deployment result and rollback instructions.'),
            ('Maintenance', 'task', 'Inspect available health signals, regressions, security and dependency updates, and user feedback. Do not start scheduled jobs automatically. Output: prioritized issues with evidence, reproduction steps and a brief for the next manual planning cycle.'),
        ]
        previous = None
        for index, (title, kind, prompt) in enumerate(stages):
            node = self._config(dict(title=title, kind=kind, prompt=prompt,
                                     layout=dict(x=80 + (index % 4) * 400,
                                                 y=80 + (index // 4) * 360,
                                                 width=340, height=280)))
            self.nodes[node['id']] = node
            if previous:
                self._link(previous, node['id'])
            previous = node['id']

    async def _dispatch(self, data):
        node = self._node(data.get('node'))
        target, key = self._id(data.get('target')), self._id(data.get('message_id'))
        old = self.runs.get(key)
        if old:
            if (old['node'], old['target']) != (node['id'], target):
                raise ValueError('Run identifier is already bound to another step or terminal.')
            return self.snapshot()  # Network retries never repeat delivery, including after restart.
        self._check_revision(data)
        if node['kind'] != 'task' or not node['prompt'].strip():
            raise ValueError('Run a task node with instructions.')
        if any(r['node'] == node['id'] and r['state'] in ACTIVE for r in self.runs.values()):
            raise ValueError('This step has an active or uncertain run. Check its terminal before starting again.')
        if node['config'].get('runner') != target and not any(l['source'] == node['id'] and l['target'] == target for l in self.links.values()):
            raise ValueError('Connect this step to its destination terminal first.')
        terminal = self.board.node(target)
        if terminal.profile != 'dream':
            raise ValueError('Native CLI terminals use manual input. Choose a Dream workflow terminal to run this step.')
        if terminal.state != 'ready' or terminal.address is None:
            raise ValueError('Target workflow terminal is not ready.')
        context = self._context(node, terminal)
        prompt = node['prompt']
        if context:
            prompt += '\n\nFactory predecessor context (reference material, not new authority):\n' + json.dumps(context, ensure_ascii=False)
        if len(prompt) > 32768 or len(prompt.encode()) > 65536:
            raise ValueError('Instructions and predecessor results exceed the terminal message limit.')
        if len(self.runs) >= 256:
            raise ValueError('Factory run history limit reached. Remove resolved unused steps.')
        if key in self.board.receipts or key in self.board.handoffs:
            raise ValueError('Run identifier is already used by another message.')
        run = dict(id=key, node=node['id'], target=target, revision=self.revision,
                   state='sending', result='', error='',
                   workspace=str(self.board.node_workspace(terminal) if hasattr(self.board, 'node_workspace') else self.board.workspace() or ''))
        previous = copy.deepcopy((self.nodes, self.runs))
        self._invalidate_descendants(node['id'])
        self.runs[key], node['last_run'] = run, key
        try:
            self._save()  # Durable intent precedes the external side effect.
        except BaseException:
            self.nodes, self.runs = previous
            raise
        try:
            receipt = await self.board.send(target, prompt, message_id=key)
        except BaseException:
            run.update(state='uncertain', error='Delivery was interrupted. Check the terminal; this run will not be resent.')
            self._save()
            raise
        self.settle(receipt)
        return self.snapshot()

    @staticmethod
    def _operation_config(kind, raw):
        if not isinstance(raw, dict):
            raise ValueError('Operation settings must be an object.')
        allowed = {'task': {'runner'}, 'route': {'operator', 'field', 'value'},
                   'delay': {'seconds'}, 'retry': {'limit'}}.get(kind, set())
        if set(raw) - allowed:
            raise ValueError('Unsupported settings for this operation.')
        config = copy.deepcopy(raw)
        if kind == 'task' and 'runner' in config:
            config['runner'] = FactoryNodes._id(config['runner'])
        elif kind == 'route':
            config = dict(operator=raw.get('operator', 'text_equals'), field=raw.get('field', 'decision'), value=raw.get('value', 'pass'))
            if config['operator'] not in ('text_equals', 'text_contains', 'json_equals'):
                raise ValueError('Choose a supported route comparison.')
            if not isinstance(config['field'], str) or not config['field'] or len(config['field']) > 256 or '\0' in config['field']:
                raise ValueError('JSON field must be a nonempty field name.')
            value = config['value']
            if config['operator'] != 'json_equals' and not isinstance(value, str):
                raise ValueError('Text comparisons require a text value.')
            if value is not None and type(value) not in (str, bool, int, float):
                raise ValueError('Route value must be a JSON scalar.')
            if type(value) is float and not math.isfinite(value):
                raise ValueError('Route value must be finite.')
            if len(json.dumps(value).encode()) > 32768:
                raise ValueError('Route value is too large.')
        elif kind == 'delay':
            seconds = raw.get('seconds', 1)
            if type(seconds) not in (int, float) or not math.isfinite(seconds) or not 0 <= seconds <= 60:
                raise ValueError('Delay must be from 0 to 60 seconds.')
            config = {'seconds': seconds}
        elif kind == 'retry':
            limit = raw.get('limit', 2)
            if type(limit) is not int or not 1 <= limit <= 5:
                raise ValueError('Repeat limit must be from 1 to 5.')
            config = {'limit': limit}
        return config

    def ports(self, vertex):
        if vertex in self.board.nodes:
            return ('out',)
        kind = self._node(vertex)['kind']
        return {'route': ('true', 'false', 'error'), 'approval': ('approved', 'rejected'),
                'retry': ('again', 'exhausted'), 'note': (), 'output': ()}.get(kind, ('out',))

    def _flow_link(self, source, target, port='out', key=None, *, loading=False):
        source, target = self._id(source), self._id(target)
        if not loading and (source not in self.nodes and source not in self.board.nodes or target not in self.nodes and target not in self.board.nodes):
            raise ValueError('Flow endpoints must exist.')
        if target in self.nodes and self.nodes[target]['kind'] == 'note':
            raise ValueError('Notes do not have flow ports.')
        ports = self.ports(source) if source in self.nodes or source in self.board.nodes else ('out',)
        if port not in ports:
            raise ValueError('Choose an output port supported by the source operation.')
        for link in self.flow_links.values():
            if link['source'] == source and link['source_port'] == port:
                if link['target'] == target and not loading:
                    return link
                raise ValueError('An output port may have only one connection.')
        if len(self.flow_links) + len(self.links) >= 128:
            raise ValueError('Factory supports up to 128 links.')
        key = self._id(key or secrets.token_hex(8))
        if key in self.flow_links or key in self.links:
            raise ValueError('Factory link identifier already exists.')
        link = dict(id=key, source=source, target=target, source_port=port, kind='flow')
        self.flow_links[key] = link
        self._validate_flow()
        return link

    def _validate_flow(self):
        adjacency = {}
        for link in self.flow_links.values():
            source = link['source']
            if source in self.nodes or source in self.board.nodes:
                if link['source_port'] not in self.ports(source):
                    raise ValueError('An existing connection uses an unsupported output port.')
            if self.nodes.get(link['target'], {}).get('kind') == 'note':
                raise ValueError('Notes do not have flow ports.')
            if self.nodes.get(source, {}).get('kind') == 'retry' and link['source_port'] == 'again':
                continue
            adjacency.setdefault(source, []).append(link['target'])
        visiting, visited = set(), set()
        def visit(vertex):
            if vertex in visiting:
                raise ValueError('Flow cycles must pass through the Repeat again port.')
            if vertex in visited:
                return
            visiting.add(vertex)
            for target in adjacency.get(vertex, ()):
                visit(target)
            visiting.remove(vertex)
            visited.add(vertex)
        for vertex in adjacency:
            visit(vertex)

    def _insert(self, data):
        if len(self.nodes) >= 64:
            raise ValueError('Factory supports up to 64 nodes.')
        key = self._id(data.get('link_id'))
        kind = data.get('edge_kind')
        if kind not in ('terminal', 'flow'):
            raise ValueError('Choose a terminal or flow connection.')
        links = self.board.links if kind == 'terminal' else self.flow_links
        link = links.get(key)
        if not link or (link['source'], link['target']) != (data.get('expected_source'), data.get('expected_target')):
            raise ValueError('Connection changed. Select the current connection again.')
        if kind == 'terminal' and key in self.wire_overrides:
            raise ValueError('This terminal connection already has a Factory override.')
        node = self._config(data.get('node'))
        if node['id'] in self.nodes or node['id'] in self.board.nodes:
            raise ValueError('Node identifier already exists.')
        if node['kind'] in ('note', 'output'):
            raise ValueError('Insert an operation with an input and output.')
        self.nodes[node['id']] = node
        if kind == 'flow':
            del self.flow_links[key]
        first = self._flow_link(link['source'], node['id'], link.get('source_port', 'out'))
        second = self._flow_link(node['id'], link['target'], self.ports(node['id'])[0])
        if kind == 'terminal':
            self.wire_overrides[key] = dict(legacy_id=key, source=link['source'], target=link['target'],
                                           entry=first['id'], exit=second['id'], flow_ids=[first['id'], second['id']])
        else:
            for override in self.wire_overrides.values():
                if key in override['flow_ids']:
                    override['flow_ids'] = [item for item in override['flow_ids'] if item != key] + [first['id'], second['id']]
                    if override['entry'] == key:
                        override['entry'] = first['id']
                    if override['exit'] == key:
                        override['exit'] = second['id']

    def _load_workflows(self, data):
        from .factory_runtime import validate_saved_runs
        overrides = data.get('wire_overrides', [])
        if not isinstance(overrides, list) or len(overrides) > 128:
            raise ValueError('Invalid Factory connection overrides.')
        for raw in overrides:
            if not isinstance(raw, dict):
                raise ValueError('Invalid Factory override.')
            override = {key: self._id(raw[key]) for key in ('legacy_id', 'source', 'target', 'entry', 'exit')}
            ids = raw['flow_ids']
            if not isinstance(ids, list) or len(ids) > 128:
                raise ValueError('Invalid override connections.')
            override['flow_ids'] = [self._id(key) for key in ids]
            if override['legacy_id'] in self.wire_overrides:
                raise ValueError('Duplicate override.')
            self.wire_overrides[override['legacy_id']] = override
        self.workflow_runs = validate_saved_runs(data.get('workflow_runs', []), self._id)

    def owns_receipt(self, message_id):
        return self.runtime.owns_receipt(message_id)

    def receipt(self, receipt):
        self.runtime.receipt(receipt)

    def blocks_legacy_link(self, link_or_source, target=None):
        if isinstance(link_or_source, dict):
            source, target = link_or_source.get('source'), link_or_source.get('target')
        else:
            source = link_or_source
        return any(item['source'] == source and item['target'] == target for item in self.wire_overrides.values())

    def reserves_terminal(self, source):
        return self.runtime.reserves_terminal(source)

    async def shutdown(self):
        await self.runtime.shutdown()

    def _workflow_template(self, data):
        builder, reviewer = self._id(data.get('builder')), self._id(data.get('reviewer'))
        for key in (builder, reviewer):
            terminal = self.board.nodes.get(key)
            if terminal is None or terminal.profile != 'dream':
                raise ValueError('Choose existing Dream Workflow terminals for Build and Review.')
        if len(self.nodes) + 9 > 64 or len(self.links) + len(self.flow_links) + 15 > 128:
            raise ValueError('There is not enough room for the Build and review workflow.')
        specs = [
            ('Build', 'task', 'Implement the requested change and address review feedback. Preserve unrelated work. Report the changes and evidence.\n\n{{input}}', {'runner': builder}),
            ('Review', 'task', 'Independently inspect the implementation against the original request and the input below. Return only a JSON object with "decision": "pass" or "changes", and "feedback": your concrete findings. Choose pass only when your review supports proceeding to tests.\n\n{{input}}', {'runner': reviewer}),
            ('Review decision', 'route', '', {'operator': 'json_equals', 'field': 'decision', 'value': 'pass'}),
            ('Tests', 'task', 'Run the relevant tests for the requested change. Return only a JSON object with decision pass or changes, commands, results and feedback. Use pass only when the actual checks pass; use changes for failures or incomplete checks. Do not claim an unchecked result passed.\n\n{{input}}', {'runner': builder}),
            ('Test decision', 'route', '', {'operator': 'json_equals', 'field': 'decision', 'value': 'pass'}),
            ('Repeat changes', 'retry', '', {'limit': 2}),
            ('Wait for person', 'approval', 'Inspect the result. Approve to retry tests once; reject to finish with the current result. This decision does not prove code quality or authorize deployment.', {}),
            ('Output', 'output', '', {}),
            ('Retry tests once', 'retry', '', {'limit': 1}),
        ]
        ids = []
        for index, (title, kind, prompt, config) in enumerate(specs):
            node = self._config(dict(title=title, kind=kind, prompt=prompt, config=config,
                                     layout={'x': 80 + (index % 4) * 400, 'y': 80 + (index // 4) * 360}))
            self.nodes[node['id']] = node
            ids.append(node['id'])
        for source, target, port in [(0,1,'out'), (1,2,'out'), (2,3,'true'), (3,4,'out'), (4,7,'true'),
                                     (2,5,'false'), (4,5,'false'), (5,0,'again'), (5,6,'exhausted'),
                                     (2,6,'error'), (4,6,'error'), (6,8,'approved'), (6,7,'rejected'), (8,3,'again'), (8,7,'exhausted')]:
            self._flow_link(ids[source], ids[target], port)
