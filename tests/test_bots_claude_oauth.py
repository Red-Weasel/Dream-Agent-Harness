"""Actual Bots click -> fictional Authorize -> real loopback callback -> stored sign-in.

The browser's fictional HTTPS authorization origin is routed to the local OAuth
fixture. Only provider endpoints and the OS keyring are faked; BotsServer,
SignIn, ClaudeFlow, PKCE verification, callbacks and readiness are real.
No real account, password, cloud endpoint, model or owner keyring is accessed.
"""
import html
import json
import sys
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
from playwright.async_api import expect
from starlette.responses import HTMLResponse
from starlette.routing import Route

from dream.bots.engines import sign_in_state
from dream.core import signin
from dream.core.signin import store as signin_store
from dream.core.signin.claude import ClaudeFlow, CLIENT_ID, SCOPE
from dream.core.signin.manager import SignIn
from signin_fakes import FakeSubscriptionOAuthServer, challenge_of, free_port, loopback_only_transport, port_is_free
from test_bots_host import setup  # noqa: F401
from test_bots_look import browser  # noqa: F401
from test_bots_live import live  # noqa: F401


AUTH_ORIGIN = "https://claude-oauth.fixture.invalid"


class ClickOAuthServer(FakeSubscriptionOAuthServer):
    def __init__(self):
        super().__init__()
        self.approvals = 0
        self.app.routes.append(Route("/claude/approve", self._approve, methods=["GET"]))

    async def _claude_authorize(self, request):
        params = request.query_params
        assert params["client_id"] == CLIENT_ID and params["scope"] == SCOPE
        assert params["response_type"] == "code" and params["code"] == "true"
        assert params["code_challenge_method"] == "S256"
        assert challenge_of(params["state"]) == params["code_challenge"]
        self._record(request, params.keys())
        fields = "".join(f'<input type="hidden" name="{html.escape(key, quote=True)}" '
                         f'value="{html.escape(value, quote=True)}">' for key, value in params.items())
        return HTMLResponse('<!doctype html><title>Fictional Claude authorization</title>'
                            '<h1>Authorize the fixture connection</h1>'
                            '<form action="/claude/approve" method="get">' + fields +
                            '<button type="submit">Authorize</button></form>')

    async def _approve(self, request):
        self.approvals += 1
        return await super()._claude_authorize(request)


async def test_claude_first_click_authorize_connects_without_paste(live, monkeypatch):
    page = live
    entries = {}
    backend = type("FixtureKeyring", (), {"__module__": "keyring.backends.kwallet"})()
    ring = SimpleNamespace(get_keyring=lambda: backend,
        get_password=lambda service, user: entries.get((service, user)),
        set_password=lambda service, user, value: entries.__setitem__((service, user), value),
        delete_password=lambda service, user: entries.pop((service, user), None))
    monkeypatch.setitem(sys.modules, "keyring", ring)
    monkeypatch.setattr(signin_store, "default_store", signin_store.KeyringStore)
    provider = await ClickOAuthServer().start()
    callback_port = free_port()
    flow = ClaudeFlow(provider.claude_endpoints(callback_port, authorize=AUTH_ORIGIN + "/claude/authorize"))
    original_flow_for = signin.flow_for
    monkeypatch.setattr(signin, "flow_for", lambda key: flow if key == "anthropic" else original_flow_for(key))
    page.setup.engines._sign_in = sign_in_state
    page.setup.server.refresh_auth = page.setup.host.refresh_auth
    from dream.core.copilot_catalog import Catalog
    monkeypatch.setattr(page.setup.engines, '_copilot_catalog', Catalog())
    await page.setup.host.refresh_auth()
    page.push()
    forbidden = []
    try:
        async with httpx.AsyncClient(transport=loopback_only_transport(), trust_env=False) as client:
            async def provider_routes(route):
                request = route.request
                parts = urlsplit(request.url)
                if parts.hostname == "claude-oauth.fixture.invalid":
                    response = await client.get(provider.base + parts.path + ("?" + parts.query if parts.query else ""))
                    await route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)
                elif parts.hostname in {"localhost", "127.0.0.1", "::1"} and parts.port == callback_port:
                    await route.continue_()  # Actual browser navigation into ClaudeFlow's callback listener.
                else:
                    forbidden.append(parts.hostname)
                    await route.abort()
            await page.context.route("**/*", provider_routes)
            await page.get_by_role("button", name="Settings", exact=True).click()
            await page.get_by_role("button", name="Models", exact=True).click()
            assert page.setup.server.signin is None
            async with page.expect_popup() as opening:
                await page.get_by_role("button", name="Sign in to Claude", exact=True).click()
            popup = await opening.value
            await expect(popup.get_by_role("button", name="Authorize", exact=True)).to_be_visible()
            assert isinstance(page.setup.server.signin, SignIn)
            assert entries == {} and provider.approvals == 0
            await expect(page.get_by_role("group", name="Claude sign-in")).to_contain_text("automatically")
            await popup.get_by_role("button", name="Authorize", exact=True).click()
            await expect(popup.locator("body")).to_contain_text("return to Dream")
            await expect(page.get_by_role("button", name="Sign out of Claude", exact=True)).to_be_visible(timeout=8000)
            await expect(page.get_by_role("group", name="Claude sign-in")).to_contain_text("Connected to Claude")
            assert provider.approvals == 1 and len(provider.exchanges) == 1
            assert provider.exchanges[0]["redirect_uri"] == f"http://localhost:{callback_port}/callback"
            assert signin_store.KeyringStore().read("anthropic") is not None
            saved = json.loads(entries[("dream", "signin:anthropic")])
            assert saved["provider"] == "anthropic" and saved["type"] == "oauth"
            assert page.setup.engines.ready("claude") == (True, "")
            assert not any(action["type"] == "signin-submit" for action in page.actions)
            assert sum(action["type"] == "signin-start" for action in page.actions) == 1
            assert port_is_free(callback_port) and not flow._logins
            assert not forbidden
            await popup.close()
            await page.context.unroute("**/*", provider_routes)
    finally:
        if page.setup.server.signin is not None:
            await page.setup.server.signin.close()
        await provider.stop()
