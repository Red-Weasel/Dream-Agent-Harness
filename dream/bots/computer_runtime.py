"""Private Docker computers for Bots (DREAM-305).

The host owns lifecycle and authorization; containers own only disposable desktop
processes and an independently labelled durable home. No host display, credential
folder, Docker socket or GPU is mounted. Image creation is an explicit operator
step. Docker's bridge permits outbound network access, including reachable LANs.
"""
from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import signal
import time
from typing import Awaitable, Callable
from urllib.parse import quote

import httpx

from ..core.run_state import atomic_write

IMAGE = 'dream-computer:1'
PROTECTED_IMAGE = 'dream-computer-protected:1'
MANAGED = 'dream-private-computer-v1'
BOT_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,95}')
MAX_RESPONSE = 10 * 1024 * 1024


class ComputerError(RuntimeError):
    """A safe user-facing failure; never contains Docker output or capability URLs."""


@dataclass(frozen=True)
class CommandResult:
    code: int
    stdout: bytes = b''
    stderr: bytes = b''


async def docker_command(argv: list[str], *, timeout: float = 30) -> CommandResult:
    """No shell interpolation. Bound time, pipe output and subprocess cleanup."""
    try:
        process = await asyncio.create_subprocess_exec(
            'docker', *argv, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, start_new_session=True,
        )
    except OSError as exc:
        raise ComputerError('Docker is unavailable. Install and start Docker to use bot computers.') from exc
    size = 0
    exceeded = False
    async def drain(stream):
        nonlocal size, exceeded
        data = bytearray()
        while chunk := await stream.read(65536):
            size += len(chunk)
            if size > MAX_RESPONSE:
                exceeded = True
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            else:
                data.extend(chunk)
        return bytes(data)
    async def communicate():
        stdout, stderr = await asyncio.gather(drain(process.stdout), drain(process.stderr))
        await process.wait()
        if exceeded:
            raise ComputerError('Docker response exceeded its limit.')
        return CommandResult(process.returncode, stdout, stderr)
    task = asyncio.create_task(communicate())
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout)
    except TimeoutError as exc:
        raise ComputerError('Docker operation timed out. Inspect the computer before retrying.') from exc
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(task, 2)
        if process.returncode is None or not process.stdout.at_eof() or not process.stderr.at_eof():
            process._transport.close()
        await process.wait()


