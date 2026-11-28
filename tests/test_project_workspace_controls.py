"""Capability facts and explicit reconciliation against CPU browser fixtures."""
from playwright.async_api import expect
from test_studio_controls import READ_ONLY_STARTUP_CALLS, controls, open_controls  # noqa: F401


async def open_coordination(page, url):
    await open_controls(page, url)
    await page.locator('#dc-diagnostics > summary').click()
    await expect(page.locator('#dc-coordination')).to_be_visible()


async def test_capabilities_unknown_and_explicit_request_reconciliation(controls):
    _, page, api, url, errors = controls
    api.runtime['capabilities'] = {
        'vision': {'known': True, 'value': False, 'source': 'fixture'},
        'tool_calling': {'known': True, 'value': True, 'source': 'fixture'},
        'configured': {'max_parallel': 4}, 'warnings': [],
    }
    api.runtime['coordination'] = {
        'enabled': True, 'state': 'uncertain', 'request_id': 'fixture-request',
        'waiting': 1, 'can_reconcile': True,
    }
    calls = []
    expected = {'action': 'reconcile_local_request', 'request_id': 'fixture-request', 'confirmed_idle': True}

    async def reconcile(route):
        payload = route.request.post_data_json
        if payload in READ_ONLY_STARTUP_CALLS:
            await route.fallback()
            return
        assert payload == expected
        calls.append(payload)
        api.runtime['coordination'] = {'enabled': True, 'state': 'idle', 'can_reconcile': False}
        await route.fulfill(json={'ok': True, 'result': api.runtime['coordination']})

    await page.route('**/api/control', reconcile)
    await open_coordination(page, url)
    facts = page.locator('#dc-capability-facts')
    for label, value in [
        ('Context tokens', 'Unknown unreported'), ('Image input', 'Unsupported fixture'),
        ('Tool calling', 'Supported fixture'),
    ]:
        fact = facts.get_by_text(label, exact=True).locator('xpath=following-sibling::dd[1]')
        await expect(fact).to_have_text(value)
    status = page.locator('#dc-coordination-status')
    submit = page.locator('#dc-reconcile-submit')
    await expect(status).to_contain_text('request fixture-request')
    await expect(status).to_contain_text('uncertain')
    await expect(submit).to_be_disabled()
    assert api.calls == READ_ONLY_STARTUP_CALLS and calls == []
    await page.locator('#dc-reconcile-confirm').check()
    await expect(submit).to_be_enabled()
    await submit.click()
    await expect(status).to_contain_text('idle')
    await expect(page.locator('#dc-reconcile-form')).to_be_hidden()
    assert calls == [expected]
    assert api.calls == READ_ONLY_STARTUP_CALLS and errors == []


async def test_reconcile_confirmation_does_not_carry_to_different_request(controls):
    _, page, api, url, errors = controls
    api.runtime['coordination'] = {
        'enabled': True, 'state': 'uncertain', 'request_id': 'first', 'can_reconcile': True,
    }
    await open_coordination(page, url)
    status = page.locator('#dc-coordination-status')
    confirm = page.locator('#dc-reconcile-confirm')
    submit = page.locator('#dc-reconcile-submit')
    await expect(status).to_contain_text('request first')
    await confirm.check()
    await expect(submit).to_be_enabled()
    api.runtime['coordination']['request_id'] = 'second'
    await page.get_by_role('button', name='Refresh controls').click()
    await expect(status).to_contain_text('request second')
    await expect(confirm).not_to_be_checked()
    await expect(submit).to_be_disabled()
    assert api.calls == READ_ONLY_STARTUP_CALLS and errors == []
