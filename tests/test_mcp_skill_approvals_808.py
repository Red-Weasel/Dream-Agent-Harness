"""DREAM-808: the reader never writes; the admin authority is independent of tool prompts."""
import asyncio
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from dream import mcp_skill_approvals as approvals
from dream.mcp_skills import AppSkills, ask_input
from dream.tools import installed_skill_tools as tools
from test_app_skills_792 import App, entry

ENDPOINT = 'https://docs.invalid/mcp'
OWNER = 45678


def _key():
    return approvals.ExactSkill('docs', ENDPOINT, 'a' * 64, 'code-review', 'b' * 64)


def _edit(directory, grants):
    fd = os.open(directory, os.O_DIRECTORY)
    try:
        approvals._save(fd, OWNER, grants)
    finally:
        os.close(fd)


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux OS authority')
def test_protected_ancestry_and_no_implicit_approval(tmp_path):
    # The real system root and /usr are trusted on an ordinary Linux install; /tmp (and hence a project
    # underneath it) isn't. Even a final file with the correct name and mode cannot repair an ancestor.
    with approvals._directory(Path('/usr'), 0) as fd:
        assert os.fstat(fd).st_uid == 0
    with pytest.raises((OSError, ValueError)):
        with approvals._directory(tmp_path, 0):
            pytest.fail('accepted a fixture under a writable system ancestor')
    assert approvals.ExactSkill.parse(json.loads(_key().reference())) == _key()


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux OS authority')
def test_durable_store_is_read_by_fresh_process_and_rejects_writable_records(tmp_path):
    key, stamp = _key(), 'c' * 32
    _edit(tmp_path, {key: stamp})
    # Isolate the protected FD seam only. A new interpreter uses the production record parser and no cache.
    code = ('import json, os, sys; from dream import mcp_skill_approvals as a; '
            'fd=os.open(sys.argv[1], os.O_DIRECTORY); key=a.ExactSkill.parse(json.loads(sys.argv[2])); '
            'print(a._read(fd, 45678, os.geteuid()).get(key)); os.close(fd)')
    def probe():
        return subprocess.check_output([sys.executable, '-c', code, str(tmp_path), key.reference()], text=True).strip()
    assert probe() == stamp
    _edit(tmp_path, {})
    assert probe() == 'None'
    _edit(tmp_path, {key: stamp})
    path = tmp_path / f'{OWNER}.json'
    path.chmod(0o664)
    fd = os.open(tmp_path, os.O_DIRECTORY)
    try:
        with pytest.raises(ValueError, match='Unprotected'):
            approvals._read(fd, OWNER, os.geteuid())
    finally:
        os.close(fd)


@pytest.mark.parametrize('extra', [{'headers': {'Cookie': 'a=b'}}, {'oauth_ref': 'other'},
                                  {'credential_ref': 'other'}, {'_dream_plugin': 'one'},
                                  {'transport': 'sse'}, {'url': ENDPOINT + '?identity=one'},
                                  {'url': 'https://someone@docs.invalid/mcp'}, {'url': 'http://localhost/mcp'}])
def test_ineligible_connections_have_no_durable_identity(extra):
    source = {'name': 'docs', 'url': ENDPOINT, **extra}
    assert approvals.anonymous_connection(source, source) is None


