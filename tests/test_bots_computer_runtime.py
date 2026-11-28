"""Private computer lifecycle contract; real Docker checks are explicit opt-in."""
import asyncio
import base64
import json
import os
import time
from pathlib import Path

import pytest

from dream.bots.computer_runtime import CommandResult, ComputerError, DockerComputerRuntime, docker_command


class Docker:
    def __init__(self):
        self.calls = []
        self.volumes = {}
        self.containers = {}
        self.images = {'dream-computer:1': {'Id': 'sha256:' + '1' * 64}}
        self.unavailable = False

    async def __call__(self, argv, *, timeout=30):
        self.calls.append(argv)
        kind, operation, *rest = argv
        if self.unavailable:
            return CommandResult(1, stderr=b'permission denied')
        resources = {'volume': self.volumes, 'container': self.containers, 'image': self.images}[kind]
        if operation == 'inspect':
            item = resources.get(rest[0])
            return CommandResult(0, json.dumps([item]).encode()) if item else CommandResult(1, stderr=b'No such object')
        if operation == 'create':
            labels = dict(rest[i + 1].split('=', 1) for i, value in enumerate(rest) if value == '--label')
            if kind == 'volume':
                resources[rest[-1]] = {'Labels': labels, 'Driver': 'local'}
            else:
                name = rest[rest.index('--name') + 1]
                resources[name] = {'Image': self.images.get(rest[-1], {'Id': rest[-1]})['Id'], 'Config': {'Labels': labels, 'Image': rest[-1], 'User': '1000:1000',
                    'Env': [rest[i + 1] for i, value in enumerate(rest) if value == '--env']},
                    'HostConfig': {'ReadonlyRootfs': True, 'Privileged': False, 'NetworkMode': 'bridge',
                    'Memory': 2048 * 1024 * 1024, 'MemorySwap': 2048 * 1024 * 1024,
                    'NanoCpus': 2_000_000_000, 'PidsLimit': int(rest[rest.index('--pids-limit') + 1]),
                    'Devices': [], 'CapDrop': ['ALL'], 'SecurityOpt': ['no-new-privileges'],
                    'PortBindings': {'8080/tcp': [{'HostIp': '127.0.0.1', 'HostPort': ''}]}},
                    'Mounts': [{'Type': 'volume', 'Name': name + '-home', 'Destination': '/home/dream'}],
                    'State': {'Running': False}, 'NetworkSettings': {'Ports': {'8080/tcp': [
                        {'HostIp': '127.0.0.1', 'HostPort': '39501'}]}}}
        elif operation == 'update':
            resources[rest[-1]]['HostConfig']['PidsLimit'] = int(rest[rest.index('--pids-limit') + 1])
        elif operation == 'start':
            resources[rest[0]]['State']['Running'] = True
        elif operation == 'stop':
            resources[rest[-1]]['State']['Running'] = False
        elif operation == 'rm':
            resources.pop(rest[-1])
        return CommandResult(0, b'owned-resource')


@pytest.fixture
def adapter(tmp_path):
    docker = Docker()
    runtime = DockerComputerRuntime(tmp_path / 'computers', runner=docker)
    async def request(bot_id, method, path, data=None, **kwargs):
        await runtime._endpoint(bot_id)
        return {'ready': True, 'width': 1280, 'height': 800, 'control': False}
    runtime._request = request
    return runtime, docker


async def test_private_homes_survive_restart_and_container_replacement(adapter):
    runtime, docker = adapter
    await runtime.provision('alpha')
    await runtime.provision('beta')
    assert len(docker.volumes) == len(docker.containers) == 2
    alpha, _ = runtime._names('alpha')
    beta, _ = runtime._names('beta')
    assert alpha != beta
    token = runtime._metadata('alpha')['token']
    await runtime.stop('alpha')
    assert (await runtime.status('alpha')) == {'exists': True, 'running': False,
        'image_id': 'sha256:' + '1' * 64, 'available_image_id': 'sha256:' + '1' * 64,
        'image_update_available': False, 'update_pending': False}
    await runtime.provision('alpha')
    assert runtime._metadata('alpha')['token'] == token
    await runtime.destroy('alpha')
    assert alpha + '-home' in docker.volumes
    assert beta in docker.containers
    await runtime.provision('alpha')
    await runtime.destroy('alpha', delete_home=True)
    assert alpha + '-home' not in docker.volumes
    assert beta + '-home' in docker.volumes


