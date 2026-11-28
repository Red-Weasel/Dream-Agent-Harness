"""DREAM-440: Dream's suggestions follow each provider's last returned list; Grok notices don't hide its list."""
from dream.core import model_picker, native_model_catalog as native


async def test_last_live_list_becomes_the_suggestion_list(monkeypatch):
    async def live(provider, force=False):
        return {'provider': 'anthropic', 'transport': 'native', 'state': 'ready', 'models': [
            {'id': 'fable', 'label': 'Fable 9', 'efforts': ['low', 'high'],
             'catalog_source': 'native_cli:claude_sdk_metadata'},
            {'id': 'claude-old', 'label': 'Old', 'efforts': [], 'catalog_source': 'bundled'}]}

    async def down(provider, force=False):
        return {'provider': 'anthropic', 'transport': 'native', 'state': 'unavailable', 'models': [],
                'error': 'offline'}

    monkeypatch.setattr(native, 'discover_native_models', live)
    await model_picker.discover('anthropic', 'native')
    monkeypatch.setattr(native, 'discover_native_models', down)
    result = await model_picker.discover('anthropic', 'native')
    assert result['state'] == 'unavailable' and result['models'] == []
    assert [(row['id'], row['label'], row['efforts']) for row in result['fallback']] == [
        ('fable', 'Fable 9', ['low', 'high'])]
    assert result['fallback'][0]['catalog_source'] == 'remembered' and result['fallback'][0]['seen']
    # Another transport keeps its own suggestions.
    assert 'fable' not in [row['id'] for row in model_picker.known_models('anthropic', 'shared')]


def test_bundled_claude_list_has_fable_5_2_and_haiku_5_5():
    ids = [row['id'] for row in model_picker.known_models('anthropic', 'native')]
    assert ids[:2] == ['claude-opus-5-5', 'claude-fable-5-2'] and 'claude-haiku-5-5' in ids


def test_grok_notice_before_the_list_is_skipped():
    output = ("Refreshing sign-in...\nYou are logged in with grok.com.\n\nDefault model: grok-4.7\n\n"
              "Available models:\n  * grok-4.7 (default)\n  - grok-4.6\n")
    assert [row['id'] for row in native.parse_grok_models(output)] == ['grok-4.7', 'grok-4.6']
