"""DREAM-689: the desktop window tests of test_crash_log.py need the system Python's GTK bindings. Under Dream's own
Python they are skipped, and they broke unseen. This runs the whole file under the system Python, with a root of its
own so nothing of the owner's is read or written, and fails if any of it fails."""
import os
from pathlib import Path
import re
import subprocess

import pytest

NEEDS = 'System GTK/VTE/WebKit bindings required'
WINDOW_TESTS = ('test_a_clean_quit_leaves_a_dated_line', 'test_a_hung_window_still_dies_on_sigterm_and_leaves_the_stuck_stack',
                'test_each_session_is_started_with_its_own_crash_file',
                'test_two_launches_in_the_same_second_get_a_crash_file_each',
                'test_the_crash_file_goes_to_the_log_folder_as_it_is_now')


@pytest.mark.skipif(not Path('/usr/bin/python3').exists(), reason='needs the system Python with GTK')
def test_the_window_tests_of_test_crash_log_pass_under_the_system_python(tmp_path):
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(root), PYTHONDONTWRITEBYTECODE='1', DREAM_ROOT=str(tmp_path / 'root'),
               NO_AT_BRIDGE='1')
    (tmp_path / 'root').mkdir()
    result = subprocess.run(['/usr/bin/python3', '-m', 'unittest', 'discover', '-s', 'tests', '-p', 'test_crash_log.py',
                             '-v'], cwd=root, env=env, capture_output=True, text=True, timeout=240)
    report = result.stdout + result.stderr
    # DREAM-693: a failure is a failure whatever else the output says; a missing prerequisite is considered only after.
    assert result.returncode == 0, report[-6000:]
    if NEEDS in result.stderr:
        pytest.skip('the system Python here has no GTK/VTE/WebKit bindings')
    assert 'skipped' not in result.stderr, result.stderr
    # unittest prints a test's name, then (for one with a docstring) its first line, then the outcome. The exit code
    # above already says every test that ran passed; this says the window tests were among them, by name.
    ran = set(re.findall(r'^(test_\w+) \(', result.stderr, re.M))
    missing = [name for name in WINDOW_TESTS if name not in ran]
    assert not missing, (missing, result.stderr[-3000:])
    assert re.search(r'^OK$', result.stderr, re.M) and not re.search(r'^(FAIL|ERROR): ', result.stderr, re.M)
