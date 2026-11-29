"""Explicit saved agent roles and session-owned, once-only dispatch.

Definitions survive restarts. Arms and run receipts never do. Only a dedicated
successful owner-lead completion event may consume an arm; display replay cannot.

DREAM-780 (the owner, 2026-11-28: [feedback]): a definition is a saved agent -- a name, what it is
for, its instructions, the model it runs on (or the main conversation's), its access, the tool groups it may not
use and the skills it opens first. The Agents page edits them, the Workspace tools panel and the main model's
agent_start launch them by name.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import fcntl
import inspect
import json
import os
from pathlib import Path
import re
import tempfile
import uuid

from .. import config
from ..core.council_config import provider_choices, validate_effort, validate_model
from ..core.agent_templates import get_template, list_templates

_ID = re.compile(r'[a-z0-9][a-z0-9-]{0,63}\Z')
_REQUEST = re.compile(r'[0-9a-f]{32}\Z')
TERMINAL = {'completed', 'failed', 'stopped', 'stale', 'unknown'}
FIELDS = {'id', 'name', 'provider', 'model', 'effort', 'instructions', 'trigger', 'mode', 'builtin',
          'description', 'permission', 'tools_off', 'skills'}
# An agent's access (DREAM-780): '' is the conversation's own mode; any other is a cap under it, never above.
PERMISSIONS = ('', 'plan', 'ask', 'accept-edits', 'auto')
# Tool groups an agent can be denied. Each names real tools (tool_group_names); a denied tool is neither listed to
# the agent nor runnable by it. Editing files and running anything that changes state are the access setting's.
TOOL_GROUPS = ('internet', 'shell', 'computer', 'media', 'apps', 'edit')
INSTRUCTIONS_MAX = 16000        # a Bot's BOT.md limit (dream/bots/store.py BOT_MD_MAX): what the agent is given
BUILTIN_ORDER = ('planner', 'software-engineer', 'verifier', 'adversarial-reviewer', 'researcher', 'designer',
                 'general-purpose')
# What a ready-made agent may do unless the owner changes it. A planner only reads. A verifier must RUN checks
# (tests, commands), which read-only access does not allow in Dream, so it keeps the conversation's access and has
# its file-editing tools switched off instead (DREAM-781): it can run the work, it cannot change it with a tool.
# Read-only access forbids every command in Dream. A verifier must run the checks and a planner must be able to
# look (versions, git status, what the tests collect), so both keep the conversation's access and have their
# file-editing tools switched off instead. (The Planner was 'plan' at first and reported it could run nothing.)
_BUILTIN_PERMISSION = {}
_BUILTIN_TOOLS_OFF = {'verifier': ['edit'], 'planner': ['edit']}

_LEGACY_INSTRUCTIONS = {
    'researcher': 'Review the available evidence. Identify unanswered questions, reliable sources to consult, and concrete next steps. Cite only evidence actually supplied.',
    'designer': 'Review the current design against the user request. Identify specific usability, accessibility and visual hierarchy improvements.',
    'adversarial-reviewer': 'Challenge the proposed implementation. Find correctness, security and failure-path risks with concrete evidence. Do not invent findings.',
}
# provider '' = the main conversation's own provider and model when the agent starts (DREAM-780): a ready-made agent
# works on whatever the owner is running, and he pins a model on the Agents page when he wants a specific one.
DEFAULTS = [dict(id=template['id'], name=template['name'], provider='', model='', effort=None,
                instructions=template['instructions'], trigger='manual', mode='work', builtin=True,
                description=template['description'], permission=_BUILTIN_PERMISSION.get(template['id'], ''),
                tools_off=list(_BUILTIN_TOOLS_OFF.get(template['id'], [])), skills=[])
            for template in sorted(list_templates(), key=lambda row: BUILTIN_ORDER.index(row['id']))]


def tool_group_names(group):
    """The tool names one group stands for, read from the tool modules so a new tool joins its group. They are the
    tools an agent is really given (dream/bots/engine.py builds its list): its own private computer's tools are
    dream/bots/computer_tools', and that computer's browser and shell are the internet and the shell by another
    door, so switching either group off closes that door too."""
    from ..bots import computer_tools as agent_computer
    from ..tools import computer_tools, craft_tools, design_tools, media_tools, vision, web
    if group == 'internet':
        return frozenset({web.web_search.name, web.browse.name, agent_computer.computer_browser.name})
    if group == 'shell':
        return frozenset({'run_bash', 'Bash', agent_computer.computer_shell.name})
    if group == 'computer':
        return frozenset(t.name for t in (*agent_computer.COMPUTER_TOOLS, *computer_tools.COMPUTER_TOOLS))
    if group == 'media':
        return frozenset(t.name for t in (*media_tools.MEDIA_TOOLS, *craft_tools.CRAFT_TOOLS,
                                          *design_tools.DESIGN_TOOLS, vision.view_image))
    if group == 'edit':
        # every tool that writes, changes or deletes a file (the permission policy's own lists)
        from ..core import policy
        return frozenset(policy._WRITE | policy._DESTRUCTIVE)
    return frozenset()          # 'apps' is the connected-apps list, not a tool name set


def denied_tools(groups):
    names = frozenset()
    for group in groups or ():
        names |= tool_group_names(group)
    return names


def public_agent(definition):
    """One saved agent as the model's catalog and the pages list it: everything but its instructions."""
    return {key: definition.get(key) for key in ('id', 'name', 'description', 'provider', 'model', 'effort',
                                                 'permission', 'tools_off', 'skills', 'builtin')}


