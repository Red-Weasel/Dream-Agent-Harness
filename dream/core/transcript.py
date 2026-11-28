"""Bounded durable tool excerpts and conservative truncation provenance."""

TOOL_EXCERPT_CHARS = 4000   # DREAM-499 (Astra #3): was 2000; retain more of each long tool result durably
TRUNCATION_MARKER = '\n[Dream transcript truncated: remaining content was not stored.]'
# DREAM-504: records written before DREAM-499 were clipped at 2,000 characters, the oldest of them without a
# marker. The read-side check must keep treating that length as possibly incomplete after the write cap rose.
LEGACY_EXCERPT_CHARS = 2000
_EXCERPT_ROLES = frozenset({'tool_use', 'tool_result', 'error'})
# DREAM-569: how a failed tool result is marked in the transcript, so a reader of the saved session (a resume,
# read_session, the session digest) can tell a refusal from a success. The call row says nothing about that.
TOOL_ERROR_MARK = '[tool error] '


# DREAM-551: what stands between the kept start and the kept end. It opens like TRUNCATION_MARKER, so every
# reader that looks for "[Dream transcript truncated:" still finds it.
_MIDDLE_MARKER = '\n[Dream transcript truncated: {n:,} characters in the middle were not stored.]\n'
_MARKER_OPENING = '\n[Dream transcript truncated: '


def result_excerpt(content: str, is_error: bool) -> str:
    """A tool result as the transcript stores it: marked when the tool reported an error (DREAM-569)."""
    return tool_excerpt((TOOL_ERROR_MARK + content) if is_error else content)


def tool_excerpt(content: str) -> str:
    """Keep the existing storage bound while making omitted text visible.

    DREAM-551: the bound holds the START and the END of a long record. It used to hold only the start, and the
    end of a tool's output is where it says how it went ("500 passed", "exit 0", the error): /goal's
    evaluator and a resumed session read these saved rows and never saw it."""
    if len(content) <= TOOL_EXCERPT_CHARS:
        return content
    room = TOOL_EXCERPT_CHARS - len(_MIDDLE_MARKER.format(n=len(content)))
    head = room // 2
    tail = room - head
    return content[:head] + _MIDDLE_MARKER.format(n=len(content) - head - tail) + content[len(content) - tail:]


def record_may_be_truncated(role: str, content: str) -> bool:
    """Legacy records at the old cap have no way to prove completeness.

    A tool can imitate the marker, but that only makes evidence less conclusive.
    This is an omission signal, never a claim of trusted content or completion.
    """
    return (role in _EXCERPT_ROLES
            and (len(content) >= TOOL_EXCERPT_CHARS or len(content) == LEGACY_EXCERPT_CHARS
                 or _MARKER_OPENING in content))      # the older end marker and the middle one both open so
