"""Session-owned skill eligibility, independent of startup tool permissions."""
from __future__ import annotations

import secrets
from typing import Iterable

from . import loader


def validated_names(names: object) -> list[str]:
    if (not isinstance(names, list) or len(names) > 2048
            or any(not isinstance(n, str) or not 0 < len(n) <= 256 for n in names)):
        raise ValueError('Choose a list of at most 2048 skill names.')
    return list(dict.fromkeys(n.casefold() for n in names))


class SkillSelection:
    """Only eligibility changes. Previously read instructions remain in history."""

    def __init__(self, names: Iterable[str] = (), *, source: str = 'No skills selected', warning: str = ''):
        self.names = frozenset(n.casefold() for n in names)
        self.revision = secrets.token_urlsafe(18)
        self.source = source
        self.warning = warning

    @classmethod
    def for_new_session(cls, skills):
        """A session starts with every enabled skill active (DREAM-818: nothing saved narrows it)."""
        return cls([s.name for s in skills if loader.enabled(s)], source='All enabled skills')

    def eligible(self, skills):
        return [s for s in skills if s.name.casefold() in self.names and loader.enabled(s)]

    def snapshot(self, skills, session_id: str = ''):
        return {'session_id': session_id, 'revision': self.revision,
                'names': sorted(s.name for s in self.eligible(skills)),
                'selected_names': sorted(self.names), 'source': self.source, 'warning': self.warning}

    def apply(self, names, revision, skills, session_id: str = ''):
        if revision != self.revision:
            raise ValueError('Active skills changed. Refresh before choosing again.')
        chosen = validated_names(names)
        available = {s.name.casefold(): s for s in skills if loader.enabled(s)}
        missing = [n for n in chosen if n not in available]
        if missing:
            raise ValueError('Skills unavailable or disabled: ' + ', '.join(missing[:8]))
        self.names = frozenset(chosen)
        self.revision = secrets.token_urlsafe(18)
        self.source = 'Selected for this session'
        self.warning = ''
        return self.snapshot(skills, session_id)