async def test_create_has_private_bounded_docker_contract(adapter):
    runtime, docker = adapter
    await runtime.provision('alpha')
    argv = next(a for a in docker.calls if a[:2] == ['container', 'create'])
    for option, value in [('--memory', '2048m'), ('--memory-swap', '2048m'),
                          ('--pids-limit', '512'), ('--cpus', '2.0'), ('--user', '1000:1000'),
                          ('--cap-drop', 'ALL'), ('--security-opt', 'no-new-privileges'),
                          ('--publish', '127.0.0.1::8080'), ('--network', 'bridge')]:
        assert argv[argv.index(option) + 1] == value
    assert '--read-only' in argv and '--init' in argv
    assert not any('docker.sock' in part or '/dev/dri' in part or 'type=bind' in part for part in argv)
    state = next(runtime.root.glob('*.json'))
    assert state.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize('bot_id', ['', '../other', '--privileged', 'a;echo hi', '/tmp/a', 'a\nzzz'])
async def test_invalid_identifiers_never_reach_docker(adapter, bot_id):
    runtime, docker = adapter
    with pytest.raises(ComputerError, match='identifier'):
        await runtime.provision(bot_id)
    assert docker.calls == []


async def test_foreign_labels_refused_on_reconnect_stop_destroy(adapter):
    runtime, docker = adapter
    await runtime.provision('alpha')
    name, _ = runtime._names('alpha')
    docker.containers[name]['Config']['Labels']['org.dream.owner'] = 'foreign'
    for method in (runtime.provision, runtime.stop, runtime.destroy):
        docker.calls.clear()
        with pytest.raises(ComputerError, match='not owned'):
            await method('alpha')
        assert all(call[1] == 'inspect' for call in docker.calls)
    assert name in docker.containers


async def test_foreign_volume_not_adopted_or_deleted(adapter):
    runtime, docker = adapter
    await runtime.provision('alpha')
    await runtime.destroy('alpha')
    name, _ = runtime._names('alpha')
    docker.volumes[name + '-home']['Labels'] = {}
    for action in ('provision', 'destroy'):
        with pytest.raises(ComputerError, match='not owned'):
            if action == 'destroy':
                await runtime.destroy('alpha', delete_home=True)
            else:
                await runtime.provision('alpha')
    assert name + '-home' in docker.volumes


@pytest.mark.parametrize('mutation', ['privileged', 'host-network', 'mount', 'publish', 'image', 'memory'])
async def test_reconnect_rejects_weakened_configuration(adapter, mutation):
    runtime, docker = adapter
    await runtime.provision('alpha')
    name, _ = runtime._names('alpha')
    item = docker.containers[name]
    if mutation == 'privileged':
        item['HostConfig']['Privileged'] = True
    elif mutation == 'host-network':
        item['HostConfig']['NetworkMode'] = 'host'
    elif mutation == 'mount':
        item['Mounts'].append({'Type': 'bind', 'Source': '/'})
    elif mutation == 'publish':
        item['HostConfig']['PortBindings']['8080/tcp'][0]['HostIp'] = '0.0.0.0'
    elif mutation == 'image':
        item['Config']['Image'] = 'foreign-image'
    else:
        item['HostConfig']['Memory'] = 0
    with pytest.raises(ComputerError):
        await runtime.provision('alpha')


async def test_daemon_failure_never_mistaken_for_absent_resource(adapter):
    runtime, docker = adapter
    docker.unavailable = True
    with pytest.raises(ComputerError, match='availability'):
        await runtime.provision('alpha')
    assert all(c[1] == 'inspect' for c in docker.calls)