async def _list(app, *, asks=True, endpoint=ENDPOINT, connection='a' * 64):
    registry = AppSkills(asks=asks)
    assert not await registry.discover('docs', app.request, remote=True, identity='docs\n' + endpoint,
                                       persistent_identity=(endpoint, connection))
    return registry, registry.get('docs:code-review')


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != 'linux', reason='Linux OS authority')
async def test_exact_grant_restart_live_revoke_and_one_read_prompt(tmp_path, monkeypatch):
    real_uid = os.geteuid()
    read = approvals._read
    @contextmanager
    def fixture_directory(path, uid):
        assert path == Path('/var/lib/dream-skill-approvals') and uid == 0
        fd = os.open(tmp_path, os.O_DIRECTORY)
        try:
            yield fd
        finally:
            os.close(fd)
    monkeypatch.setattr(approvals, '_directory', fixture_directory)
    monkeypatch.setattr(approvals.os, 'geteuid', lambda: OWNER)
    monkeypatch.setattr(approvals, '_read', lambda fd, uid, owner, **kw: read(fd, uid, real_uid, **kw))
    asked = []
    choice = False
    async def ask(skill):
        asked.append(ask_input(skill))
        return choice
    monkeypatch.setattr(tools, 'bound_context', lambda: SimpleNamespace(ask_app_skill=ask))
    app = App([entry()])
    reg, skill = await _list(app)
    _edit(tmp_path, {})  # actively provisioned; there is no grant yet
    denied = await tools._app_read(reg, skill)
    assert denied['is_error'] and ENDPOINT in asked[-1]['question']
    assert json.loads(skill.approval_key.reference())['manifest'] == skill.fingerprint
    assert all(method != 'resources/read' for method, _ in app.asked)
    _edit(tmp_path, {skill.approval_key: 'c' * 32})
    reg, skill = await _list(app)  # replace every conversation-local object
    assert not (await tools._app_read(reg, skill)).get('is_error')
    assert not (await tools._app_read(reg, skill, 'templates/checklist.md')).get('is_error')
    assert len(asked) == 1
    for endpoint, connection in [(ENDPOINT, 'd' * 64), ('https://other.invalid/mcp', 'a' * 64)]:
        other, other_skill = await _list(app, endpoint=endpoint, connection=connection)
        assert (await tools._app_read(other, other_skill))['is_error']
    changed = entry()
    changed['resources'][0]['size'] += 1
    other, other_skill = await _list(App([changed]))
    assert (await tools._app_read(other, other_skill))['is_error']
    bot, bot_skill = await _list(app, asks=False)
    assert (await tools._app_read(bot, bot_skill))['is_error']
    dynamic, dynamic_skill = await _list(App([entry(resources='dynamic')]))
    assert dynamic_skill.approval_key is None
    assert (await tools._app_read(dynamic, dynamic_skill))['is_error']
    _edit(tmp_path, {})
    assert (await tools._app_read(reg, skill, 'templates/checklist.md'))['is_error']
    choice = True
    assert not (await tools._app_read(reg, skill)).get('is_error')
    choice = False
    assert (await tools._app_read(reg, skill))['is_error']  # chat yes was one read, not durable


