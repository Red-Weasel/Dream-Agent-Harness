"""Owner/session boundary and handoff races, independent of Docker availability."""
import asyncio
from types import SimpleNamespace

import httpx
import pytest

from dream.bots.computers import Computers, ComputerConflict
from dream.bots.server import BotsServer


class Store:
    def get(self, name):
        if name != "alpha":
            raise KeyError(name)
        return SimpleNamespace(id=name)


class Runtime:
    def __init__(self):
        self.caps = {}
        self.calls = []
        self.wait = None
        self.next_cap = 0

    async def screen_session(self, bot, control=False):
        if self.wait is not None:
            await self.wait.wait()
        cap = f"cap-{self.next_cap}"
        self.next_cap += 1
        self.caps[cap] = control
        return {"capability": cap, "control": control, "expires_in": 60, "width": 1280, "height": 800}

    def validate_session(self, bot, cap, control=False):
        if cap not in self.caps or control and not self.caps[cap]:
            raise ValueError("Session expired or control is required.")
        return {"valid": True, "control": self.caps[cap]}

    async def release_control(self, bot):
        self.caps = {key: value for key, value in self.caps.items() if not value}

    async def execute(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return {"code": 0, "stdout": "fixture", "stderr": ""}

    async def observe(self, bot):
        return b"fixture-png"

    async def close(self):
        self.caps.clear()


async def test_view_never_grants_input_and_release_revokes_control():
    runtime = Runtime()
    service = Computers(Store(), runtime, busy=lambda _: False)
    view = await service.action("alpha", {"op": "session"})
    with pytest.raises(ValueError, match="control"):
        await service.action("alpha", {"op": "execute", "command": "echo fixture", **view})
    assert not runtime.calls
    control = await service.action("alpha", {"op": "session", "control": True})
    assert service.controlled("alpha")
    output = await service.action("alpha", {"op": "execute", "command": "echo fixture", **control})
    assert output["exit_code"] == 0 and output["stdout"] == "fixture"
    await service.action("alpha", {"op": "release", "capability": control["capability"]})
    assert not service.controlled("alpha")
    with pytest.raises(ValueError):
        await service.action("alpha", {"op": "execute", "command": "echo again", **control})
    assert len(runtime.calls) == 1
    assert await service.screen("alpha", view["capability"]) == b"fixture-png"


async def test_takeover_refuses_busy_and_fences_during_provisioning():
    runtime = Runtime()
    busy = True
    service = Computers(Store(), runtime, busy=lambda _: busy)
    with pytest.raises(ComputerConflict):
        await service.action("alpha", {"op": "session", "control": True})
    busy = False
    runtime.wait = asyncio.Event()
    task = asyncio.create_task(service.action("alpha", {"op": "session", "control": True}))
    await asyncio.sleep(0)
    assert service.controlled("alpha")
    busy = True
    runtime.wait.set()
    with pytest.raises(ComputerConflict):
        await task
    assert not service.controlled("alpha") and not runtime.caps


async def test_explicit_owner_release_recovers_lost_browser_control_without_old_capability():
    runtime = Runtime()
    service = Computers(Store(), runtime, busy=lambda _: False)
    old = await service.action('alpha', {'op': 'session', 'control': True})
    assert service.controlled('alpha')
    # A crashed tab cannot send end_session or give the new page its secret.
    await service.action('alpha', {'op': 'release_all'})
    assert not service.controlled('alpha')
    with pytest.raises(ValueError):
        runtime.validate_session('alpha', old['capability'], control=True)
    assert (await service.action('alpha', {'op': 'session', 'control': True}))['control']


async def test_delayed_old_release_cannot_clear_new_control_lease():
    class Delayed(Runtime):
        def __init__(self):
            super().__init__()
            self.revoked, self.resume = asyncio.Event(), asyncio.Event()
            self.first = True

        async def release_control(self, bot):
            await super().release_control(bot)
            if self.first:
                self.first = False
                self.revoked.set()
                await self.resume.wait()

    runtime = Delayed()
    service = Computers(Store(), runtime, busy=lambda _: False)
    old = await service.action('alpha', {'op': 'session', 'control': True})
    releasing = asyncio.create_task(service.action('alpha', {'op': 'release', 'capability': old['capability']}))
    await runtime.revoked.wait()
    recover = asyncio.create_task(service.action('alpha', {'op': 'release_all'}))
    await asyncio.sleep(0)
    if recover.done():
        # The reproduced unsafe ordering: B exists before delayed A returns.
        new = await service.action('alpha', {'op': 'session', 'control': True})
        runtime.resume.set()
        await releasing
    else:
        # Serialized transition: A finishes, then recovery, then B.
        runtime.resume.set()
        await releasing
        await recover
        new = await service.action('alpha', {'op': 'session', 'control': True})
    assert runtime.validate_session('alpha', new['capability'], control=True)['valid']
    assert service.controlled('alpha')
    await recover


async def test_unknown_bot_never_reaches_runtime():
    runtime = Runtime()
    service = Computers(Store(), runtime, busy=lambda _: False)
    with pytest.raises(ValueError, match="no longer exists"):
        await service.action("../other", {"op": "session", "control": True})
    assert not runtime.caps


async def test_http_screen_and_commands_require_owner_token_and_same_origin():
    runtime = Runtime()
    server = BotsServer(state_provider=lambda: {})
    server.port = 8123
    server.computers = Computers(Store(), runtime, busy=lambda _: False)
    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8123") as client:
        response = await client.post("/api/computer/alpha", json={"op": "session"})
        assert response.status_code == 401
        auth = {"X-Dream-Token": server.token}
        response = await client.post("/api/computer/alpha", json={"op": "session"}, headers=auth)
        assert response.status_code == 200
        cap = response.json()["capability"]
        screen = f"/api/computer/alpha/screen?capability={cap}"
        assert (await client.get(screen)).status_code == 401
        response = await client.get(screen, headers=auth)
        assert response.content == b"fixture-png" and response.headers["cache-control"] == "no-store"
        response = await client.post("/api/computer/alpha", json={"op": "session", "control": True},
                                     headers={**auth, "Origin": "https://other.invalid"})
        assert response.status_code == 403
        response = await client.post("/api/computer/alpha", json={"op": "execute", "capability": cap,
                                                                               "command": "echo fixture"}, headers=auth)
        assert response.status_code == 400 and not runtime.calls


async def test_full_viewer_requires_owner_and_current_capability_and_uses_fixed_proxy():
    runtime = Runtime()
    server = BotsServer(state_provider=lambda: {})
    server.port = 8123
    server.computers = Computers(Store(), runtime, busy=lambda _: False)
    cap = (await runtime.screen_session('alpha'))['capability']
    path = f'/api/computer/alpha/view/{cap}/'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url='http://127.0.0.1:8123') as client:
        assert (await client.get(path)).status_code == 401
        response = await client.get(path, params={'token': server.token})
        assert response.status_code == 200 and '/api/computer/alpha/ws?' in response.text
        assert 'import("/novnc/core/rfb.js")' in response.text
        assert '/novnc/' not in response.text.split('import(')[0]
        assert '127.0.0.1:' not in response.text
        assert "default-src 'none'" in response.headers['content-security-policy']
        assert "frame-ancestors 'none'" not in response.headers['content-security-policy']
        assert "frame-ancestors 'self'" in response.headers['content-security-policy']
        assert response.headers['referrer-policy'] == 'no-referrer'
        index = await client.get('/')
        assert "frame-ancestors 'none'" in index.headers['content-security-policy']
        response = await client.get(path, params={'token': server.token}, headers={'Origin': 'https://other.invalid'})
        assert response.status_code == 401
        runtime.caps.clear()
        assert (await client.get(path, params={'token': server.token})).status_code == 403