async def test_two_runtime_instances_serialize_same_bot_provision(adapter):
    first, docker = adapter
    second = DockerComputerRuntime(first.root, runner=docker)
    second._request = first._request
    await asyncio.gather(first.provision('alpha'), second.provision('alpha'))
    assert sum(c[:2] == ['container', 'create'] for c in docker.calls) == 1
    assert len(docker.volumes) == 1


async def test_close_stops_only_runtime_started_computers_and_refuses_new_work(adapter):
    runtime, docker = adapter
    await runtime.provision('alpha')
    await runtime.close()
    assert not (await runtime.status('alpha'))['running']
    assert len(docker.volumes) == 1
    with pytest.raises(ComputerError, match='closing'):
        await runtime.provision('beta')


async def test_invalid_limits_do_not_create_runtime(tmp_path):
    for args in ({'cpus': float('nan')}, {'memory_mb': 0}, {'pids': True}, {'image': '--privileged'}):
        with pytest.raises(ValueError):
            DockerComputerRuntime(tmp_path / 'not-created', **args)
    assert not (tmp_path / 'not-created').exists()


async def test_labelled_bind_backed_volume_is_not_a_private_home(adapter):
    runtime, docker = adapter
    await runtime.provision('alpha')
    name, _ = runtime._names('alpha')
    docker.volumes[name + '-home']['Options'] = {'type': 'none', 'device': '/', 'o': 'bind'}
    with pytest.raises(ComputerError, match='plain local'):
        await runtime.provision('alpha')


@pytest.fixture
def fake_docker_process(tmp_path, monkeypatch):
    import sys
    script = tmp_path / 'docker'
    script.write_text(f'#!{sys.executable}\n' + '''import pathlib, sys, time
if sys.argv[1] == 'overflow':
    sys.stdout.write('x' * 12000000)
else:
    time.sleep(2)
    pathlib.Path(sys.argv[1]).write_text('late')
''')
    script.chmod(0o700)
    monkeypatch.setenv('PATH', str(tmp_path) + os.pathsep + os.environ['PATH'])
    return tmp_path / 'late'


async def test_docker_output_limit_terminates_without_pipe_deadlock(fake_docker_process):
    before = time.monotonic()
    with pytest.raises(ComputerError, match='exceeded'):
        await docker_command(['overflow'])
    assert time.monotonic() - before < 4


async def test_docker_cancel_does_not_leave_delayed_mutation(fake_docker_process):
    pending = asyncio.create_task(docker_command([str(fake_docker_process)]))
    await asyncio.sleep(.1)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    await asyncio.sleep(2)
    assert not fake_docker_process.exists()


