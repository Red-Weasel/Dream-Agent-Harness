"""Serial, durable Factory execution; callbacks enqueue and never dispatch inline.

The graph is edited under FactoryNodes.lock. Child delivery is deliberately outside
that lock: DeepSleep may synchronously publish the receipt during board.send().
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import math
import time
from collections import deque

LIVE = {'running', 'waiting', 'paused', 'uncertain'}
FINAL = {'completed', 'failed', 'blocked', 'stopped'}
PENDING = {'sending', 'queued', 'running'}
STATES = LIVE | FINAL
ACTIVATION_STATES = PENDING | {'waiting', 'completed', 'failed', 'blocked', 'uncertain', 'stopped'}


def text(value, *, prompt=False):
    limit = 65536
    if not isinstance(value, str) or len(value.encode()) > limit or '\0' in value:
        raise ValueError('Workflow text must contain at most 64 KiB and no null characters.')
    if prompt and (not value.strip() or len(value) > 32768):
        raise ValueError('Terminal input must be nonempty and at most 32768 characters.')
    return value


def identity(terminal):
    return hashlib.sha256(json.dumps([terminal.bridge_token, terminal.launch_generation,
                                     str(getattr(terminal, 'workspace', ''))], separators=(',', ':')).encode()).hexdigest()


def validate_saved_runs(raw_runs, ident):
    """Reject corrupt history and retain every receipt tombstone across restart."""
    if not isinstance(raw_runs, list) or len(raw_runs) > 32:
        raise ValueError('Invalid workflow history.')
    runs, messages = {}, set()
    for raw in raw_runs:
        if not isinstance(raw, dict):
            raise ValueError('Invalid workflow run.')
        run = copy.deepcopy(raw)
        key = ident(run['id'])
        if key in runs or type(run['revision']) is not int or run['revision'] < 0 or run['state'] not in STATES:
            raise ValueError('Invalid workflow identity or state.')
        ident(run['start'])
        for field in ('input', 'output', 'error', 'next_input'):
            text(run[field])
        if type(run['max_activations']) is not int or not 1 <= run['max_activations'] <= 64:
            raise ValueError('Invalid workflow activation limit.')
        if run['cursor'] is not None:
            ident(run['cursor'])
        identities = run['terminal_identities']
        if not isinstance(identities, dict) or len(identities) > 12:
            raise ValueError('Invalid terminal identities.')
        for terminal, token in identities.items():
            ident(terminal)
            if not isinstance(token, str) or len(token) != 64 or any(c not in '0123456789abcdef' for c in token):
                raise ValueError('Invalid terminal identity.')
        retries = run['retries']
        if not isinstance(retries, dict) or len(retries) > 64:
            raise ValueError('Invalid repeat counts.')
        for vertex, count in retries.items():
            ident(vertex)
            if type(count) is not int or not 0 <= count <= 64:
                raise ValueError('Invalid repeat count.')
        validate_graph_snapshot(run['graph_snapshot'], ident)
        activations = run['activations']
        if not isinstance(activations, list) or len(activations) > run['max_activations']:
            raise ValueError('Invalid workflow activations.')
        seen = set()
        for activation in activations:
            if not isinstance(activation, dict):
                raise ValueError('Invalid activation.')
            aid = ident(activation['id'])
            ident(activation['vertex'])
            if aid in seen or activation['state'] not in ACTIVATION_STATES:
                raise ValueError('Invalid activation identity or state.')
            seen.add(aid)
            for field in ('input', 'output', 'error'):
                text(activation[field])
            if type(activation.get('advanced', False)) is not bool:
                raise ValueError('Invalid activation advancement.')
            if 'due_at' in activation and (type(activation['due_at']) not in (int, float) or not math.isfinite(activation['due_at'])):
                raise ValueError('Invalid activation deadline.')
            if 'chosen_port' in activation and activation['chosen_port'] not in ('out', 'true', 'false', 'error', 'approved', 'rejected', 'again', 'exhausted'):
                raise ValueError('Invalid activation port.')
            if 'message_id' in activation:
                message = ident(activation['message_id'])
                terminal = ident(activation['terminal_id'])
                if message in messages or terminal not in identities:
                    raise ValueError('Invalid workflow receipt ownership.')
                messages.add(message)
            if run['state'] in LIVE and activation['state'] in PENDING | {'waiting'}:
                activation.update(state='uncertain', error='Workspace reopened; inspect previous work before starting a new run.')
        if run['state'] in LIVE:
            run.update(state='uncertain', error='Workspace reopened. This workflow will not resume or resend automatically; inspect its work and Stop it before a new run.')
        runs[key] = run
    return runs


def validate_graph_snapshot(graph, ident):
    from .factory_nodes import FactoryNodes
    if not isinstance(graph, dict) or set(graph) != {'nodes', 'links', 'terminals'}:
        raise ValueError('Invalid frozen workflow graph.')
    if any(not isinstance(graph[field], list) or len(graph[field]) > limit for field, limit in [('nodes', 64), ('links', 128), ('terminals', 12)]):
        raise ValueError('Invalid frozen graph collections.')
    vertices = set()
    for node in graph['nodes']:
        if not isinstance(node, dict) or set(node) != {'id', 'title', 'kind', 'prompt', 'config'}:
            raise ValueError('Invalid frozen operation.')
        ident(node['id'])
        if node['id'] in vertices or node['kind'] not in ('task', 'approval', 'route', 'prompt', 'delay', 'retry', 'output'):
            raise ValueError('Invalid frozen operation identity.')
        vertices.add(node['id'])
        if not isinstance(node['title'], str) or not node['title'].strip() or len(node['title']) > 100 or any(ord(c) < 32 for c in node['title']):
            raise ValueError('Invalid frozen operation title.')
        if len(text(node['prompt']).encode()) > 32768:
            raise ValueError('Invalid frozen instructions.')
        if FactoryNodes._operation_config(node['kind'], node['config']) != node['config']:
            raise ValueError('Invalid frozen operation configuration.')
    for terminal in graph['terminals']:
        if not isinstance(terminal, dict) or set(terminal) != {'id', 'title', 'provider', 'model'}:
            raise ValueError('Invalid frozen terminal display.')
        ident(terminal['id'])
        if terminal['id'] in vertices or any(not isinstance(terminal[key], str) or len(terminal[key]) > 1024 for key in ('title', 'provider', 'model')):
            raise ValueError('Invalid frozen terminal identity.')
        vertices.add(terminal['id'])
    edges = set()
    for edge in graph['links']:
        if not isinstance(edge, dict) or set(edge) != {'id', 'source', 'target', 'source_port', 'kind'}:
            raise ValueError('Invalid frozen connection.')
        ident(edge['id'])
        if edge['id'] in edges or edge['source'] not in vertices or edge['target'] not in vertices or edge['kind'] != 'flow' or edge['source_port'] not in ('out', 'true', 'false', 'error', 'approved', 'rejected', 'again', 'exhausted'):
            raise ValueError('Invalid frozen connection endpoint.')
        edges.add(edge['id'])


class FactoryRuntime:
    def __init__(self, factory):
        self.factory = factory
        self.queue = deque()
        self.event = asyncio.Event()
        self.worker = None
        self.closed = False

    def active(self):
        return next((run for run in self.factory.workflow_runs.values() if run['state'] in LIVE), None)

    def owns_receipt(self, message_id):
        return any(a.get('message_id') == message_id for run in self.factory.workflow_runs.values() for a in run['activations'])

    def reserves_terminal(self, source):
        terminal = self.factory.board.nodes.get(source)
        if terminal is None:
            return False
        token = identity(terminal)
        return any(run['terminal_identities'].get(source) == token and any(a.get('terminal_id') == source and a['state'] in PENDING | {'uncertain'} for a in run['activations']) for run in self.factory.workflow_runs.values())

    def receipt(self, receipt):
        if not isinstance(receipt, dict) or not self.owns_receipt(receipt.get('id')) or self.closed:
            return
        if len(self.queue) >= 1024:
            self.factory.storage_error = 'Workflow receipt queue exceeded its limit. Inspect terminal work before reopening.'
            return
        self.queue.append(copy.deepcopy(receipt))
        self._wake()

    def _wake(self):
        self.event.set()
        if not self.closed and (self.worker is None or self.worker.done()):
            self.worker = asyncio.create_task(self._schedule())

    def _terminal(self, key, run=None):
        terminal = self.factory.board.nodes.get(key)
        if terminal is None or terminal.profile != 'dream':
            raise ValueError('Choose an existing Dream Workflow terminal; Native CLI terminals are manual.')
        if terminal.state != 'ready' or terminal.address is None:
            raise ValueError('Workflow terminal is not ready.')
        if hasattr(self.factory.board, 'node_workspace'):
            self.factory.board.node_workspace(terminal)
        if run is not None and run['terminal_identities'].get(key) != identity(terminal):
            raise ValueError('Workflow terminal was restarted or replaced. Start a new run after checking its work.')
        return terminal

    def _runner(self, vertex):
        if vertex in self.factory.board.nodes:
            return vertex
        node = self.factory.nodes[vertex]
        if node['kind'] != 'task':
            return None
        runner = node['config'].get('runner')
        if runner:
            return runner
        candidates = {link['target'] for link in self.factory.links.values() if link['source'] == vertex and link['target'] in self.factory.board.nodes}
        if len(candidates) != 1:
            raise ValueError('Assign one Workflow terminal to each task before starting.')
        return next(iter(candidates))

    def _freeze(self, start):
        self.factory._validate_flow()
        identities, pending, seen = {}, [start], set()
        while pending:
            vertex = pending.pop()
            if vertex in seen:
                continue
            seen.add(vertex)
            node = self.factory.nodes.get(vertex)
            if node is None and vertex not in self.factory.board.nodes:
                raise ValueError('A workflow endpoint no longer exists.')
            if node and node['kind'] == 'note':
                raise ValueError('Notes cannot execute.')
            runner = self._runner(vertex)
            if runner:
                if self.reserves_terminal(runner):
                    raise ValueError('A stopped or unresolved workflow still has work in this terminal. Wait for its result or restart the terminal before another workflow.')
                identities[runner] = identity(self._terminal(runner))
            pending.extend(link['target'] for link in self.factory.flow_links.values() if link['source'] == vertex)
        if hasattr(self.factory.board, 'same_workspace'):
            self.factory.board.same_workspace(*(self.factory.board.nodes[key] for key in identities))
        graph = dict(nodes=[{key: copy.deepcopy(node[key]) for key in ('id', 'title', 'kind', 'prompt', 'config')} for vertex, node in self.factory.nodes.items() if vertex in seen],
                     links=[copy.deepcopy(link) for link in self.factory.flow_links.values() if link['source'] in seen],
                     terminals=[dict(id=key, title=getattr(self.factory.board.nodes[key], 'title', key), provider=getattr(self.factory.board.nodes[key], 'provider', ''), model=getattr(self.factory.board.nodes[key], 'model', '')) for key in identities])
        validate_graph_snapshot(graph, self.factory._id)
        return identities, graph

    async def action(self, data):
        f = self.factory
        async with f.lock:
            if self.closed or f.storage_error:
                raise ValueError(f.storage_error or 'Factory execution is closed.')
            f._check_revision(data)
            key = f._id(data.get('run_id'))
            before = copy.deepcopy(f.workflow_runs)
            try:
                action = data['action']
                if action == 'factory_workflow_start':
                    start, value = f._id(data.get('start')), text(data.get('input', ''))
                    cap = data.get('max_activations', 64)
                    if type(cap) is not int or not 1 <= cap <= 64:
                        raise ValueError('Activation limit must be from 1 to 64.')
                    old = f.workflow_runs.get(key)
                    if old:
                        if (old['start'], old['input'], old['max_activations'], old['revision']) != (start, value, cap, data['revision']):
                            raise ValueError('Run identifier already belongs to different workflow input.')
                        return f.snapshot()
                    if self.active():
                        raise ValueError('Stop or finish the active workflow before starting another.')
                    if any(r['state'] in {'sending', 'queued', 'running', 'uncertain'} for r in f.runs.values()):
                        raise ValueError('Resolve active manual steps before starting a workflow.')
                    if len(f.workflow_runs) >= 32:
                        raise ValueError('Workflow history limit reached; retained receipts cannot be discarded automatically.')
                    identities, graph = self._freeze(start)
                    run = dict(id=key, revision=f.revision, state='running', start=start, input=value, output='', error='',
                               max_activations=cap, activations=[], terminal_identities=identities, graph_snapshot=graph, retries={}, cursor=start, next_input=value)
                    f.workflow_runs[key] = run
                elif action == 'factory_workflow_control':
                    run = f.workflow_runs.get(key)
                    if not run:
                        raise ValueError('Workflow run does not exist.')
                    command = data.get('command')
                    if command == 'stop':
                        if run['state'] not in FINAL:
                            run.update(state='stopped', error='Stopped future workflow steps. In-flight terminal work was not cancelled.')
                    elif command == 'pause':
                        if run['state'] in ('running', 'waiting'):
                            run['state'] = 'paused'
                        elif run['state'] != 'paused':
                            raise ValueError('Only a running workflow can pause.')
                    elif command == 'resume':
                        if run['state'] != 'paused':
                            raise ValueError('Only a paused workflow can resume. Uncertain work must be inspected and stopped.')
                        if run['revision'] != f.revision:
                            raise ValueError('Workflow graph changed; start a new run.')
                        for terminal in run['terminal_identities']:
                            self._terminal(terminal, run)
                        run['state'] = 'running'
                    else:
                        raise ValueError('Choose pause, resume or stop.')
                elif action == 'factory_workflow_decide':
                    run = f.workflow_runs.get(key)
                    if not run or run['state'] not in ('running', 'waiting', 'paused') or not run['activations']:
                        raise ValueError('No active workflow approval is waiting.')
                    activation = run['activations'][-1]
                    if activation['id'] != data.get('activation_id') or f.nodes[activation['vertex']]['kind'] != 'approval':
                        raise ValueError('Approval activation changed. Review the current activation.')
                    approved = data.get('approved')
                    if type(approved) is not bool:
                        raise ValueError('Approval must be an explicit boolean.')
                    value = text(data.get('text', activation['input']))
                    if activation['state'] == 'completed' and activation.get('chosen_port') == ('approved' if approved else 'rejected') and activation['output'] == value:
                        return f.snapshot()
                    if activation['state'] != 'waiting':
                        raise ValueError('This activation is no longer waiting for approval.')
                    activation.update(state='completed', output=value, chosen_port='approved' if approved else 'rejected')
                    if run['state'] != 'paused':
                        run['state'] = 'running'
                else:
                    raise ValueError('Unknown workflow action.')
                f._save()
            except BaseException as exc:
                f.workflow_runs = before
                from .factory_nodes import FactoryConflict
                if isinstance(exc, (FactoryConflict, OSError)):
                    f.storage_error = 'Workflow storage changed or could not be saved. Reopen and inspect its work before continuing.'
                    self.event.set()
                raise
        self._wake()
        return f.snapshot()

    def _save(self, run):
        try:
            self.factory._save()
            return True
        except Exception:
            run.update(state='uncertain', error='Workflow progress could not be saved. Inspect terminal work; no successors will run.')
            self.factory.storage_error = 'Workflow storage changed or could not be saved. Reopen and inspect the run before continuing.'
            return False

    def _consume(self):
        changed = None
        while self.queue:
            receipt = self.queue.popleft()
            for run in self.factory.workflow_runs.values():
                progressing = run['state'] in ('running', 'waiting', 'paused')
                for a in run['activations']:
                    if a.get('message_id') != receipt.get('id') or a.get('terminal_id') != receipt.get('target') or a['state'] not in PENDING | {'uncertain'}:
                        continue
                    try:
                        self._terminal(a['terminal_id'], run)
                        state = receipt.get('state')
                        if state not in PENDING | {'completed', 'failed', 'interrupted', 'uncertain'}:
                            a.update(state='uncertain', error='Child returned an unknown delivery state.')
                            if progressing:
                                run.update(state='uncertain', error=a['error'])
                            changed = run
                            continue
                        if state in PENDING:
                            ranks = {'sending': 0, 'queued': 1, 'running': 2}
                            if a['state'] == 'uncertain' or ranks[state] < ranks[a['state']]:
                                continue
                            a['state'] = state
                        elif state == 'completed':
                            if receipt.get('result_truncated'):
                                raise ValueError('Terminal result was truncated; workflow cannot route incomplete evidence.')
                            if text(receipt.get('error', '')):
                                raise ValueError('Completed terminal result also reports an error; inspect it before proceeding.')
                            result = text(receipt.get('result', ''))
                            a.update(state='completed', output=result, chosen_port='out')
                            if progressing and run['state'] != 'paused':
                                run['state'] = 'running'
                        else:
                            error = text(receipt.get('error', '')) or 'Terminal did not complete the requested work.'
                            a.update(state='uncertain' if state == 'uncertain' else 'blocked', error=error)
                            if progressing:
                                run.update(state='uncertain' if state == 'uncertain' else 'blocked', error=error)
                    except ValueError as exc:
                        a.update(state='blocked', error=str(exc))
                        if progressing:
                            run.update(state='blocked', error=str(exc))
                    changed = run
        if changed:
            return self._save(changed)
        return True

    def _advance(self, run, a):
        a['advanced'] = True
        run['output'] = a['output']
        node = self.factory.nodes.get(a['vertex'])
        if node and node['kind'] == 'output':
            run.update(state='completed', cursor=None)
            return
        port = a.get('chosen_port', 'out')
        link = next((edge for edge in self.factory.flow_links.values() if edge['source'] == a['vertex'] and edge['source_port'] == port), None)
        if not link:
            run.update(state='blocked', error=f'Connect the {port} output of this step, or finish with an Output node.', cursor=None)
            return
        run.update(cursor=link['target'], next_input=a['output'], state='running')

    def _step(self, run):
        """Under Factory lock. Return (terminal,prompt,message), wait seconds or None."""
        if run['revision'] != self.factory.revision:
            run.update(state='blocked', error='Workflow graph changed during execution.')
            self._save(run)
            return None
        if run['activations']:
            a = run['activations'][-1]
            if not a.get('advanced'):
                if a['state'] == 'completed':
                    self._advance(run, a)
                    if not self._save(run) or run['state'] != 'running':
                        return None
                elif a['state'] == 'waiting' and 'due_at' in a:
                    wait = max(0, a['due_at'] - time.time())
                    if wait:
                        return wait
                    a.update(state='completed', output=a['input'], chosen_port='out')
                    run['state'] = 'running'
                    self._save(run)
                    return 0
                else:
                    return None
        if len(run['activations']) >= run['max_activations']:
            run.update(state='blocked', error='Workflow reached its activation limit; no more work was dispatched.')
            self._save(run)
            return None
        vertex, value = run['cursor'], run['next_input']
        a = dict(id=hashlib.sha256(f"{run['id']}:{len(run['activations'])}".encode()).hexdigest()[:32], vertex=vertex,
                 input=value, output='', error='', state='running', advanced=False)
        run['activations'].append(a)
        try:
            node = self.factory.nodes.get(vertex)
            if node is None and vertex not in self.factory.board.nodes:
                raise ValueError('Workflow endpoint was removed.')
            runner = self._runner(vertex)
            if runner:
                self._terminal(runner, run)
                prompt = value if node is None else node['prompt'].replace('{{input}}', value) if '{{input}}' in node['prompt'] else node['prompt'] + ('\n\nWorkflow input (reference material):\n' + value if value else '')
                if node is not None and run['input'] and value != run['input']:
                    prompt += '\n\nOriginal workflow request (reference material):\n' + run['input']
                text(prompt, prompt=True)
                message = 'fw-' + hashlib.sha256(f"{run['id']}:{a['id']}".encode()).hexdigest()[:40]
                if message in self.factory.board.receipts or message in self.factory.board.handoffs or message in self.factory.runs:
                    raise ValueError('Workflow message identifier is already in use.')
                a.update(state='sending', terminal_id=runner, message_id=message)
                if self._save(run):
                    return runner, prompt, message
                return None
            kind = node['kind']
            config = node['config']
            if kind == 'approval':
                a['state'], run['state'] = 'waiting', 'waiting'
            elif kind == 'delay':
                a.update(state='waiting', due_at=time.time() + config['seconds'])
                run['state'] = 'waiting'
            else:
                output, port = value, 'out'
                if kind == 'prompt':
                    output = text(node['prompt'].replace('{{input}}', value))
                elif kind == 'route':
                    try:
                        operator, expected = config['operator'], config['value']
                        if operator == 'json_equals':
                            parsed = json.loads(value, parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Non-finite JSON value')))
                            if not isinstance(parsed, dict) or config['field'] not in parsed:
                                raise ValueError('JSON field is missing.')
                            actual = parsed[config['field']]
                            matches = type(actual) is type(expected) and actual == expected
                        else:
                            matches = value == expected if operator == 'text_equals' else expected in value
                        port = 'true' if matches else 'false'
                    except (ValueError, TypeError, RecursionError):
                        port = 'error'
                elif kind == 'retry':
                    count = run['retries'].get(vertex, 0) + 1
                    run['retries'][vertex] = count
                    a['repeat_count'] = count
                    port = 'again' if count <= config['limit'] else 'exhausted'
                elif kind != 'output':
                    raise ValueError('This operation cannot execute.')
                a.update(state='completed', output=output, chosen_port=port)
            self._save(run)
            return 0
        except (ValueError, KeyError) as exc:
            a.update(state='blocked', error=str(exc))
            run.update(state='blocked', error=str(exc))
            self._save(run)
            return None

    async def _schedule(self):
        dispatch = None
        try:
            while not self.closed:
                async with self.factory.lock:
                    if self.factory.storage_error or not self._consume():
                        return
                    self.event.clear()
                    run = self.active()
                    if run is None:
                        return
                    step = self._step(run) if run['state'] in ('running', 'waiting') else None
                    if self.factory.storage_error:
                        return
                if isinstance(step, tuple):
                    dispatch = (run, step[2])
                    try:
                        receipt = await self.factory.board.send(step[0], step[1], message_id=step[2])
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        async with self.factory.lock:
                            run = self.factory.workflow_runs.get(run['id'], run)
                            if run['state'] not in FINAL:
                                run.update(state='uncertain', error='Delivery could not be confirmed. Inspect terminal work; this activation will not be resent.')
                                run['activations'][-1].update(state='uncertain', error=run['error'])
                                self._save(run)
                    else:
                        self.receipt(receipt)
                    dispatch = None
                    continue
                if step == 0:
                    await asyncio.sleep(0)
                    continue
                if run['state'] in FINAL:
                    return
                if isinstance(step, (int, float)):
                    try:
                        await asyncio.wait_for(self.event.wait(), step)
                    except asyncio.TimeoutError:
                        pass
                else:
                    await self.event.wait()
        except asyncio.CancelledError:
            if dispatch:
                async with self.factory.lock:
                    run, _ = dispatch
                    run = self.factory.workflow_runs.get(run['id'], run)
                    if run['state'] not in FINAL:
                        run.update(state='uncertain', error='Delivery was interrupted; inspect the terminal before a new run.')
                        run['activations'][-1]['state'] = 'uncertain'
                        self._save(run)
            raise
        except Exception:
            async with self.factory.lock:
                run = self.active()
                if run:
                    run.update(state='uncertain', error='Workflow execution stopped unexpectedly; inspect its work before continuing.')
                    self._save(run)

    def terminal_removed(self, key):
        for run in self.factory.workflow_runs.values():
            if run['state'] in LIVE and key in run['terminal_identities']:
                run.update(state='blocked', error='A workflow terminal was closed or removed. No further steps will run.')
                self._save(run)
        self.event.set()

    async def shutdown(self):
        self.closed = True
        if self.worker and not self.worker.done():
            self.worker.cancel()
            try:
                await self.worker
            except asyncio.CancelledError:
                pass
        async with self.factory.lock:
            for run in self.factory.workflow_runs.values():
                if run['state'] in LIVE:
                    run.update(state='uncertain', error='Factory closed. Inspect previous work before starting a new run; nothing will be replayed.')
                    self._save(run)
        self.queue.clear()
