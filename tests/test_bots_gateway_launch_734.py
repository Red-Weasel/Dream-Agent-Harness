"""DREAM-734: a bot that reopens its browser is told so, also when several windows return."""
import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import types

import pytest


IMAGE = Path(__file__).parents[1] / 'dream/bots/computer_image'
NORMAL = '_NET_WM_WINDOW_TYPE(ATOM) = _NET_WM_WINDOW_TYPE_NORMAL'
UTILITY = '_NET_WM_WINDOW_TYPE(ATOM) = _NET_WM_WINDOW_TYPE_UTILITY'


class Request:
    async def json(self):
        return {'app': 'browser'}


class Desktop:
    """A fake X desktop: windows in stacking order (front last) and one focused window."""

    def __init__(self):
        self.windows, self.stack, self.active = {}, [], 'desk'
        self.clock, self.events, self.launches, self.activations = 0.0, [], 0, []
        self.grants_focus = True
        self.on_launch = lambda: None

    def open(self, window, kind=NORMAL, pid='101', focus=True):
        self.windows[window] = {'kind': kind, 'pid': pid}
        self.stack.append(window)
        if focus:
            self.active = window

    def focus(self, window):
        self.stack.remove(window)
        self.stack.append(window)
        self.active = window

    def close_all(self):
        self.windows.clear()
        self.stack.clear()
        self.active = 'desk'

    def after(self, seconds, action, *args):
        self.events.append((self.clock + seconds, action, args))

    async def sleep(self, seconds):
        self.clock = round(self.clock + seconds, 3)
        due = sorted((event for event in self.events if event[0] <= self.clock), key=lambda event: event[0])
        self.events = [event for event in self.events if event[0] > self.clock]
        for _, action, args in due:
            action(*args)

    async def launch(self, request, argv):
        assert argv == ['/opt/dream-computer/launch-browser.sh']
        self.launches += 1
        self.on_launch()

    async def run(self, argv, **kwargs):
        code, output = 0, ''
        if argv[:2] == ['xdotool', 'search']:
            output, code = '\n'.join(self.stack), 0 if self.stack else 1
        elif argv[0] == 'xprop':
            output = self.windows[argv[2]]['kind']
        elif argv[1] == 'getwindowpid':
            output = self.windows[argv[2]]['pid']
        elif argv[1] == 'get_desktop_for_window':
            output = '0'
        elif argv[1] == 'set_desktop':
            self.activations.append((argv[-1], list(self.stack), self.clock))
            if self.grants_focus:
                self.focus(argv[-1])
        elif argv[1] == 'getactivewindow':
            output = self.active
        return {'code': code, 'stdout': output.encode(), 'stderr': b''}


@pytest.fixture
def desktop(monkeypatch, tmp_path):
    try:
        import aiohttp  # noqa: F401  Installed in the computer image, not for Dream itself.
    except ImportError:
        # launch() needs only these names; serving HTTP is not under test.
        web = types.SimpleNamespace(
            middleware=lambda handler: handler,
            json_response=lambda data: types.SimpleNamespace(body=json.dumps(data).encode()),
            HTTPForbidden=type('HTTPForbidden', (Exception,), {}))
        monkeypatch.setitem(sys.modules, 'aiohttp', types.SimpleNamespace(web=web, WSMsgType=None))
    spec = importlib.util.spec_from_file_location('gateway_launch_734', IMAGE / 'gateway.py')
    gateway = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gateway)
    fake = Desktop()
    for pid, name in {'101': b'brave', '102': b'python3'}.items():
        (tmp_path / pid).mkdir()
        (tmp_path / pid / 'comm').write_bytes(name)

    async def allowed(_data):
        pass

    class Clock:
        """Stands in for asyncio inside the gateway: only sleeping is simulated."""
        sleep = staticmethod(fake.sleep)

        def __getattr__(self, name):
            return getattr(asyncio, name)

    monkeypatch.delenv('DREAM_COMPUTER_BROWSER', raising=False)
    monkeypatch.setattr(gateway, 'PROTECTED', False)
    monkeypatch.setattr(gateway, 'check_mutation', allowed)
    monkeypatch.setattr(gateway, 'launch_desktop_process', fake.launch)
    monkeypatch.setattr(gateway, 'run', fake.run)
    monkeypatch.setattr(gateway, 'asyncio', Clock())
    monkeypatch.setattr(gateway, 'Path', lambda root, pid, leaf: tmp_path / pid / leaf)
    fake.gateway = gateway
    return fake


async def launched(desktop):
    response = await desktop.gateway.launch(Request())
    return json.loads(response.body)


async def test_restored_session_with_four_windows_reports_launched(desktop):
    # Each restored window takes the focus as it appears; the browser then brings
    # the one that was in front last time forward again.
    def restore():
        for delay, window in ((.45, '11'), (.55, '12'), (.65, '13'), (.75, '14')):
            desktop.after(delay, desktop.open, window)
        desktop.after(.8, desktop.focus, '12')
    desktop.on_launch = restore
    assert await launched(desktop) == {'launched': True}
    assert desktop.launches == 1
    window, stack, clock = desktop.activations[0]
    assert sorted(stack) == ['11', '12', '13', '14'], 'activated before every window was back'
    assert clock >= 1.2, 'the windows had not stayed the same for half a second'
    assert len(desktop.activations) == 1 and window == desktop.active == '12'


async def test_window_arriving_after_activation_does_not_fail_the_launch(desktop):
    desktop.on_launch = lambda: desktop.after(.3, desktop.open, '11')
    grant = desktop.focus

    def activate_then_lose(window):
        grant(window)
        if len(desktop.activations) == 1:
            desktop.open('12')  # A window that comes back late takes the focus.
    desktop.focus = activate_then_lose
    assert await launched(desktop) == {'launched': True}
    assert [entry[0] for entry in desktop.activations] == ['11', '12']
    assert desktop.active == '12'


async def test_running_browser_is_brought_forward_without_relaunch_or_wait(desktop):
    desktop.open('11')
    desktop.open('12')
    desktop.open('20', kind=UTILITY)
    desktop.open('30', pid='102')  # Another program using the browser's window class.
    desktop.active = 'desk'
    assert await launched(desktop) == {'launched': True}
    assert desktop.launches == 0 and desktop.clock == 0
    assert [entry[0] for entry in desktop.activations] == ['12']


async def test_browser_that_never_opens_a_window_is_still_a_failure(desktop):
    desktop.open('20', kind=UTILITY, focus=False)
    with pytest.raises(OSError, match='No normal browser window'):
        await launched(desktop)
    assert desktop.launches == 1 and not desktop.activations
    assert 2.9 <= desktop.clock <= 3.1


async def test_browser_that_dies_right_after_opening_is_still_a_failure(desktop):
    def crash():
        desktop.after(.3, desktop.open, '11')
        desktop.after(.5, desktop.close_all)
    desktop.on_launch = crash
    with pytest.raises(OSError, match='No normal browser window'):
        await launched(desktop)
    assert not desktop.activations


async def test_focus_that_never_reaches_the_browser_is_still_a_failure(desktop):
    desktop.open('11', focus=False)
    desktop.grants_focus = False  # For example a modal dialog keeps it.
    with pytest.raises(OSError, match='Browser did not become active'):
        await launched(desktop)
    assert [entry[0] for entry in desktop.activations] == ['11', '11', '11']
    assert desktop.launches == 0