@pytest.mark.skipif(os.environ.get('DREAM_TEST_DOCKER_COMPUTER') != '1', reason='Explicit private Docker desktop acceptance')
async def test_real_desktop_private_home_controls_browser_and_restart(tmp_path):
    runtime = DockerComputerRuntime(tmp_path / 'real-computers')
    try:
        await runtime.provision('alpha')
        await runtime.provision('beta')
        for bot in ('alpha', 'beta'):
            image = await runtime.observe(bot)
            assert image.startswith(b'\x89PNG') and len(image) > 1000
        value = base64.b64encode(b'private alpha').decode()
        await runtime.files('alpha', 'write', 'proof.txt', value)
        assert (await runtime.files('alpha', 'read', 'proof.txt'))['data'] == value
        assert not (await runtime.files('beta', 'list'))['files']
        result = await runtime.execute('alpha', ['id', '-u'])
        assert result['stdout'].strip() == '1000'
        import httpx
        endpoint, admin = await runtime._endpoint('alpha')
        async with httpx.AsyncClient(trust_env=False) as client:
            assert (await client.get(endpoint + '/health')).status_code == 401
            malformed = await client.post(endpoint + '/actions', json=[], headers={'Authorization': 'Bearer ' + admin})
            assert malformed.status_code == 400
            viewer = await client.get(endpoint + '/vnc.html')
            assert viewer.status_code == 200 and 'rfb.js' in viewer.text
            assert (await client.get(endpoint + '/novnc/core/rfb.js')).status_code == 200
        with pytest.raises(ComputerError):
            await runtime.files('alpha', 'read', '../.browser-profile/Preferences')
        await runtime.execute('alpha', ['ln', '-s', '/etc/passwd', 'escape'])
        with pytest.raises(ComputerError):
            await runtime.files('alpha', 'read', 'escape')
        await runtime.execute('alpha', ['sh', '-c', 'mkdir -p /home/dream/.browser-profile; printf persisted > /home/dream/.browser-profile/dream-proof'])
        cap = await runtime.screen_session('alpha', control=True)
        import websockets
        socket = await websockets.connect(await runtime.screen_target('alpha', cap['capability']))
        assert (await asyncio.wait_for(socket.recv(), 3)).startswith(b'RFB ')
        with pytest.raises(ComputerError, match='human control'):
            await runtime.execute('alpha', ['true'])
        assert (await runtime.execute('alpha', ['true'], capability=cap['capability']))['code'] == 0
        await runtime.release_control('alpha')
        with pytest.raises(websockets.exceptions.ConnectionClosed):
            await asyncio.wait_for(socket.recv(), 3)
        with pytest.raises(ComputerError, match='revoked'):
            await runtime.validate_session('alpha', cap['capability'])
        # The Browser dock must raise Chromium above a real foreground terminal.
        await runtime.launch('alpha', 'terminal')
        terminal = None
        for _ in range(30):
            found = await runtime.execute('alpha', ['xdotool', 'search', '--onlyvisible', '--class', '^XTerm$'])
            if found['code'] == 0 and found['stdout'].strip():
                terminal = found['stdout'].splitlines()[-1]
                break
            await asyncio.sleep(.1)
        assert terminal is not None, 'Real xterm did not map a visible window'
        assert (await runtime.execute('alpha', ['xdotool', 'windowactivate', '--sync', terminal]))['code'] == 0
        assert (await runtime.execute('alpha', ['xdotool', 'getactivewindow']))['stdout'].strip() == terminal
        geometry = (await runtime.execute('alpha', ['xdotool', 'getwindowgeometry', '--shell', terminal]))['stdout']
        dragged = await runtime.execute('alpha', ['xdotool', 'mousemove', '--window', terminal, '80', '80',
            'keydown', 'Alt_L', 'mousedown', '1', 'mousemove_relative', '--', '-70', '70',
            'mouseup', '1', 'keyup', 'Alt_L'])
        assert dragged['code'] == 0
        assert (await runtime.execute('alpha', ['xdotool', 'getwindowgeometry', '--shell', terminal]))['stdout'] != geometry
        # Crossing a workspace edge while dragging hides Chromium on desktop 0.
        # Deterministically finish on desktop 1 to cover that native UI sequence.
        assert (await runtime.execute('alpha', ['xdotool', 'set_desktop', '1']))['code'] == 0
        assert (await runtime.execute('alpha', ['xdotool', 'get_desktop']))['stdout'].strip() == '1'
        hidden = await runtime.execute('alpha', ['xdotool', 'search', '--onlyvisible', '--class', '^chromium$'])
        assert hidden['code'] != 0 and not hidden['stdout'].strip()
        try:
            assert (await runtime.launch('alpha', 'browser'))['launched']
        except ComputerError:
            # Failure diagnostics contain only X window IDs/classes/process IDs.
            print('Active window:', await runtime.execute('alpha', ['xdotool', 'getactivewindow']))
            windows = await runtime.execute('alpha', ['xdotool', 'search', '--class', 'chromium'])
            print('All Chromium windows:', windows)
            print('Exact class:', await runtime.execute('alpha', ['xdotool', 'search', '--class', '^chromium$']))
            for window in windows['stdout'].splitlines():
                if window.isdigit():
                    print(await runtime.execute('alpha', ['xprop', '-id', window, 'WM_CLASS', '_NET_WM_WINDOW_TYPE', '_NET_WM_PID', '_NET_WM_DESKTOP']))
                    pid = (await runtime.execute('alpha', ['xdotool', 'getwindowpid', window]))['stdout'].strip()
                    if pid.isdigit():
                        print('Process:', await runtime.execute('alpha', ['cat', '/proc/' + pid + '/comm']))
                    print('Desktop:', await runtime.execute('alpha', ['xdotool', 'get_desktop_for_window', window]))
            raise
        active = (await runtime.execute('alpha', ['xdotool', 'getactivewindow']))['stdout'].strip()
        active_class = await runtime.execute('alpha', ['xprop', '-id', active, 'WM_CLASS'])
        assert '"chromium"' in active_class['stdout'].lower(), active_class
        pid = (await runtime.execute('alpha', ['xdotool', 'getwindowpid', active]))['stdout'].strip()
        assert (await runtime.execute('alpha', ['cat', '/proc/' + pid + '/comm']))['stdout'].strip() == 'chromium'
        assert (await runtime.execute('alpha', ['xdotool', 'get_desktop']))['stdout'].strip() == '0'
        # A real visible browser fixture; no public site or provider account is used.
        await runtime.files('alpha', 'write', 'fixture.html', base64.b64encode(
            b'<html><title>Dream computer fixture</title><body><button onclick="document.cookie=\'dream=alpha; Max-Age=3600\';this.textContent=\'Clicked\'">Press me</button><p id="cookie"></p><script>document.getElementById("cookie").textContent=document.cookie;</script></body></html>').decode())
        server = ['python3', '-c', 'import subprocess; subprocess.Popen(["python3","-m","http.server","8765","--bind","127.0.0.1"],start_new_session=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)']
        await runtime.execute('alpha', server)
        await runtime.browser('alpha', 'navigate', {'url': 'http://127.0.0.1:8765/fixture.html'})
        snap = await runtime.browser('alpha', 'snapshot')
        assert 'Dream computer fixture' in json.dumps(snap)
        button = next(element for element in snap['elements'] if element['role'] == 'button')
        acted = await runtime.browser('alpha', 'act', {'actions': [{'kind': 'click', 'ref': button['ref']}]})
        assert acted['completed'] == 1 and 'Clicked' in json.dumps(acted)
        screenshot = await runtime.observe('alpha')
        (tmp_path / 'browser.png').write_bytes(screenshot)
        if evidence := os.environ.get('DREAM_COMPUTER_EVIDENCE_DIR'):
            Path(evidence).mkdir(parents=True, exist_ok=True)
            (Path(evidence) / 'browser.png').write_bytes(screenshot)
        before = time.monotonic()
        with pytest.raises(ComputerError):
            await runtime.execute('alpha', ['python3', '-c', 'print("x" * 3000000)'])
        assert time.monotonic() - before < 4
        with pytest.raises(ComputerError):
            await runtime.execute('alpha', ['sleep', '5'], timeout=1)
        assert (await runtime.execute('alpha', ['true']))['code'] == 0
        pending = asyncio.create_task(runtime.execute('alpha', ['sh', '-c', 'sleep 2; printf bad > late-write']))
        await asyncio.sleep(.3)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        await asyncio.sleep(2)
        assert 'late-write' not in {item['name'] for item in (await runtime.files('alpha', 'list'))['files']}
        await runtime.stop('alpha')
        await runtime.provision('alpha')
        assert (await runtime.files('alpha', 'read', 'proof.txt'))['data'] == value
        result = await runtime.execute('alpha', ['cat', '/home/dream/.browser-profile/dream-proof'])
        assert result['stdout'] == 'persisted'
        await runtime.execute('alpha', server)
        await runtime.browser('alpha', 'navigate', {'url': 'http://127.0.0.1:8765/fixture.html'})
        assert 'dream=alpha' in json.dumps(await runtime.browser('alpha', 'snapshot'))
        with pytest.raises(ComputerError):
            await runtime.validate_session('alpha', cap['capability'])
    finally:
        await runtime.destroy('alpha', delete_home=True)
        await runtime.destroy('beta', delete_home=True)


