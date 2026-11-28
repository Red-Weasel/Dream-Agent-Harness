"""Damaged credentials are absent, finite and never deleted during passive reads."""
import json
from dataclasses import replace

import pytest

from dream.core.signin.store import Credential, KeyringStore, dump, parse


VALID = Credential('gemini', 'fixture-access', 'fixture-refresh', 123.0, project='fixture-project')


@pytest.mark.parametrize('expiry', [float('nan'), float('inf'), -float('inf'), 10 ** 400])
def test_corrupted_expiry_is_absent_instead_of_fresh_or_crashing(expiry):
    data = json.loads(dump(VALID))
    data['expires_at'] = expiry
    assert parse('gemini', json.dumps(data)) is None


@pytest.mark.parametrize('expiry', [float('nan'), float('inf'), -float('inf')])
def test_invalid_expiry_cannot_be_serialized_for_persistence(expiry):
    with pytest.raises(ValueError):
        dump(replace(VALID, expires_at=expiry))


def test_credential_under_wrong_provider_name_is_not_adopted():
    assert parse('codex', dump(VALID)) is None


def test_provider_api_base_round_trips_and_legacy_entries_remain_usable():
    credential = Credential('copilot', 'service-access', 'github-refresh-envelope', 123.0,
                            api_base='https://api.individual.githubcopilot.com')
    assert parse('copilot', dump(credential)) == credential
    legacy = json.loads(dump(VALID))
    legacy.pop('api_base', None)
    assert parse('gemini', json.dumps(legacy)) == VALID


@pytest.mark.parametrize('endpoint', [False, {}, '', 'http://api.example',
    'https://user:secret@api.example', 'https://api.example?token=secret',
    'https://api.example#secret', 'https://api.example:bad', 'https://api.example/\nsecret'])
def test_damaged_provider_api_base_is_not_adopted(endpoint):
    data = json.loads(dump(VALID))
    data['api_base'] = endpoint
    assert parse('gemini', json.dumps(data)) is None


def test_passive_damaged_read_does_not_delete_concurrent_new_signin(monkeypatch):
    class Ring:
        value = '{invalid'
        deletes = 0
        def get_password(self, service, username):
            result = self.value
            self.value = dump(VALID)  # Another process completes sign-in after this read.
            return result
        def delete_password(self, *args):
            self.deletes += 1
            self.value = None
    ring = Ring()
    store = KeyringStore()
    monkeypatch.setattr(store, '_ring', lambda: ring)
    assert store.read('gemini') is None
    assert ring.deletes == 0
    assert parse('gemini', ring.value) == VALID


@pytest.mark.parametrize('expiry', [float('nan'), float('inf'), -1, 0, 10 ** 400],
                         ids=['nan', 'infinity', 'negative', 'zero', 'overflow'])
def test_chatgpt_token_response_cannot_create_invalid_expiry(expiry):
    import base64
    from dream.core.signin.openai import ChatGPTFlow
    from dream.core.signin.oauth import SignInFailed
    claims = {'https://api.openai.com/auth': {'chatgpt_account_id': 'fixture-account'}}
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')
    with pytest.raises(SignInFailed, match='incomplete'):
        ChatGPTFlow()._credential({'access_token':'header.' + encoded + '.signature',
                                  'refresh_token':'fixture-refresh', 'expires_in':expiry})
