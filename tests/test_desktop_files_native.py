"""DREAM-690: ten test files hold desktop-window tests that need the system Python's GTK bindings. Under Dream's own
Python they are skipped, nothing else ran them, and seven had been failing unseen. This runs those files under the
system Python on a private Broadway display (no window ever reaches the owner's screen) in every suite run."""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ElementTree

import pytest

FILES = ('test_desktop_terminal_folder_picker.py', 'test_desktop_design.py', 'test_bots_desktop.py',
         'test_native_connection_recovery_409.py', 'test_frontier_desktop.py', 'test_desktop_browser.py',
         'test_preview_markup_native.py', 'test_load_screen_card.py', 'test_desktop_preview_native.py',
         'test_companion_upgrade_ui.py')
# DREAM-693: the only skips allowed are the acceptance tests that are off unless asked for by name. A skip for a
# missing binding or a missing display means the desktop tests did not run, and that fails this test.
OPT_IN = re.compile(r'Explicit private |Set DREAM_[A-Z0-9_]+=1 ')
SYSTEM_PYTHON = Path('/usr/bin/python3')


def system_python_matches():
    if not SYSTEM_PYTHON.exists() or not Path('/usr/bin/broadwayd').exists():
        return False
    probe = subprocess.run([str(SYSTEM_PYTHON), '-c',
                            'import sys, gi; gi.require_version("Gtk", "3.0"); print("%d.%d" % sys.version_info[:2])'],
                           capture_output=True, text=True, timeout=30)
    return probe.returncode == 0 and probe.stdout.strip() == '%d.%d' % sys.version_info[:2]


@pytest.mark.skipif(not system_python_matches(),
                    reason="needs broadwayd and a system Python of this version with the GTK bindings")
def test_the_desktop_window_tests_pass_under_the_system_python():
    root = Path(__file__).resolve().parents[1]
    packages = Path(sys.prefix) / 'lib' / ('python%d.%d' % sys.version_info[:2]) / 'site-packages'
    with tempfile.TemporaryDirectory(prefix='dream-desktop-tests-') as runtime:
        env = dict(os.environ, XDG_RUNTIME_DIR=runtime, GDK_BACKEND='broadway', BROADWAY_DISPLAY=':33',
                   NO_AT_BRIDGE='1', PYTHONDONTWRITEBYTECODE='1', PYTHONPATH=os.pathsep.join((str(root), str(packages))))
        env.pop('DISPLAY', None)
        env.pop('WAYLAND_DISPLAY', None)
        results = Path(runtime) / 'results.xml'
        with open(Path(runtime) / 'display.log', 'w+') as log:
            display = subprocess.Popen(['/usr/bin/broadwayd', '--unixsocket', runtime + '/http.socket', ':33'],
                                       env=env, stdout=log, stderr=log)
            try:
                for _ in range(100):
                    if display.poll() is not None:
                        log.seek(0)
                        raise AssertionError(log.read())
                    if Path(runtime, 'broadway34.socket').exists():
                        break
                    time.sleep(.02)
                result = subprocess.run([str(SYSTEM_PYTHON), '-m', 'pytest', '-q', *('tests/' + name for name in FILES),
                                         '-p', 'no:randomly', '-p', 'no:cacheprovider', '--tb=short', '-rs',
                                         '--junitxml', str(results)],
                                        cwd=root, env=env, capture_output=True, text=True, timeout=900)
            finally:
                display.terminate()
                display.wait(timeout=5)
        report = result.stdout + result.stderr
        assert result.returncode == 0, report[-6000:]                   # any failure or error in the child fails here
        cases = list(ElementTree.parse(results).getroot().iter('testcase'))
    ran, skipped = {}, []
    for case in cases:
        name = (case.get('classname') or '').split('.')
        file = (name[1] if len(name) > 1 and name[0] == 'tests' else name[0]) + '.py'
        skip = case.find('skipped')
        if skip is not None:
            skipped.append((file, case.get('name'), skip.get('message') or ''))
        elif case.find('failure') is None and case.find('error') is None:
            ran[file] = ran.get(file, 0) + 1
    unexpected = [entry for entry in skipped if not OPT_IN.search(entry[2])]
    assert not unexpected, unexpected                                   # the desktop tests ran; they were not skipped
    assert all(ran.get(name, 0) >= 1 for name in FILES), {name: ran.get(name, 0) for name in FILES}
    assert sum(ran.values()) >= 90, ran                                 # 97 on 2026-11-20