async def test_legacy_browser_thread_limit_upgrades_without_restarting_or_losing_home(adapter):
    runtime, docker = adapter
    await runtime.provision('alpha')
    name, _ = runtime._names('alpha')
    home = docker.volumes[name + '-home']
    container = docker.containers[name]
    container['HostConfig']['PidsLimit'] = 256
    docker.calls.clear()
    await runtime.provision('alpha')
    assert container['HostConfig']['PidsLimit'] == 512
    assert docker.volumes[name + '-home'] is home
    assert container['State']['Running']
    assert ['container','update','--pids-limit','512',name] in docker.calls
    assert not any(call[:2] in [['container','stop'],['container','rm']] for call in docker.calls)


@pytest.mark.parametrize('failure', ['refused', 'unchanged', 'foreign'])
async def test_legacy_limit_upgrade_failure_never_restarts_or_destroys_home(adapter, failure):
    runtime, docker = adapter
    await runtime.provision('alpha')
    name, _ = runtime._names('alpha')
    container = docker.containers[name]
    container['HostConfig']['PidsLimit'] = 256
    if failure == 'foreign':
        container['Config']['Labels']['org.dream.owner'] = 'someone-else'
    original = runtime.runner
    async def fail(argv, **kwargs):
        if argv[:2] == ['container', 'update']:
            docker.calls.append(argv)
            return CommandResult(1, stderr=b'fixture denied') if failure == 'refused' else CommandResult(0)
        return await original(argv, **kwargs)
    runtime.runner = fail
    docker.calls.clear()
    with pytest.raises(ComputerError):
        await runtime.provision('alpha')
    assert name + '-home' in docker.volumes and container['State']['Running']
    assert not any(call[:2] in [['container','stop'],['container','rm']] for call in docker.calls)
    if failure == 'foreign':
        assert not any(call[:2] == ['container','update'] for call in docker.calls)


