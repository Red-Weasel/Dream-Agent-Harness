"""Owner-only sign-in controls use the one Bots page server."""
import asyncio
import httpx
import pytest

from dream.bots.server import BotsServer


class SignIn:
    def __init__(self):
        self.calls = []

    async def start(self, provider, method=None):
        self.calls.append((provider, method))
        return {"mode": "device-code", "login_id": "fixture-login", "url": "https://auth.example.test", "code": "TEST"}

    def status(self, key):
        return {"state": "connected", "provider": "codex"}

    async def close(self):
        self.calls.append("closed")


async def test_signin_requires_owner_token_and_refreshes_readiness():
    server = BotsServer(state_provider=lambda: {}, on_act=lambda _: {})
    manager = SignIn()
    server.signin = manager
    refreshed = []
    async def refresh():
        refreshed.append(True)
    server.refresh_auth = refresh
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://127.0.0.1:12345") as client:
        action = {"type": "signin-start", "p": {"engine": "codex", "method": "device"}}
        assert (await client.post("/api/act", json=action)).status_code == 401
        assert manager.calls == []
        headers = {"X-Dream-Token": server.token}
        response = await client.post("/api/act", json=action, headers=headers)
        assert response.status_code == 200 and response.json()["code"] == "TEST"
        assert manager.calls == [("codex", "device")]
        response = await client.post("/api/act", json={"type": "signin-status", "p": {"id": "fixture-login"}}, headers=headers)
        assert response.json()["state"] == "connected" and refreshed == [True]
    await server.stop()
    assert manager.calls[-1] == "closed"


async def test_signout_waits_for_delete_before_refreshing_readiness():
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    class PendingSignOut(SignIn):
        async def sign_out(self, provider):
            calls.append(("deleting", provider))
            entered.set()
            await release.wait()
            calls.append("deleted")

    server = BotsServer(state_provider=lambda: {}, on_act=lambda _: {})
    server.signin = PendingSignOut()
    async def refresh():
        calls.append("refreshed")
    server.refresh_auth = refresh
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://127.0.0.1:12345") as client:
        action = {"type": "signout", "p": {"engine": "codex"}}
        assert (await client.post("/api/act", json=action)).status_code == 401
        assert calls == []
        request = asyncio.create_task(client.post("/api/act", json=action, headers={"X-Dream-Token": server.token}))
        await asyncio.wait_for(entered.wait(), 1)
        assert calls == [("deleting", "codex")] and not request.done()
        release.set()
        response = await asyncio.wait_for(request, 1)
        assert response.status_code == 200
        assert calls == [("deleting", "codex"), "deleted", "refreshed"]
    await server.stop()