@pytest.mark.asyncio
async def test_in_flight_revocation_blocks_release(monkeypatch):
    class SlowApp(App):
        async def request(self, method, params):
            if method == 'resources/read':
                started.set()
                await proceed.wait()
            return await super().request(method, params)
    started, proceed = asyncio.Event(), asyncio.Event()
    reg, skill = await _list(SlowApp([entry()]))
    generation = 'c' * 32
    monkeypatch.setattr(approvals, 'lookup', lambda key: (True, generation if key == skill.approval_key else None))
    opened = asyncio.create_task(tools._app_read(reg, skill))
    await asyncio.wait_for(started.wait(), 2)
    generation = 'd' * 32  # revoked then independently re-approved; still refuse this old read
    proceed.set()
    result = await opened
    assert result['is_error'] and 'changed while reading' in str(result)
    assert '# Code review' not in str(result)


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux administrator CLI')
def test_only_admin_console_can_init_approve_and_revoke(tmp_path, monkeypatch, capsys):
    real_uid = os.geteuid()
    read = approvals._read
    @contextmanager
    def fixture_directory(path, uid):
        assert uid == 0 and path == Path('/var/lib/dream-skill-approvals')
        fd = os.open(tmp_path, os.O_DIRECTORY)
        try:
            yield fd
        finally:
            os.close(fd)
    class Console(io.StringIO):
        def isatty(self):
            return True
    def cli(action, contents=''):
        monkeypatch.setattr(sys, 'argv', ['independent-admin', action, '--uid', str(OWNER)])
        monkeypatch.setattr(sys, 'stdin', Console(contents))
        return approvals.main()
    monkeypatch.setattr(approvals, '_directory', fixture_directory)
    monkeypatch.setattr(approvals, '_read', lambda fd, uid, owner, **kw: read(fd, uid, real_uid, **kw))
    monkeypatch.setattr(sys.stdout, 'isatty', lambda: True)
    monkeypatch.setattr(os, 'geteuid', lambda: OWNER)
    with pytest.raises(SystemExit) as refused:
        cli('approve', _key().reference() + '\napprove\n')
    assert refused.value.code == 1 and not (tmp_path / f'{OWNER}.json').exists()
    monkeypatch.setattr(os, 'getuid', lambda: 0)
    monkeypatch.setattr(os, 'geteuid', lambda: 0)
    assert cli('init') == 0
    assert cli('approve', _key().reference() + '\nno\n') == 1
    monkeypatch.setattr(os, 'geteuid', lambda: OWNER)
    assert approvals.lookup(_key()) == (True, None)
    monkeypatch.setattr(os, 'geteuid', lambda: 0)
    assert cli('approve', _key().reference() + '\napprove\n') == 0
    assert cli('list') == 0
    assert _key().reference() in capsys.readouterr().out
    monkeypatch.setattr(os, 'geteuid', lambda: OWNER)
    assert approvals.lookup(_key())[1] is not None
    monkeypatch.setattr(os, 'geteuid', lambda: 0)
    assert cli('revoke', _key().reference() + '\nrevoke\n') == 0
    monkeypatch.setattr(os, 'geteuid', lambda: OWNER)
    assert approvals.lookup(_key()) == (True, None)


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux OS authority')
def test_a_fresh_dream_process_uses_the_remembered_version_then_observes_revocation(tmp_path):
    import select

    code = r'''
import asyncio, json, os, sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
from test_mcp_skill_approvals_808 import _list, App, entry, OWNER
from dream import mcp_skill_approvals as a
from dream.tools import installed_skill_tools as tools
real_uid, reader = os.geteuid(), a._read
@contextmanager
def authority(path, uid):
    assert path == Path('/var/lib/dream-skill-approvals') and uid == 0
    fd = os.open(sys.argv[2], os.O_DIRECTORY)
    try:
        yield fd
    finally:
        os.close(fd)
a._directory = authority
a._read = lambda fd, uid, owner, **kw: reader(fd, uid, real_uid, **kw)
a.os.geteuid = lambda: OWNER
tools.bound_context = lambda: SimpleNamespace()
async def run():
    registry, skill = await _list(App([entry()]))
    if sys.argv[3] == 'reference':
        print(skill.approval_key.reference(), flush=True)
        return
    for _ in range(2):
        output = await tools._app_read(registry, skill, 'templates/checklist.md')
        print('refused' if output.get('is_error') else output['content'][0]['text'].splitlines()[-1], flush=True)
        sys.stdin.readline()
asyncio.run(run())
'''
    args = [sys.executable, '-c', code, str(Path(__file__).parent), str(tmp_path)]
    ref = subprocess.check_output([*args, 'reference'], text=True, timeout=8)
    _edit(tmp_path, {approvals.ExactSkill.parse(json.loads(ref)): 'a' * 32})
    with subprocess.Popen([*args, 'check'], text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as session:
        try:
            assert select.select([session.stdout], [], [], 8)[0]
            assert session.stdout.readline().strip() == '- [ ] no secrets'
            _edit(tmp_path, {})
            session.stdin.write('\n')
            session.stdin.flush()
            assert select.select([session.stdout], [], [], 8)[0]
            assert session.stdout.readline().strip() == 'refused'
            session.stdin.close()
            assert session.wait(timeout=8) == 0
        finally:
            if session.poll() is None:
                session.kill()