OLD_IMAGE = 'sha256:' + '1' * 64
NEW_IMAGE = 'sha256:' + '2' * 64


async def prepare_update(adapter):
    runtime, docker = adapter
    await runtime.provision('alpha')
    await runtime.stop('alpha')
    docker.images[runtime.image] = {'Id': NEW_IMAGE}
    docker.calls.clear()
    return runtime._names('alpha')[0]


async def test_stale_image_status_is_read_only_and_wake_does_not_replace(adapter):
    runtime, docker = adapter
    name = await prepare_update(adapter)
    assert (await runtime.status('alpha'))['image_update_available'] is True
    assert all(call[1] == 'inspect' for call in docker.calls)
    await runtime.provision('alpha')
    assert docker.containers[name]['Image'] == OLD_IMAGE
    assert not any(call[1] in ('rm', 'create') for call in docker.calls)


async def test_explicit_update_preserves_home_metadata_and_stays_stopped(adapter):
    runtime, docker = adapter
    name = await prepare_update(adapter)
    home = docker.volumes[name + '-home']
    token = runtime._metadata('alpha')['token']
    result = await runtime.update('alpha', expected_image_id=OLD_IMAGE, expected_available_image_id=NEW_IMAGE)
    assert result['updated'] and not result['running']
    assert docker.volumes[name + '-home'] is home
    assert runtime._metadata('alpha')['token'] == token
    assert runtime._metadata('alpha')['previous_image_id'] == OLD_IMAGE
    create = next(call for call in docker.calls if call[:2] == ['container', 'create'])
    assert create[-1] == NEW_IMAGE and create[create.index('--pull') + 1] == 'never'
    assert not any(call[1] in ('start', 'stop', 'pull') or call[:2] == ['volume', 'rm'] for call in docker.calls)
    assert not (await runtime.status('alpha'))['image_update_available']
    await runtime.provision('alpha')
    assert docker.containers[name]['Image'] == NEW_IMAGE


