"""Fixed public tasks and separate host-only grading for improvement experiments.

Only ``fixtures`` output is sent to workers. Answer keys and graders stay here.
Outputs are parsed as data, never imported, executed, or rendered by the host.
"""
from __future__ import annotations

import ast
import hashlib
import json
from copy import deepcopy
from html.parser import HTMLParser
from pathlib import Path
import re

from .mission_execution import _read
from .evaluation_html import unsafe_report_css


_TASKS = {
    'development': [
        {'id': 'repair', 'title': 'Repair a boundary condition', 'output': 'shipping.py',
         'goal': 'Fix shipping.py so orders of exactly 50 also ship free. Preserve all other source behavior and change only the comparison operator.',
         'files': {'shipping.py': 'def shipping(total):\n    return 0 if total > 50 else 5\n'}},
        {'id': 'csv', 'title': 'Calculate exact region totals', 'output': 'totals.json',
         'goal': 'Read sales.csv and write totals.json with exactly totals (decimal strings with two fractional digits by region), rows (all source data rows), and excluded (blank amount rows). Exclude blank amounts from totals and preserve quoted region names.',
         'files': {'sales.csv': 'region,amount\n"North, Central",10.10\nSouth,20.00\n"North, Central",2.20\nSouth,\n'}},
        {'id': 'artifact', 'title': 'Create a standalone report', 'output': 'report.html',
         'goal': 'Read brief.txt and create standalone report.html without external resources or scripts. Use lang="en" on html, an h1 containing the project name, a two-column table with nonempty column headers and exactly the supplied metric names and values, and a paragraph describing the delivery deadline.',
         'files': {'brief.txt': 'Project: Cedar\nDeadline: 2026-11-15\nMetrics: Completed 12; Remaining 3\n'}},
    ],
    'heldout': [
        {'id': 'repair', 'title': 'Repair a different boundary condition', 'output': 'discount.py',
         'goal': 'Fix discount.py so orders of exactly 80 also receive the discount. Preserve all other source behavior and change only the comparison operator.',
         'files': {'discount.py': 'def discount(total):\n    return 8 if total > 80 else 0\n'}},
        {'id': 'csv', 'title': 'Calculate unseen region totals', 'output': 'totals.json',
         'goal': 'Read sales.csv and write totals.json with exactly totals (decimal strings with two fractional digits by region), rows (all source data rows), and excluded (blank amount rows). Exclude blank amounts from totals and preserve quoted region names.',
         'files': {'sales.csv': 'region,amount\n"East, Bay",3.05\nWest,11.10\n"East, Bay",-1.20\nWest,0.90\n"East, Bay",\nWest,\n'}},
        {'id': 'artifact', 'title': 'Create an unseen standalone report', 'output': 'report.html',
         'goal': 'Read brief.txt and create standalone report.html without external resources or scripts. Use lang="en" on html, an h1 containing the project name, a two-column table with nonempty column headers and exactly the supplied metric names and values, and a paragraph describing the delivery deadline.',
         'files': {'brief.txt': 'Project: Willow\nDeadline: 2027-02-19\nMetrics: Accepted 17; Pending 6\n'}},
    ],
}
_ANSWERS = {
    ('development', 'repair'): 'def shipping(total):\n    return 0 if total >= 50 else 5\n',
    ('heldout', 'repair'): 'def discount(total):\n    return 8 if total >= 80 else 0\n',
    ('development', 'csv'): {'totals': {'North, Central': '12.30', 'South': '20.00'}, 'rows': 4, 'excluded': 1},
    ('heldout', 'csv'): {'totals': {'East, Bay': '1.85', 'West': '12.00'}, 'rows': 6, 'excluded': 2},
    ('development', 'artifact'): ('Cedar', '2026-11-15', {'completed': '12', 'remaining': '3'}),
    ('heldout', 'artifact'): ('Willow', '2027-02-19', {'accepted': '17', 'pending': '6'}),
}


def fixture_version():
    """Binds fixtures AND the grading implementation, separately from bundles."""
    source = Path(__file__).read_bytes()
    css_profile = Path(__file__).with_name('evaluation_html.py').read_bytes()
    return hashlib.sha256(source + b'\0' + css_profile).hexdigest()


def fixtures(split):
    return deepcopy(_TASKS[split])


def strict_json(text):
    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise ValueError('Duplicate JSON field')
            value[key] = item
        return value

    def nonfinite(value):
        raise ValueError('Nonfinite JSON number')

    return json.loads(text, object_pairs_hook=pairs, parse_constant=nonfinite)


def read_artifact(workspace, name, case_id, *, maximum=131072):
    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+', name):
        raise ValueError('Fixed output filename required')
    body = _read(Path(workspace), (name,), maximum=maximum)
    text = body.decode('utf-8')
    artifact = {'id': case_id + '-output', 'name': name, 'bytes': len(body),
                'sha256': hashlib.sha256(body).hexdigest(), 'text': text[:8192],
                'truncated': len(text) > 8192}
    return text, artifact