def find_agent(reference, definitions):
    """A saved agent by its id, else by its name (case and spacing ignored); ValueError names what exists."""
    if not isinstance(reference, str) or not reference.strip() or len(reference) > 120:
        raise ValueError('Name the saved agent to start.')
    wanted = ' '.join(reference.split()).casefold()
    for definition in definitions:
        if definition['id'] == reference.strip():
            return definition
    matches = [d for d in definitions if ' '.join(d['name'].split()).casefold() == wanted]
    if len(matches) == 1:
        return matches[0]
    names = ', '.join(sorted(d['name'] for d in definitions))
    raise ValueError(('More than one saved agent is named that; use its id. ' if matches else
                      'No saved agent has that name or id. ') + 'Saved agents: ' + names)


def validate_definition(raw, *, new=False, check_capabilities=True):
    """Validate stored shape separately from today's selectable model controls."""
    if not isinstance(raw, dict) or set(raw) - FIELDS:
        raise ValueError('Unknown agent settings')
    identifier = raw.get('id') or ('role-' + uuid.uuid4().hex if new else '')
    if not isinstance(identifier, str) or not _ID.fullmatch(identifier):
        raise ValueError('Invalid agent id')
    name, instructions = raw.get('name'), raw.get('instructions')
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80 or any(ord(c) < 32 for c in name):
        raise ValueError('Give the agent a name of 1 to 80 printable characters')
    if not isinstance(instructions, str) or not 1 <= len(instructions.strip()) <= INSTRUCTIONS_MAX:
        raise ValueError(f'Give the agent instructions of 1 to {INSTRUCTIONS_MAX:,} characters')
    provider = raw.get('provider')
    from ..core.session_agents import SUPPORTED_PROVIDERS
    # '' is "the main conversation's model" (DREAM-780); it cannot carry a model or an effort of its own.
    if not isinstance(provider, str) or (provider and provider not in
                                         {p['key'] for p in provider_choices()} | SUPPORTED_PROVIDERS):
        raise ValueError('Choose a supported provider')
    model = raw.get('model', '')
    if not isinstance(model, str):
        raise ValueError('Model must be text')
    model = validate_model(model, allow_empty=True) if model else ''
    if not provider and (model or raw.get('effort') is not None):
        raise ValueError("An agent on the main conversation's model has no model or effort of its own")
    description = raw.get('description', '')
    if not isinstance(description, str) or len(description.strip()) > 200 or any(ord(c) < 32 for c in description):
        raise ValueError('The "use it for" line must be at most 200 printable characters')
    permission = raw.get('permission', '')
    if permission not in PERMISSIONS:
        raise ValueError('Choose a supported access level')
    tools_off, skills = raw.get('tools_off', []), raw.get('skills', [])
    if (not isinstance(tools_off, list) or len(set(map(str, tools_off))) != len(tools_off)
            or any(group not in TOOL_GROUPS for group in tools_off)):
        raise ValueError('Tool groups must be chosen from: ' + ', '.join(TOOL_GROUPS))
    if (not isinstance(skills, list) or len(skills) > 12 or len(set(map(str, skills))) != len(skills)
            or any(not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}', name)
                   for name in skills)):
        raise ValueError('Skills must be at most 12 distinct installed skill names')
    effort = raw.get('effort')
    if effort is not None:
        if not isinstance(effort, str) or not effort or len(effort) > 32 or not effort.isprintable():
            raise ValueError('The selected model does not support this effort. Choose provider default.')
    if effort is not None and check_capabilities and provider:
        from ..core.bench_calls import SHARED_PROVIDERS
        if provider in SHARED_PROVIDERS:
            from ..core.backends.direct import direct_model_choices
            choices = direct_model_choices(provider)
            selected = model or (choices[0]['id'] if choices else '')
            card = next((choice for choice in choices if choice['id'] == selected), None)
            if card is not None and effort not in card.get('efforts', []):
                raise ValueError('The selected model does not support this effort. Choose provider default.')
        else:
            validate_effort(provider, effort, model or None)
    trigger, mode = raw.get('trigger', 'manual'), raw.get('mode', 'work')
    if trigger not in ('manual', 'after-next-lead-once') or mode not in ('review', 'work'):
        raise ValueError('Choose a supported trigger and mode')
    if mode == 'review' and provider:
        from ..core.bench_calls import MONITOR_PROVIDERS, SHARED_PROVIDERS
        if provider not in MONITOR_PROVIDERS | SHARED_PROVIDERS:
            raise ValueError('This provider cannot enforce read-only advice. Choose workspace work explicitly.')
    return dict(id=identifier, name=name.strip(), provider=provider, model=model, effort=effort,
                instructions=instructions.strip(), trigger=trigger, mode=mode,
                builtin=identifier in {d['id'] for d in DEFAULTS},
                description=description.strip(), permission=permission, tools_off=list(tools_off),
                skills=list(skills))