@pytest.mark.parametrize('invalid', ['running', 'foreign', 'foreign_home', 'missing_home', 'missing_image', 'tag_changed', 'container_changed'])
async def test_update_refuses_changed_or_unsafe_state_without_mutation(adapter, invalid):
    runtime, docker = adapter
    name = await prepare_update(adapter)
    if invalid == 'running': docker.containers[name]['State']['Running'] = True
    elif invalid == 'foreign': docker.containers[name]['Config']['Labels'] = {}
    elif invalid == 'foreign_home': docker.volumes[name + '-home']['Labels'] = {}
    elif invalid == 'missing_home': docker.volumes.pop(name + '-home')
    elif invalid == 'missing_image': docker.images.clear()
    elif invalid == 'tag_changed': docker.images[runtime.image]['Id'] = OLD_IMAGE
    else: docker.containers[name]['Image'] = NEW_IMAGE
    with pytest.raises(ComputerError):
        await runtime.update('alpha', expected_image_id=OLD_IMAGE, expected_available_image_id=NEW_IMAGE)
    assert all(call[1] == 'inspect' for call in docker.calls)
    assert not runtime._metadata('alpha').get('update_pending')


async def test_update_failure_is_durable_and_never_replayed_by_wake(adapter):
    runtime, docker = adapter
    name = await prepare_update(adapter)
    async def failing(argv, **kwargs):
        if argv[:2] == ['container', 'create']:
            return CommandResult(1, stderr=b'create failed')
        return await docker(argv, **kwargs)
    runtime.runner = failing
    with pytest.raises(ComputerError, match='did not finish'):
        await runtime.update('alpha', expected_image_id=OLD_IMAGE, expected_available_image_id=NEW_IMAGE)
    assert name not in docker.containers and name + '-home' in docker.volumes
    assert (await runtime.status('alpha'))['update_pending']
    docker.calls.clear()
    for method in (runtime.provision,):
        with pytest.raises(ComputerError, match='will not replay'):
            await method('alpha')
    with pytest.raises(ComputerError, match='no update was replayed'):
        await runtime.update('alpha', expected_image_id=OLD_IMAGE, expected_available_image_id=NEW_IMAGE)
    assert docker.calls == []


async def test_concurrent_updates_are_serialized_and_second_cannot_replay(adapter):
    runtime, docker = adapter
    await prepare_update(adapter)
    second = DockerComputerRuntime(runtime.root, runner=docker)
    results = await asyncio.gather(*(r.update('alpha', expected_image_id=OLD_IMAGE,
        expected_available_image_id=NEW_IMAGE) for r in (runtime, second)), return_exceptions=True)
    assert sum(isinstance(r, ComputerError) for r in results) == 1
    assert sum(call[:2] == ['container', 'rm'] for call in docker.calls) == 1
    assert sum(call[:2] == ['container', 'create'] for call in docker.calls) == 1


async def test_host_rechecks_busy_after_update_preflight_before_mutation(adapter):
    runtime, docker = adapter
    await prepare_update(adapter)
    def reject():
        raise ComputerError('Bot became busy')
    with pytest.raises(ComputerError, match='became busy'):
        await runtime.update('alpha', expected_image_id=OLD_IMAGE, expected_available_image_id=NEW_IMAGE, ready=reject)
    assert all(call[1] == 'inspect' for call in docker.calls)


async def test_update_is_pinned_if_tag_changes_after_confirmation(adapter):
    runtime, docker = adapter
    name = await prepare_update(adapter)
    async def retag(argv, **kwargs):
        if argv[:2] == ['container', 'rm']:
            docker.images[runtime.image] = {'Id': 'sha256:' + '3' * 64}
        return await docker(argv, **kwargs)
    runtime.runner = retag
    await runtime.update('alpha', expected_image_id=OLD_IMAGE, expected_available_image_id=NEW_IMAGE)
    assert docker.containers[name]['Image'] == NEW_IMAGE
    assert (await runtime.status('alpha'))['image_update_available']


async def test_cancelled_update_keeps_unknown_outcome_and_home(adapter):
    runtime, docker = adapter
    name = await prepare_update(adapter)
    removed = asyncio.Event()
    async def paused(argv, **kwargs):
        result = await docker(argv, **kwargs)
        if argv[:2] == ['container', 'rm']:
            removed.set()
            await asyncio.Event().wait()
        return result
    runtime.runner = paused
    task = asyncio.create_task(runtime.update('alpha', expected_image_id=OLD_IMAGE,
        expected_available_image_id=NEW_IMAGE))
    await removed.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert name + '-home' in docker.volumes
    assert runtime._metadata('alpha')['update_pending'] is True
    docker.calls.clear()
    with pytest.raises(ComputerError, match='will not replay'):
        await runtime.provision('alpha')
    assert not docker.calls