class DockerComputerRuntime:
    """Async adapter; all identifiers map to names controlled by this installation.

    Public screen_session returns a short-lived capability, never an admin token.
    screen_target/viewer_target are INTERNAL targets for the owner-authenticated
    HTTP/WS proxy. The proxy must never accept an arbitrary upstream URL.
    """

    def __init__(self, root: Path, *, image: str | None = None,
                 runner: Callable[..., Awaitable[CommandResult]] = docker_command,
                 memory_mb: int = 2048, cpus: float = 2.0, pids: int = 512,
                 protected: bool = False):
        if type(protected) is not bool:
            raise ValueError('Protected browser mode must be boolean.')
        self.protected = protected
        image = image if image is not None else PROTECTED_IMAGE if protected else IMAGE
        if not isinstance(image, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/:@-]{0,255}', image):
            raise ValueError('Invalid computer image')
        if type(memory_mb) is not int or not 512 <= memory_mb <= 16384:
            raise ValueError('Computer memory must be 512–16384 MiB')
        if type(cpus) not in (int, float) or not math.isfinite(cpus) or not .25 <= cpus <= 16:
            raise ValueError('Computer CPUs must be 0.25–16')
        if type(pids) is not int or not 64 <= pids <= 1024:
            raise ValueError('Computer PID limit must be 64–1024')
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.root.is_symlink():
            raise ComputerError('Computer state directory must not be a symlink.')
        os.chmod(self.root, 0o700)
        # A stable root hash namespaces resources without revealing local paths.
        self.owner = hashlib.sha256(str(self.root.resolve()).encode()).hexdigest()[:24]
        self.image, self.runner = image, runner
        self.memory_mb, self.cpus, self.pids = memory_mb, cpus, pids
        self._started: set[str] = set()
        self._closing = False

    def _names(self, bot_id):
        if not isinstance(bot_id, str) or not BOT_ID.fullmatch(bot_id):
            raise ComputerError('Invalid bot identifier.')
        digest = hashlib.sha256(bot_id.encode()).hexdigest()[:24]
        return f'dream-computer-{self.owner[:12]}-{digest}', digest

    def _labels(self, bot_id):
        _, digest = self._names(bot_id)
        return {'org.dream.managed': MANAGED, 'org.dream.owner': self.owner, 'org.dream.bot': digest}

    @contextlib.asynccontextmanager
    async def _lock(self, bot_id):
        name, _ = self._names(bot_id)
        fd = os.open(self.root / (name + '.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            async with asyncio.timeout(35):
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        await asyncio.sleep(.05)
            yield
        except TimeoutError as exc:
            raise ComputerError('Computer is busy with another lifecycle operation.') from exc
        finally:
            os.close(fd)

    def _metadata(self, bot_id, *, create=False):
        name, _ = self._names(bot_id)
        path = self.root / (name + '.json')
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            if not create:
                raise ComputerError('Computer has not been provisioned.') from None
            result = {'token': secrets.token_urlsafe(48)}
            atomic_write(path, json.dumps(result))
            return result
        with os.fdopen(fd) as stream:
            try:
                result = json.loads(stream.read(4096))
            except (ValueError, UnicodeError):
                raise ComputerError('Computer state is damaged. Recovery is required.') from None
        if not isinstance(result, dict) or not isinstance(result.get('token'), str) or not re.fullmatch(r'[A-Za-z0-9_-]{48,100}', result['token']):
            raise ComputerError('Computer state is damaged. Recovery is required.')
        return result

    async def _command(self, argv, *, timeout=30):
        result = await self.runner(argv, timeout=timeout)
        if result.code:
            raise ComputerError('Docker operation failed. Check Docker availability and the computer image.')
        return result.stdout

    async def _inspect(self, kind, name):
        result = await self.runner([kind, 'inspect', name], timeout=15)
        if result.code:
            # Never interpret daemon/auth/network failure as "not found".
            if re.search(rb'no such (volume|container|image|object)', result.stderr.lower()):
                return None
            raise ComputerError('Docker could not inspect the computer. Check Docker availability.')
        try:
            values = json.loads(result.stdout)
            if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], dict):
                raise ValueError()
            return values[0]
        except (ValueError, TypeError):
            raise ComputerError('Docker returned invalid computer metadata.') from None

    def _owned(self, resource, bot_id, *, container=False):
        labels = resource.get('Config', {}).get('Labels') if container else resource.get('Labels')
        if not isinstance(labels, dict) or any(labels.get(k) != v for k, v in self._labels(bot_id).items()):
            raise ComputerError('Refusing a Docker resource that is not owned by this bot.')
        if not container and (resource.get('Driver') != 'local' or resource.get('Options')):
            raise ComputerError('Computer home must be a plain local Docker volume.')

    def _check_container(self, resource, bot_id, token):
        self._owned(resource, bot_id, container=True)
        config, host = resource.get('Config', {}), resource.get('HostConfig', {})
        name, _ = self._names(bot_id)
        mounts = resource.get('Mounts', [])
        homes = [m for m in mounts if m.get('Type') == 'volume' and m.get('Name') == name + '-home' and m.get('Destination') == '/home/dream']
        env = config.get('Env') or []
        metadata = self._metadata(bot_id)
        pinned_ids = [metadata.get('image_id')]
        if metadata.get('update_pending'):
            pinned_ids.append(metadata.get('previous_image_id'))
        image_matches = config.get('Image') == self.image or (
            any(isinstance(pinned, str) and config.get('Image') == pinned
                and resource.get('Image') == pinned for pinned in pinned_ids))
        if (not image_matches or config.get('User') != '1000:1000'
            or host.get('ReadonlyRootfs') is not True or host.get('Privileged') is not False
            or host.get('NetworkMode') != 'bridge' or host.get('Devices') or host.get('DeviceRequests')
            or host.get('CapAdd') or host.get('Binds') or host.get('VolumesFrom')
            or any(host.get(field) not in ('', None, 'private')
                   for field in ('PidMode', 'IpcMode', 'UTSMode', 'CgroupnsMode'))
            or host.get('UsernsMode') not in ('', None)
            or set(host.get('CapDrop') or []) != {'ALL'}
            or set(host.get('SecurityOpt') or []) != {'no-new-privileges'}
            or len(homes) != 1 or len(mounts) != 1
            or 'DREAM_COMPUTER_TOKEN=' + token not in env):
            raise ComputerError('Existing computer configuration does not match the private-computer contract.')
        expected_protected = ['DREAM_COMPUTER_PROTECTED=1'] if self.protected else []
        if [value for value in env if value.startswith('DREAM_COMPUTER_PROTECTED=')] != expected_protected:
            raise ComputerError('Existing computer does not match its browser protection mode.')
        if (host.get('Memory') != self.memory_mb * 1024 * 1024
            or host.get('MemorySwap') != self.memory_mb * 1024 * 1024
            or host.get('NanoCpus') != int(self.cpus * 1_000_000_000)
            or host.get('PidsLimit') not in ({256, 512} if self.pids == 512 else {self.pids})):
            raise ComputerError('Existing computer resource limits do not match its configuration.')
        binds = host.get('PortBindings') or {}
        if set(binds) != {'8080/tcp'} or any(b.get('HostIp') != '127.0.0.1' for b in binds['8080/tcp']):
            raise ComputerError('Computer gateway must be published only on loopback.')

    async def _create_container(self, bot_id, name, metadata, *, image_ref=None):
        labels = [item for k, v in self._labels(bot_id).items() for item in ('--label', f'{k}={v}')]
        await self._command([
            'container', 'create', '--pull', 'never', '--name', name, '--hostname', name,
            *labels, '--user', '1000:1000', '--init', '--read-only',
            '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
            '--memory', f'{self.memory_mb}m', '--memory-swap', f'{self.memory_mb}m',
            '--cpus', str(self.cpus), '--pids-limit', str(self.pids),
            '--shm-size', '256m', '--tmpfs', '/tmp:rw,nosuid,nodev,size=268435456,mode=1777',
            '--network', 'bridge', '--ipc', 'private', '--cgroupns', 'private',
            '--publish', '127.0.0.1::8080',
            '--mount', f'type=volume,src={name}-home,dst=/home/dream',
            '--env', 'DREAM_COMPUTER_TOKEN=' + metadata['token'],
            *(['--env', 'DREAM_COMPUTER_PROTECTED=1'] if self.protected else []),
            '--log-driver', 'local', '--log-opt', 'max-size=10m', '--log-opt', 'max-file=2',
            image_ref or self.image,
        ])

    async def provision(self, bot_id):
        if self._closing:
            raise ComputerError('Computer runtime is closing.')
        self._names(bot_id)
        # Register before the first await, so close() also waits for in-flight
        # creation and stops a container whose start races with shutdown.
        self._started.add(bot_id)
        async with self._lock(bot_id):
            if self._closing:
                raise ComputerError('Computer runtime is closing.')
            name, _ = self._names(bot_id)
            metadata = self._metadata(bot_id, create=True)
            if metadata.get('update_pending'):
                raise ComputerError('Computer update was interrupted. Home is preserved; inspect the stopped computer before recovery. Wake will not replay the update.')
            volume = await self._inspect('volume', name + '-home')
            if volume:
                self._owned(volume, bot_id)
            else:
                labels = [item for k, v in self._labels(bot_id).items() for item in ('--label', f'{k}={v}')]
                await self._command(['volume', 'create', *labels, name + '-home'])
            container = await self._inspect('container', name)
            if container:
                self._check_container(container, bot_id, metadata['token'])
                # Browser threads count toward cgroup pids. Upgrade the older bound
                # in place, after ownership/isolation checks; never restart a desktop.
                if self.pids == 512 and container['HostConfig']['PidsLimit'] == 256:
                    await self._command(['container', 'update', '--pids-limit', '512', name])
                    container = await self._inspect('container', name)
                    if container is None:
                        raise ComputerError('Computer disappeared while updating its process limit.')
                    self._check_container(container, bot_id, metadata['token'])
                    if container['HostConfig']['PidsLimit'] != self.pids:
                        raise ComputerError('Computer process limit could not be updated.')
            else:
                if await self._inspect('image', self.image) is None:
                    raise ComputerError(f'Computer image is missing. Build {self.image} from dream/bots/computer_image first.')
                await self._create_container(bot_id, name, metadata)
            if not container or not container.get('State', {}).get('Running'):
                await self._command(['container', 'start', name])
            self._started.add(bot_id)
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            if self._closing:
                raise ComputerError('Computer runtime is closing.')
            try:
                health = await self._request(bot_id, 'GET', '/health', timeout=2)
            except ComputerError:
                await asyncio.sleep(.25)
                continue
            self._check_health(health)
            return health
        raise ComputerError('Computer did not become ready. Inspect or restart the computer.')

    async def status(self, bot_id):
        name, _ = self._names(bot_id)
        container = await self._inspect('container', name)
        if not container:
            return {'running': False, 'exists': False,
                    'update_pending': self.registered(bot_id) and bool(self._metadata(bot_id).get('update_pending'))}
        self._check_container(container, bot_id, self._metadata(bot_id)['token'])
        result = {'running': bool(container.get('State', {}).get('Running')), 'exists': True}
        image = await self._inspect('image', self.image)
        current_id, available_id = container.get('Image'), image.get('Id') if image else None
        result.update(image_id=current_id, available_image_id=available_id,
                      image_update_available=(current_id != available_id) if current_id and available_id else None,
                      update_pending=bool(self._metadata(bot_id).get('update_pending')))
        if self.protected and result['running']:
            health = await self._request(bot_id, 'GET', '/health', timeout=2)
            self._check_health(health)
            result.update({key: health[key] for key in ('login_required', 'approved_origin')})
        return result

    async def update(self, bot_id, *, expected_image_id, expected_available_image_id, ready=None):
        """Replace an explicitly confirmed stopped computer, preserving its home.

        Pending metadata blocks Wake after an uncertain Docker outcome. There is
        no implicit retry, image pull, start or deletion of the durable volume.
        """
        if not all(isinstance(value, str) and re.fullmatch(r'sha256:[0-9a-f]{64}', value)
                   for value in (expected_image_id, expected_available_image_id)):
            raise ComputerError('Refresh the computer before confirming its image update.')
        async with self._lock(bot_id):
            if self._closing:
                raise ComputerError('Computer runtime is closing.')
            name, _ = self._names(bot_id)
            metadata = self._metadata(bot_id)
            if metadata.get('update_pending'):
                raise ComputerError('Previous update outcome needs inspection. Home is preserved; no update was replayed.')
            container = await self._inspect('container', name)
            if container is None:
                raise ComputerError('Computer no longer exists. Refresh before updating.')
            self._check_container(container, bot_id, metadata['token'])
            state = container.get('State', {})
            if state.get('Running') is not False or state.get('Paused') or state.get('Restarting'):
                raise ComputerError('Stop the computer before updating its image.')
            volume = await self._inspect('volume', name + '-home')
            if volume is None:
                raise ComputerError('Computer home is missing. Recovery is required before updating.')
            self._owned(volume, bot_id)
            image = await self._inspect('image', self.image)
            if image is None:
                raise ComputerError('Computer image is missing. Build it explicitly before updating.')
            if container.get('Image') != expected_image_id or image.get('Id') != expected_available_image_id:
                raise ComputerError('Computer image changed. Refresh before confirming an update.')
            if ready is not None:
                ready()
            if expected_image_id == expected_available_image_id:
                return {'updated': False, 'running': False, 'exists': True}
            metadata.update(previous_image_id=expected_image_id, image_id=expected_available_image_id,
                            update_pending=True)
            path = self.root / (name + '.json')
            atomic_write(path, json.dumps(metadata))
            try:
                # No force: Docker also refuses removal if an external actor starts it.
                await self._command(['container', 'rm', name])
                await self._create_container(bot_id, name, metadata, image_ref=expected_available_image_id)
                replacement = await self._inspect('container', name)
                if replacement is None:
                    raise ComputerError('Replacement computer is missing.')
                self._check_container(replacement, bot_id, metadata['token'])
                if replacement.get('Image') != expected_available_image_id or replacement.get('State', {}).get('Running') is not False:
                    raise ComputerError('Replacement computer could not be verified as stopped.')
                metadata.pop('update_pending')
                atomic_write(path, json.dumps(metadata))
            except Exception as exc:
                raise ComputerError('Computer update did not finish. Home is preserved; inspect the container before recovery. Nothing was restarted or replayed.') from exc
            self._started.discard(bot_id)
            return {'updated': True, 'running': False, 'exists': True,
                    'image_id': expected_available_image_id, 'available_image_id': expected_available_image_id,
                    'image_update_available': False, 'update_pending': False}

    def _check_health(self, health):
        if self.protected and (not isinstance(health, dict) or health.get('protected') is not True
                or type(health.get('protected_protocol')) is not int or health.get('protected_protocol') != 1
                or type(health.get('login_required')) is not bool
                or not (health.get('approved_origin') is None or isinstance(health.get('approved_origin'), str))):
            raise ComputerError('This image does not support protected login. Rebuild the computer image before using Protected browser.')

    async def complete_login(self, bot_id, capability, origin):
        if not self.protected:
            raise ComputerError('Choose Protected browser before completing a protected sign-in.')
        return await self._request(bot_id, 'POST', '/protected/complete',
                                   {'capability': capability, 'origin': origin})

    def registered(self, bot_id):
        """Local registration only; deleting a never-used bot needs no Docker daemon."""
        name, _ = self._names(bot_id)
        return (self.root / (name + '.json')).exists()

    async def reconnect(self, bot_id):
        return await self.provision(bot_id)

    async def _endpoint(self, bot_id):
        name, _ = self._names(bot_id)
        metadata = self._metadata(bot_id)
        resource = await self._inspect('container', name)
        if not resource:
            raise ComputerError('Computer is not running. Start it first.')
        self._check_container(resource, bot_id, metadata['token'])
        if not resource.get('State', {}).get('Running'):
            raise ComputerError('Computer is stopped. Start it first.')
        try:
            binding = resource['NetworkSettings']['Ports']['8080/tcp']
            if len(binding) != 1 or binding[0]['HostIp'] != '127.0.0.1':
                raise ValueError()
            port = int(binding[0]['HostPort'])
            if not 1024 <= port <= 65535:
                raise ValueError()
        except (KeyError, TypeError, ValueError):
            raise ComputerError('Computer has no valid private gateway.') from None
        return f'http://127.0.0.1:{port}', metadata['token']

    async def _request(self, bot_id, method, path, data=None, *, timeout=35, raw=False, capability=None):
        endpoint, token = await self._endpoint(bot_id)
        headers = {'Authorization': 'Bearer ' + token, 'Accept-Encoding': 'identity'}
        if capability is not None:
            if not isinstance(capability, str) or not re.fullmatch(r'[A-Za-z0-9_-]{20,512}', capability):
                raise ComputerError('Invalid computer viewing session.')
            headers['X-Dream-Control-Capability'] = capability
        try:
            async with asyncio.timeout(timeout + 2):
                async with httpx.AsyncClient(trust_env=False, timeout=timeout) as client:
                    async with client.stream(method, endpoint + path,
                        headers=headers, json=data) as response:
                        if response.headers.get('Content-Encoding', '').strip().lower() not in ('', 'identity'):
                            raise ComputerError('Compressed computer responses are not accepted.')
                        body = bytearray()
                        async for chunk in response.aiter_raw():
                            body.extend(chunk)
                            if len(body) > MAX_RESPONSE:
                                raise ComputerError('Computer response exceeded its limit.')
                        if response.status_code == 409:
                            if self.protected:
                                raise ComputerError('Protected browser is paused or the page changed. Take control and finish sign-in again before continuing.')
                            raise ComputerError('Release human control before the bot acts.')
                        if response.status_code in (401, 403):
                            raise ComputerError('Computer session expired or was revoked.')
                        if response.status_code >= 400:
                            raise ComputerError('Computer operation failed. Inspect state before retrying.')
                        return bytes(body) if raw else json.loads(body)
        except (httpx.HTTPError, TimeoutError, ValueError) as exc:
            raise ComputerError('Computer gateway is unavailable. Inspect state before retrying.') from exc

    async def screen_session(self, bot_id, control=False):
        result = await self._request(bot_id, 'POST', '/session', {'control': control})
        return {'capability': result['token'], 'control': result['control'],
                'expires_in': result['expiresIn'], 'width': result['width'], 'height': result['height']}

    async def validate_session(self, bot_id, token, control=False):
        return await self._request(bot_id, 'POST', '/validate', {'token': token, 'control': control})

    async def release_control(self, bot_id):
        return await self._request(bot_id, 'DELETE', '/session', {})

    async def revoke_session(self, bot_id, token):
        return await self._request(bot_id, 'DELETE', '/session', {'token': token})

    async def screen_target(self, bot_id, token):
        await self.validate_session(bot_id, token)
        endpoint, _ = await self._endpoint(bot_id)
        return endpoint.replace('http:', 'ws:', 1) + '/screen?token=' + quote(token, safe='')

    async def viewer_target(self, bot_id, token):
        await self.validate_session(bot_id, token)
        endpoint, _ = await self._endpoint(bot_id)
        return endpoint + '/vnc.html?token=' + quote(token, safe='')

    async def observe(self, bot_id, capability=None):
        return await self._request(bot_id, 'GET', '/observe', raw=True, capability=capability)

    async def actions(self, bot_id, actions, capability=None):
        if not isinstance(actions, list) or not 1 <= len(actions) <= 24:
            raise ComputerError('Expected 1–24 computer actions.')
        normalized = []
        for action in actions:
            if not isinstance(action, dict):
                raise ComputerError('Invalid computer action.')
            item = dict(action)
            item['kind'] = item.pop('type', item.get('kind'))
            if item['kind'] == 'text':
                item['kind'] = 'type'
            if item['kind'] == 'click' and ('x' in item or 'y' in item):
                normalized.append({'kind': 'move', 'x': item.pop('x', None), 'y': item.pop('y', None)})
            normalized.append(item)
        if len(normalized) > 24:
            raise ComputerError('Too many computer action steps.')
        return await self._request(bot_id, 'POST', '/actions', {'actions': normalized, 'capability': capability})

    async def execute(self, bot_id, argv, timeout=30, capability=None):
        if type(timeout) is not int or not 1 <= timeout <= 120:
            raise ComputerError('Command timeout must be 1–120 seconds.')
        return await self._request(bot_id, 'POST', '/execute',
            {'argv': argv, 'timeout': timeout, 'capability': capability}, timeout=timeout + 5)

    async def files(self, bot_id, operation, path='', data=None, capability=None):
        return await self._request(bot_id, 'POST', '/files',
            {'operation': operation, 'path': path, 'data': data, 'capability': capability})

    async def browser(self, bot_id, command, args=None, capability=None):
        return await self._request(bot_id, 'POST', '/browser',
            {'command': command, 'args': args or {}, 'capability': capability})

    async def launch(self, bot_id, app, capability=None):
        if app not in ('browser', 'terminal', 'files'):
            raise ComputerError('Unknown computer app.')
        # Detached desktop apps outlive the HTTP request. Fixed argv only.
        return await self._request(bot_id, 'POST', '/launch', {'app': app, 'capability': capability})

    async def stop(self, bot_id):
        async with self._lock(bot_id):
            name, _ = self._names(bot_id)
            container = await self._inspect('container', name)
            if container:
                self._check_container(container, bot_id, self._metadata(bot_id)['token'])
                if container.get('State', {}).get('Running'):
                    with contextlib.suppress(ComputerError):
                        await self._request(bot_id, 'DELETE', '/session', {'all': True}, timeout=2)
                await self._command(['container', 'stop', '--time', '15', name], timeout=25)
            self._started.discard(bot_id)

    async def destroy(self, bot_id, *, delete_home=False):
        """Delete only verified owned resources; home survives unless explicitly requested."""
        async with self._lock(bot_id):
            name, _ = self._names(bot_id)
            container = await self._inspect('container', name)
            if container:
                self._check_container(container, bot_id, self._metadata(bot_id)['token'])
                await self._command(['container', 'stop', '--time', '15', name], timeout=25)
                await self._command(['container', 'rm', name])
            if delete_home:
                volume = await self._inspect('volume', name + '-home')
                if volume:
                    self._owned(volume, bot_id)
                    await self._command(['volume', 'rm', name + '-home'])
                (self.root / (name + '.json')).unlink(missing_ok=True)
            self._started.discard(bot_id)

    async def close(self):
        self._closing = True
        results = await asyncio.gather(*(self.stop(bot) for bot in tuple(self._started)), return_exceptions=True)
        if any(isinstance(result, BaseException) for result in results):
            raise ComputerError('One or more computers could not be stopped; their homes are preserved.')
