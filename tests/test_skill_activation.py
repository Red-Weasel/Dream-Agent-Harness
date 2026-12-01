"""Live skill eligibility changes neither tool policy nor another session."""
import httpx
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette

from dream import config
from dream.gui.skill_routes import routes
from dream.skills import loader
from dream.skills.activation import SkillSelection
from dream.tools import installed_skill_tools as ist
from dream.tools.context import bind_context
from test_skill_loader import _skill


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    root = tmp_path / 'catalog'
    _skill(root, 'writing', 'Write clearly')
    _skill(root, 'review', 'Review code')
    monkeypatch.setenv('DREAM_SKILL_DIRS', str(root))
    monkeypatch.setattr(ist, '_CACHE', None)
    return ist.inventory(refresh=True)


def test_a_new_session_starts_with_every_enabled_skill_active(catalog, monkeypatch):
    assert SkillSelection.for_new_session(catalog).snapshot(catalog)['names'] == ['review', 'writing']
    # DREAM-818: a presets file left on disk by an earlier Dream narrows nothing.
    saved = config.DATA_DIR / 'config' / 'presets.json'
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_text('{"active": "Legal", "presets": {"Legal": {"skills": ["writing"]}}}')
    assert SkillSelection.for_new_session(catalog).snapshot(catalog)['names'] == ['review', 'writing']
    monkeypatch.setattr(loader, 'enabled', lambda s: s.name != 'review')   # a skill switched off is not active
    assert SkillSelection.for_new_session(catalog).snapshot(catalog)['names'] == ['writing']


def test_apply_is_session_owned_atomic_and_revision_guarded(catalog, monkeypatch):
    one, two = SkillSelection(), SkillSelection()
    initial = one.revision
    result = one.apply(['writing'], initial, catalog, 'session-1')
    assert result['names'] == ['writing'] and result['session_id'] == 'session-1'
    assert two.snapshot(catalog)['names'] == []
    with pytest.raises(ValueError, match='changed'):
        one.apply([], initial, catalog)
    for invalid in (['missing'], ['writing', None], 'writing'):
        with pytest.raises(ValueError):
            one.apply(invalid, one.revision, catalog)
        assert one.snapshot(catalog)['names'] == ['writing']
    monkeypatch.setattr(loader, 'enabled', lambda s: s.name != 'review')
    with pytest.raises(ValueError, match='disabled'):
        one.apply(['review'], one.revision, catalog)


def test_installed_and_skill_lookup_follow_bound_session_not_other_engine(catalog):
    a = SimpleNamespace(bot=None, skill_selection=SkillSelection(['writing']))
    b = SimpleNamespace(bot=None, skill_selection=SkillSelection(['review']))
    bot = SimpleNamespace(bot=object(), bot_skills=[catalog[0]], skill_selection=SkillSelection())
    with bind_context(a):
        assert [s.name for s in ist.installed()] == ['writing']
        assert any('writing' in line for line in ist.index_lines())
        assert any('writing' in line for line in ist.description_index()[0])
        assert ist._by_name('review') is None
        with bind_context(b):
            assert [s.name for s in ist.installed()] == ['review']
        assert [s.name for s in ist.installed()] == ['writing']
    with bind_context(bot):
        assert ist.installed() == [catalog[0]]


def test_private_override_is_information_and_unrelated_collision_still_warns(tmp_path):
    private, original, collision = config.DATA_DIR / 'skills', tmp_path / 'original', tmp_path / 'collision'
    _skill(private, 'handoff', 'Edited')
    _skill(original, 'handoff', 'Original')
    _skill(original, 'other', 'First')
    _skill(collision, 'other', 'Second')
    notes = []
    found, warnings = loader.discover([private, original, collision], aliases=notes)
    assert notes == ['Using your edited handoff skill']
    assert len(warnings) == 1 and "'other'" in warnings[0]
    assert next(s for s in found if s.name == 'handoff').description == 'Edited'
    assert (original / 'handoff/SKILL.md').is_file()


async def test_selection_route_auth_origin_size_idle_failure_and_no_false_ack(catalog):
    selection = SkillSelection()
    seen = []
    class Server:
        def _authorized(self, request):
            return request.headers.get('x-dream-token') == 'fixture'
        def _on_control(self, body):
            seen.append(body)
            if body['action'] == 'skill_selection_apply':
                raise ValueError('Wait until the current turn finishes.')
            return selection.snapshot(catalog, 'session-1')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=Starlette(routes=routes(Server()))), base_url='http://testserver') as client:
        assert (await client.get('/api/skill-selection')).status_code == 401
        client.headers['x-dream-token'] = 'fixture'
        assert (await client.get('/api/skill-selection')).json()['names'] == []
        assert (await client.post('/api/skill-selection', headers={'origin': 'https://other.test'}, json={})).status_code == 403
        assert (await client.post('/api/skill-selection', content='x' * 32769)).status_code == 413
        reply = await client.post('/api/skill-selection', json={'names': ['writing'], 'revision': selection.revision})
        assert reply.status_code == 400 and 'current turn' in reply.json()['error']
        assert selection.names == frozenset()
        assert seen[-1]['action'] == 'skill_selection_apply'