# Defaults this file shipped earlier, by what marks them: a saved row that is exactly one of these was never changed
# by the owner. The Planner was first saved Read only (it could run no command at all, and said so in a live build).
_SUPERSEDED = {'planner': [{'permission': 'plan', 'tools_off': [],
                            'instructions': 'dadb4686f170fa346c05f5e027c0495e7d5aedd312ac505b22df1197a745792c'}],
               # the Verifier before it could set a wrong check aside
               'verifier': [{'permission': '', 'tools_off': ['edit'],
                             'instructions': '101ccc0b2e63a40a3116e018d450bf699a12d21202bd9f4520c8a7f26b66d75b'}]}


def _never_changed(row) -> bool:
    """Whether a saved ready-made agent is exactly a default shipped earlier (so it may follow the current one)."""
    import hashlib
    now = next((d for d in DEFAULTS if d['id'] == row.get('id')), None)
    if now is None:
        return False
    marks = hashlib.sha256(row['instructions'].encode()).hexdigest()
    return (all(row.get(key) == now[key] for key in ('name', 'description', 'provider', 'model', 'effort', 'skills',
                                                    'trigger', 'mode'))
            and any(row.get('permission') == old['permission'] and row.get('tools_off') == old['tools_off']
                    and marks == old['instructions'] for old in _SUPERSEDED.get(row['id'], ())))