class UpdateRuntime(Runtime):
    async def update(self, bot, *, ready, **kwargs):
        self.calls.append((bot, kwargs))
        if self.wait is not None:
            await self.wait.wait()
        ready()
        return {'updated': True, 'running': False, 'exists': True}


def update_payload(**changes):
    return {'op': 'update', 'expected_revision': 0,
            'expected_image_id': 'sha256:' + '1' * 64,
            'expected_available_image_id': 'sha256:' + '2' * 64,
            'acknowledge_disposable_state': True, **changes}


@pytest.mark.parametrize('blocker', ['busy', 'control', 'taking', 'revision', 'acknowledgment'])
async def test_owner_update_refuses_busy_stale_or_unconfirmed_request(blocker):
    runtime = UpdateRuntime()
    service = Computers(Store(), runtime, busy=lambda _: blocker == 'busy')
    if blocker == 'control':
        await service.action('alpha', {'op': 'session', 'control': True})
    if blocker == 'taking':
        service._taking.add('alpha')
    payload = update_payload()
    if blocker == 'revision': payload['expected_revision'] = 1
    if blocker == 'acknowledgment': payload['acknowledge_disposable_state'] = False
    with pytest.raises(ValueError):
        await service.action('alpha', payload)
    assert not runtime.calls


async def test_owner_update_fences_agent_and_rechecks_busy_before_removal():
    runtime = UpdateRuntime()
    runtime.wait = asyncio.Event()
    busy = False
    service = Computers(Store(), runtime, busy=lambda _: busy)
    task = asyncio.create_task(service.action('alpha', update_payload()))
    await asyncio.sleep(0)
    assert service.controlled('alpha')
    busy = True
    runtime.wait.set()
    with pytest.raises(ComputerConflict, match='state changed'):
        await task
    assert not service.controlled('alpha')


async def test_owner_update_returns_current_mode_and_releases_fence():
    runtime = UpdateRuntime()
    service = Computers(Store(), runtime, busy=lambda _: False)
    result = await service.action('alpha', update_payload())
    assert result == {'updated': True, 'running': False, 'exists': True, 'mode': 'normal', 'mode_revision': 0}
    assert not service.controlled('alpha')
    assert runtime.calls[0][1]['expected_image_id'] == update_payload()['expected_image_id']
