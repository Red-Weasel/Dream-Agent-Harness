"""DREAM-462: memory_read (and all memory tools) accept a name given WITH its .md extension.

Owner, 2026-11-15: memory_read showed "385 attempts · 12 completed · 373 failed". The failures were all
"no memory named '<name>-md'": a model passes the file name it saw ("foo.md"), slugify turned ".md" into
"-md", and "foo-md" never exists. Stripping a trailing .md first makes "foo" and "foo.md" the same memory.
"""
from dream.tools.memory_file_tools import _name


def test_trailing_md_extension_is_stripped_not_slugged_to_dash_md():
    assert _name('orbit-launch-scene-notes.md') == 'orbit-launch-scene-notes'
    assert _name('orbit-launch-scene-notes') == 'orbit-launch-scene-notes'
    # The two forms resolve to the SAME memory name.
    assert _name('device-target-and-root-path.md') == _name('device-target-and-root-path')


def test_md_strip_is_case_insensitive_and_only_the_extension():
    assert _name('My Memory.MD') == 'my-memory'
    assert _name('foo.md') == 'foo'
    # A real name that merely ends in "md" with no dot is NOT altered.
    assert _name('scrum-md') == 'scrum-md'
    # Empty / junk still rejected.
    assert _name('.md') is None
    assert _name('') is None