class DefinitionStore:
    def __init__(self, path=None):
        self.path = Path(path or os.environ.get('DREAM_AGENTS_PATH', str(config.DATA_DIR / 'config' / 'dream-agents.json')))

    def read(self):
        try:
            with self.path.open('rb') as stream:
                raw = stream.read(600001)
        except FileNotFoundError:
            return {'revision': 0, 'definitions': deepcopy(DEFAULTS), 'removed': []}
        if len(raw) > 600000:
            raise ValueError('Agent definitions exceed the size limit')
        try:
            data = json.loads(raw)
            if (data.get('version') != 1 or type(data.get('revision')) is not int or data['revision'] < 0
                    or not isinstance(data.get('definitions'), list) or len(data['definitions']) > 64):
                raise ValueError()
            # Catalog changes must not strand old roles behind a broken editor.
            # Preserve selections; save/launch separately validate current controls.
            definitions = [validate_definition(d, check_capabilities=False) for d in data['definitions']]
            if len({d['id'] for d in definitions}) != len(definitions):
                raise ValueError()
            removed = data.get('removed', [])
            if (not isinstance(removed, list) or len(removed) > 64
                    or any(not isinstance(i, str) or not _ID.fullmatch(i) for i in removed)):
                raise ValueError()
            # DREAM-780: a file written before a ready-made agent existed gains it, unless the owner removed it.
            # Never past the 64 the file may hold (it would stop reading after the next save), and never under a
            # name one of the owner's own agents already has (a name is how an agent is started).
            have = {d['id'] for d in definitions}
            names = {' '.join(d['name'].split()).casefold() for d in definitions}
            for default in DEFAULTS:
                if (default['id'] in have or default['id'] in removed or len(definitions) >= 64
                        or ' '.join(default['name'].split()).casefold() in names):
                    continue
                definitions.append(deepcopy(default))
            # A ready-made agent the owner never changed follows the default as it is now (DREAM-783).
            for index, definition in enumerate(definitions):
                if _never_changed(definition):
                    definitions[index] = deepcopy(next(d for d in DEFAULTS if d['id'] == definition['id']))
            # Upgrade only untouched, manually launched legacy built-ins. Custom
            # instructions and armed passive definitions retain their meaning.
            for definition in definitions:
                if (definition['trigger'] == 'manual' and definition['id'] in _LEGACY_INSTRUCTIONS
                        and definition['instructions'] == _LEGACY_INSTRUCTIONS[definition['id']]):
                    definition['instructions'] = get_template(definition['id'])['instructions']
                    definition['mode'] = 'work'

        except (ValueError, TypeError, AttributeError, KeyError):
            raise ValueError('Agent definitions are invalid; repair the file before saving') from None
        return {'revision': data['revision'], 'definitions': definitions, 'removed': list(removed)}

    def change(self, payload):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix('.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError('Another agent definition save is in progress; refresh and retry') from None
            data = self.read()
            if type(payload.get('revision')) is not int or payload['revision'] != data['revision']:
                raise ValueError('Agent definitions changed; refresh before saving')
            if payload['action'] == 'save':
                row = validate_definition(payload.get('definition'), new=True)
                if row['id'] not in {d['id'] for d in data['definitions']} and len(data['definitions']) >= 64:
                    raise ValueError('At most 64 agents can be saved; delete one first')
                if any(d['id'] != row['id'] and ' '.join(d['name'].split()).casefold()
                       == ' '.join(row['name'].split()).casefold() for d in data['definitions']):
                    raise ValueError('Another saved agent already has this name; names are how agents are started')
                # an edit keeps the agent's place in the list; a new one goes last
                if row['id'] in {d['id'] for d in data['definitions']}:
                    data['definitions'] = [row if d['id'] == row['id'] else d for d in data['definitions']]
                else:
                    data['definitions'] = data['definitions'] + [row]
                data['removed'] = [i for i in data['removed'] if i != row['id']]
            elif payload['action'] == 'reset':
                identifier = payload.get('id')
                default = next((d for d in DEFAULTS if d['id'] == identifier), None)
                if default is None:
                    raise ValueError('Only a ready-made agent can be reset')
                # The same two rules a save obeys: one name per agent, and never more rows than the file may hold.
                wanted = ' '.join(default['name'].split()).casefold()
                if any(d['id'] != identifier and ' '.join(d['name'].split()).casefold() == wanted
                       for d in data['definitions']):
                    raise ValueError(f'Another saved agent is named "{default["name"]}". Rename it first; names are '
                                     'how agents are started')
                if identifier not in {d['id'] for d in data['definitions']} and len(data['definitions']) >= 64:
                    raise ValueError('At most 64 agents can be saved; delete one before bringing this agent back')
                data['removed'] = [i for i in data['removed'] if i != identifier]
                if identifier in {d['id'] for d in data['definitions']}:
                    data['definitions'] = [deepcopy(default) if d['id'] == identifier else d
                                           for d in data['definitions']]
                else:
                    data['definitions'] = data['definitions'] + [deepcopy(default)]
            else:
                identifier = payload.get('id')
                if identifier not in {d['id'] for d in data['definitions']}:
                    raise ValueError('This agent no longer exists; refresh Agents')
                data['definitions'] = [d for d in data['definitions'] if d['id'] != identifier]
                if identifier in {d['id'] for d in DEFAULTS} and identifier not in data['removed']:
                    data['removed'] = data['removed'] + [identifier]
            data['revision'] += 1
            fd, temp = tempfile.mkstemp(prefix='.dream-agents-', dir=self.path.parent)
            try:
                with os.fdopen(fd, 'w') as stream:
                    json.dump({'version': 1, **data}, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp, self.path)
            finally:
                if os.path.exists(temp):
                    os.unlink(temp)
            return data


class AgentRuntime:
    def __init__(self, bus, *, session, dispatch, store=None):
        self.bus, self.session, self.dispatch = bus, session, dispatch
        self.store = store or DefinitionStore()
        self.runs, self.tasks = {}, {}
        self.lock = asyncio.Lock()
        self.closed = False
        self.listener = self.subscription = self.subscription_context = None
        self.last_generation = {}

    async def call(self, payload):
        if self.dispatch is None:
            raise ValueError('Runtime controls are unavailable')
        result = self.dispatch(payload)
        return await result if inspect.isawaitable(result) else result

    def _session_id(self):
        data = self.session()
        return data.get('session_id') if isinstance(data, dict) else None

    async def reconcile_agents(self):
        active = [row for row in self.runs.values() if row.get('_agent')
                  and row['session_id'] == self._session_id()]
        if not active:
            return
        try:
            epochs = {row['run_id']: row.get('_local_epoch', 0) for row in active}
            status = await self.call({'action': 'session_agent_status', 'session_id': self._session_id()})
            if not isinstance(status, dict) or not isinstance(status.get('runs'), list):
                raise ValueError('Missing agent receipts')
            receipts = {row.get('run_id'): row for row in status['runs'] if isinstance(row, dict)}
        except Exception:
            receipts = {}
        for row in active:
            if row.get('_local_epoch', 0) != epochs.get(row['run_id']):
                continue
            receipt = receipts.get(row['run_id'])
            if receipt is None:
                if row['state'] in TERMINAL and not row.get('_unresolved'):
                    continue
                row.update(state='unknown', error='Agent outcome is unconfirmed. Inspect or stop this run before retrying.',
                           _unresolved=True)
            else:
                self._agent_update(row, receipt)

    async def status(self, *, reconcile=True):
        from ..core.bench_calls import agent_choices
        from ..core.session_agents import SUPPORTED_PROVIDERS
        if reconcile:
            await self.reconcile_agents()
        data = await asyncio.to_thread(self.store.read)
        definition_problems = {}
        for definition in data['definitions']:
            try:
                validate_definition(definition)
            except ValueError as exc:
                definition_problems[definition['id']] = str(exc)
        current = self._session_id()
        for row in self.runs.values():
            if row['state'] == 'armed' and row['session_id'] != current:
                row.update(state='stale', error='The session changed. Arm again explicitly in the new session.')
        return dict(version=1, **data, definition_problems=definition_problems,
                    templates=list_templates(), session_id=current, available=self.dispatch is not None and bool(current),
                    runs=[self.public(r) for r in self.runs.values()]
                         + await self._other_helpers(current, look=reconcile),
                    choices=[{**p, 'review_available': True}
                             for p in agent_choices(shared_signin=True)
                             if p['key'] in SUPPORTED_PROVIDERS],
                    limits={'max_roles': 64, 'max_runs': 128, 'generation_timeout_seconds': None},
                    recovery='Only definitions persist. Arms and runs are never replayed after restart or disconnect.')

    async def _other_helpers(self, current, *, look=True):
        """DREAM-805: the helpers of this conversation that were not started from this panel (the main model
        started them, Sandman routed them). The panel listed only its own, so the chip of a helper waiting for
        the owner opened a panel that said "No agents yet" and showed nothing to answer."""
        if self.dispatch is None or not current:
            return []
        kept = getattr(self, '_helpers_seen', None)
        if not look:
            # The answer to an action (a Stop, a save) is built without a look: it must not wait on one.
            mine = {row.get('run_id') for row in self.runs.values()}
            return [deepcopy(row) for row in (kept[1] if kept and kept[0] == current else [])
                    if row.get('run_id') not in mine]
        try:
            status = await self.call({'action': 'session_agent_status', 'session_id': current})
            rows = status.get('runs') if isinstance(status, dict) else None
            if not isinstance(rows, list):
                raise ValueError('no list of helpers')
        except Exception:
            # A look that failed for a moment does not blank the list (it flashed between the helpers and "No
            # agents yet"): what was last read for this conversation is shown until the next look.
            return deepcopy(kept[1]) if kept and kept[0] == current else []
        mine = {row.get('run_id') for row in self.runs.values()}
        seen = [deepcopy(row) for row in rows if isinstance(row, dict) and row.get('run_id') not in mine
                and row.get('session_id') == current]
        self._helpers_seen = (current, seen)
        return deepcopy(seen)

    @staticmethod
    def public(row):
        return deepcopy({k:v for k,v in row.items() if not k.startswith('_')})

    def attach(self):
        if self.listener is None:
            self.subscription_context = self.bus.subscribe()
            self.subscription = self.subscription_context.__enter__()
            self.listener = asyncio.create_task(self.listen(), name='dream-agents-events')

    async def control(self, payload):
        if not isinstance(payload, dict):
            raise ValueError('Expected an agent action object')
        action = payload.get('action')
        fields = {'save': {'action','revision','definition'}, 'delete': {'action','revision','id'},
                  'reset': {'action','revision','id'},
                  'run': {'action','revision','id','session_id','request_id'},
                  'arm': {'action','revision','id','session_id','request_id'},
                  'stop': {'action','run_id','session_id'}}
        if action == 'launch_template':
            required = {'action','template_id','session_id','request_id','provider','model','effort','prompt'}
            if not required <= set(payload) or set(payload) - required - {'revision','permission'}:
                raise ValueError('Unknown or missing template launch fields')
        elif action == 'launch_agent':
            # DREAM-780: a saved agent, by id, with the task it is to do. provider/model/effort/permission, when
            # sent, are this one launch's own choice (the panel's pickers); otherwise the agent's saved ones apply.
            required = {'action','id','session_id','request_id','prompt'}
            if not required <= set(payload) or set(payload) - required - {'provider','model','effort','permission'}:
                raise ValueError('Unknown or missing agent launch fields')
        elif action not in fields or set(payload) != fields[action]:
            raise ValueError('Unknown or missing agent action fields')
        async with self.lock:
            if self.closed:
                raise ValueError('This agent runtime is closed')
            if action in ('save', 'delete', 'reset'):
                await asyncio.to_thread(self.store.change, payload)
            else:
                current = self._session_id()
                if not current or current != payload.get('session_id'):
                    raise ValueError('The session changed; refresh before acting')
                if self.dispatch is None:
                    raise ValueError('Runtime controls are unavailable')
                if action == 'stop':
                    await self.stop(payload['run_id'])
                else:
                    identifier = payload.get('request_id')
                    if not isinstance(identifier, str) or not _REQUEST.fullmatch(identifier):
                        raise ValueError('request_id must be 32 lowercase hexadecimal characters')
                    if identifier in self.runs:
                        if self.runs[identifier]['_request'] != payload:
                            raise ValueError('Request id already belongs to another action')
                    else:
                        if action == 'launch_template':
                            template = get_template(payload['template_id'])
                            prompt = payload['prompt']
                            if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 100000:
                                raise ValueError('Enter the task this agent should carry out')
                            if not payload['provider']:
                                raise ValueError('Choose a supported provider')
                            role = validate_definition(dict(id=template['id'], name=template['name'],
                                provider=payload['provider'], model=payload['model'], effort=payload['effort'],
                                instructions=template['instructions'], trigger='manual', mode='work'))
                            permission = payload.get('permission')
                            if permission is not None and permission not in ('plan', 'ask', 'accept-edits', 'auto'):
                                raise ValueError('Choose a supported permission mode')
                        elif action == 'launch_agent':
                            data = await asyncio.to_thread(self.store.read)
                            saved = next((d for d in data['definitions'] if d['id'] == payload['id']), None)
                            if saved is None:
                                raise ValueError('This saved agent no longer exists; refresh Agents')
                            prompt = payload['prompt']
                            if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 100000:
                                raise ValueError('Enter the task this agent should carry out')
                            chosen = dict(saved)
                            if 'provider' not in payload and ('model' in payload or 'effort' in payload):
                                raise ValueError('To give this launch its own model send provider, model and effort '
                                                 'together')
                            if 'provider' in payload:       # this launch's own model, from the panel's pickers
                                chosen.update(provider=payload['provider'], model=payload.get('model') or '',
                                              effort=payload.get('effort'))
                            role = validate_definition(chosen)
                            permission = payload.get('permission', role['permission'] or None)
                            if permission is not None and permission not in ('plan', 'ask', 'accept-edits', 'auto'):
                                raise ValueError('Choose a supported permission mode')
                        else:
                            data = await asyncio.to_thread(self.store.read)
                            if type(payload['revision']) is not int or payload['revision'] != data['revision']:
                                raise ValueError('Agent definitions changed; refresh before launching')
                            role = next((d for d in data['definitions'] if d['id'] == payload['id']), None)
                            if role is None:
                                raise ValueError('This agent no longer exists; refresh Agents')
                            role = validate_definition(role)
                            expected = 'manual' if action == 'run' else 'after-next-lead-once'
                            if role['trigger'] != expected:
                                raise ValueError('This agent is not set to start that way')
                            prompt = 'Carry out your role for the current task and workspace. Inspect the supplied evidence and actual files.'
                            permission = 'plan' if role['mode'] == 'review' else (role['permission'] or None)
                        if len(self.runs) >= 128:
                            raise ValueError('This session has 128 agent requests; start a new session')
                        await self.reconcile_agents()
                        if any(row.get('_unresolved') for row in self.runs.values()):
                            raise ValueError('Stop or inspect the unconfirmed agent before starting another')
                        status = await self.call({'action': 'agent_status'})
                        if not isinstance(status, dict) or status.get('main_available') is not True:
                            raise ValueError('The owning session is unavailable')
                        row = dict(run_id=identifier, role_id=role['id'], session_id=current,
                            state='armed' if action == 'arm' else 'queued', error='', result='',
                            trigger=role['trigger'], mode=role['mode'], _role=deepcopy(role), _request=deepcopy(payload),
                            _prompt=prompt, _permission=permission,
                            _armed_generation=self.session().get('lead_completed_generation', 0))
                        self.runs[identifier] = row
                        self.attach()
                        if action != 'arm':
                            self.launch(row)
            return await self.status(reconcile=False)

    def launch(self, row):
        row['state'] = 'queued'
        task = self.tasks[row['run_id']] = asyncio.create_task(self.execute(row), name='dream-agent-' + row['run_id'])
        task.add_done_callback(lambda done: None if done.cancelled() else done.exception())

    async def execute(self, row):
        role = row['_role']
        try:
            if row['session_id'] != self._session_id():
                row.update(state='stale', error='The session changed before dispatch.')
                return
            row['state'], row['_agent'] = 'queued', True
            request = dict(action='session_agent_start', run_id=row['run_id'], session_id=row['session_id'],
                provider=role['provider'], model=role['model'], effort=role['effort'], name=role['name'][:60],
                instructions=role['instructions'], prompt=row['_prompt'])
            for key in ('tools_off', 'skills'):         # only when set: an unscoped launch is unchanged
                if role.get(key):
                    request[key] = list(role[key])
            if row['_permission'] is not None:
                request['permission'] = row['_permission']
            response = await self.call(request)
            if not isinstance(response, dict) or response.get('run_id') != row['run_id']:
                raise RuntimeError('Unconfirmed agent admission')
            self._agent_update(row, response)
        except asyncio.CancelledError:
            if row['state'] not in TERMINAL:
                row.update(state='unknown', error='Launch interrupted. Inspect this agent; no task was replayed.', _unresolved=True)
            raise
        except Exception as exc:
            row.update(state='failed' if isinstance(exc, ValueError) else 'unknown',
                       error=str(exc)[:1000] if isinstance(exc, ValueError) else 'Agent launch is unconfirmed; inspect or stop this run.',
                       _unresolved=not isinstance(exc, ValueError))

    @staticmethod
    def _agent_update(row, data):
        if (not isinstance(data, dict) or data.get('run_id') != row['run_id']
                or data.get('session_id') != row['session_id']):
            return
        revision = data.get('revision')
        prior = row.get('_runtime_revision')
        if type(revision) is int:
            if type(prior) is int and revision < prior:
                return
            row['_runtime_revision'] = row['revision'] = revision
        elif row.get('_stop_requested') or type(prior) is int:
            return
        for key in ('state', 'result', 'error', 'failure_kind', 'provider', 'model', 'effort', 'agent_session_id',
                    'usage', 'usage_source', 'tool_count', 'events', 'prompt', 'name', 'permission',
                    'context_window', 'output_tokens', 'memory', 'workspace'):
            if key in data:
                row[key] = deepcopy(data[key])
        row['_unresolved'] = row.get('state') == 'unknown'

    async def listen(self):
        try:
            dropped = self.subscription.dropped
            while True:
                event = await self.subscription.get()
                if self.subscription.dropped != dropped:
                    for row in self.runs.values():
                        if row['state'] == 'armed':
                            row.update(state='unknown', error='Event history was lost. Arm again explicitly.')
                    dropped = self.subscription.dropped
                data = event.data if isinstance(event.data, dict) else {}
                current = self._session_id()
                for row in self.runs.values():
                    if row['state'] == 'armed' and row['session_id'] != current:
                        row.update(state='stale', error='The session changed. Arm again explicitly.')
                if event.kind == 'session_agent_activity':
                    row = self.runs.get(data.get('run_id'))
                    if row:
                        self._agent_update(row, data)
                elif event.kind == 'dream_lead_completed':
                    session, generation = data.get('session_id'), data.get('generation')
                    if (session != self._session_id() or type(generation) is not int
                            or generation <= self.last_generation.get(session, -1)):
                        continue
                    self.last_generation[session] = generation
                    for row in self.runs.values():
                        if (row['state'] == 'armed' and row['session_id'] == session
                                and type(row['_armed_generation']) is int and generation > row['_armed_generation']):
                            self.launch(row)
        except asyncio.CancelledError:
            pass

    async def stop(self, identifier):
        row = self.runs.get(identifier)
        if row is None:
            raise ValueError('Unknown agent run')
        # A real agent can resume through the direct follow-up API before this
        # controller's cached terminal snapshot catches up. Explicit Stop must
        # reach its authoritative host even when the cached state says completed.
        if row['state'] in TERMINAL and not row.get('_unresolved') and not row.get('_agent'):
            return
        row['_local_epoch'] = row.get('_local_epoch', 0) + 1
        row['_stop_requested'] = True
        if row.get('_agent'):
            response = await self.call({'action': 'session_agent_stop', 'run_id': identifier,
                                        'session_id': row['session_id']})
            if not isinstance(response, dict) or not (response.get('stopped') is True or response.get('state') == 'stopped'):
                raise ValueError('Agent stop is unconfirmed; inspect this run before retrying')
            self._agent_update(row, response)
        row.update(state='stopped', error='Stopped by the user.', _unresolved=False)
        task = self.tasks.get(identifier)
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def disconnect(self):
        # Losing the last owner UI never leaves a future trigger armed.
        for row in self.runs.values():
            if row['state'] == 'armed':
                row.update(state='stopped', error='The UI disconnected. Arm again explicitly.')

    async def close(self):
        self.closed = True
        await self.disconnect()
        for task in self.tasks.values():
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)
        if self.listener:
            self.listener.cancel()
            await asyncio.gather(self.listener, return_exceptions=True)
            self.subscription_context.__exit__(None, None, None)
