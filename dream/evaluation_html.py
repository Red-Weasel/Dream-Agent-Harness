"""Conservative resource-free CSS profile shared by fixed artifact graders.

This is an acceptance profile, not a general HTML/CSS sanitizer. Graded HTML is
never executed in the evaluations UI. Unknown CSS functions and at-rules fail
closed, so new resource syntax cannot silently qualify as a standalone report.
"""
import re

_SAFE_FUNCTIONS = frozenset('''
    rgb rgba hsl hsla hwb lab lch oklab oklch color color-mix
    calc min max clamp var env
    linear-gradient radial-gradient conic-gradient
    repeating-linear-gradient repeating-radial-gradient repeating-conic-gradient
    translate translatex translatey translatez translate3d
    scale scalex scaley scalez scale3d rotate rotatex rotatey rotatez rotate3d
    skew skewx skewy matrix matrix3d perspective cubic-bezier steps counter counters
'''.split())


def unsafe_report_css(value):
    value = value or ''
    if not isinstance(value, str) or '\\' in value or '@' in value:
        return True
    text = re.sub(r'/\*.*?\*/', '', value, flags=re.S)
    functions = re.findall(r'([-_a-zA-Z][-_a-zA-Z0-9]*)\s*\(', text)
    return any(name.lower() not in _SAFE_FUNCTIONS for name in functions)
