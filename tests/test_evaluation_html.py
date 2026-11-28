"""Both fixed report graders reject CSS resource functions, including string URLs."""
import pytest

from dream.evaluations import _grade_output
from dream.improvement_fixtures import grade_fixture


REPORT = ('<html lang="en"><h1>Cedar</h1><table><tr><th>Metric</th><th>Count</th></tr>'
          '<tr><td>Completed</td><td>12</td></tr><tr><td>Remaining</td><td>3</td></tr></table>'
          '<p>Deadline: 2026-11-15</p>{extra}</html>')


@pytest.mark.parametrize('function', ['image-set', '-webkit-image-set', 'image', 'url', 'expression', 'unknown-new-function'])
@pytest.mark.parametrize('element', [True, False])
def test_resource_or_unqualified_css_functions_fail_both_graders(tmp_path, function, element):
    css = function + '("https://example.invalid/pixel.png" 1x)'
    extra = '<style>body{background:' + css + '}</style>' if element else "<div style='background:" + css + "'></div>"
    (tmp_path / 'report.html').write_text(REPORT.format(extra=extra))
    for checks, _ in (_grade_output('artifact', tmp_path, 'report.html'),
                      grade_fixture('development', 'artifact', tmp_path, 'report.html')):
        assert not all(check['passed'] for check in checks)


@pytest.mark.parametrize('css', ['color:rgb(102 51 153)', 'width:calc(100% - 2rem)',
    'background:linear-gradient(90deg, #000, #333)', 'color:var(--accent)', 'padding:clamp(1rem, 2vw, 3rem)'])
def test_common_nonresource_css_remains_usable(tmp_path, css):
    (tmp_path / 'report.html').write_text(REPORT.format(extra="<div style='" + css + "'></div>"))
    for checks, _ in (_grade_output('artifact', tmp_path, 'report.html'),
                      grade_fixture('development', 'artifact', tmp_path, 'report.html')):
        assert all(check['passed'] for check in checks)