async def test_update_removal_failure_preserves_old_computer_and_blocks_replay(adapter):
    runtime, docker = adapter
    name = await prepare_update(adapter)
    original = docker.containers[name]
    mutations = []
    async def removal_fails(argv, **kwargs):
        if argv[1] != 'inspect':
            mutations.append(argv)
        if argv[:2] == ['container', 'rm']:
            return CommandResult(1, stderr=b'remove failed')
        return await docker(argv, **kwargs)
    runtime.runner = removal_fails
    with pytest.raises(ComputerError, match='did not finish'):
        await runtime.update('alpha', expected_image_id=OLD_IMAGE, expected_available_image_id=NEW_IMAGE)
    assert docker.containers[name] is original
    assert name + '-home' in docker.volumes
    assert mutations == [['container', 'rm', name]]
    assert (await runtime.status('alpha'))['update_pending'] is True
    with pytest.raises(ComputerError, match='will not replay'):
        await runtime.provision('alpha')
    assert mutations == [['container', 'rm', name]]


async def test_failed_replacement_verification_keeps_marker_and_never_starts(adapter):
    runtime, docker = adapter
    name = await prepare_update(adapter)
    async def incorrect_replacement(argv, **kwargs):
        result = await docker(argv, **kwargs)
        if argv[:2] == ['container', 'create']:
            docker.containers[name]['Image'] = 'sha256:' + '3' * 64
        return result
    runtime.runner = incorrect_replacement
    with pytest.raises(ComputerError, match='did not finish'):
        await runtime.update('alpha', expected_image_id=OLD_IMAGE, expected_available_image_id=NEW_IMAGE)
    assert runtime._metadata('alpha')['update_pending'] is True
    assert name + '-home' in docker.volumes
    assert not docker.containers[name]['State']['Running']
    assert not any(call[1] in ('start', 'stop', 'pull') for call in docker.calls)
    count = len(docker.calls)
    with pytest.raises(ComputerError, match='will not replay'):
        await runtime.provision('alpha')
    assert len(docker.calls) == count


async def test_protected_update_keeps_protected_home_and_gateway_contract(tmp_path):
    docker = Docker()
    runtime = DockerComputerRuntime(tmp_path / 'protected', runner=docker, protected=True)
    docker.images[runtime.image] = {'Id': OLD_IMAGE}
    async def request(bot_id, *args, **kwargs):
        await runtime._endpoint(bot_id)
        return {'protected': True, 'protected_protocol': 1, 'login_required': True, 'approved_origin': None}
    runtime._request = request
    name = await prepare_update((runtime, docker))
    token = runtime._metadata('alpha')['token']
    home = docker.volumes[name + '-home']
    await runtime.update('alpha', expected_image_id=OLD_IMAGE, expected_available_image_id=NEW_IMAGE)
    assert docker.volumes[name + '-home'] is home
    assert runtime._metadata('alpha')['token'] == token
    assert 'DREAM_COMPUTER_PROTECTED=1' in docker.containers[name]['Config']['Env']
    assert not docker.containers[name]['State']['Running']
    await runtime.provision('alpha')
    assert (await runtime.status('alpha'))['login_required'] is True


async def test_owner_observation_capability_never_enters_agent_request(tmp_path):
    # Kept from the removed protected-runtime tests (DREAM-731), on the ordinary runtime: the same request path.
    runtime = DockerComputerRuntime(tmp_path)
    calls = []
    async def request(*args, **kwargs):
        calls.append((args, kwargs))
        return b'fixture'
    runtime._request = request
    await runtime.observe('alpha')
    await runtime.observe('alpha', capability='owner-view')
    assert calls[0][1]['capability'] is None
    assert calls[1][1]['capability'] == 'owner-view'
