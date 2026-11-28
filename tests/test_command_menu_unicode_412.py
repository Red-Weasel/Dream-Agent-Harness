import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from dream.core.invocations import expand_invocation
from dream.gui.server import StudioServer


@pytest.mark.asyncio
@pytest.mark.parametrize('name', ['café', "two words", "owner's tool", r'back\slash'])
async def test_skill_menu_invocation_round_trips_to_real_parser(monkeypatch, name):
    from dream.tools import installed_skill_tools
    from dream.skills import loader
    from dream import plugins

    skill = SimpleNamespace(name=name, description='A skill', root=Path('/fixture'))
    monkeypatch.setattr(installed_skill_tools, 'installed', lambda: [skill])
    monkeypatch.setattr(loader, 'load_body', lambda _: 'Instructions')
    monkeypatch.setattr(plugins, 'loaded', lambda: [])
    fake_server = SimpleNamespace(_authorized=lambda _: True)
    response = await StudioServer._commands(fake_server, None)
    commands = json.loads(response.body)['commands']
    insert = next(c['insert'] for c in commands if c.get('kind') == 'skill')
    prompt = expand_invocation(insert + 'perform task')
    assert f'owner explicitly invoked the enabled skill {name}.' in prompt
    assert prompt.endswith('perform task')