class _Report(HTMLParser):
    allowed = frozenset(('html head title meta style body h1 h2 h3 h4 h5 h6 '
        'table thead tbody tfoot tr td th caption col colgroup p div span section '
        'article main header footer ul ol li strong em small br hr code pre a img '
        'figure figcaption b i u dl dt dd blockquote').split())

    def __init__(self):
        super().__init__()
        self.headings, self.paragraphs, self.tables = [], [], []
        self.table = self.row = self.cell = self.paragraph = self.heading = None
        self.in_style = self.language = self.unsafe = self.invalid = False

    @staticmethod
    def normalize(parts):
        return ' '.join(''.join(parts).split())

    @staticmethod
    def unsafe_css(text):
        return unsafe_report_css(text)

    def handle_starttag(self, tag, attrs):
        self.unsafe |= tag not in self.allowed or len(attrs) != len({key for key, _ in attrs})
        attrs = dict(attrs)
        self.unsafe |= any(key.startswith('on') or key == 'http-equiv'
            or key in {'src', 'href'} and value and not re.fullmatch(r'#[^\s,]*', value)
            or key in {'srcset', 'ping', 'xlink:href', 'action', 'formaction', 'poster', 'background'} and bool(value)
            for key, value in attrs.items())
        self.unsafe |= self.unsafe_css(attrs.get('style') or '')
        self.language |= tag == 'html' and attrs.get('lang') == 'en'
        if tag == 'h1':
            self.heading = []
        if tag == 'style':
            self.in_style = True
        if tag == 'table':
            self.invalid |= self.table is not None
            self.table = []
        elif tag == 'tr':
            self.invalid |= self.table is None or self.row is not None
            self.row = []
        elif tag in {'td', 'th'}:
            self.invalid |= self.row is None or self.cell is not None
            self.cell = (tag, [])
        elif tag == 'p':
            self.paragraph = []

    def handle_endtag(self, tag):
        if tag == 'h1' and self.heading is not None:
            self.headings.append(self.normalize(self.heading))
            self.heading = None
        elif tag == 'style':
            self.in_style = False
        elif tag in {'td', 'th'}:
            if self.row is None or self.cell is None or self.cell[0] != tag:
                self.invalid = True
            else:
                self.row.append((tag, self.normalize(self.cell[1])))
            self.cell = None
        elif tag == 'tr':
            if self.table is None or self.row is None or self.cell is not None:
                self.invalid = True
            else:
                self.table.append(self.row)
            self.row = None
        elif tag == 'table':
            if self.table is None or self.row is not None:
                self.invalid = True
            else:
                self.tables.append(self.table)
            self.table = None
        elif tag == 'p' and self.paragraph is not None:
            self.paragraphs.append(self.normalize(self.paragraph))
            self.paragraph = None

    def handle_data(self, data):
        if self.in_style:
            self.unsafe |= self.unsafe_css(data)
        for collector in (self.heading, self.paragraph, self.cell[1] if self.cell else None):
            if collector is not None:
                collector.append(data)

    def exact_table(self, expected):
        if self.invalid or self.table is not None:
            return False
        for rows in self.tables:
            if len(rows) != len(expected) + 1 or len(rows[0]) != 2:
                continue
            if any(tag != 'th' or not text for tag, text in rows[0]):
                continue
            if any(len(row) != 2 for row in rows[1:]):
                continue
            actual = [tuple(value.casefold() for _, value in row) for row in rows[1:]]
            if sorted(actual) == sorted(expected.items()):
                return True
        return False


def grade_fixture(split, family, workspace, output, case_id=None):
    text, artifact = read_artifact(workspace, output, case_id or family)
    expected = _ANSWERS[(split, family)]
    if family == 'repair':
        try:
            passed = ast.dump(ast.parse(text)) == ast.dump(ast.parse(expected))
        except (SyntaxError, ValueError, RecursionError):
            passed = False
        checks = [{'name': 'exact comparison-only repair', 'passed': passed}]
    elif family == 'csv':
        try:
            value = strict_json(text)
        except (ValueError, RecursionError):
            value = None
        checks = [{'name': 'exact decimal totals and row accounting', 'passed': isinstance(value, dict)
            and type(value.get('rows')) is int and type(value.get('excluded')) is int and value == expected}]
    else:
        report = _Report()
        report.feed(text)
        report.close()
        name, deadline, metrics = expected
        checks = [
            {'name': 'project heading and English language', 'passed': report.language
             and any(re.search(r'\b' + re.escape(name) + r'\b', heading) for heading in report.headings)},
            {'name': 'exact metric table and deadline paragraph', 'passed': report.exact_table(metrics)
             and any(re.search(r'(?<![0-9])' + re.escape(deadline) + r'(?![0-9])', p) for p in report.paragraphs)},
            {'name': 'standalone nonexecutable HTML profile', 'passed': not report.unsafe},
        ]
    return checks, artifact
